"""Generate RPM specs for commit-addressed Python Git sources."""

import re

from packaging.version import Version

from backend.core.spec_generator import ensure_enabled_extras


def rpm_version_for_python(value: str) -> str:
    version = Version(value)
    if version.epoch:
        raise ValueError('Python version epochs are not yet supported for Git packages')
    result = '.'.join(str(part) for part in version.release)
    if version.pre:
        result += f'~{version.pre[0]}{version.pre[1]}'
    if version.post is not None:
        result += f'^post{version.post}'
    if version.dev is not None:
        result += f'~dev{version.dev}'
    if version.local:
        result += f'+{version.local}'
    if len(result) > 100:
        raise ValueError('Git-derived RPM version is too long')
    return result


def validate_git_source_spec(spec: str, name: str, commit: str) -> None:
    sources = re.findall(r'^\s*Source0?\s*:\s*(\S+)\s*$', spec, re.MULTILINE | re.IGNORECASE)
    if sources != [f'{name}-{commit}.tar.gz']:
        raise ValueError(f'Spec Source0 must be the archived Git commit {commit}')


def generate_git_spec(name: str, commit: str, metadata: dict, enabled_extras: list[str]) -> str:
    if not re.fullmatch(r'[a-z0-9][a-z0-9-]*', name):
        raise ValueError('Invalid package name')
    if not re.fullmatch(r'[0-9a-f]{40}', commit):
        raise ValueError('Invalid Git commit')
    python_version = str(Version(metadata['version']))
    rpm_version = rpm_version_for_python(python_version)
    for extra in enabled_extras:
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', extra):
            raise ValueError(f'Invalid Python extra name: {extra!r}')
    extras_argument = f" -x {','.join(sorted(set(enabled_extras)))}" if enabled_extras else ''
    summary = str(metadata.get('summary') or '').strip().split('\n', 1)[0] or f'Python package {name}'
    license_value = str(metadata.get('license') or '').strip().split('\n', 1)[0] or 'Unknown'
    summary = summary.replace('%', '%%')[:200]
    license_value = license_value.replace('%', '%%')[:100]
    spec = f"""# Git commit: {commit}
Name:           python3-{name}
Version:        {rpm_version}
Release:        1%{{?dist}}
Summary:        {summary}
License:        {license_value}
Source0:        {name}-{commit}.tar.gz
BuildArch:      noarch
BuildRequires:  python3-devel
BuildRequires:  pyproject-rpm-macros

%description
{summary}

%prep
%autosetup -n {name}-{commit}

%generate_buildrequires
export SETUPTOOLS_SCM_PRETEND_VERSION='{python_version}'
%pyproject_buildrequires{extras_argument}

%build
export SETUPTOOLS_SCM_PRETEND_VERSION='{python_version}'
%pyproject_wheel

%install
%pyproject_install
%pyproject_save_files '*'
if [ -d "%{{buildroot}}%{{_bindir}}" ]; then
    find "%{{buildroot}}%{{_bindir}}" \\( -type f -o -type l \\) -printf '%{{_bindir}}/%%P\\n' >> %{{pyproject_files}}
fi

%files -f %{{pyproject_files}}
"""
    return ensure_enabled_extras(spec, enabled_extras)
