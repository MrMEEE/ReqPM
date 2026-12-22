"""Detect recorded dependency cycles and provide narrowly verified remedies."""
import difflib
import hashlib
import re
import tarfile
from pathlib import Path

from django.conf import settings
from packaging.version import InvalidVersion, Version

from backend.apps.packages.models import Package, PackageDependency, SpecFileRevision


SBOM_FLIT_FIX = 'python-sbom-backend-flit'
_MARKER = '# ReqPM: bootstrap python-sbom-backend with flit'
_BACKEND = 'build-backend = "uv_build"'
_REQUIRES = 'requires = ["uv-build>=0.13,<0.14"]'
_SBOM_SOURCE_SHA256 = 'd25108fe223a90102d039c10712698ce768edda94432db2d1dbf0f4e140bec49'
_PREP_PATCH = f"""
{_MARKER}
reqpm_pyproject="%{{_builddir}}/python_sbom_backend-%{{version}}/pyproject.toml"
if [ "$(grep -Fxc '{_BACKEND}' "$reqpm_pyproject")" -ne 1 ] || [ "$(grep -Fxc '{_REQUIRES}' "$reqpm_pyproject")" -ne 1 ]; then
    echo "Unexpected python-sbom-backend build configuration; cannot bootstrap" >&2
    exit 1
fi
sed -i -e 's|^{_BACKEND}$|build-backend = "flit_core.buildapi"|' -e 's|^requires = \\["uv-build>=0.13,<0.14"\\]$|requires = ["flit_core>=3.12,<4"]|' "$reqpm_pyproject"
"""


def _components(nodes, edges):
    """Return strongly connected components without recursion."""
    graph = {node: [] for node in nodes}
    reverse = {node: [] for node in nodes}
    for source, target in edges:
        graph[source].append(target)
        reverse[target].append(source)

    visited = set()
    order = []
    for node in graph:
        if node in visited:
            continue
        visited.add(node)
        stack = [(node, iter(graph[node]))]
        while stack:
            current, children = stack[-1]
            child = next(children, None)
            if child is None:
                order.append(current)
                stack.pop()
            elif child not in visited:
                visited.add(child)
                stack.append((child, iter(graph[child])))

    visited.clear()
    components = []
    for node in reversed(order):
        if node in visited:
            continue
        visited.add(node)
        component = []
        stack = [node]
        while stack:
            current = stack.pop()
            component.append(current)
            for child in reverse[current]:
                if child not in visited:
                    visited.add(child)
                    stack.append(child)
        if len(component) > 1 or node in graph[node]:
            components.append(component)
    return components


def _verified_sbom_source(package):
    if package.name.lower().replace('_', '-') != 'python-sbom-backend' or package.version != '0.1.1':
        return False
    archive_path = (
        Path(settings.REQPM['BUILD_DIR']) / 'sources' / package.name
        / 'python_sbom_backend-0.1.1.tar.gz'
    )
    if not archive_path.is_file():
        return False
    with archive_path.open('rb') as source:
        if hashlib.file_digest(source, 'sha256').hexdigest() != _SBOM_SOURCE_SHA256:
            return False
    with tarfile.open(archive_path, 'r:gz') as archive:
        prefix = 'python_sbom_backend-0.1.1/'
        members = {member.name: member for member in archive.getmembers()}
        expected = {
            prefix + 'pyproject.toml',
            prefix + 'src/python_sbom_backend/__init__.py',
            prefix + 'src/python_sbom_backend/_backend.py',
        }
        module_files = {
            name for name, member in members.items()
            if name.startswith(prefix + 'src/python_sbom_backend/') and not member.isdir()
        }
        if module_files != expected - {prefix + 'pyproject.toml'}:
            return False
        if any(name not in members or not members[name].isfile() for name in expected):
            return False
        pyproject = members[prefix + 'pyproject.toml']
        if pyproject.size > 256_000:
            return False
        source = archive.extractfile(pyproject)
        if source is None:
            raise tarfile.ReadError('Cannot read python-sbom-backend pyproject.toml')
        contents = source.read().decode('utf-8')
        return contents.splitlines().count(_BACKEND) == 1 and contents.splitlines().count(_REQUIRES) == 1


