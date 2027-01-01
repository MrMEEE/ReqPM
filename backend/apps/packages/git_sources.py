"""Persist validated Git source snapshots and invalidate obsolete local builds."""

import hashlib
import os
from pathlib import Path
import shutil
import tempfile

from django.db import transaction
from django.utils import timezone
from packaging.utils import canonicalize_name

from backend.apps.builds.models import BuildQueue
from backend.apps.packages.artifact_cleanup import (
    reset_package_build_state, wipe_package_build_artifacts_for_rebuild,
)
from backend.apps.packages.models import Package, PackageExtra, SpecFileRevision
from backend.apps.packages.version_invalidation import (
    dependent_packages, invalidate_built_dependents, lock_project_builds,
)
from backend.core.git_sources import GitSource
from backend.core.git_spec import generate_git_spec, rpm_version_for_python
from backend.core.source_archives import valid_source_archive


class GitSourceConflict(Exception):
    """A source update conflicts with active work or could not be applied."""


def apply_requested_extras(package: Package, requested_extras: list[str]) -> None:
    """Enable imported extras without disabling existing user selections."""
    requested = sorted({canonicalize_name(extra) for extra in requested_extras})
    failure = None
    with lock_project_builds(package.project_id):
        current = Package.objects.select_for_update().get(pk=package.pk)
        existing = {}
        for extra in current.extras.all():
            name = canonicalize_name(extra.name)
            if name in existing:
                raise GitSourceConflict(f'Conflicting existing extras: {name}')
            existing[name] = extra
        enabled = {name for name, extra in existing.items() if extra.enabled}
        if set(requested) - enabled:
            dependents = dependent_packages(current)
            affected = [current, *dependents]
            busy = [
                item.name for item in affected
                if item.build_status in ('building', 'fixing', 'pending')
            ]
            busy.extend(BuildQueue.objects.filter(
                package_id__in=[item.pk for item in affected],
                status__in=('pending', 'queued', 'building', 'blocked'),
            ).values_list('package__name', flat=True))
            if busy:
                raise GitSourceConflict(
                    'Cannot enable imported extras while affected builds are active or queued: '
                    + ', '.join(dict.fromkeys(busy))
                )
        else:
            affected = []
        try:
            with transaction.atomic():
                if affected:
                    _, errors = invalidate_built_dependents(current, dependents)
                    if errors:
                        raise GitSourceConflict('Could not invalidate dependent builds: ' + '; '.join(errors))
                    wipe_package_build_artifacts_for_rebuild(current, reason='imported-extras', strict=True)
                    reset_package_build_state(current)
                for name in requested:
                    extra = existing.get(name) or PackageExtra(package=current, name=name)
                    extra.name = name
                    extra.enabled = True
                    extra.save()
                current.requested_extras = requested
                current.save(update_fields=['requested_extras'])
        except Exception as exc:
            if not affected:
                raise
            for item in affected:
                item.refresh_from_db()
                reset_package_build_state(item)
                item.build_status = 'failed'
                item.build_error_message = f'Extras update failed after invalidation began: {exc}'[:2000]
                item.save(update_fields=['build_status', 'build_error_message'])
            failure = exc
    if failure:
        raise failure
    package.refresh_from_db()


def refresh_git_source(package, *, allow_queued_package=False):
    """Resolve the requested ref and update a package to its current commit."""
    from backend.apps.packages.dependency_resolution import recalculate_dependencies
    from backend.core.git_sources import prepare_git_source

    expected_source = (package.git_requirement, package.git_commit, package.source_cache_generation)
    with tempfile.TemporaryDirectory(prefix='reqpm-git-refresh-') as directory:
        source = prepare_git_source(package.git_requirement, package.name, Path(directory))
        changed = apply_git_source(
            package, package.git_requirement, source, package.requested_extras,
            allow_queued_package=allow_queued_package,
            expected_source=expected_source,
        )
    created = recalculate_dependencies(package, allow_pending=allow_queued_package)
    return changed, created


