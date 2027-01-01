"""Prepare a read-only review of changes to a project's direct requirements."""

import hashlib
import json
import logging
import posixpath
import shlex
import tempfile
from contextlib import contextmanager
from pathlib import Path, PurePosixPath

import git
from django.core.serializers.json import DjangoJSONEncoder
from django.db.models.functions import MD5
from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version

from backend.apps.packages.distribution import (
    apply_local_consumer_evidence,
    distribution_consumer_inputs,
    effective_distribution_requirements,
    effective_incoming,
    evaluate_providers,
    local_consumer_evidence,
    query_distribution,
    rpm_requirement_names,
)
from backend.apps.packages.models import Package, PackageDependency, PackageExtra, SpecFileRevision
from backend.core.git_auth import git_auth_env
from backend.core.git_sources import prepare_git_source
from backend.core.git_spec import rpm_version_for_python
from backend.core.pypi_client import PyPIClient
from backend.core.requirement_markers import requirement_applies_to_project

logger = logging.getLogger(__name__)


class SourceUpdateError(ValueError):
    """The source cannot be reviewed safely."""


class SourceUpdateApplyError(SourceUpdateError):
    """A reviewed update stopped after zero or more decisions were applied."""

    def __init__(self, message, *, applied, skipped, failed, scheduling_errors):
        super().__init__(message)
        self.applied = applied
        self.skipped = skipped
        self.failed = failed
        self.scheduling_errors = scheduling_errors


class SourceUpdateResolutionError(SourceUpdateError):
    """Resolution stopped after zero or more dependency passes."""

    def __init__(self, message, *, new_package_ids):
        super().__init__(message)
        self.new_package_ids = new_package_ids


SOURCE_REVIEW_TTL = 60 * 60
SOURCE_REVIEW_APPLY_TTL = 2 * 60 * 60


def source_review_cache_key(project_id, user_id, review_id):
    return f'reqpm:source-review:{project_id}:{user_id}:{review_id}'


def source_review_apply_lock_key(project_id):
    return f'reqpm:source-review-applying:{project_id}'


def source_review_fingerprint(project):
    """Detect changes to project, packages and dependency evidence during review."""
    from backend.apps.builds.models import BuildQueue

    project.refresh_from_db()
    data = {
        'project': [
            project.git_url, project.git_branch, project.git_tag, project.git_commit,
            project.git_credential_id, project.requirements_files, project.rhel_version,
            project.rhel_versions, project.python_version, project.build_repositories, project.source_update_skipped,
            project.source_update_graph_pending, project.enable_epel, project.status,
        ],
        'packages': list(project.packages.exclude_releases().annotate(
            build_log_hash=MD5('build_log'),
        ).order_by('pk').values(
            'pk', 'name', 'python_name', 'version', 'build_system', 'is_direct_dependency', 'direct_requirements',
            'requirements_file', 'requested_extras', 'git_requirement', 'git_commit', 'git_metadata',
            'git_archive_sha256', 'git_python_version',
            'distribution_selection', 'source_cache_isolated', 'source_cache_generation',
            'source_update_spec_pending', 'build_status', 'updated_at',
            'analyzed_errors', 'build_log_hash',
        )),
        'links': list(PackageDependency.objects.filter(package__project=project).order_by('pk').values_list(
            'pk', 'package_id', 'depends_on_id', 'dependency_type', 'version_constraint',
        )),
        'extras': list(PackageExtra.objects.filter(package__project=project).order_by('pk').values_list(
            'pk', 'package_id', 'name', 'enabled', 'dependencies',
        )),
        'specs': list(SpecFileRevision.objects.filter(package__project=project).annotate(
            content_hash=MD5('content'),
        ).order_by('pk').values_list('pk', 'package_id', 'content_hash')),
        'active_builds': list(BuildQueue.objects.filter(
            package__project=project, status__in=('pending', 'queued', 'building', 'blocked'),
        ).order_by('pk').values_list(
            'pk', 'package_id', 'status',
        )),
    }
    encoded = json.dumps(data, cls=DjangoJSONEncoder, sort_keys=True, separators=(',', ':'))
    return hashlib.sha256(encoded.encode()).hexdigest()


def _pypi_transition_metadata(client, name, version, required_extras):
    """Verify the exact PyPI release before replacing a Git source."""
    from backend.apps.packages.tasks import _extract_extras_from_pypi_info

    metadata = client._fetch_metadata(name, version)
    if not isinstance(metadata, dict) or not isinstance(metadata.get('info'), dict):
        raise SourceUpdateError(f'{name}: PyPI metadata for version {version} is unavailable.')
    info = metadata['info']
    try:
        identity_matches = (
            canonicalize_name(info['name']) == name
            and Version(info['version']) == Version(version)
        )
    except (KeyError, TypeError, InvalidVersion) as exc:
        raise SourceUpdateError(f'{name}: invalid PyPI release identity.') from exc
    if not identity_matches:
        raise SourceUpdateError(f'{name}: PyPI returned a different package or version.')
    releases = metadata.get('urls')
    if not isinstance(releases, list):
        raise SourceUpdateError(f'{name}: invalid PyPI release files.')
    sources = []
    for item in releases:
        if not isinstance(item, dict) or item.get('packagetype') != 'sdist':
            continue
        digests = item.get('digests')
        if (
            isinstance(digests, dict) and isinstance(digests.get('sha256'), str)
            and len(digests['sha256']) == 64
            and all(char in '0123456789abcdefABCDEF' for char in digests['sha256'])
            and isinstance(item.get('filename'), str) and item['filename']
            and isinstance(item.get('url'), str) and item['url']
        ):
            sources.append((item['filename'], digests['sha256']))
    if not sources:
        raise SourceUpdateError(f'{name}: the PyPI release has no verifiable source distribution.')
    requirements = info.get('requires_dist') or []
    provided_extras = info.get('provides_extra') or []
    if (
        not isinstance(requirements, list) or any(not isinstance(value, str) for value in requirements)
        or not isinstance(provided_extras, list) or any(not isinstance(value, str) for value in provided_extras)
    ):
        raise SourceUpdateError(f'{name}: invalid PyPI dependency or extras metadata.')
    try:
        extras = {
            canonicalize_name(key): value
            for key, value in _extract_extras_from_pypi_info(info).items()
        }
        missing = {canonicalize_name(value) for value in required_extras} - set(extras)
        if missing:
            raise SourceUpdateError(
                f'{name}: PyPI does not define enabled extras: {", ".join(sorted(missing))}.'
            )
        for requirement in requirements:
            Requirement(requirement)
    except (TypeError, ValueError, InvalidRequirement) as exc:
        if isinstance(exc, SourceUpdateError):
            raise
        raise SourceUpdateError(f'{name}: invalid PyPI dependency or extras metadata.') from exc
    data = {
        'name': name, 'version': str(Version(version)), 'requirements': sorted(requirements),
        'extras': extras,
        'sources': sorted(sources),
    }
    digest = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
    return {'digest': digest, 'extras': extras, 'requirements': requirements}


