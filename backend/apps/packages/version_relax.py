"""
Spec helpers that make a package ignore upstream version requirements on a dependency.

The generated snippet runs at the end of %prep and strips version specifiers for one
dependency from the upstream build metadata, so both the generated BuildRequires and
the runtime Requires become unversioned for that dependency. Source distribution
PKG-INFO headers are updated too, since some build backends reuse that metadata.
"""
import re

MARKER_PREFIX = '# ReqPM: ignore version requirement for '
_NAME_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]*$')
_PREP_RE = re.compile(r'^%prep\b')
_SECTION_RE = re.compile(
    r'^%(generate_buildrequires|build|install|check|files|changelog|pre|post|preun|postun|'
    r'pretrans|posttrans|package|description|conf)\b'
)


def normalize_dependency_name(name: str) -> str:
    name = (name or '').strip()
    if not _NAME_RE.match(name):
        raise ValueError(f'Invalid dependency name: {name!r}')
    return re.sub(r'[-_.]+', '-', name).lower()


def ignored_version_requirements(spec_content: str) -> list[str]:
    return [
        line.strip()[len(MARKER_PREFIX):].strip()
        for line in (spec_content or '').splitlines()
        if line.strip().startswith(MARKER_PREFIX)
    ]


def _snippet(name: str) -> list[str]:
    pattern = '[-_.]'.join(part for part in name.split('-'))
    files = (
        r"\( -name pyproject.toml -o -name setup.cfg -o -name setup.py "
        r"-o -name 'requirements*.txt' \)"
    )
    pep508 = (
        rf"s/(^|[^A-Za-z0-9._-])({pattern})(\[[^]]*\])?[[:space:]]*"
        r"""(\([^)]*\)|(<=?|>=?|[=!~]=)[^\"';#]*)/\1\2\3/gI"""
    )
    poetry = rf"""s/^([[:space:]]*[\"']?{pattern}[\"']?[[:space:]]*=[[:space:]]*)\"[^\"]*\"/\1\"*\"/I"""
    pkg_info = (
        rf's/^(Requires-Dist:[[:space:]]*)({pattern})(\[[^]]*\])?[[:space:]]*'
        r'(\([^)]*\)|(<=?|>=?|[=!~]=)[^;]*)/\1\2\3/I'
    )
    return [
        f'{MARKER_PREFIX}{name}',
        f'find %{{_builddir}} -maxdepth 4 -type f {files} '
        f'-exec sed -E -i -e "{pep508}" -e "{poetry}" {{}} + || true',
        f"find %{{_builddir}} -maxdepth 4 -type f -name PKG-INFO "
        f"-exec sed -E -i -e '1,/^[[:space:]]*$/ {{ {pkg_info}; }}' {{}} +",
    ]


def remove_ignore_version_requirement(spec_content: str, dependency_name: str) -> tuple[str, bool]:
    """Remove the snippet added by add_ignore_version_requirement. Returns (new_spec, changed)."""
    name = normalize_dependency_name(dependency_name)
    lines = spec_content.splitlines()
    out = []
    changed = False
    i = 0
    while i < len(lines):
        stripped = lines[i].strip()
        if (
            stripped.startswith(MARKER_PREFIX)
            and normalize_dependency_name(stripped[len(MARKER_PREFIX):]) == name
        ):
            changed = True
            if out and not out[-1].strip():
                out.pop()
            i += 1
            if i < len(lines) and lines[i].lstrip().startswith('find %{_builddir}'):
                i += 1
                if i < len(lines) and lines[i].strip() == _snippet(name)[2]:
                    i += 1
            continue
        out.append(lines[i])
        i += 1
    if not changed:
        return spec_content, False
    new_content = '\n'.join(out)
    if spec_content.endswith('\n'):
        new_content += '\n'
    return new_content, True


def add_ignore_version_requirement(spec_content: str, dependency_name: str) -> tuple[str, bool]:
    """Return (new_spec, changed). Raises ValueError if the spec has no %prep section."""
    name = normalize_dependency_name(dependency_name)
    lines = spec_content.splitlines()
    markers = [
        i for i, line in enumerate(lines)
        if line.strip().startswith(MARKER_PREFIX)
        and normalize_dependency_name(line.strip()[len(MARKER_PREFIX):]) == name
    ]
    if markers:
        snippet = _snippet(name)
        if len(markers) != 1 or markers[0] + 1 >= len(lines) or lines[markers[0] + 1].strip() != snippet[1]:
            raise ValueError(f'Existing override for {name} has been customized; update it manually')
        metadata_index = markers[0] + 2
        if metadata_index < len(lines) and lines[metadata_index].strip() == snippet[2]:
            return spec_content, False
        if metadata_index < len(lines) and 'PKG-INFO' in lines[metadata_index]:
            raise ValueError(f'Existing override for {name} has been customized; update it manually')
        lines.insert(metadata_index, snippet[2])
        content = '\n'.join(lines)
        if spec_content.endswith('\n'):
            content += '\n'
        return content, True

    prep_index = next((i for i, line in enumerate(lines) if _PREP_RE.match(line)), None)
    if prep_index is None:
        raise ValueError('Spec file has no %prep section')

    end = next(
        (i for i in range(prep_index + 1, len(lines)) if _SECTION_RE.match(lines[i])),
        len(lines),
    )
    insert_at = end
    while insert_at > prep_index + 1 and not lines[insert_at - 1].strip():
        insert_at -= 1

    snippet = ['', *_snippet(name)]
    new_lines = lines[:insert_at] + snippet + lines[insert_at:]
    new_content = '\n'.join(new_lines)
    if spec_content.endswith('\n'):
        new_content += '\n'
    return new_content, True


