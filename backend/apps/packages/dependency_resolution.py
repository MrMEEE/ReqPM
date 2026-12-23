"""Recalculate the dependencies of a single package."""

from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name

from backend.apps.packages.models import Package, PackageDependency
from backend.apps.packages.version_invalidation import lock_project_builds
from backend.apps.packages.tasks import _extract_extras_from_pypi_info
from backend.apps.projects.tasks import normalize_package_name
from backend.core.pypi_client import PyPIClient
from backend.core.requirement_markers import project_marker_target, requirement_applies_to_project


class DependencyRecalculationError(Exception):
    pass


class DependencyRecalculationConflict(Exception):
    pass


def recalculate_dependencies(package, *, allow_pending=False):
    """Replace outgoing links with declared runtime dependencies, preserving packages."""
    client = PyPIClient()
    version = package.version
    git_commit = package.git_commit
    marker_target = project_marker_target(package.project)
    if package.git_requirement:
        if not git_commit or not package.git_metadata:
            raise DependencyRecalculationError('Git source metadata has not been prepared')
        requirements = list(package.git_metadata['dependencies'])
        extras = package.git_metadata['extras']
    else:
        info = client.get_package_info(package.python_name or package.name, version or None)
        if not info:
            raise DependencyRecalculationError(
                f'Could not fetch PyPI metadata for {package.python_name or package.name} {version}'
            )
        requirements = list(info.runtime_dependencies)
        extras = {
            canonicalize_name(name): dependencies
            for name, dependencies in _extract_extras_from_pypi_info({'requires_dist': info.requires_dist}).items()
        }
    for extra in package.extras.filter(enabled=True):
        requirements.extend(extras.get(canonicalize_name(extra.name), []))

    resolved = {}
    for raw in requirements:
        try:
            requirement = Requirement(raw)
        except InvalidRequirement as exc:
            raise DependencyRecalculationError(f'Invalid dependency requirement: {raw}') from exc
        if not requirement_applies_to_project(requirement, package.project):
            continue
        name = normalize_package_name(requirement.name)
        if name == normalize_package_name(package.python_name or package.name):
            continue
        if name in resolved:
            continue
        existing = Package.objects.filter(project=package.project, name__iexact=name).first()
        if requirement.url and (not existing or existing.git_requirement != requirement.url):
            raise DependencyRecalculationError(
                f'Direct dependency {requirement.name} must be imported from its declared source first'
            )
        dep_version = existing.version if existing else ''
        if not dep_version:
            if existing and existing.git_requirement:
                raise DependencyRecalculationError(
                    f'Git source metadata has not been prepared for dependency {requirement.name}'
                )
            dep_info = client.get_package_info(requirement.name)
            if not dep_info:
                raise DependencyRecalculationError(
                    f'Could not fetch PyPI metadata for dependency {requirement.name}'
                )
            dep_version = dep_info.version
        resolved[name] = (requirement.name, dep_version, raw)

    created_ids = []
    with lock_project_builds(package.project_id):
        current = Package.objects.select_for_update().get(pk=package.pk)
        busy_statuses = ('building', 'fixing') if allow_pending else ('building', 'fixing', 'pending')
        if (current.version != version or current.git_commit != git_commit
                or project_marker_target(current.project) != marker_target
                or current.build_status in busy_statuses):
            raise DependencyRecalculationConflict(
                'The package version or project target changed, or a build is active. Try again.'
            )
        current.dependencies.filter(dependency_type=PackageDependency.DependencyType.RUNTIME).delete()
        for name, (python_name, dep_version, raw) in resolved.items():
            dependency = Package.objects.filter(project=current.project, name__iexact=name).first()
            created = dependency is None
            if created:
                dependency = Package.objects.create(
                    project=current.project,
                    name=name,
                    python_name=python_name,
                    version=dep_version,
                    package_type=Package.PackageType.DEPENDENCY,
                    is_direct_dependency=False,
                    distribution_auto_select_pending=True,
                )
            if created:
                created_ids.append(dependency.pk)
            elif not dependency.version:
                dependency.version = dep_version
                dependency.save(update_fields=['version'])
            relation, created = PackageDependency.objects.get_or_create(
                package=current,
                depends_on=dependency,
                defaults={
                    'dependency_type': PackageDependency.DependencyType.RUNTIME,
                    'version_constraint': raw[:255],
                },
            )
            if not created:
                relation.dependency_type = PackageDependency.DependencyType.BOTH
                relation.version_constraint = raw[:255]
                relation.save(update_fields=['dependency_type', 'version_constraint'])
        if current.build_status in ('waiting_for_deps', 'dep_build_pending'):
            current.build_status = 'not_built'
            current.save(update_fields=['build_status'])

    return created_ids