def _check_git_transition_consumers(package):
    for relation in package.dependents.select_related('package'):
        raw = relation.version_constraint
        if not raw:
            continue
        if raw.strip().startswith(('<', '>', '=', '!', '~', '(')):
            raw = f'{package.python_name or package.name}{raw.strip()}'
        try:
            requirement = Requirement(raw)
        except InvalidRequirement as exc:
            raise SourceUpdateError(
                f'{package.name}: cannot verify {relation.package.name} dependency {raw}.'
            ) from exc
        if requirement.url:
            raise SourceUpdateError(
                f'{package.name}: {relation.package.name} still requires a direct source URL; '
                'update that dependency before switching to PyPI.'
            )


@contextmanager
def verified_review_sources(project, review, decisions):
    """Keep snapshots alive; the caller must recheck the fingerprint under its apply lock."""
    changes = review['changes']
    by_name = {change['name']: change for change in changes}
    if not isinstance(decisions, dict) or len(by_name) != len(changes) or set(decisions) != set(by_name):
        raise SourceUpdateError('Provide exactly one decision for every reviewed package.')
    for name, decision in decisions.items():
        if not isinstance(decision, bool):
            raise SourceUpdateError(f'{name}: the accept decision must be true or false.')
    if source_review_fingerprint(project) != review['fingerprint']:
        raise SourceUpdateError('The project changed after this review was prepared; start a new review.')
    commit, requirements = _read_requirements(project)
    if commit != review['commit']:
        raise SourceUpdateError('The selected project ref changed after the review; start a new review.')
    with tempfile.TemporaryDirectory(prefix='reqpm-reviewed-sources-') as temporary:
        snapshots = {}
        for name, accepted in decisions.items():
            if not accepted:
                continue
            change = by_name[name]
            if change.get('unavailable_reason'):
                raise SourceUpdateError(f"{name}: {change['unavailable_reason']}")
            if change['kind'] == 'remove':
                if name in requirements:
                    raise SourceUpdateError(f'{name}: the reviewed removal no longer matches the source.')
                continue
            entry = requirements.get(name)
            if not entry or sorted(entry['lines']) != sorted(change['requirements']):
                raise SourceUpdateError(f'{name}: the reviewed requirements no longer match the source.')
            if change['source_url']:
                source = prepare_git_source(change['source_url'], name, Path(temporary) / name)
                if source.commit != change['git_commit'] or rpm_version_for_python(
                    source.metadata['version']
                ) != change['version']:
                    raise SourceUpdateError(f'{name}: the Git source changed after the review.')
                snapshots[name] = source
            elif change.get('source_transition') == 'git-to-pypi':
                package = Package.objects.get(pk=change['package_id'], project=project)
                _check_git_transition_consumers(package)
                extras = [canonicalize_name(extra) for extra in package.extras.values_list('name', flat=True)]
                if len(extras) != len(set(extras)):
                    raise SourceUpdateError(f'{name}: resolve conflicting extras before switching to PyPI.')
                metadata = _pypi_transition_metadata(
                    PyPIClient(), name, change['version'],
                    set(change['extras']) | set(package.enabled_extras),
                )
                if metadata['digest'] != change.get('pypi_metadata_digest'):
                    raise SourceUpdateError(f'{name}: PyPI release metadata changed; start a new review.')
                snapshots[name] = metadata
        if source_review_fingerprint(project) != review['fingerprint']:
            raise SourceUpdateError('The project changed while validating the review; start a new review.')
        yield snapshots


