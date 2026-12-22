"""Validation for source archives before they are used in a build."""
import bz2
import gzip
import lzma
import re
import tarfile
import zipfile
import zlib
from typing import Union


ARCHIVE_SUFFIXES = ('.tar.gz', '.tar.bz2', '.tar.xz', '.tgz', '.zip', '.whl')

_PYPI_SOURCE_RE = re.compile(
    r'^%\{pypi_source(?:\s+([A-Za-z0-9._+-]+))?'
    r'(?:\s+(%\{version\}|[A-Za-z0-9._+~!-]+))?'
    r'(?:\s+(tar\.gz|tar\.bz2|tar\.xz|tgz|zip))?\}$'
)


def parse_pypi_source(expression, default_name, default_version):
    """Resolve the supported RPM pypi_source macro arguments."""
    match = _PYPI_SOURCE_RE.fullmatch(expression.strip())
    if not match:
        raise ValueError(f'Unsupported pypi_source expression: {expression}')
    name = match.group(1) or default_name
    version = match.group(2) or default_version
    if version == '%{version}':
        version = default_version
    if not name or not version:
        raise ValueError(f'pypi_source requires a package name and version: {expression}')
    return name, version, match.group(3) or 'tar.gz', bool(match.group(3))


def is_source_archive(name):
    return name.lower().endswith(ARCHIVE_SUFFIXES)


def valid_source_archive(path, name=None):
    """Check archive structure and compressed data, including its checksum."""
    name = (name or path.name).lower()
    try:
        if path.stat().st_size == 0:
            return False
        if name.endswith(('.zip', '.whl')):
            with zipfile.ZipFile(path) as archive:
                return bool(archive.infolist()) and archive.testzip() is None

        stream: Union[gzip.GzipFile, bz2.BZ2File, lzma.LZMAFile]
        if name.endswith(('.tar.gz', '.tgz')):
            stream = gzip.GzipFile(filename=path, mode='rb')
        elif name.endswith('.tar.bz2'):
            stream = bz2.BZ2File(path, 'rb')
        elif name.endswith('.tar.xz'):
            stream = lzma.LZMAFile(path, 'rb')
        else:
            raise ValueError(f'Unsupported source archive: {name}')

        with stream:
            with tarfile.open(fileobj=stream, mode='r|') as archive:
                found_member = False
                for member in archive:
                    found_member = True
                    if member.isfile():
                        source = archive.extractfile(member)
                        if source is None:
                            return False
                        while source.read(1024 * 1024):
                            pass
            while stream.read(1024 * 1024):
                pass
        return found_member
    except (OSError, EOFError, tarfile.TarError, zipfile.BadZipFile, lzma.LZMAError, zlib.error):
        return False
