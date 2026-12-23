"""Identify potential orphans using recorded project dependency links."""

import ast
import logging
from pathlib import Path
import re
import subprocess

from django.conf import settings
from django.utils import timezone
from kombu.exceptions import OperationalError

from backend.apps.packages.models import Package, PackageDependency
from backend.apps.projects.models import DependencyCleanupRequest

logger = logging.getLogger(__name__)


def unused_dependency_ids(project):
    packages = list(Package.objects.filter(project=project).values(
        'id', 'package_type', 'is_direct_dependency', 'cleanup_keep',
    ))
    roots = {
        package['id'] for package in packages
        if package['is_direct_dependency'] or package['cleanup_keep']
        or package['package_type'] != Package.PackageType.DEPENDENCY
    }
    if not roots:
        return set()
    graph = {}
    links = PackageDependency.objects.filter(
        package__project=project, depends_on__project=project,
    ).values_list('package_id', 'depends_on_id')
    for package_id, dependency_id in links:
        graph.setdefault(package_id, set()).add(dependency_id)
    reachable = set(roots)
    pending = list(roots)
    while pending:
        for dependency_id in graph.get(pending.pop(), ()):
            if dependency_id not in reachable:
                reachable.add(dependency_id)
                pending.append(dependency_id)
    return {
        package['id'] for package in packages
        if package['package_type'] == Package.PackageType.DEPENDENCY
        and package['id'] not in reachable
    }


def unused_dependent_closure(selected, candidates):
    """Include unused dependents while rejecting protected external references."""
    remove = set(selected)
    frontier = set(selected)
    while frontier:
        dependents = set(PackageDependency.objects.filter(
            depends_on_id__in=frontier,
        ).values_list('package_id', flat=True))
        frontier = dependents - remove
        if not frontier <= candidates:
            raise ValueError('A protected package depends on the selection; rescan before reviewing.')
        remove.update(frontier)
    return remove


def package_cleanup_pending(package):
    return any(
        package.pk in ids
        for ids in DependencyCleanupRequest.objects.filter(
            project_id=package.project_id, status='pending',
        ).values_list('package_ids', flat=True)
    )


def cleanup_activity(project_id, packages, queue_items):
    """Check workers and detached local builders, not just database statuses."""
    from backend.reqpm.celery import app

    try:
        replies = app.control.inspect(timeout=2).active()
    except OperationalError:
        logger.exception('Could not inspect workers before dependency cleanup')
        return 'Waiting for the task broker before removing build files.'
    if not replies:
        return 'Waiting for workers to respond before removing build files.'
    package_ids = {package.pk for package in packages}
    queue_ids = {item.pk for item in queue_items}
    for tasks in replies.values():
        for task in tasks:
            name = task['name']
            args = task.get('args', [])
            kwargs = task.get('kwargs', {})
            if isinstance(args, str):
                args = ast.literal_eval(args)
            if isinstance(kwargs, str):
                kwargs = ast.literal_eval(kwargs)
            if name == 'backend.apps.builds.tasks.build_package_task':
                relevant = kwargs.get('build_queue_id', args[0] if args else None) in queue_ids
            elif name.startswith('backend.apps.projects.tasks.'):
                relevant = kwargs.get('project_id', args[0] if args else None) == project_id
            else:
                relevant = kwargs.get('package_id', args[0] if args else None) in package_ids
            if relevant:
                return 'Waiting for an active package task to finish.'

    root = Path(settings.REQPM['BUILD_DIR']).resolve()
    directories = [root / 'package_builds' / str(pk) for pk in package_ids]
    directories.extend(root / str(item.build_job_id) / item.package.name for item in queue_items)
    suffixes = [rf'pkg{pk}(?:-\d+)?' for pk in package_ids] + [rf'build{pk}' for pk in queue_ids]
    unique = re.compile(r'(?:^|[=\s/\x00-])(?:' + '|'.join(suffixes) + r')(?=$|[\s/\x00])')
    for entry in Path('/proc').iterdir():
        if not entry.name.isdigit():
            continue
        try:
            command = (entry / 'cmdline').read_bytes().decode(errors='replace')
        except (FileNotFoundError, ProcessLookupError):
            continue
        if unique.search(command) or any(
            re.search(re.escape(str(directory)) + r'(?=$|[/\s\x00])', command)
            for directory in directories
        ):
            return 'Waiting for a build subprocess to stop before removing its files.'
    return ''


def process_dependency_cleanup(request_id):
    from backend.apps.builds.models import BuildJob, BuildQueue
    from backend.apps.packages.artifact_cleanup import (
        reset_package_build_state, wipe_package_build_artifacts_for_rebuild,
    )
    from backend.apps.packages.version_invalidation import lock_project_builds

    request = DependencyCleanupRequest.objects.get(pk=request_id)
    with lock_project_builds(request.project_id):
        request.refresh_from_db()
        if request.status != 'pending':
            return request
        touched = []
        try:
            if request.project.status in ('cloning', 'analyzing'):
                request.detail = 'Waiting for project analysis to finish.'
                request.save(update_fields=['detail'])
                return request
            existing = set(Package.objects.filter(
                project_id=request.project_id, pk__in=request.package_ids,
            ).values_list('pk', flat=True))
            candidates = unused_dependency_ids(request.project)
            if not existing <= candidates:
                raise ValueError('The dependency graph changed; rescan and review removal again.')
            ids = unused_dependent_closure(existing, candidates)
            request.package_ids = sorted(ids)
            request.save(update_fields=['package_ids'])
            packages = list(Package.objects.filter(pk__in=ids))
            queue_items = list(BuildQueue.objects.filter(package_id__in=ids).select_related('package'))
            busy = any(package.build_status in ('building', 'fixing') for package in packages)
            busy = busy or any(item.status == 'building' for item in queue_items)
            activity = 'Waiting for active builds or fixes to finish.' if busy else (
                cleanup_activity(request.project_id, packages, queue_items) if packages else ''
            )
            if activity:
                request.detail = activity
                request.save(update_fields=['detail'])
                return request
            for package in packages:
                touched.append(package)
                wipe_package_build_artifacts_for_rebuild(
                    package, reason='unused-dependency-removal', strict=True,
                )
            request.removed_names = [package.name for package in packages]
            job_ids = {item.build_job_id for item in queue_items}
            Package.objects.filter(pk__in=ids).delete()
            for job in BuildJob.objects.filter(pk__in=job_ids):
                remaining = job.queue_items.all()
                job.total_packages = remaining.count()
                job.completed_packages = remaining.filter(status='completed').count()
                job.failed_packages = remaining.filter(status='failed').count()
                if not remaining.filter(status__in=('pending', 'queued', 'building', 'blocked')).exists():
                    job.status = 'failed' if job.failed_packages else ('completed' if job.total_packages else 'cancelled')
                    job.completed_at = timezone.now()
                job.save(update_fields=[
                    'total_packages', 'completed_packages', 'failed_packages', 'status', 'completed_at',
                ])
            request.status = 'completed'
            request.detail = f'{len(packages)} package(s) removed.'
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            for package in touched:
                reset_package_build_state(package)
            request.status = 'failed'
            request.detail = f'Packages were not removed: {exc}'
            logger.exception('Dependency cleanup %s failed', request.pk)
        if request.status != 'pending':
            request.completed_at = timezone.now()
        request.save(update_fields=['status', 'detail', 'removed_names', 'completed_at'])
    return request