def change_reviewed_version(package, version, *, pypi_transition=None):
    """Apply a reviewed local version using an isolated source cache."""
    from django.db import transaction
    from uuid import uuid4
    from backend.apps.builds.models import BuildQueue
    from backend.apps.packages.artifact_cleanup import (
        reset_package_build_state, wipe_package_build_artifacts_for_rebuild,
    )
    from backend.apps.packages.version_invalidation import (
        dependent_packages, invalidate_built_dependents, lock_project_builds,
    )

    failure = None
    invalidated = []
    with lock_project_builds(package.project_id):
        current = Package.objects.select_for_update().get(pk=package.pk)
        if current.distribution_selection or (current.git_requirement and pypi_transition is None):
            raise SourceUpdateError(f'{current.name}: change its source or distribution selection first.')
        if pypi_transition is not None:
            if not current.git_requirement:
                raise SourceUpdateError(f'{current.name}: the reviewed Git source has changed.')
            _check_git_transition_consumers(current)
        if current.version == version and pypi_transition is None:
            return []
        dependents = dependent_packages(current)
        affected = [current, *dependents]
        busy = [
            item.name for item in affected if item.build_status in ('building', 'fixing', 'pending')
        ]
        busy.extend(BuildQueue.objects.filter(
            package_id__in=[item.pk for item in affected],
            status__in=('pending', 'queued', 'building', 'blocked'),
        ).values_list('package__name', flat=True))
        if busy:
            raise SourceUpdateError(
                'Cannot change version while affected builds are active or queued: '
                + ', '.join(dict.fromkeys(busy))
            )
        try:
            with transaction.atomic():
                invalidated, errors = invalidate_built_dependents(current, dependents)
                if errors:
                    raise SourceUpdateError('Could not invalidate dependent builds: ' + '; '.join(errors))
                wipe_package_build_artifacts_for_rebuild(current, reason='source-update-version', strict=True)
                reset_package_build_state(current)
                current.version = version
                current.source_cache_isolated = True
                current.source_cache_generation = uuid4().hex
                current.source_update_spec_pending = True
                current.sources_fetched_at = None
                current.status = Package.Status.PENDING
                if pypi_transition is not None:
                    from backend.apps.projects.models import Project

                    Project.objects.filter(pk=current.project_id).update(source_update_graph_pending=True)
                    current.git_requirement = ''
                    current.git_commit = ''
                    current.git_archive_sha256 = ''
                    current.git_python_version = ''
                    current.git_metadata = {}
                    current.build_system = Package.BuildSystem.UNKNOWN
                    for extra in current.extras.all():
                        name = canonicalize_name(extra.name)
                        if name not in pypi_transition['extras']:
                            extra.delete()
                        else:
                            extra.dependencies = ', '.join(pypi_transition['extras'][name])
                            extra.save(update_fields=['dependencies'])
                current.save(update_fields=[
                    'version', 'source_cache_isolated', 'source_cache_generation', 'source_update_spec_pending',
                    'sources_fetched_at', 'status',
                    *(['git_requirement', 'git_commit', 'git_archive_sha256', 'git_python_version',
                       'git_metadata', 'build_system'] if pypi_transition is not None else []),
                ])
        except Exception as exc:
            logger.exception('Could not apply reviewed version for package %s', current.pk)
            for item in affected:
                if item.distribution_selection:
                    continue
                item.refresh_from_db()
                reset_package_build_state(item)
                item.build_status = 'failed'
                item.build_error_message = f'Source update failed after invalidation began: {exc}'[:2000]
                item.save(update_fields=['build_status', 'build_error_message'])
            failure = exc
    if failure:
        raise SourceUpdateError(f'{package.name}: version update failed: {failure}') from failure
    package.refresh_from_db()
    return invalidated


def apply_reviewed_change(project, change, accepted, expected_fingerprint, *, git_source=None,
                          pypi_transition=None):
    """Apply one reviewed change while checking the state under the build lock.

    The caller must validate the review's source snapshot first and schedule spec
    generation and dependency resolution after successful changes.
    """
    from uuid import uuid4
    from backend.apps.packages.git_sources import apply_git_source, apply_requested_extras
    from backend.apps.packages.version_invalidation import lock_project_builds

    if not isinstance(accepted, bool):
        raise SourceUpdateError('The accept decision must be true or false.')
    failure = None
    result = None
    with lock_project_builds(project.pk):
        project.refresh_from_db()
        if source_review_fingerprint(project) != expected_fingerprint:
            raise SourceUpdateError('The project changed after this review was prepared; start a new review.')
        name = change['name']
        skipped = {canonicalize_name(value) for value in project.source_update_skipped}
        if not accepted:
            skipped.add(name)
            project.source_update_skipped = sorted(skipped)
            project.save(update_fields=['source_update_skipped'])
            result = {'name': name, 'accepted': False, 'package_id': change['package_id'], 'generate_spec': False}
        else:
            package = (
                Package.objects.select_for_update().get(pk=change['package_id'], project=project)
                if change['package_id'] else None
            )
            if change['kind'] != 'remove':
                if change['source_url'] and (
                    not git_source or git_source.commit != change['git_commit']
                    or rpm_version_for_python(git_source.metadata['version']) != change['version']
                ):
                    raise SourceUpdateError(f'{name}: the verified Git source is missing or changed.')
                if package and package.git_requirement and not change['source_url'] and (
                    change.get('source_transition') != 'git-to-pypi' or pypi_transition is None
                ):
                    raise SourceUpdateError(f'{name}: the verified PyPI transition is missing.')
            try:
                generate_spec = False
                if change['kind'] == 'remove':
                    package.is_direct_dependency = False
                    package.direct_requirements = []
                    package.requirements_file = ''
                    package.save(update_fields=['is_direct_dependency', 'direct_requirements', 'requirements_file'])
                else:
                    if package and package.distribution_selection:
                        convert_reviewed_provider(project, package.pk, None, expected_fingerprint)
                        package.refresh_from_db()
                    if package is None:
                        package = Package.objects.create(
                            project=project, name=name, python_name=change['python_name'],
                            version='' if change['source_url'] else change['version'],
                            source_cache_isolated=True, source_cache_generation=uuid4().hex,
                            source_update_spec_pending=not bool(change['source_url']),
                        )
                        generate_spec = not bool(change['source_url'])
                    elif not change['source_url']:
                        version_changed = package.version != change['version']
                        if version_changed or pypi_transition is not None:
                            change_reviewed_version(package, change['version'], pypi_transition=pypi_transition)
                            generate_spec = True
                    if change['source_url']:
                        changed = apply_git_source(
                            package, change['source_url'], git_source, change['extras'], isolate_cache=True,
                        )
                        if changed and package.source_update_spec_pending:
                            package.source_update_spec_pending = False
                            package.save(update_fields=['source_update_spec_pending'])
                    else:
                        enabled_before = {canonicalize_name(extra) for extra in package.enabled_extras}
                        apply_requested_extras(package, change['extras'])
                        if set(change['extras']) - enabled_before:
                            package.source_update_spec_pending = True
                            package.save(update_fields=['source_update_spec_pending'])
                            generate_spec = True
                    generate_spec = generate_spec or package.source_update_spec_pending or not package.spec_revisions.exists()
                    package.is_direct_dependency = True
                    package.direct_requirements = change['requirements']
                    package.requirements_file = change['files'][0] if change['files'] else ''
                    if not package.python_name:
                        package.python_name = change['python_name']
                    package.distribution_auto_select_pending = False
                    package.save(update_fields=[
                        'is_direct_dependency', 'direct_requirements', 'requirements_file', 'python_name',
                        'distribution_auto_select_pending',
                    ])
                skipped.discard(name)
                project.source_update_skipped = sorted(skipped)
                project.save(update_fields=['source_update_skipped'])
                result = {
                    'name': name, 'accepted': True, 'package_id': package.pk, 'generate_spec': generate_spec,
                }
            except Exception as exc:
                # Helpers can remove files before failing; commit their failure markers.
                failure = exc
        if result is not None:
            result['fingerprint'] = source_review_fingerprint(project)
    if failure:
        raise SourceUpdateError(f'{change["name"]}: applying the change failed: {failure}') from failure
    return result