def apply_git_source(
    package: Package,
    requirement: str,
    source: GitSource,
    requested_extras: list[str],
    *,
    allow_queued_package: bool = False,
    isolate_cache: bool = False,
    expected_source: tuple[str, str, str] | None = None,
) -> bool:
    """Install a snapshot only after checking affected builds and local artifacts."""
    requested = sorted({canonicalize_name(extra) for extra in requested_extras})
    available = source.metadata['extras']
    missing = sorted(set(requested) - set(available))
    if missing:
        raise GitSourceConflict(f"Git source does not define requested extras: {', '.join(missing)}")
    if not valid_source_archive(source.archive_path):
        raise GitSourceConflict('Git source archive is invalid')
    version = rpm_version_for_python(source.metadata['version'])

    failure = None
    with lock_project_builds(package.project_id):
        current = Package.objects.select_for_update().get(pk=package.pk)
        if expected_source is not None and (
            current.git_requirement, current.git_commit, current.source_cache_generation
        ) != expected_source:
            raise GitSourceConflict('Package source changed while refreshing Git; retry.')
        changed = (
            current.git_requirement != requirement or current.git_commit != source.commit
            or current.version != version
        )
        existing_extras = {}
        for extra in current.extras.all():
            normalized = canonicalize_name(extra.name)
            if normalized in existing_extras:
                raise GitSourceConflict(f'Conflicting existing extras: {normalized}')
            existing_extras[normalized] = extra
        previous_enabled = {name for name, extra in existing_extras.items() if extra.enabled}
        enabled = previous_enabled | set(requested)
        unsupported_enabled = sorted(enabled - set(available))
        if unsupported_enabled:
            raise GitSourceConflict(
                'Git source does not define enabled extras: ' + ', '.join(unsupported_enabled)
            )
        changed = changed or enabled != previous_enabled
        dependents = dependent_packages(current) if changed else []
        affected = [current, *dependents]
        busy = [
            item.name for item in affected
            if item.build_status in ('building', 'fixing', 'pending')
            and not (allow_queued_package and item.pk == current.pk and item.build_status == 'pending')
        ]
        queue = BuildQueue.objects.filter(
            package_id__in=[item.pk for item in affected],
            status__in=('pending', 'queued', 'building', 'blocked'),
        )
        busy.extend(queue.values_list('package__name', flat=True))
        if busy:
            raise GitSourceConflict(
                'Cannot update Git source while affected builds are active or queued: '
                + ', '.join(dict.fromkeys(busy))
            )
        try:
            with transaction.atomic():
                if changed:
                    _, errors = invalidate_built_dependents(current, dependents)
                    if errors:
                        raise GitSourceConflict('Could not invalidate dependent builds: ' + '; '.join(errors))
                    wipe_package_build_artifacts_for_rebuild(current, reason='git-source-change', strict=True)
                    was_pending = allow_queued_package and current.build_status == 'pending'
                    reset_package_build_state(current)
                    if was_pending:
                        current.build_status = 'pending'

                with source.archive_path.open('rb') as archive:
                    archive_sha256 = hashlib.file_digest(archive, 'sha256').hexdigest()
                current.git_requirement = requirement
                current.git_commit = source.commit
                current.git_archive_sha256 = archive_sha256
                current.git_python_version = source.metadata['version']
                current.git_metadata = source.metadata
                current.requested_extras = requested
                current.version = version
                current.summary = str(source.metadata.get('summary') or '')[:500]
                current.license = str(source.metadata.get('license') or '')[:100]
                current.sources_fetched_at = timezone.now()
                if isolate_cache:
                    from uuid import uuid4
                    current.source_cache_isolated = True
                    current.source_cache_generation = uuid4().hex
                current.save(update_fields=[
                    'git_requirement', 'git_commit', 'git_archive_sha256', 'git_python_version', 'git_metadata',
                    'requested_extras', 'version', 'summary', 'license', 'sources_fetched_at', 'build_status',
                    *(['source_cache_isolated', 'source_cache_generation'] if isolate_cache else []),
                ])

                source_dir = current.source_directory
                source_dir.mkdir(parents=True, exist_ok=True)
                target = source_dir / f'{current.name}-{source.commit}.tar.gz'
                with tempfile.TemporaryDirectory(dir=source_dir, prefix='.copy-') as temp_dir:
                    temporary = Path(temp_dir) / target.name
                    shutil.copyfile(source.archive_path, temporary)
                    if not valid_source_archive(temporary):
                        raise GitSourceConflict('Copied Git archive failed verification')
                    with temporary.open('rb') as copied:
                        if hashlib.file_digest(copied, 'sha256').hexdigest() != archive_sha256:
                            raise GitSourceConflict('Copied Git archive checksum does not match')
                    os.replace(temporary, target)

                for extra_name, dependencies in available.items():
                    extra = existing_extras.get(extra_name)
                    if extra is None:
                        extra = PackageExtra(package=current, name=extra_name)
                    extra.name = extra_name
                    extra.dependencies = ', '.join(dependencies)
                    if extra_name in enabled:
                        extra.enabled = True
                    extra.save()

                if changed or not current.spec_revisions.exists():
                    content = generate_git_spec(current.name, source.commit, source.metadata, sorted(enabled))
                    SpecFileRevision.objects.create(
                        package=current, content=content,
                        commit_message=f'Git source {source.commit}',
                    )
        except Exception as exc:
            if not changed:
                raise
            # Files already removed cannot be restored by a database rollback.
            for item in affected:
                item.refresh_from_db()
                reset_package_build_state(item)
                item.build_status = 'failed'
                item.build_error_message = f'Git source update failed after invalidation began: {exc}'[:2000]
                item.save(update_fields=['build_status', 'build_error_message'])
            failure = exc
    if failure:
        raise failure
    package.refresh_from_db()
    return changed
