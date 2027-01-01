"""Safe selection and reversal of project distribution providers."""

import ast
import logging
import subprocess
import time
from datetime import timedelta
from pathlib import Path

from django.conf import settings
from django.utils import timezone
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name
from packaging.version import Version

from backend.apps.builds.models import BuildQueue
from backend.apps.packages.artifact_cleanup import (
    reset_package_build_state, wipe_package_build_artifacts_for_rebuild,
)
from backend.apps.packages.distribution import availability_input_hash
from backend.apps.packages.models import Package, SpecFileRevision
from backend.apps.packages.version_invalidation import (
    dependent_packages, invalidate_built_dependents, lock_project_builds,
)
from backend.apps.packages.version_relax import (
    add_distribution_version_override, remove_distribution_version_override,
    validate_distribution_version_override, distribution_spec_version_mismatches,
)


class DistributionConversionError(Exception):
    pass


class DistributionBuildConflict(DistributionConversionError):
    def __init__(self, packages):
        self.affected_builds = [
            {'id': package.pk, 'name': package.name, 'build_status': package.build_status}
            for package in packages
        ]
        super().__init__('Affected builds are active or queued: ' + ', '.join(
            package.name for package in packages
        ))


def snapshot_stale(package):
    project = package.project
    return bool(
        not package.distribution_checked_at or package.distribution_error
        or package.distribution_checked_at < timezone.now() - timedelta(hours=6)
        or package.distribution_config != {
            'rhel_version': project.rhel_version,
            'python_version': project.python_version,
            'build_repositories': project.build_repositories,
            'enable_epel': project.enable_epel,
        }
        or package.distribution_input_hash != availability_input_hash(
            package, [(link.package_id, link.version_constraint) for link in package.dependents.all()],
        )
    )


_PROVIDER_KEYS = ('name', 'arch', 'evr', 'repository', 'version', 'python')


def _same_provider(first, second):
    return all(first.get(key) == second.get(key) for key in _PROVIDER_KEYS)


def selected_provider_available(package):
    selection = package.distribution_selection
    if not selection or snapshot_stale(package):
        return False
    provider = next(
        (item for item in package.distribution_providers if _same_provider(item, selection['provider'])),
        None,
    )
    if not provider or not (
        provider.get('compatible') is True
        or (
            selection.get('forced') and provider.get('can_force_version') is True
            and selection.get('input_hash') == package.distribution_input_hash
        )
    ):
        return False
    if provider.get('rpm_compatible', True) is not True:
        return False
    for relation in package.dependents.select_related('package'):
        if relation.package.distribution_selection:
            continue
        latest = relation.package.spec_revisions.order_by('-created_at', '-id').first()
        if latest:
            try:
                if distribution_spec_version_mismatches(
                    latest.content, package.python_name or package.name, provider['version'],
                ):
                    return False
            except ValueError:
                return False
    for dependent_id, record in selection.get('overrides', {}).items():
        latest = SpecFileRevision.objects.filter(package_id=dependent_id).order_by('-created_at', '-id').first()
        if not latest:
            return False
        try:
            validate_distribution_version_override(latest.content, package.python_name or package.name, record)
        except ValueError:
            return False
    return True


def dependency_satisfied(package):
    if package.build_status == 'not_required':
        return selected_provider_available(package)
    return package.build_status == 'completed'


def _busy_packages(packages):
    ids = [package.pk for package in packages]
    queued_ids = set(BuildQueue.objects.filter(
        package_id__in=ids, status__in=('pending', 'queued', 'building', 'blocked'),
    ).values_list('package_id', flat=True))
    return [
        package for package in packages
        if package.build_status in ('building', 'fixing', 'pending') or package.pk in queued_ids
    ]


