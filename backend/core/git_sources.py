"""Resolve Git requirements and archive the exact selected commit."""

from dataclasses import dataclass
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import tempfile
from urllib.parse import parse_qsl, unquote, urlsplit, urlunsplit

from packaging.utils import canonicalize_name

from backend.core.git_metadata import GitMetadataError, read_git_metadata
from backend.core.source_archives import valid_source_archive


class GitSourceError(ValueError):
    """A Git requirement or its source could not be resolved."""


@dataclass(frozen=True)
class GitReference:
    url: str
    ref: str
    subdirectory: str


@dataclass(frozen=True)
class GitSource:
    commit: str
    archive_path: Path
    archive_root: str
    metadata: dict


def parse_git_reference(value: str) -> GitReference:
    if not value.startswith('git+'):
        raise GitSourceError('Only git+https and git+ssh direct references are supported')
    url = urlsplit(value[4:])
    if url.scheme not in ('https', 'ssh') or not url.hostname or url.query:
        raise GitSourceError('Only git+https and git+ssh URLs without queries are supported')
    if url.password or (url.scheme == 'https' and url.username):
        raise GitSourceError('Credentials must not be embedded in Git requirement URLs')
    path, separator, ref = url.path.rpartition('@')
    if not separator:
        path, ref = url.path, ''
    elif not path or not ref:
        raise GitSourceError('Invalid Git ref')
    ref = unquote(ref)
    if ref and (ref.startswith('-') or not re.fullmatch(r'[A-Za-z0-9._/-]+', ref)):
        raise GitSourceError('Invalid Git ref')
    try:
        fragment = parse_qsl(url.fragment, keep_blank_values=True, strict_parsing=True)
    except ValueError as exc:
        raise GitSourceError('Invalid Git URL fragment') from exc
    if any(key != 'subdirectory' for key, _ in fragment) or len(fragment) > 1:
        raise GitSourceError('Only one subdirectory URL fragment is supported')
    subdirectory = fragment[0][1] if fragment else ''
    parts = PurePosixPath(subdirectory).parts
    if subdirectory and (subdirectory.startswith('/') or '..' in parts or '\\' in subdirectory):
        raise GitSourceError('Invalid Git source subdirectory')
    if not path or path == '/':
        raise GitSourceError('Missing Git repository path')
    return GitReference(urlunsplit((url.scheme, url.netloc, path, '', '')), ref, subdirectory)


def _git(args: list[str], cwd: Path | None = None, *, check: bool = True) -> subprocess.CompletedProcess:
    env = dict(os.environ, GIT_TERMINAL_PROMPT='0', GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL='/dev/null')
    result = subprocess.run(
        ['git', '-c', 'core.hooksPath=/dev/null', '-c', 'protocol.allow=never',
         '-c', 'protocol.https.allow=always', '-c', 'protocol.ssh.allow=always', *args],
        cwd=cwd, env=env, text=True, capture_output=True, timeout=900,
    )
    if check and result.returncode:
        raise GitSourceError(f"Git operation failed: {(result.stderr or result.stdout).strip()[-1000:]}")
    return result


def _resolve_commit(repository: Path, ref: str) -> str:
    if not ref:
        candidates = ['HEAD']
    elif re.fullmatch(r'[0-9a-fA-F]{7,40}', ref):
        candidates = [ref]
    elif ref.startswith('refs/'):
        candidates = [ref]
    else:
        candidates = [f'refs/remotes/origin/{ref}', f'refs/tags/{ref}']
    commits = set()
    for candidate in candidates:
        result = _git(['rev-parse', '--verify', '--quiet', f'{candidate}^{{commit}}'], repository, check=False)
        if result.returncode == 0:
            commits.add(result.stdout.strip())
    if len(commits) != 1:
        raise GitSourceError(f'Git ref {ref or "HEAD"} is missing or ambiguous')
    return commits.pop()


def prepare_git_source(requirement_url: str, package_name: str, output_dir: Path) -> GitSource:
    """Fetch a fresh ref and create a commit-addressed archive without running upstream code."""
    reference = parse_git_reference(requirement_url)
    name = canonicalize_name(package_name)
    if not re.fullmatch(r'[a-z0-9][a-z0-9-]*', name):
        raise GitSourceError('Invalid package name')
    output_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='reqpm-git-') as temporary:
        checkout = Path(temporary) / 'repository'
        _git(['clone', '--quiet', '--no-checkout', '--', reference.url, str(checkout)])
        commit = _resolve_commit(checkout, reference.ref)
        _git(['checkout', '--quiet', '--detach', commit], checkout)
        submodules = _git(['ls-tree', '-r', commit], checkout).stdout
        if any(line.startswith('160000 ') for line in submodules.splitlines()):
            raise GitSourceError('Git submodules are not yet supported')
        metadata = read_git_metadata(checkout, reference.subdirectory)
        if canonicalize_name(metadata['name']) != name:
            raise GitMetadataError(
                f"Git source declares {metadata['name']!r}, not {package_name!r}"
            )
        archive_root = f'{name}-{commit}'
        target = output_dir / f'{archive_root}.tar.gz'
        tree = f'{commit}:{reference.subdirectory}' if reference.subdirectory else commit
        with tempfile.TemporaryDirectory(dir=output_dir, prefix='.git-source-') as temporary_archive:
            temporary_path = Path(temporary_archive) / target.name
            _git(['archive', '--format=tar.gz', f'--prefix={archive_root}/',
                  f'--output={temporary_path}', tree], checkout)
            if not valid_source_archive(temporary_path):
                raise GitSourceError('Git produced an invalid or empty source archive')
            os.replace(temporary_path, target)
        return GitSource(commit, target, archive_root, metadata)