def _distribution_requirement_patterns(dependency_name):
    name = normalize_dependency_name(dependency_name)
    dependency_pattern = r'[-_.]'.join(re.escape(part) for part in name.split('-'))
    python_prefix = r'(?:python3(?:\.\d+)?|python%\{python3_pkgversion\})'
    dependency = (
        rf'(?:{python_prefix}dist\({dependency_pattern}(?:\[[^\]]+\])?\)'
        rf'|python3-{dependency_pattern}(?:\+[A-Za-z0-9._-]+)?(?![A-Za-z0-9._-]))'
    )
    simple = re.compile(
        rf'^(?P<prefix>\s*(?:BuildRequires|Requires)\s*:\s*{dependency})'
        r'\s*(?P<operator><=|>=|==|!=|=|<|>)\s*(?P<version>[A-Za-z0-9][A-Za-z0-9_.+~^-]*)'
        r'(?P<comment>\s*(?:#.*)?)$', re.IGNORECASE,
    )
    return simple, re.compile(dependency, re.IGNORECASE), re.compile(
        r'^\s*(?:BuildRequires|Requires)\s*:', re.IGNORECASE,
    )


def distribution_spec_version_mismatches(spec_content, dependency_name, provider_version):
    """Check simple explicit Python capability requirements; reject ambiguous syntax."""
    from packaging.specifiers import InvalidSpecifier, SpecifierSet
    from packaging.version import InvalidVersion, Version

    simple, target, field = _distribution_requirement_patterns(dependency_name)
    mismatched = False
    for line in spec_content.splitlines():
        code = line.split('#', 1)[0]
        if not field.match(code) or not target.search(code) or not re.search(r'[<>=!]', code):
            continue
        match = simple.match(line)
        if not match or 'dist(' not in match.group('prefix').lower():
            raise ValueError(f'Cannot safely compare complex spec requirement: {line.strip()}')
        operator = '==' if match.group('operator') == '=' else match.group('operator')
        try:
            if Version(provider_version) not in SpecifierSet(operator + match.group('version')):
                mismatched = True
        except (InvalidSpecifier, InvalidVersion) as exc:
            raise ValueError(f'Cannot compare spec requirement: {line.strip()}') from exc
    return mismatched


def add_distribution_version_override(spec_content: str, dependency_name: str, provider_id: int):
    """Relax a dependency without losing static requirements or an existing user override."""
    name = normalize_dependency_name(dependency_name)
    if provider_id <= 0:
        raise ValueError('Invalid distribution package identifier')
    had_override = name in ignored_version_requirements(spec_content)
    content, _ = add_ignore_version_requirement(spec_content, name)
    simple, target, field = _distribution_requirement_patterns(name)
    lines = content.splitlines()
    result = []
    edits = []
    for line in lines:
        match = simple.match(line)
        if match:
            replacement = match.group('prefix') + match.group('comment')
            marker = f'# ReqPM distribution override {provider_id}:{len(edits)}'
            edits.append({'marker': marker, 'original': line, 'replacement': replacement})
            result.extend([marker, replacement, f'{marker} end'])
        elif field.match(line) and target.search(line) and re.search(r'[<>=!]', line):
            raise ValueError(f'Cannot safely relax complex spec requirement: {line.strip()}')
        else:
            result.append(line)
    new_content = '\n'.join(result)
    if content.endswith('\n'):
        new_content += '\n'
    return new_content, {
        'provider_id': provider_id, 'created_metadata_override': not had_override, 'edits': edits,
    }


def validate_distribution_version_override(spec_content: str, dependency_name: str, record: dict):
    """Reject missing or customized generated overrides before reuse or reversal."""
    upgraded, changed = add_ignore_version_requirement(spec_content, dependency_name)
    if changed or upgraded != spec_content:
        raise ValueError('Distribution version override is missing or has been modified')
    lines = spec_content.splitlines()
    for edit in record['edits']:
        marker = edit['marker']
        indexes = [index for index, line in enumerate(lines) if line == marker]
        if len(indexes) != 1 or lines[indexes[0]:indexes[0] + 3] != [
            marker, edit['replacement'], f'{marker} end',
        ]:
            raise ValueError('Distribution version override has been modified')
    _, unrecorded = add_distribution_version_override(spec_content, dependency_name, record['provider_id'])
    if unrecorded['edits']:
        raise ValueError('Spec contains a new versioned requirement for the distribution package')


def remove_distribution_version_override(spec_content: str, dependency_name: str, record: dict):
    """Restore only the generated changes, keeping unrelated subsequent edits."""
    validate_distribution_version_override(spec_content, dependency_name, record)
    content = spec_content
    if record['created_metadata_override']:
        content, _ = remove_ignore_version_requirement(content, dependency_name)
    lines = content.splitlines()
    for edit in record['edits']:
        index = lines.index(edit['marker'])
        lines[index:index + 3] = [edit['original']]
    restored = '\n'.join(lines)
    if content.endswith('\n'):
        restored += '\n'
    return restored