def _conversion_task_ids(replies, package_ids, queue_ids):
    package_tasks = {
        'backend.apps.packages.tasks.build_single_package_task',
        'backend.apps.packages.tasks.fix_and_rebuild_task',
        'backend.apps.packages.tasks.ai_fix_package_task',
        'backend.apps.packages.tasks.generate_spec_file_task',
        'backend.apps.packages.tasks.fetch_package_source_task',
        'fetch_package_source_task',
    }
    task_ids = set()
    for tasks in replies.values():
        for task in tasks:
            task = task.get('request', task)
            args, kwargs = task.get('args', []), task.get('kwargs', {})
            if isinstance(args, str):
                args = ast.literal_eval(args)
            if isinstance(kwargs, str):
                kwargs = ast.literal_eval(kwargs)
            if not isinstance(args, (list, tuple)) or not isinstance(kwargs, dict):
                raise ValueError('Worker returned invalid task arguments; cancellation cannot be verified.')
            if task.get('name') in package_tasks:
                relevant = kwargs.get('package_id', args[0] if args else None) in package_ids
            elif task.get('name') == 'backend.apps.builds.tasks.build_package_task':
                relevant = kwargs.get('build_queue_id', args[0] if args else None) in queue_ids
            else:
                relevant = False
            if relevant:
                task_ids.add(task['id'])
    return task_ids


def _cancel_conversion_builds(packages):
    """Stop approved writers before touching their artifacts or rescheduling."""
    from celery import current_app
    from django.db import transaction
    from kombu.exceptions import OperationalError
    from backend.apps.builds.concurrency import limiter, task_limiter
    from backend.apps.builds.tasks import check_build_job_completion, send_queue_item_update

    package_ids = {package.pk for package in packages}
    queue_items = list(BuildQueue.objects.filter(
        package_id__in=package_ids, status__in=('pending', 'queued', 'building', 'blocked'),
    ))
    queue_ids = {item.pk for item in queue_items}
    if settings.REQPM.get('BUILD_EXECUTOR') != 'kubernetes' and (
        any(package.build_status == 'building' for package in packages)
        or any(item.status == 'building' for item in queue_items)
    ):
        raise DistributionConversionError(
            'Running local builds must finish before conversion; their subprocesses cannot be stopped safely here.'
        )
    try:
        inspector = current_app.control.inspect(timeout=2)
        active = inspector.active()
        reserved = inspector.reserved()
        scheduled = inspector.scheduled()
        if not active or not reserved or not scheduled or not (
            active.keys() == reserved.keys() == scheduled.keys()
        ):
            raise DistributionConversionError('Unable to verify worker activity; no build artifacts were removed. Retry.')
        active_ids = _conversion_task_ids(active, package_ids, queue_ids)
        task_ids = active_ids | _conversion_task_ids(reserved, package_ids, queue_ids)
        task_ids |= _conversion_task_ids(scheduled, package_ids, queue_ids)
        task_ids.update(item.celery_task_id for item in queue_items if item.celery_task_id)
        if settings.REQPM.get('BUILD_EXECUTOR') == 'kubernetes':
            from backend.plugins.builders.pod import verify_build_pod_access
            from kubernetes.client.exceptions import ApiException
            from kubernetes.config.config_exception import ConfigException
            from urllib3.exceptions import HTTPError
            try:
                verify_build_pod_access()
            except (ApiException, ConfigException, HTTPError) as exc:
                raise OSError(f'Could not verify build pod access: {exc}') from exc
        for task_id in task_ids:
            current_app.control.revoke(task_id, terminate=task_id in active_ids, signal='SIGKILL')
        deadline = time.monotonic() + 20
        worker_names = set(active)
        while True:
            active = inspector.active()
            if not active or not worker_names <= active.keys():
                raise DistributionConversionError('Workers stopped responding during cancellation; retry before converting.')
            active_ids = _conversion_task_ids(active, package_ids, queue_ids)
            if not active_ids:
                break
            if time.monotonic() >= deadline:
                raise DistributionConversionError('Affected tasks have not stopped yet; retry the conversion.')
            for task_id in active_ids:
                current_app.control.revoke(task_id, terminate=True, signal='SIGKILL')
            time.sleep(1)
        from backend.apps.builds.remote import cancel_package_builds
        for package_id in package_ids:
            cancel_package_builds(package_id)
        if settings.REQPM.get('BUILD_EXECUTOR') == 'kubernetes':
            from backend.plugins.builders.pod import delete_build_pods
            try:
                for package_id in package_ids:
                    delete_build_pods(package_id, wait=True)
            except (ApiException, ConfigException, HTTPError) as exc:
                raise OSError(f'Could not verify build pod deletion: {exc}') from exc
    except (OperationalError, OSError, ValueError, SyntaxError) as exc:
        logging.getLogger(__name__).exception('Could not stop builds for distribution conversion')
        raise DistributionConversionError(f'Could not stop affected builds: {exc}') from exc
    for package in packages:
        package.build_status = 'not_built'
        package.autofix_context = {}
        package.save(update_fields=['build_status', 'autofix_context'])
        limiter.force_release(f'build_package_{package.pk}')
        task_limiter.force_release(f'spec_{package.pk}')
        task_limiter.force_release(f'fetch_{package.pk}')
    for item in queue_items:
        item.status = 'cancelled'
        item.error_message = 'Cancelled for dependency conversion; replacement build will be scheduled.'
        item.save(update_fields=['status', 'error_message'])
        limiter.force_release(f'build_{item.pk}')
        transaction.on_commit(lambda queue_id=item.pk: send_queue_item_update(queue_id))
    for job_id in {item.build_job_id for item in queue_items}:
        transaction.on_commit(lambda job_id=job_id: check_build_job_completion.delay(job_id))