def resolve_reviewed_dependencies(project, expected_fingerprint):
    """Resolve the complete graph without scheduling work between guarded passes."""
    from backend.apps.projects.tasks import resolve_dependencies_task

    created = []
    try:
        while True:
            result = resolve_dependencies_task.run(
                project.pk, recursive=True, schedule_followups=False,
                expected_fingerprint=expected_fingerprint,
            )
            created.extend(result['new_package_ids'])
            expected_fingerprint = result['fingerprint']
            if not result['new_package_ids']:
                return {'new_package_ids': created, 'fingerprint': expected_fingerprint}
    except Exception as exc:
        logger.exception('Reviewed dependency resolution failed for project %s', project.pk)
        raise SourceUpdateResolutionError(
            f'Dependency resolution stopped: {exc}', new_package_ids=created,
        ) from exc


def convert_reviewed_provider(project, package_id, provider, expected_fingerprint):
    """Convert one package against a freshly checked distribution snapshot."""
    from backend.apps.packages.artifact_cleanup import reset_package_build_state
    from backend.apps.packages.distribution_conversion import DistributionConversionError, convert_distribution
    from backend.apps.packages.version_invalidation import dependent_packages, lock_project_builds

    failure = None
    changed = []
    mutation_started = False

    def mark_mutation_started():
        nonlocal mutation_started
        mutation_started = True

    with lock_project_builds(project.pk):
        project.refresh_from_db()
        if source_review_fingerprint(project) != expected_fingerprint:
            raise SourceUpdateError('The project changed after this review was prepared; start a new review.')
        package = Package.objects.select_for_update().get(pk=package_id, project=project)
        try:
            package, changed, errors = convert_distribution(
                package_id, provider=provider, on_mutation_start=mark_mutation_started,
            )
            if errors:
                failure = SourceUpdateError('; '.join(errors))
        except DistributionConversionError as exc:
            failure = exc
        except Exception as exc:
            logger.exception('Reviewed distribution conversion failed for package %s', package_id)
            if mutation_started:
                for item in [package, *dependent_packages(package)]:
                    if item.distribution_selection:
                        continue
                    item.refresh_from_db()
                    reset_package_build_state(item)
                    item.build_status = 'failed'
                    item.build_error_message = f'Distribution conversion failed: {exc}'[:2000]
                    item.save(update_fields=['build_status', 'build_error_message'])
            failure = exc
        fingerprint = source_review_fingerprint(project)
    if failure:
        raise SourceUpdateError(
            f'{package.name}: distribution conversion failed and may have partially modified builds: {failure}'
        ) from failure
    return {'package_id': package.pk, 'changed_ids': changed, 'fingerprint': fingerprint}


