"""Invalidate project-local builds when a dependency version changes."""

from contextlib import contextmanager
import subprocess

from django.db import connection, transaction
from django.db.models import F
from packaging.utils import canonicalize_name

from backend.apps.packages.artifact_cleanup import (
    reset_package_build_state, wipe_package_build_artifacts_for_rebuild,
)
from backend.apps.packages.models import Package, PackageDependency
from backend.apps.packages.distribution import rpm_requirement_names
from backend.apps.projects.models import Project


@contextmanager
def lock_project_builds(project_id):
    """Serialize version changes with the start of project package builds."""
    with transaction.atomic():
        if connection.vendor == 'sqlite':
            if not Project.objects.filter(pk=project_id).update(updated_at=F('updated_at')):
                raise Project.DoesNotExist
        else:
            Project.objects.select_for_update().get(pk=project_id)
        yield


def dependent_packages(package):
    """Return all project dependents, following every dependency type and cycles."""
    seen = {package.pk}
    frontier = {package.pk}
    names = {
        pk: canonicalize_name(python_name or name)
        for pk, python_name, name in Package.objects.filter(
            project_id=package.project_id,
        ).values_list('pk', 'python_name', 'name')
    }
    rpm_edges = {
        pk: rpm_requirement_names(selection['provider'].get('requires', []))
        for pk, selection in Package.objects.filter(project_id=package.project_id).exclude(
            distribution_selection={},
        ).values_list('pk', 'distribution_selection')
    }
    while frontier:
        found = set(PackageDependency.objects.filter(
            depends_on_id__in=frontier, package__project_id=package.project_id,
        ).values_list('package_id', flat=True))
        frontier_names = {names[pk] for pk in frontier}
        found.update(pk for pk, requirements in rpm_edges.items() if frontier_names & requirements)
        frontier = found - seen
        seen.update(frontier)
    return list(
        Package.objects.select_for_update().filter(pk__in=seen - {package.pk}).order_by('pk')
    )


def invalidate_built_dependents(package, dependents, *, force_ids=()):
    """Remove local outputs, preserving sources; return affected IDs and errors."""
    invalidated = []
    errors = []
    for dependent in dependents:
        if dependent.distribution_selection:
            continue
        if not (
            dependent.pk in force_ids or dependent.build_status == 'completed' or dependent.last_built_at
            or dependent.rpm_path or dependent.srpm_path or dependent.builds.exists()
        ):
            continue
        try:
            wipe_package_build_artifacts_for_rebuild(
                dependent, reason=f'dependency-version-change:{package.pk}', strict=True,
            )
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            dependent.build_status = 'not_built'
            dependent.build_error_message = f'Could not remove invalidated build artifacts: {exc}'[:2000]
            dependent.save(update_fields=['build_status', 'build_error_message'])
            errors.append(f'{dependent.name}: {exc}')
        else:
            reset_package_build_state(dependent)
        invalidated.append(dependent.pk)
    return invalidated, errors
