"""Stored Git credentials: encryption, URL rules and the environment for ``git``."""

import base64
from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import re
import shlex
import tempfile
from urllib.parse import urlsplit

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from django.conf import settings

_SCP_URL_RE = re.compile(r'^[A-Za-z0-9_][A-Za-z0-9_.-]*@[A-Za-z0-9][A-Za-z0-9.-]*:(?!/)\S+$')


def _fernet() -> Fernet:
    digest = hashlib.sha256(b'reqpm-credentials:' + settings.SECRET_KEY.encode()).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def encrypt(value: str) -> str:
    return _fernet().encrypt(value.encode()).decode()


def decrypt(value: str) -> str:
    try:
        return _fernet().decrypt(value.encode()).decode()
    except InvalidToken as exc:
        raise ValueError('The stored credential cannot be decrypted; create it again.') from exc


def generate_ssh_key(comment: str) -> tuple[str, str]:
    """Return ``(private_key, public_key)`` for a new Ed25519 key."""
    private_key, public_key = read_ssh_key(Ed25519PrivateKey.generate().private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.OpenSSH, serialization.NoEncryption(),
    ).decode())
    return private_key, f'{public_key} {comment}'


def read_ssh_key(value: str) -> tuple[str, str]:
    """Validate a pasted private key and return it with its public key."""
    private_key = value.replace('\r\n', '\n').strip() + '\n'
    data = private_key.encode()
    loader = (serialization.load_ssh_private_key if b'BEGIN OPENSSH' in data
              else serialization.load_pem_private_key)
    try:
        key = loader(data, password=None)
        public_key = key.public_key().public_bytes(
            serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH,
        ).decode()
    except TypeError as exc:
        raise ValueError('Keys protected by a passphrase are not supported.') from exc
    except Exception as exc:
        raise ValueError('This is not a valid SSH private key.') from exc
    return private_key, public_key


def is_ssh_url(url: str) -> bool:
    return url.startswith('ssh://') or bool(_SCP_URL_RE.match(url))


def is_remote_git_url(url: str) -> bool:
    if is_ssh_url(url):
        return True
    parts = urlsplit(url)
    return parts.scheme in ('http', 'https') and bool(parts.hostname) and not any(c.isspace() for c in url)


def url_problem(credential_type: str, host: str, url: str) -> str:
    """Why a credential cannot be used for ``url``; empty when it can."""
    if credential_type == 'ssh':
        return '' if is_ssh_url(url) else 'An SSH key needs an SSH URL, e.g. git@github.com:org/repo.git.'
    parts = urlsplit(url)
    netloc = parts.netloc.rpartition('@')[2].lower()
    if parts.scheme != 'https' or netloc != host.lower():
        return f'This API token is only used for https://{host}/ URLs.'
    return ''


@contextmanager
def git_auth_env(credential, url: str):
    """
    Yield the environment for a ``git`` command that contacts ``url``.

    ``credential`` may be None. Secrets never appear in arguments, remote URLs
    or repository configuration.
    """
    env = {'GIT_TERMINAL_PROMPT': '0'}
    if credential is not None:
        problem = url_problem(credential.type, credential.host, url)
        if problem:
            raise ValueError(f'Credential "{credential.name}": {problem}')

    with tempfile.TemporaryDirectory(prefix='reqpm-auth-') as directory:
        known_hosts = Path(directory) / 'known_hosts'
        stored_hosts = credential.known_hosts if credential is not None else ''
        if is_ssh_url(url):
            known_hosts.write_text(stored_hosts)
            # Host keys are trusted on first use and remembered with the credential.
            command = ['ssh', '-F', '/dev/null', '-o', 'BatchMode=yes',
                       '-o', f'UserKnownHostsFile={known_hosts}',
                       '-o', 'StrictHostKeyChecking=accept-new']
            if credential is not None:
                key_file = Path(directory) / 'key'
                key_file.touch(mode=0o600)
                key_file.write_text(decrypt(credential.secret))
                command += ['-i', str(key_file), '-o', 'IdentitiesOnly=yes']
            env['GIT_SSH_COMMAND'] = shlex.join(command)
        elif credential is not None:
            basic = base64.b64encode(
                f'{credential.username or "x-access-token"}:{decrypt(credential.secret)}'.encode()
            ).decode()
            env.update({
                'GIT_CONFIG_COUNT': '1',
                'GIT_CONFIG_KEY_0': f'http.https://{credential.host}/.extraHeader',
                'GIT_CONFIG_VALUE_0': f'Authorization: Basic {basic}',
            })
        try:
            yield env
        finally:
            if credential is not None and is_ssh_url(url):
                learned = known_hosts.read_text()
                if learned != stored_hosts:
                    credential.known_hosts = learned
                    if credential.pk:
                        credential.save(update_fields=['known_hosts'])


def git_environment(overrides: dict) -> dict:
    return {**os.environ, **overrides}