def apply_source_review(project, review, decisions, provider_choices=None):
    """Apply validated decisions individually and queue follow-up work for completed changes."""
    from backend.apps.packages.tasks import generate_spec_file_task, refresh_missing_packages_state_task
    from backend.apps.projects.tasks import resolve_dependencies_task

    applied = []
    skipped = []
    spec_packages = []
    added = False
    failure = None
    failed_name = None
    with verified_review_sources(project, review, decisions) as snapshots:
        if provider_choices is None:
            provider_choices = {
                change['name']: None for change in review['changes']
                if decisions[change['name']] and change.get('kind') != 'remove'
            }
        selected, local_names = reviewed_rpm_selections(project, review, decisions, provider_choices)
        selected = refresh_reviewed_rpm_selections(project, selected)
        validate_reviewed_rpm_combination(selected, local_names)
        validate_reviewed_prospective_dependencies(project, review, decisions, snapshots, selected)
        fingerprint = review['fingerprint']
        changes = sorted(review['changes'], key=lambda change: decisions[change['name']])
        for change in changes:
            try:
                result = apply_reviewed_change(
                    project, change, decisions[change['name']], fingerprint,
                    git_source=snapshots.get(change['name']) if change.get('source_url') else None,
                    pypi_transition=(snapshots.get(change['name'])
                                     if change.get('source_transition') == 'git-to-pypi' else None),
                )
            except Exception as exc:
                logger.exception('Source review failed while applying %s to project %s', change['name'], project.pk)
                failure = exc
                failed_name = change['name']
                break
            fingerprint = result['fingerprint']
            if result['accepted']:
                applied.append(result['name'])
                if result['generate_spec']:
                    spec_packages.append(result['package_id'])
                added = added or change.get('kind') == 'add'
            else:
                skipped.append(result['name'])
        if failure is None:
            try:
                from backend.apps.projects.tasks import refresh_distribution_availability_task
                refreshed = refresh_distribution_availability_task.run(
                    project.pk, force=True, auto_select=False,
                    expected_fingerprint=fingerprint,
                )
                fingerprint = refreshed['fingerprint']
                for change in changes:
                    if not decisions[change['name']] or change.get('kind') == 'remove':
                        continue
                    provider = provider_choices[change['name']]
                    if provider is None:
                        continue
                    package = Package.objects.filter(
                        project=project,
                        pk=change['package_id'] if change['package_id'] else None,
                    ).first()
                    if package is None:
                        package = Package.objects.filter(
                            project=project,
                            name=change['name'],
                        ).first()
                    if package is None:
                        raise SourceUpdateError(
                            f"{change['name']}: package state disappeared during provider conversion."
                        )
                    converted = convert_reviewed_provider(
                        project, package.pk, provider, fingerprint,
                    )
                    fingerprint = converted['fingerprint']
            except Exception as exc:
                logger.exception(
                    'Source review failed while applying distribution choices to project %s',
                    project.pk,
                )
                failure = exc
                failed_name = change['name'] if 'change' in locals() else None

    scheduling_errors = []
    for package_id in spec_packages:
        try:
            generate_spec_file_task.delay(package_id, force=True, auto_fetch=False, respect_source_skips=True)
        except Exception as exc:
            logger.exception('Could not queue a reviewed spec for package %s', package_id)
            scheduling_errors.append(f'Could not queue spec generation for package {package_id}: {exc}')
    if applied:
        try:
            resolve_dependencies_task.delay(project.pk, recursive=True)
        except Exception as exc:
            logger.exception('Could not queue dependency resolution for project %s', project.pk)
            scheduling_errors.append(f'Could not queue dependency resolution: {exc}')
    if added:
        try:
            refresh_missing_packages_state_task.delay(project.pk)
        except Exception as exc:
            logger.exception('Could not queue missing package refresh for project %s', project.pk)
            scheduling_errors.append(f'Could not queue missing package refresh: {exc}')
    if failure or scheduling_errors:
        raise SourceUpdateApplyError(
            (f'Applying {failed_name} failed and may have partially modified it: {failure}'
             if failure else 'One or more follow-up tasks could not be queued.'),
            applied=applied, skipped=skipped, failed=failed_name, scheduling_errors=scheduling_errors,
        ) from failure
    return {'applied': applied, 'skipped': skipped}


def _read_requirements(project):
    """Read the selected ref from a fresh checkout, never the shared Git cache."""
    files = project.requirements_files or ['requirements.txt']
    if not files:
        raise SourceUpdateError('Select at least one requirements file.')
    with tempfile.TemporaryDirectory(prefix='reqpm-source-review-') as temporary:
        checkout = Path(temporary) / 'repository'
        with git_auth_env(project.access_credential(), project.git_url) as env:
            try:
                repo = git.Repo.clone_from(
                    project.git_url, checkout, branch=project.git_ref(), depth=1, env=env,
                )
            except git.GitCommandError as exc:
                raise SourceUpdateError(f'Cannot clone the selected project ref: {exc.stderr}') from exc
        commit = repo.head.commit
        collected = {}
        visited = set()

        def read_file(filename, ancestors):
            path = PurePosixPath(filename)
            if not filename or path.is_absolute() or '..' in path.parts or '\\' in filename:
                raise SourceUpdateError(f'Invalid requirements file path: {filename}')
            if filename in ancestors:
                raise SourceUpdateError(f'Requirements file include cycle: {filename}')
            if filename in visited:
                return
            try:
                blob = commit.tree / filename
                if blob.type != 'blob' or blob.mode == 0o120000:
                    raise SourceUpdateError(f'Requirements file is not a regular file: {filename}')
                content = blob.data_stream.read().decode('utf-8')
            except (KeyError, UnicodeDecodeError) as exc:
                raise SourceUpdateError(f'Cannot read requirements file: {filename}') from exc
            for number, line in enumerate(content.splitlines(), 1):
                line = line.strip()
                if not line or line.startswith('#'):
                    continue
                line = line.split(' #', 1)[0].strip()
                if line.startswith(('-r', '--requirement')):
                    try:
                        parts = shlex.split(line)
                    except ValueError as exc:
                        raise SourceUpdateError(f'{filename}:{number}: invalid include: {line}') from exc
                    if len(parts) == 1 and parts[0].startswith('--requirement='):
                        included = parts[0].partition('=')[2]
                    elif len(parts) == 1 and parts[0].startswith('-r') and len(parts[0]) > 2:
                        included = parts[0][2:]
                    elif len(parts) == 2 and parts[0] in ('-r', '--requirement'):
                        included = parts[1]
                    else:
                        raise SourceUpdateError(f'{filename}:{number}: invalid include: {line}')
                    if not included or included.startswith('/') or '\\' in included:
                        raise SourceUpdateError(f'{filename}:{number}: invalid include path: {included}')
                    relative = posixpath.normpath(posixpath.join(posixpath.dirname(filename), included))
                    read_file(relative, (*ancestors, filename))
                    continue
                try:
                    requirement = Requirement(line)
                except InvalidRequirement as exc:
                    raise SourceUpdateError(
                        f'{filename}:{number}: unsupported or invalid requirement: {line}'
                    ) from exc
                if not requirement_applies_to_project(requirement, project):
                    continue
                name = canonicalize_name(requirement.name)
                entry = collected.setdefault(name, {'name': requirement.name, 'lines': [], 'files': []})
                if line not in entry['lines']:
                    entry['lines'].append(line)
                if filename not in entry['files']:
                    entry['files'].append(filename)
            visited.add(filename)

        for filename in files:
            read_file(filename, ())
        return commit.hexsha, collected


