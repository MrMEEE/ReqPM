"""Conservative checks for Python-version markers against build targets."""

import re

_DEFAULT_PYTHON = {'8': '3.6', '9': '3.9', '10': '3.12'}
_QUOTED = re.compile(r"""'(?:\\.|[^'\\])*'|"(?:\\.|[^"\\])*" """.strip())


def project_marker_target(project):
    return project.python_version, project.rhel_version, tuple(project.rhel_versions or [])


def requirement_applies_to_project(requirement, project):
    """Keep unknown markers; exclude only those false for every known target."""
    if not requirement.marker:
        return True
    unquoted = _QUOTED.sub('', str(requirement.marker))
    words = set(re.findall(r'[A-Za-z_][A-Za-z0-9_]*', unquoted))
    if not words <= {'python_version', 'and', 'or', 'in', 'not'}:
        return True
    python_version = project.python_version
    if python_version and python_version != 'default':
        versions = [python_version]
    else:
        targets = {str(project.rhel_version), *(str(target) for target in (project.rhel_versions or []))}
        if not targets or not targets <= _DEFAULT_PYTHON.keys():
            return True
        versions = [_DEFAULT_PYTHON[target] for target in targets]
    if not all(re.fullmatch(r'\d+\.\d+', version) for version in versions):
        return True
    return any(requirement.marker.evaluate({'python_version': version}) for version in versions)