def reschedule_distribution_builds(package_ids):
    from django.db import transaction
    from backend.apps.packages.tasks import (
        _dependency_relation_blocker, build_single_package_task, fetch_package_source_task,
        generate_spec_file_task, log_package, send_package_update,
    )

    scheduled = []
    for package in Package.objects.filter(pk__in=package_ids).select_related('project'):
        with lock_project_builds(package.project_id):
            package.refresh_from_db()
            if package.distribution_selection or package.build_status in ('building', 'fixing', 'pending'):
                continue
            blocked = any(
                _dependency_relation_blocker(relation, package.project)
                for relation in package.dependencies.select_related('depends_on__project')
            )
            package.build_status = 'waiting_for_deps' if blocked else 'pending'
            package.save(update_fields=['build_status'])
            if not package.spec_revisions.exists():
                transaction.on_commit(lambda pk=package.pk, ready=not blocked:
                                      generate_spec_file_task.delay(pk, auto_build=ready))
            elif not package.source_fetched:
                transaction.on_commit(lambda pk=package.pk, ready=not blocked:
                                      fetch_package_source_task.delay(pk, auto_build=ready))
            elif not blocked:
                transaction.on_commit(lambda pk=package.pk: build_single_package_task.delay(pk))
            transaction.on_commit(lambda pk=package.pk: send_package_update(pk))
            log_package(package.pk, 'info', 'Build rescheduled after dependency conversion.')
            scheduled.append(package.pk)
    return scheduled


def _mismatched_requirement(raw, name, version):
    raw = raw.strip()
    if not raw:
        return False
    if raw[0] in '<>=!~(':
        raw = f'{name}{raw}'
    requirement = Requirement(raw)
    return bool(requirement.specifier and Version(version) not in requirement.specifier)


