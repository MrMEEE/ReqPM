"""Names of RPMs built from Python distributions."""

import re


def python_rpm_name(name: str) -> str:
    normalized = re.sub(r'[-_.]+', '-', name.strip().lower())
    normalized = re.sub(r'^(?:python3?-)+', '', normalized)
    if not normalized:
        raise ValueError(f'Cannot derive an RPM name from {name!r}')
    return f'python3-{normalized}'


def normalize_python_rpm_names(spec: str) -> str:
    """Fix duplicated Python prefixes in literal RPM names, not PyPI names."""
    header = re.compile(
        r'^(\s*(?:Name|Requires|BuildRequires|Provides|Obsoletes|Conflicts)\s*:\s*)'
        r'(python3-python(?:3)?[-_.][A-Za-z0-9._+-]+)',
        re.IGNORECASE | re.MULTILINE,
    )
    section = re.compile(
        r'^(\s*%(?:package|files|description|pyproject_extras_subpkg|python_extras_subpkg)'
        r'\s+-n\s+)(python3-python(?:3)?[-_.][A-Za-z0-9._+-]+)',
        re.IGNORECASE | re.MULTILINE,
    )
    for pattern in (header, section):
        spec = pattern.sub(lambda match: match.group(1) + python_rpm_name(match.group(2)), spec)
    return spec
