"""Conservative, line-preserving view of RPM package headers."""

import difflib
import re

HEADER = re.compile(r'^([ \t]*)([A-Za-z][A-Za-z0-9_]*(?:\([^)]*\))?):([ \t]*)(.*?)(\r?\n)?$')
SECTION = re.compile(r'^%(package|description|prep|generate_buildrequires|build|install|check|files|'
                     r'pre|post|preun|postun|trigger\w*|changelog)\b(.*)$')
PACKAGE = re.compile(r'^\s*(-n\s+)?([A-Za-z0-9_.+-]+)\s*$')
REPEATABLE_TAGS = {
    'requires': 'Requires', 'recommends': 'Recommends', 'suggests': 'Suggests',
    'supplements': 'Supplements', 'enhances': 'Enhances', 'provides': 'Provides',
    'conflicts': 'Conflicts', 'obsoletes': 'Obsoletes', 'buildrequires': 'BuildRequires',
    'buildconflicts': 'BuildConflicts',
}
SINGLE_TAGS = {
    'summary': 'Summary', 'license': 'License', 'url': 'URL', 'group': 'Group',
    'buildarch': 'BuildArch', 'version': 'Version', 'release': 'Release',
}


def spec_packages(content):
    """Return literal package headers; conditional and managed fields are read-only."""
    packages = [{'name': '(main)', 'id': -1, 'fields': [], 'insert_after': None}]
    current = packages[0]
    headers = True
    conditional = 0
    header_conditional = 0
    managed = False
    main_name = None
    for index, line in enumerate(content.splitlines(keepends=True)):
        stripped = line.strip()
        if stripped.startswith('# ReqPM:') and stripped.endswith('-begin'):
            managed = True
        if headers and header_conditional and (
            (stripped.startswith('%endif') and conditional == header_conditional)
            or (re.match(r'^%el(?:se|if)\b', stripped) and conditional == header_conditional)
        ):
            headers = False
        if re.match(r'^%if(?:arch|narch|os|nos)?\b', stripped):
            conditional += 1
        elif stripped.startswith('%endif'):
            conditional = max(0, conditional - 1)
        section = SECTION.match(stripped)
        if section:
            headers = section.group(1) == 'package'
            if headers:
                match = PACKAGE.match(section.group(2))
                header_conditional = conditional
                name = section.group(2).strip()
                if match:
                    suffix = match.group(2)
                    name = suffix if match.group(1) else f'{main_name or "(main)"}-{suffix}'
                current = {
                    'name': name, 'id': index, 'fields': [],
                    'insert_after': index if match and not managed and line.endswith('\n') else None,
                }
                packages.append(current)
            continue
        match = HEADER.match(line) if headers else None
        if match:
            tag = match.group(2)
            value = match.group(4)
            if current is packages[0] and tag.lower() == 'name' and re.fullmatch(r'[A-Za-z0-9_.+-]+', value):
                main_name = value
                current['name'] = value
                if not conditional and not managed and line.endswith('\n'):
                    current['insert_after'] = index
            editable = (
                conditional == header_conditional and not managed and bool(value.strip())
                and tag.lower() != 'name'
                and not (current is packages[0] and tag.lower() in {'version', 'release'})
                and not any(c in value for c in '%#\\')
            )
            current['fields'].append({
                'line': index, 'tag': tag, 'value': value, 'editable': editable,
            })
        if stripped.startswith('# ReqPM:') and stripped.endswith('-end'):
            managed = False
    return packages


