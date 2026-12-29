"""Validated, signed external repository configuration for Mock."""

import re
from urllib.parse import urlsplit


_NAME = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_-]*$')
_URL = re.compile(r'^[A-Za-z0-9._~:/%+$-]+$')


def parse_external_repositories(text):
    """Parse lines of name|HTTPS base URL|HTTPS RPM signing-key URL."""
    repositories = []
    names = set()
    for number, line in enumerate((text or '').splitlines(), 1):
        line = line.strip()
        if not line or line.startswith('#'):
            continue
        parts = [part.strip() for part in line.split('|')]
        if len(parts) != 3 or not _NAME.fullmatch(parts[0]):
            raise ValueError(f'Line {number}: expected name|HTTPS repository URL|HTTPS signing-key URL')
        name, baseurl, keyurl = parts
        if name.lower() in names:
            raise ValueError(f'Line {number}: duplicate repository name {name}')
        for value in (baseurl, keyurl):
            try:
                parsed = urlsplit(value)
                valid = (
                    _URL.fullmatch(value) and parsed.scheme == 'https' and parsed.hostname
                    and not parsed.username and not parsed.password and not parsed.query
                    and not parsed.fragment and (parsed.port is None or parsed.port > 0)
                )
            except ValueError:
                valid = False
            if not valid:
                raise ValueError(f'Line {number}: repository and key URLs must be valid HTTPS URLs')
        names.add(name.lower())
        repositories.append((name, baseurl, keyurl))
    return repositories


def external_repository_config(repositories):
    return ''.join(
        f'\n[reqpm-extra-{name}]\nname=ReqPM {name}\nbaseurl={baseurl}\n'
        f'enabled=1\ngpgcheck=1\ngpgkey={keyurl}\nsslverify=1\nskip_if_unavailable=0\n'
        for name, baseurl, keyurl in repositories
    )


def write_mock_wrapper(path, target, repository_config, environment=None):
    base = target if target.endswith('.cfg') else f'{target}.cfg'
    path.write_text(
        f'include({base!r})\nconfig_opts[\'dnf.conf\'] += {repository_config!r}\n'
        + ''.join(f"config_opts['environment'][{name!r}] = {value!r}\n"
                  for name, value in (environment or {}).items())
    )
