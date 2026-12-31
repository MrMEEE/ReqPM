"""Safe selection and reversal of project distribution providers."""

import subprocess
from datetime import timedelta
from pathlib import Path

from django.conf import settings
from django.utils import timezone
from packaging.requirements import Requirement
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
    busy = [package.name for package in packages if package.build_status in ('building', 'fixing', 'pending')]
    busy.extend(BuildQueue.objects.filter(
        package_id__in=ids, status__in=('pending', 'queued', 'building', 'blocked'),
    ).values_list('package__name', flat=True))
    return list(dict.fromkeys(busy))


def _mismatched_requirement(raw, name, version):
    raw = raw.strip()
    if raw and raw[0] in '<>=!~(':
        raw = f'{name}{raw}'
    requirement = Requirement(raw)
    return bool(requirement.specifier and Version(version) not in requirement.specifier)


def convert_distribution(package_id, *, provider=None, force=False, user=None, automatic=False,
                         upgrade=False):
    """Convert to a verified provider, or revert to a locally built package."""
    project_id = Package.objects.only('project_id').get(pk=package_id).project_id
    errors = []
    changed_ids = []
    with lock_project_builds(project_id):
        package = Package.objects.select_for_update().select_related('project').get(pk=package_id)
        dependents = dependent_packages(package)
        if automatic:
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
        if busy:
            raise DistributionConversionError('Affected builds are active or queued: ' + ', '.join(busy))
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

        invalidated, errors = invalidate_built_dependents(package, dependents)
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
