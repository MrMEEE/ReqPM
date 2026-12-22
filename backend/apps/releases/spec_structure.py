"""Conservative, line-preserving view of RPM package headers."""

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