def _available_flit(packages, project):
    from backend.apps.packages.tasks import _built_for_rhel

    for package in packages.values():
        if package.name.lower().replace('_', '-') != 'flit-core' or package.build_status != 'completed':
            continue
        try:
            version = Version(package.version)
        except InvalidVersion:
            continue
        if Version('3.12') <= version < Version('4') and _built_for_rhel(package, project.rhel_version):
            return package
    return None


def _patched_spec(content):
    if _MARKER in content:
        return None
    prep = re.search(r'(?m)^%prep(?:[ \t][^\n]*)?[ \t]*$', content)
    if not prep:
        return None
    next_section = re.search(
        r'(?m)^%(?:generate_buildrequires|build|install|check|files|changelog|package|description)\b',
        content[prep.end():],
    )
    if not next_section:
        return None
    position = prep.end() + next_section.start()
    return content[:position] + _PREP_PATCH + '\n' + content[position:]


def project_dependency_cycles(project):
    packages = {
        p.pk: p for p in Package.objects.filter(project=project).exclude(package_type=Package.PackageType.RELEASE)
    }
    relations = list(
        PackageDependency.objects.filter(package_id__in=packages, depends_on_id__in=packages)
        .values('package_id', 'depends_on_id', 'dependency_type', 'version_constraint')
    )
    edges = [(rel['package_id'], rel['depends_on_id']) for rel in relations]
    components = _components(packages, edges)
    cycles = []
    flit = None
    flit_checked = False
    for component in components:
        ids = set(component)
        members = sorted((packages[pk] for pk in ids), key=lambda p: (p.name.lower(), p.pk))
        internal = [rel for rel in relations if rel['package_id'] in ids and rel['depends_on_id'] in ids]
        suggestions = []
        for package in members:
            if package.build_status in {'building', 'fixing', 'pending'}:
                continue
            uv_edge = next((
                rel for rel in internal
                if rel['package_id'] == package.pk and rel['dependency_type'] == 'build'
                and packages[rel['depends_on_id']].name.lower().replace('_', '-') == 'uv-build'
            ), None)
            if not uv_edge or _components(ids, [
                (rel['package_id'], rel['depends_on_id']) for rel in internal if rel is not uv_edge
            ]) or not _verified_sbom_source(package):
                continue
            if not flit_checked:
                flit = _available_flit(packages, project)
                flit_checked = True
            if not flit or flit.pk in ids:
                continue
            proposed_edges = [
                edge for edge in edges
                if edge != (package.pk, uv_edge['depends_on_id'])
            ] + [(package.pk, flit.pk)]
            if any(package.pk in group for group in _components(packages, proposed_edges)):
                continue
            revision = SpecFileRevision.objects.filter(package=package).order_by('-created_at', '-pk').first()
            if not revision:
                continue
            patched = _patched_spec(revision.content)
            if not patched:
                continue
            diff = ''.join(difflib.unified_diff(
                revision.content.splitlines(keepends=True),
                patched.splitlines(keepends=True),
                fromfile='current.spec', tofile='proposed.spec',
            ))
            suggestions.append({
                'id': SBOM_FLIT_FIX,
                'package_id': package.pk,
                'package_name': package.name,
                'revision_id': revision.pk,
                'dependency_id': uv_edge['depends_on_id'],
                'flit_package_id': flit.pk,
                'title': 'Build python-sbom-backend with Flit',
                'description': (
                    'Replace uv-build with the already built Flit backend for this package. '
                    'Replace its recorded build dependency on uv-build with flit-core and rebuild. '
                    'SBOM generation remains enabled; additional dependencies may still be needed.'
                ),
                'diff': diff,
            })
        cycles.append({
            'packages': [
                {'id': p.pk, 'name': p.name, 'version': p.version, 'build_status': p.build_status}
                for p in members
            ],
            'edges': [
                {
                    'package_id': rel['package_id'],
                    'package_name': packages[rel['package_id']].name,
                    'dependency_id': rel['depends_on_id'],
                    'dependency_name': packages[rel['depends_on_id']].name,
                    'dependency_type': rel['dependency_type'],
                    'version_constraint': rel['version_constraint'],
                }
                for rel in sorted(internal, key=lambda rel: (
                    packages[rel['package_id']].name.lower(),
                    packages[rel['depends_on_id']].name.lower(),
                ))
            ],
            'suggestions': suggestions,
        })
    return sorted(cycles, key=lambda cycle: cycle['packages'][0]['name'].lower())