def _choose_version(name, requirements, current, client):
    constraints = [Requirement(line).specifier for line in requirements]

    def matches(version):
        return all(spec.contains(version, prereleases=True) for spec in constraints)

    if current:
        try:
            if matches(Version(current)):
                return current
        except InvalidVersion:
            pass
    available = []
    for candidate in client.get_all_versions(name):
        try:
            version = Version(candidate)
        except InvalidVersion:
            continue
        if matches(version):
            available.append(version)
    if not available:
        raise SourceUpdateError(f'No available version of {name} satisfies all selected requirements.')
    stable = [version for version in available if not version.is_prerelease]
    return str(max(stable or available))


def _providers_for(project, package, lines, extras, source_url, providers, context, prospective_requirements):
    selections, consumers, incoming, rpm_consumers, consumer_inputs = context
    links = effective_incoming(package, incoming.get(package.pk, []), selections) if package.pk else []
    requirements = [*lines, *prospective_requirements]
    if package.pk:
        requirements += effective_distribution_requirements(package, links, selections, consumers)
    results = evaluate_providers(
        providers.get(canonicalize_name(package.python_name or package.name), []),
        package_name=package.python_name or package.name, python_version=project.python_version,
        requirements=requirements, extras=extras, git=bool(source_url),
        rpm_consumers=[consumer for pk, consumer in rpm_consumers.items() if pk != package.pk],
        selected=package.distribution_selection.get('provider'),
    )
    specs, errors, build_requirements = local_consumer_evidence(
        package, links, selections, consumer_inputs,
    )
    results = apply_local_consumer_evidence(results, package, specs, errors, build_requirements)
    return [result for result in results if result.get('compatible') is True]


def _filter_prospective_rpm_consumers(changes, selected_consumers, local_names):
    """Only offer candidates safe for every other candidate that could be selected."""
    from backend.apps.packages.distribution import DistributionQueryError
    from backend.apps.packages.rpm_dependency_metadata import inspect_rpm_candidates
    import subprocess

    candidates = {change['name']: change['providers'] for change in changes}
    for change in changes:
        other_candidates = [
            provider for name, providers in candidates.items() if name != change['name']
            for provider in providers
        ]
        if not change['providers']:
            continue
        try:
            inspected = (
                inspect_rpm_candidates(
                    [dict(provider) for provider in change['providers']],
                    other_candidates, change['python_name'],
                ) if other_candidates else list(change['providers'])
            )
            verified = []
            for candidate in inspected:
                if other_candidates and candidate.get('rpm_compatible') is not True:
                    continue
                uncertain = (local_names | set(candidates)) - {change['name']}
                if uncertain and (
                    'requires' not in candidate
                    or rpm_requirement_names(candidate['requires']) & uncertain
                ):
                    continue
                valid = True
                for package_name, existing in selected_consumers.items():
                    if package_name == change['name']:
                        continue
                    result = inspect_rpm_candidates([dict(existing)], [candidate], package_name)
                    if not result or result[0].get('rpm_compatible') is not True:
                        valid = False
                        break
                if valid:
                    verified.append(candidate)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            raise DistributionQueryError(f'Cannot verify prospective RPM dependencies: {exc}') from exc
        change['providers'] = verified


def reviewed_rpm_selections(project, review, decisions, provider_choices):
    """Construct the proposed RPM selections without trusting client provider metadata."""
    from backend.apps.packages.distribution_conversion import _PROVIDER_KEYS, _same_provider

    changes = {change['name']: change for change in review['changes']}
    if len(changes) != len(review['changes']) or not isinstance(decisions, dict) or set(decisions) != set(changes):
        raise SourceUpdateError('Provide exactly one decision for every reviewed package.')
    if any(not isinstance(accepted, bool) for accepted in decisions.values()):
        raise SourceUpdateError('Each accept decision must be true or false.')
    for name, change in changes.items():
        if decisions[name] and change.get('unavailable_reason'):
            raise SourceUpdateError(f"{name}: {change['unavailable_reason']}")
    expected_choices = {
        name for name, change in changes.items() if decisions[name] and change.get('kind') != 'remove'
    }
    if not isinstance(provider_choices, dict) or set(provider_choices) != expected_choices:
        raise SourceUpdateError('Choose a local build or reviewed distribution provider for each accepted package.')

    selected = {}
    local_names = set()
    packages = list(project.packages.exclude_releases())
    names = [canonicalize_name(package.python_name or package.name) for package in packages]
    if len(names) != len(set(names)):
        raise SourceUpdateError('Multiple packages have the same normalized name; resolve duplicates before updating.')
    for package, name in zip(packages, names):
        change = changes.get(name)
        if change and decisions[name] and change.get('kind') != 'remove':
            continue
        if package.distribution_selection:
            selected[name] = package.distribution_selection['provider']
        else:
            local_names.add(name)

    for name in expected_choices:
        choice = provider_choices[name]
        if choice is None:
            local_names.add(name)
            continue
        if not isinstance(choice, dict) or any(
            not isinstance(choice.get(key), str) or not choice[key] for key in _PROVIDER_KEYS
        ):
            raise SourceUpdateError(f'{name}: select a reviewed distribution provider or a local build.')
        provider = next((
            item for item in changes[name].get('providers', [])
            if item.get('compatible') is True and _same_provider(item, choice)
        ), None)
        if not provider:
            raise SourceUpdateError(f'{name}: the selected distribution provider was not in this review.')
        selected[name] = provider
    return selected, local_names


