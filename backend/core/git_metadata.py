"""Read supported Python package metadata without executing project code."""

import ast
import os
from pathlib import Path
import re
import tomllib

from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version
from setuptools_scm import get_version


class GitMetadataError(ValueError):
    """Source metadata cannot be read safely or unambiguously."""


_VERSION_SCHEMES = {
    'guess-next-dev', 'no-guess-dev', 'post-release', 'only-version',
    'calver-by-date', 'release-branch-semver',
}
_LOCAL_SCHEMES = {'node-and-date', 'node-and-timestamp', 'dirty-tag', 'no-local-version'}


def _requirements_from_file(root: Path, relative_path: str) -> list[str]:
    path = (root / relative_path).resolve()
    if not path.is_relative_to(root.resolve()) or not path.is_file():
        raise GitMetadataError(f'Invalid metadata dependency file: {relative_path}')
    result = []
    for number, line in enumerate(path.read_text(encoding='utf-8').splitlines(), 1):
        line = re.split(r'\s+#', line.strip(), maxsplit=1)[0].strip()
        if not line or line.startswith('#'):
            continue
        try:
            Requirement(line)
        except InvalidRequirement as exc:
            raise GitMetadataError(f'Invalid dependency in {relative_path}:{number}: {line}') from exc
        result.append(line)
    return result


def _file_dependencies(root: Path, definition: object) -> list[str]:
    if not isinstance(definition, dict) or set(definition) != {'file'}:
        raise GitMetadataError('Only file-based dynamic dependencies are supported')
    files = definition['file']
    if isinstance(files, str):
        files = [files]
    if not isinstance(files, list) or not all(isinstance(item, str) for item in files):
        raise GitMetadataError('Dynamic dependency files must be a list of paths')
    return [requirement for name in files for requirement in _requirements_from_file(root, name)]


def _setup_metadata(path: Path) -> dict:
    tree = ast.parse(path.read_text(encoding='utf-8'), filename=str(path))
    calls = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and ((isinstance(node.func, ast.Name) and node.func.id == 'setup')
             or (isinstance(node.func, ast.Attribute) and node.func.attr == 'setup'))
    ]
    if len(calls) != 1:
        raise GitMetadataError('Expected exactly one setup() call')
    values = {}
    for keyword in calls[0].keywords:
        if keyword.arg is None:
            raise GitMetadataError('Cannot statically read setup.py keyword expansions')
        if keyword.arg not in ('name', 'version', 'description', 'license', 'install_requires', 'extras_require'):
            continue
        try:
            values[keyword.arg] = ast.literal_eval(keyword.value)
        except (ValueError, TypeError) as exc:
            raise GitMetadataError(f'Cannot statically read setup.py {keyword.arg}') from exc
    return {
        'name': values.get('name', ''),
        'version': values.get('version', ''),
        'summary': values.get('description', ''),
        'license': values.get('license', ''),
        'dependencies': values.get('install_requires', []),
        'extras': values.get('extras_require', {}),
    }


def read_git_metadata(repository: Path, subdirectory: str = '') -> dict:
    """Read static PEP 621 or setuptools metadata at the checked-out revision."""
    repository = repository.resolve()
    root = (repository / subdirectory).resolve()
    if not root.is_relative_to(repository) or not root.is_dir():
        raise GitMetadataError('Git source subdirectory is outside the repository or does not exist')

    pyproject = root / 'pyproject.toml'
    if pyproject.is_file():
        if not pyproject.resolve().is_relative_to(root):
            raise GitMetadataError('Project metadata points outside the source directory')
        data = tomllib.loads(pyproject.read_text(encoding='utf-8'))
        project = data.get('project')
        if not isinstance(project, dict):
            raise GitMetadataError('pyproject.toml has no supported [project] metadata')
        dynamic = project.get('dynamic', [])
        tool = data.get('tool', {})
        setuptools = tool.get('setuptools', {})
        definitions = setuptools.get('dynamic', {})
        dependencies = project.get('dependencies', [])
        extras = project.get('optional-dependencies', {})
        if 'dependencies' in dynamic:
            dependencies = _file_dependencies(root, definitions.get('dependencies'))
        if 'optional-dependencies' in dynamic:
            extra_definitions = definitions.get('optional-dependencies')
            if not isinstance(extra_definitions, dict):
                raise GitMetadataError('Missing dynamic optional-dependency definitions')
            extras = {
                name: _file_dependencies(root, definition)
                for name, definition in extra_definitions.items()
            }
        version = project.get('version', '')
        if 'version' in dynamic:
            scm = tool.get('setuptools_scm')
            if not isinstance(scm, dict):
                raise GitMetadataError('Unsupported dynamic version source')
            allowed = {'version_scheme', 'local_scheme'}
            unknown = set(scm) - allowed
            if unknown:
                raise GitMetadataError(f'Unsupported setuptools-scm configuration: {sorted(unknown)}')
            version_scheme = scm.get('version_scheme', 'guess-next-dev')
            local_scheme = scm.get('local_scheme', 'node-and-date')
            if version_scheme not in _VERSION_SCHEMES or local_scheme not in _LOCAL_SCHEMES:
                raise GitMetadataError('Unsupported setuptools-scm version scheme')
            if any(name.startswith(('SETUPTOOLS_SCM_PRETEND_VERSION', 'SETUPTOOLS_SCM_OVERRIDES_FOR'))
                   for name in os.environ):
                raise GitMetadataError('setuptools-scm version overrides are not allowed')
            version = get_version(root=repository, version_scheme=version_scheme, local_scheme=local_scheme)
        license_value = project.get('license', '')
        if isinstance(license_value, dict):
            license_value = license_value.get('text', '')
        metadata = {
            'name': project.get('name', ''),
            'version': version,
            'summary': project.get('description', ''),
            'license': license_value,
            'dependencies': dependencies,
            'extras': extras,
        }
    elif (root / 'setup.py').is_file():
        setup_py = root / 'setup.py'
        if not setup_py.resolve().is_relative_to(root):
            raise GitMetadataError('Project metadata points outside the source directory')
        metadata = _setup_metadata(setup_py)
    else:
        raise GitMetadataError('No supported Python project metadata found')

    if not isinstance(metadata['name'], str) or not metadata['name']:
        raise GitMetadataError('Missing package name')
    try:
        metadata['version'] = str(Version(metadata['version']))
    except (InvalidVersion, TypeError) as exc:
        raise GitMetadataError('Missing or invalid Python package version') from exc
    if not isinstance(metadata['dependencies'], list) or not isinstance(metadata['extras'], dict):
        raise GitMetadataError('Invalid dependency metadata')
    for requirements in [metadata['dependencies'], *metadata['extras'].values()]:
        if not isinstance(requirements, list):
            raise GitMetadataError('Dependencies must be lists of requirement strings')
        for requirement in requirements:
            try:
                Requirement(requirement)
            except (InvalidRequirement, TypeError) as exc:
                raise GitMetadataError(f'Invalid dependency: {requirement!r}') from exc
    normalized_extras = {}
    for name, values in metadata['extras'].items():
        if not isinstance(name, str):
            raise GitMetadataError('Invalid extra name')
        normalized = canonicalize_name(name)
        if normalized in normalized_extras:
            raise GitMetadataError(f'Conflicting extra names normalize to {normalized!r}')
        normalized_extras[normalized] = values
    metadata['extras'] = normalized_extras
    return metadata