def convert_distribution(package_id, *, provider=None, force=False, user=None, automatic=False,
                         upgrade=False, cancel_build_ids=(), on_mutation_start=None):
    """Convert to a verified provider, or revert to a locally built package."""
    project_id = Package.objects.only('project_id').get(pk=package_id).project_id
    errors = []
    changed_ids = []
    with lock_project_builds(project_id):
        package = Package.objects.select_for_update().select_related('project').get(pk=package_id)
        dependents = dependent_packages(package)
        if automatic:
            if canonicalize_name(package.python_name or package.name) in {
                canonicalize_name(name) for name in package.project.source_update_skipped
            }:
                raise DistributionConversionError('Source update for this package was skipped; review it manually.')
            if not package.distribution_auto_select_pending or provider is None or force:
                raise DistributionConversionError('Package is not eligible for automatic selection.')
            if package.build_status != 'not_built' or any(
                item.last_built_at or item.rpm_path or item.srpm_path or item.builds.exists()
                for item in [package, *dependents]
            ):
                raise DistributionConversionError('Affected packages have builds or build history; review this provider manually.')
            if package.spec_revisions.filter(created_by__isnull=False).exists():
                raise DistributionConversionError('Package has a manually edited spec; review this provider manually.')
            if (Path(settings.REQPM['BUILD_DIR']) / 'package_builds' / str(package.pk)).exists():
                raise DistributionConversionError('Package has local build files; review this provider manually.')
        busy = _busy_packages([package, *dependents])
        approved_ids = set(cancel_build_ids)
        affected_ids = {
            item.pk for item in [package, *dependents]
            if item.pk == package.pk or not item.distribution_selection
        }
        if not approved_ids <= affected_ids:
            raise DistributionConversionError('Only builds affected by this conversion may be cancelled.')
        if any(item.pk not in approved_ids for item in busy):
            raise DistributionBuildConflict(busy)
        existing = package.distribution_selection
        revisions = []
        if provider is not None:
            if existing and not upgrade:
                raise DistributionConversionError('Convert back to a local package before selecting another provider.')
            if upgrade and not existing:
                raise DistributionConversionError('Select a distribution provider before updating it.')
            if snapshot_stale(package):
                raise DistributionConversionError('Distribution availability is stale; refresh it first.')
            selected = next(
                (item for item in package.distribution_providers if _same_provider(item, provider)),
                None,
            )
            if not selected:
                raise DistributionConversionError('The selected provider is no longer available.')
            if upgrade and not (
                selected.get('newer_than_selected')
                and selected.get('update_from_evr') == existing['provider'].get('evr')
                and provider.get('update_from_evr') == existing['provider'].get('evr')
            ):
                raise DistributionConversionError('This RPM is not a newer version of the selected provider.')
            if selected.get('rpm_compatible', True) is not True:
                raise DistributionConversionError(
                    'The selected provider does not have verified compatible RPM dependencies; refresh availability.'
                )
            if selected.get('compatible') is not True:
                if not force or selected.get('can_force_version') is not True:
                    raise DistributionConversionError('This provider cannot safely satisfy the recorded requirements.')
            overrides = dict(existing.get('overrides', {})) if upgrade else {}
            for relation in package.dependents.select_related('package'):
                dependent = relation.package
                if dependent.distribution_selection:
                    continue
                if dependent.pk == package.pk:
                    continue
                if dependent.distribution_selection:
                    continue
                mismatched = _mismatched_requirement(
                    relation.version_constraint, package.python_name or package.name, selected['version'],
                )
                latest = dependent.spec_revisions.order_by('-created_at', '-id').first()
                try:
                    if latest:
                        mismatched |= distribution_spec_version_mismatches(
                            latest.content, package.python_name or package.name, selected['version'],
                        )
                    if mismatched:
                        if not force:
                            raise DistributionConversionError(
                                f'{dependent.name} has an incompatible requirement; explicit version override is required.'
                            )
                        if not latest:
                            raise DistributionConversionError(
                                f'{dependent.name} needs a spec before its requirements can be relaxed.'
                            )
                        if str(dependent.pk) in overrides:
                            validate_distribution_version_override(
                                latest.content, package.python_name or package.name,
                                overrides[str(dependent.pk)],
                            )
                        else:
                            content, record = add_distribution_version_override(
                                latest.content, package.python_name or package.name, package.pk,
                            )
                            revisions.append((dependent, content, 'Relax requirements for distribution provider'))
                            overrides[str(dependent.pk)] = record
                except ValueError as exc:
                    raise DistributionConversionError(f'{dependent.name}: {exc}') from exc
            selection = {
                'provider': selected, 'forced': force, 'overrides': overrides,
                'input_hash': package.distribution_input_hash,
            }
        else:
            if not existing:
                raise DistributionConversionError('This package already builds locally.')
            for dependent_id, record in existing.get('overrides', {}).items():
                dependent = Package.objects.filter(pk=dependent_id, project_id=project_id).first()
                if not dependent:
                    continue
                latest = dependent.spec_revisions.order_by('-created_at', '-id').first()
                if not latest:
                    raise DistributionConversionError(f'{dependent.name}: the overridden spec is missing.')
                try:
                    content = remove_distribution_version_override(
                        latest.content, package.python_name or package.name, record,
                    )
                except ValueError as exc:
                    raise DistributionConversionError(f'{dependent.name}: {exc}') from exc
                revisions.append((dependent, content, 'Restore requirements after distribution conversion'))
            selection = {}

        updated_providers = package.distribution_providers
        if selection:
            from backend.apps.packages.rpm_dependency_metadata import inspect_rpm_candidates
            updates = {
                (item['name'], item['arch'], item['evr']): item
                for item in inspect_rpm_candidates([
                    {key: item[key] for key in ('name', 'arch', 'evr')}
                    for item in updated_providers
                ], [], package.python_name or package.name, selection['provider'])
            }
            updated_providers = [{
                **item,
                'newer_than_selected': updates[(item['name'], item['arch'], item['evr'])]['newer_than_selected'],
                'update_from_evr': selection['provider']['evr'],
            } for item in updated_providers]

        if on_mutation_start is not None:
            on_mutation_start()
        if busy:
            _cancel_conversion_builds(busy)
        invalidated, errors = invalidate_built_dependents(package, dependents, force_ids=approved_ids)
        changed_ids.extend(invalidated)
        if not errors:
            try:
                wipe_package_build_artifacts_for_rebuild(package, reason='distribution-conversion', strict=True)
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                package.build_status = 'not_built'
                package.build_error_message = f'Could not remove build artifacts: {exc}'[:2000]
                package.save(update_fields=['build_status', 'build_error_message'])
                errors.append(f'{package.name}: {exc}')
            else:
                reset_package_build_state(package)
                for dependent, content, message in revisions:
                    SpecFileRevision.objects.create(
                        package=dependent, content=content, commit_message=message, created_by=user,
                    )
                    changed_ids.append(dependent.pk)
                package.distribution_selection = selection
                if selection:
                    package.distribution_input_hash = availability_input_hash(
                        package, [(link.package_id, link.version_constraint) for link in package.dependents.all()],
                    )
                    selection['input_hash'] = package.distribution_input_hash
                package.distribution_providers = updated_providers
                package.distribution_update_available = bool(selection) and any(
                    item['newer_than_selected'] for item in updated_providers
                )
                package.distribution_auto_select_pending = False
                package.build_status = 'not_required' if selection else 'not_built'
                package.status = 'ready' if selection or package.spec_revisions.exists() else 'pending'
                package.save(update_fields=[
                    'distribution_selection', 'distribution_auto_select_pending', 'build_status', 'status',
                    'distribution_update_available',
                    'distribution_providers',
                    'distribution_input_hash',
                ])
                changed_ids.append(package.pk)
                if upgrade:
                    for dependent in dependents:
                        if dependent.distribution_selection:
                            continue
                        dependent.refresh_from_db()
                        dependent.build_status = 'waiting_for_deps'
                        dependent.save(update_fields=['build_status'])
                        changed_ids.append(dependent.pk)
    return package, list(dict.fromkeys(changed_ids)), errors


def notify_distribution_conversion(package, changed_ids):
    from backend.apps.packages.tasks import log_package, send_package_update

    for package_id in changed_ids:
        log_package(package_id, 'info', f'Build state changed by distribution conversion of {package.name}')
        send_package_update(package_id)