def refresh_reviewed_rpm_selections(project, selected):
    """Replace reviewed RPM metadata with fresh data for the exact same providers."""
    from backend.apps.packages.distribution import DistributionQueryError
    from backend.apps.packages.distribution_conversion import _same_provider

    if not selected:
        return {}
    try:
        available = query_distribution(
            project.rhel_version, enable_epel=project.enable_epel,
            repositories=project.build_repositories, force=True,
        )
    except DistributionQueryError as exc:
        raise SourceUpdateError(f'Cannot refresh distribution providers: {exc}') from exc
    refreshed = {}
    for name, provider in selected.items():
        matches = [
            item for item in available.get(name, [])
            if _same_provider(item, provider)
        ]
        if not matches or not any(item.get('extras') == [] for item in matches):
            raise SourceUpdateError(f'{name}: the selected distribution provider is no longer available.')
        extras = {canonicalize_name(extra) for item in matches for extra in item.get('extras', [])}
        if not {canonicalize_name(extra) for extra in provider.get('extras', [])} <= extras:
            raise SourceUpdateError(f'{name}: distribution provider extras changed; start a new review.')
        metadata = {}
        for field in ('requires', 'provides'):
            if any(not isinstance(item.get(field), list) for item in matches):
                raise SourceUpdateError(f'{name}: complete RPM dependency metadata is required.')
            if any(item[field] != matches[0][field] for item in matches[1:]):
                raise SourceUpdateError(f'{name}: inconsistent RPM dependency metadata; retry the review.')
            metadata[field] = matches[0][field]
        refreshed[name] = {**provider, **metadata, 'extras': sorted(extras)}
    return refreshed


def validate_reviewed_rpm_combination(selected, local_names):
    """Check all prospective RPM consumers against the exact selected providers."""
    import subprocess
    from backend.apps.packages.rpm_dependency_metadata import inspect_rpm_candidates

    local_names = {canonicalize_name(name) for name in local_names}
    if local_names & {canonicalize_name(name) for name in selected}:
        raise SourceUpdateError('A package cannot be both local and a selected distribution provider.')
    for name, provider in selected.items():
        if not isinstance(provider, dict) or any(
            not isinstance(provider.get(field), list)
            or any(not isinstance(value, str) for value in provider[field])
            for field in ('requires', 'provides')
        ) or not provider['provides'] or any(
            not isinstance(provider.get(field), str) or not provider[field] for field in ('name', 'evr')
        ):
            raise SourceUpdateError(f'{name}: complete RPM dependency metadata is required.')
        local_dependencies = rpm_requirement_names(provider['requires']) & local_names
        if local_dependencies:
            raise SourceUpdateError(
                f'{name}: cannot yet verify its RPM requirements against local packages: '
                + ', '.join(sorted(local_dependencies))
            )
    for name, provider in selected.items():
        consumers = [item for other_name, item in selected.items() if other_name != name]
        if not consumers:
            continue
        try:
            inspected = inspect_rpm_candidates([dict(provider)], consumers, name)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            raise SourceUpdateError(f'{name}: cannot verify RPM dependencies: {exc}') from exc
        if len(inspected) != 1 or inspected[0].get('rpm_compatible') is not True:
            reasons = inspected[0].get('rpm_compatibility_reasons', []) if inspected else []
            detail = '; '.join(reasons) or 'RPM compatibility could not be verified.'
            raise SourceUpdateError(f'{name}: {detail}')


def validate_reviewed_prospective_dependencies(project, review, decisions, snapshots, selected):
    """Check accepted local consumers against the RPM versions they would use."""
    if not selected:
        return
    client = PyPIClient()
    for change in review['changes']:
        if not decisions[change['name']] or change.get('kind') == 'remove':
            continue
        name = change['name']
        if name in selected:
            continue
        if change['source_url']:
            source = snapshots[name]
            dependencies = list(source.metadata['dependencies'])
            for extra in change['extras']:
                dependencies.extend(source.metadata.get('extras', {}).get(extra, []))
        else:
            info = client.get_package_info(name, change['version'])
            try:
                matches_version = bool(info) and Version(info.version) == Version(change['version'])
            except (AttributeError, InvalidVersion, TypeError) as exc:
                raise SourceUpdateError(f'{name}: invalid package metadata version.') from exc
            if not matches_version:
                raise SourceUpdateError(f'{name}: cannot verify the reviewed package metadata.')
            dependencies = info.requires_dist
        for raw in dependencies:
            try:
                requirement = Requirement(raw)
            except InvalidRequirement as exc:
                raise SourceUpdateError(f'{name}: cannot interpret dependency {raw}.') from exc
            provider = selected.get(canonicalize_name(requirement.name))
            if not provider or not requirement_applies_to_project(requirement, project):
                continue
            if requirement.url or requirement.marker:
                raise SourceUpdateError(f'{name}: cannot verify distribution dependency {raw}.')
            try:
                matches = requirement.specifier.contains(Version(provider['version']), prereleases=True)
            except (InvalidVersion, KeyError, TypeError) as exc:
                raise SourceUpdateError(f'{name}: invalid selected distribution version for {raw}.') from exc
            extras = {canonicalize_name(value) for value in provider.get('extras', [])}
            if not matches or not {canonicalize_name(value) for value in requirement.extras} <= extras:
                raise SourceUpdateError(
                    f"{name}: {raw} is incompatible with {provider['name']} {provider['version']}."
                )