def edit_spec_fields(content, changes):
    """Apply validated header changes without rewriting other spec lines."""
    if not isinstance(changes, list) or not changes:
        raise ValueError('Provide at least one field change.')
    packages = spec_packages(content)
    fields = {field['line']: field for package in packages for field in package['fields']}
    package_by_id = {package['id']: package for package in packages}
    lines = content.splitlines(keepends=True)
    seen = set()
    inserts = {}
    added_single = set()
    for change in changes:
        if not isinstance(change, dict):
            raise ValueError('Each change must be an object.')
        operation = change.get('op', 'edit')
        if operation == 'add':
            package_id = change.get('package')
            package = package_by_id.get(package_id) if type(package_id) is int else None
            tag = change.get('tag')
            tag_key = tag.lower() if isinstance(tag, str) else ''
            canonical_tag = REPEATABLE_TAGS.get(tag_key) or SINGLE_TAGS.get(tag_key)
            if not package or package['insert_after'] is None:
                raise ValueError('Cannot safely add fields to this package; use the raw editor.')
            if not canonical_tag or (package_id == -1 and tag_key in {'version', 'release'}):
                raise ValueError('This header cannot be added here; use the raw editor.')
            if package_id != -1 and tag_key in {'buildrequires', 'buildconflicts'}:
                raise ValueError('Build dependencies can only be added to the main package.')
            if tag_key in SINGLE_TAGS:
                if (package_id, tag_key) in added_single or any(
                    field['tag'].lower() == tag_key for field in package['fields']
                ):
                    raise ValueError(f'{canonical_tag} already exists in this package.')
                added_single.add((package_id, tag_key))
            value = change.get('value')
            if not isinstance(value, str) or not value.strip() or any(c in value for c in '\r\n%#\\'):
                raise ValueError('Invalid value; use the raw editor for macros or comments.')
            anchor = package['insert_after']
            newline = '\r\n' if lines[anchor].endswith('\r\n') else '\n'
            inserts.setdefault(anchor, []).append(f'{canonical_tag}: {value.strip()}{newline}')
            continue
        if operation not in ('edit', 'remove') or type(change.get('line')) is not int:
            raise ValueError('Each edit or removal must specify a line number.')
        index = change['line']
        field = fields.get(index)
        if index in seen or not field or not field['editable']:
            raise ValueError(f'Field on line {index + 1} cannot be edited safely.')
        seen.add(index)
        if operation == 'remove':
            lines[index] = ''
            continue
        value = change.get('value')
        if not isinstance(value, str) or not value.strip() or any(c in value for c in '\r\n%#\\'):
            raise ValueError(f'Invalid value on line {index + 1}; use the raw editor for macros or comments.')
        match = HEADER.match(lines[index])
        lines[index] = f'{match.group(1)}{match.group(2)}:{match.group(3)}{value.strip()}{match.group(5) or ""}'
    return ''.join(line + ''.join(inserts.get(index, [])) for index, line in enumerate(lines))


CONDITIONAL = re.compile(r'^%(if\w*|else|elif\w*|endif)\b')


def _managed_marker(line, kind):
    stripped = line.strip()
    return stripped.startswith('# ReqPM:') and stripped.endswith(f'-{kind}')


def _is_dependency(line):
    if _managed_marker(line, 'begin') or _managed_marker(line, 'end'):
        return True
    match = HEADER.match(line)
    return bool(match) and match.group(2).split('(')[0].lower() in REPEATABLE_TAGS


def _only_dependencies(lines):
    """Whether ``lines`` hold just dependencies with their comments and complete conditionals."""
    depth = 0
    for line in lines:
        stripped = line.strip()
        conditional = CONDITIONAL.match(stripped)
        if conditional:
            depth += conditional.group(1).startswith('if') - (conditional.group(1) == 'endif')
            if depth < 0 or (depth == 0 and conditional.group(1).startswith('el')):
                return False
        elif stripped and not stripped.startswith('#') and not _is_dependency(line):
            return False
    return depth == 0


def _header_sections(lines):
    """Header line range of each package, keyed by its ``%package`` argument (``None``: main)."""
    sections, repeated = {}, set()
    key, start = None, 0
    for index, line in enumerate([*lines, '%changelog']):
        section = SECTION.match(line.strip())
        if not section:
            continue
        if start is not None:
            if key in sections:
                repeated.add(key)
            sections[key] = (start, index)
        key, start = (section.group(2).strip(), index + 1) if section.group(1) == 'package' else (None, None)
    return {key: span for key, span in sections.items() if key not in repeated}


def _split_managed(lines):
    """``lines`` without the bodies of managed blocks, and those bodies by begin marker."""
    kept, bodies, body = [], {}, None
    for line in lines:
        if _managed_marker(line, 'end'):
            body = None
        if body is None:
            kept.append(line)
        else:
            body.append(line)
        if _managed_marker(line, 'begin'):
            body = bodies.setdefault(line.strip(), [])
    return kept, bodies


def update_dependency_headers(content, source):
    """
    Give ``content`` the dependency headers of ``source``, package by package.

    Every other line of ``content`` is kept, as are the packages that only one
    of the specs has and the bodies of ReqPM-managed blocks.
    """
    if source and not source.endswith('\n'):
        source += '\n'
    lines = content.splitlines(keepends=True)
    source_lines = source.splitlines(keepends=True)
    source_sections = _header_sections(source_lines)
    # From the end, so the line numbers of earlier packages stay valid.
    for key, (start, end) in sorted(_header_sections(lines).items(), key=lambda item: -item[1][0]):
        if key not in source_sections:
            continue
        current, bodies = _split_managed(lines[start:end])
        wanted = _split_managed(source_lines[slice(*source_sections[key])])[0]
        merged = []
        for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, current, wanted, autojunk=False).get_opcodes():
            old, new = current[i1:i2], wanted[j1:j2]
            if tag == 'equal':
                merged += old
            elif _only_dependencies(old) and _only_dependencies(new) and any(map(_is_dependency, old + new)):
                # Comments and conditionals around a dependency change belong to it.
                merged += new
            else:
                merged += [line for line in old if not _is_dependency(line)]
                merged += [line for line in new if _is_dependency(line)]
        lines[start:end] = [part for line in merged for part in (line, *bodies.get(line.strip(), ()))]
    return ''.join(lines)
