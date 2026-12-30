"""RPM-native comparisons, executed with the system Python that ships rpm."""

import functools
import json
import re
import subprocess
import sys
from pathlib import Path


_ATOM = re.compile(
    r'(python\d+(?:\.\d+)?dist\(([^)]+)\))'
    r'(?:\s*(<=|>=|=|<|>)\s*([^\s()]+))?'
)
_TOKEN = re.compile(
    r'python\d+(?:\.\d+)?dist\([^)]+\)(?:\s*(?:<=|>=|=|<|>)\s*[^\s()]+)?'
    r'|\(|\)|\b(?:and|or|with)\b'
)


def _normalize(name):
    return re.sub(r'[-_.]+', '-', name.lower()).split('[', 1)[0]


def _evr(value):
    epoch, separator, version = value.partition(':')
    if not separator:
        epoch, version = '0', epoch
    version, separator, release = version.rpartition('-')
    return (epoch, version, release) if separator else (epoch, release, '')


def _matches(expression, provides, target):
    import rpm

    flags = {
        None: 0, '=': rpm.RPMSENSE_EQUAL, '<': rpm.RPMSENSE_LESS,
        '>': rpm.RPMSENSE_GREATER,
        '<=': rpm.RPMSENSE_LESS | rpm.RPMSENSE_EQUAL,
        '>=': rpm.RPMSENSE_GREATER | rpm.RPMSENSE_EQUAL,
    }
    tokens = _TOKEN.findall(expression)
    if re.sub(r'\s+', '', ''.join(tokens)) != re.sub(r'\s+', '', expression):
        return None
    position = 0

    def atom(value):
        requirement = _ATOM.fullmatch(value)
        if not requirement:
            return None
        name, python_name, operator, version = requirement.groups()
        if _normalize(python_name) != _normalize(target):
            return None
        dependency = rpm.ds((name, flags[operator], version or ''), 'requires')
        for provide in provides:
            capability = _ATOM.fullmatch(provide)
            if capability and capability[1] == name:
                candidate = rpm.ds(
                    (capability[1], flags[capability[3]], capability[4] or ''), 'provides',
                )
                if dependency.Compare(candidate):
                    return True
        return False

    def term():
        nonlocal position
        if position >= len(tokens):
            raise ValueError('Missing RPM dependency operand')
        value = tokens[position]
        position += 1
        if value != '(':
            return atom(value)
        left = term()
        while position < len(tokens) and tokens[position] != ')':
            operator = tokens[position]
            position += 1
            if operator not in ('and', 'or', 'with'):
                raise ValueError('Unsupported RPM dependency operator')
            right = term()
            if operator == 'or':
                left = True if left is True or right is True else (
                    None if left is None or right is None else False
                )
            else:
                left = False if left is False or right is False else (
                    None if left is None or right is None else True
                )
        if position >= len(tokens) or tokens[position] != ')':
            raise ValueError('Unbalanced RPM dependency')
        position += 1
        return left

    try:
        result = term()
        return result if position == len(tokens) else None
    except ValueError:
        return None


def _inspect(data):
    import rpm

    candidates = data['candidates']
    selected = data.get('selected')
    for candidate in candidates:
        candidate['update_from_evr'] = selected.get('evr') if selected else None
        candidate['newer_than_selected'] = bool(
            selected and selected.get('evr') and candidate['name'] == selected.get('name')
            and candidate['arch'] == selected.get('arch')
            and rpm.labelCompare(_evr(candidate['evr']), _evr(selected['evr'])) > 0
        )
        reasons = []
        compatible = True
        for consumer in data['consumers']:
            if 'requires' not in consumer or 'provides' not in candidate:
                compatible = None if compatible is True else compatible
                reasons.append(f"Refresh RPM dependency metadata for {consumer['name']}.")
                continue
            for requirement in consumer['requires']:
                if not any(
                    _normalize(match[2]) == _normalize(data['package_name'])
                    for match in _ATOM.finditer(requirement)
                ):
                    continue
                matches = _matches(requirement, candidate['provides'], data['package_name'])
                if matches is not True:
                    compatible = False if matches is False else (
                        None if compatible is True else compatible
                    )
                    reasons.append(
                        f"{consumer['name']} {consumer['evr']} requires {requirement}."
                        if matches is False else
                        f"Cannot verify RPM requirement from {consumer['name']}: {requirement}."
                    )
        candidate['rpm_compatible'] = compatible
        candidate['rpm_compatibility_reasons'] = reasons
    candidates.sort(key=functools.cmp_to_key(
        lambda first, second: -rpm.labelCompare(_evr(first['evr']), _evr(second['evr'])),
    ))
    return candidates


def inspect_rpm_candidates(candidates, consumers, package_name, selected=None):
    result = subprocess.run(
        ['/usr/bin/python3', str(Path(__file__).resolve())],
        input=json.dumps({
            'candidates': candidates, 'consumers': consumers,
            'package_name': package_name, 'selected': selected,
        }),
        capture_output=True, text=True, timeout=60, check=True,
    )
    return json.loads(result.stdout)


if __name__ == '__main__':
    json.dump(_inspect(json.load(sys.stdin)), sys.stdout)