def prepare_source_review(project):
    """Fetch the selected source and calculate changes without modifying the project."""
    fingerprint = source_review_fingerprint(project)
    if project.source_update_graph_pending:
        raise SourceUpdateError('Wait for the previous source update dependency resolution to finish.')
    if project.status in ('cloning', 'analyzing'):
        raise SourceUpdateError('Wait for project analysis to finish.')
    commit, requirements = _read_requirements(project)
    packages = list(project.packages.exclude_releases().select_related('project').prefetch_related('extras'))
    by_name = {canonicalize_name(package.python_name or package.name): package for package in packages}
    if len(by_name) != len(packages):
        raise SourceUpdateError('Multiple packages have the same normalized name; resolve duplicates before updating.')
    selections = {package.pk: package.distribution_selection for package in packages if package.distribution_selection}
    consumers = {package.pk: package for package in packages}
    incoming = {}
    for package_id, dependent_id, requirement in PackageDependency.objects.filter(
        depends_on__project=project,
    ).values_list('depends_on_id', 'package_id', 'version_constraint'):
        incoming.setdefault(package_id, []).append((dependent_id, requirement))
    providers = query_distribution(
        project.rhel_version, enable_epel=project.enable_epel, repositories=project.build_repositories,
    )
    from backend.apps.packages.distribution_conversion import _same_provider

    rpm_consumers = {}
    for package in packages:
        if package.distribution_selection:
            selected = package.distribution_selection['provider']
            rpm_consumers[package.pk] = next(
                (provider for provider in providers.get(canonicalize_name(package.python_name or package.name), [])
                 if _same_provider(provider, selected)),
                {'name': selected.get('name', package.name)},
            )
    context = (selections, consumers, incoming, rpm_consumers,
               distribution_consumer_inputs(project.pk, include_logs=True))
    client = PyPIClient()
    changes = []
    prospective_dependencies = {}
    skipped_names = {canonicalize_name(name) for name in project.source_update_skipped}
    with tempfile.TemporaryDirectory(prefix='reqpm-source-review-git-') as temporary:
        for name, entry in sorted(requirements.items()):
            parsed = [Requirement(line) for line in entry['lines']]
            urls = {item.url for item in parsed if item.url}
            if len(urls) > 1 or (urls and any(not item.url for item in parsed)):
                raise SourceUpdateError(f'{name}: conflicting source requirements.')
            source_url = next(iter(urls), '')
            current = by_name.get(name)
            extras = sorted({canonicalize_name(extra) for item in parsed for extra in item.extras})
            git_commit = ''
            transition = bool(current and current.git_requirement and not source_url)
            pypi_metadata = None
            unavailable_reason = ''
            if source_url:
                source = prepare_git_source(source_url, name, Path(temporary) / name)
                version = rpm_version_for_python(source.metadata['version'])
                git_commit = source.commit
            else:
                try:
                    current_version = current.version if current else ''
                    if transition:
                        _check_git_transition_consumers(current)
                        available = client.get_all_versions(name)
                        try:
                            current_parsed = Version(current_version)
                        except InvalidVersion:
                            current_version = ''
                        else:
                            matched = False
                            for candidate in available:
                                try:
                                    matched |= Version(candidate) == current_parsed
                                except InvalidVersion:
                                    continue
                            if not matched:
                                current_version = ''
                    version = _choose_version(name, entry['lines'], current_version, client)
                    if transition:
                        pypi_metadata = _pypi_transition_metadata(
                            client, name, version, set(extras) | set(current.enabled_extras),
                        )
                except SourceUpdateError as exc:
                    if not transition:
                        raise
                    version = ''
                    unavailable_reason = str(exc)
            changed = (
                not current or not current.is_direct_dependency
                or sorted(current.direct_requirements or []) != sorted(entry['lines'])
                or current.version != version or current.git_requirement != source_url
                or (source_url and current.git_commit != git_commit)
                or sorted(current.requested_extras or []) != extras
                or name in skipped_names
            )
            if not changed:
                continue
            if source_url:
                dependencies = list(source.metadata['dependencies'])
                for extra in extras:
                    dependencies.extend(source.metadata.get('extras', {}).get(extra, []))
            elif pypi_metadata is not None:
                dependencies = pypi_metadata['requirements']
            elif unavailable_reason:
                dependencies = []
            else:
                info = client.get_package_info(name, version)
                if not info:
                    raise SourceUpdateError(f'Cannot verify dependencies of {name} {version}.')
                dependencies = info.requires_dist
            for raw in dependencies:
                try:
                    dependency = Requirement(raw)
                except InvalidRequirement as exc:
                    raise SourceUpdateError(f'Cannot interpret {name} dependency: {raw}') from exc
                dependency_name = canonicalize_name(dependency.name)
                if dependency_name != name and requirement_applies_to_project(dependency, project):
                    prospective_dependencies.setdefault(dependency_name, []).append(raw)
            changes.append({
                'name': name, 'python_name': entry['name'], 'package_id': current.pk if current else None,
                'kind': 'update' if current else 'add',
                'current_version': current.version if current else '',
                'current_distribution': (current.distribution_selection or {}).get('provider') if current else None,
                'version': version, 'requirements': entry['lines'], 'files': entry['files'],
                'extras': extras, 'source_url': source_url, 'git_commit': git_commit,
                **({
                    'source_transition': 'git-to-pypi',
                    'current_git_commit': current.git_commit,
                    'pypi_metadata_digest': pypi_metadata['digest'] if pypi_metadata else '',
                    'unavailable_reason': unavailable_reason,
                } if transition else {}),
                'providers': [],
            })
    for change in changes:
        if change.get('unavailable_reason'):
            continue
        current = by_name.get(change['name'])
        candidate = current or Package(project=project, name=change['name'], python_name=change['python_name'])
        enabled = {extra.name for extra in current.extras.all() if extra.enabled} if current else set()
        change['providers'] = _providers_for(
            project, candidate, change['requirements'], set(change['extras']) | enabled,
            change['source_url'], providers, context, prospective_dependencies.get(change['name'], []),
        )
    _filter_prospective_rpm_consumers(
        changes,
        {canonicalize_name(consumers[pk].python_name or consumers[pk].name): value
         for pk, value in rpm_consumers.items()},
        {canonicalize_name(package.python_name or package.name)
         for package in packages if not package.distribution_selection},
    )
    for package in packages:
        name = canonicalize_name(package.python_name or package.name)
        if package.is_direct_dependency and name not in requirements:
            changes.append({
                'name': name, 'package_id': package.pk, 'kind': 'remove',
                'current_version': package.version,
                'current_distribution': (package.distribution_selection or {}).get('provider'),
                'providers': [],
            })
    if source_review_fingerprint(project) != fingerprint:
        raise SourceUpdateError('The project changed while preparing the review; try again.')
    return {'commit': commit, 'ref': project.git_ref(), 'changes': changes, 'fingerprint': fingerprint}
