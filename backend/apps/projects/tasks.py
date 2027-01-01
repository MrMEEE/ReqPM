"""
Celery tasks for project operations
"""
import os
from celery import shared_task
from django.conf import settings
from django.utils import timezone
import logging

from backend.core.git_manager import GitManager, project_cache_name
from backend.core.requirements_parser import RequirementsParser, DependencyResolver, RequirementsParseError
from backend.apps.projects.models import Project, ProjectBranch, ProjectLog

logger = logging.getLogger(__name__)


def normalize_package_name(name: str) -> str:
    """
    Normalize a package name per PEP 503 to prevent duplicates.
    Lowercases and replaces hyphens, underscores, and dots with a single hyphen.
    
    This means 'typing-extensions', 'typing_extensions', and 'Typing.Extensions'
    all normalize to 'typing-extensions'.
    """
    import re
    if not name:
        return name
    return re.sub(r'[-_.]+', '-', name.lower())


def log_project(project_id: int, level: str, message: str):
    """
    Helper function to log project messages
    
    Args:
        project_id: ID of the project
        level: Log level (debug, info, warning, error)
        message: Log message
    """
    try:
        ProjectLog.objects.create(
            project_id=project_id,
            level=level,
            message=message
        )
    except Exception as e:
        logger.error(f"Failed to create project log: {e}")


def send_project_update(project_id: int):
    """Push a project status update to the WebSocket channel group."""
    try:
        from channels.layers import get_channel_layer
        from asgiref.sync import async_to_sync
        project = Project.objects.get(id=project_id)
        channel_layer = get_channel_layer()
        async_to_sync(channel_layer.group_send)(
            f'project_{project_id}',
            {
                'type': 'project_update',
                'status': project.status,
                'status_message': project.status_message or '',
            }
        )
    except Exception as e:
        logger.error(f"Failed to send project WS update for {project_id}: {e}")


@shared_task
def prepare_source_review_task(project_id, user_id, review_id):
    """Prepare a private source review without modifying project packages."""
    from django.core.cache import cache
    from backend.apps.packages.distribution import DistributionQueryError
    from backend.apps.projects.source_update import (
        SOURCE_REVIEW_TTL, SourceUpdateError, prepare_source_review, source_review_cache_key,
    )
    from backend.core.git_metadata import GitMetadataError
    from backend.core.git_sources import GitSourceError

    key = source_review_cache_key(project_id, user_id, review_id)
    if cache.get(key) is None:
        return
    try:
        trusted_review = prepare_source_review(Project.objects.get(pk=project_id))
        review = {**trusted_review, 'distribution_review_complete': True}
    except (SourceUpdateError, DistributionQueryError, GitSourceError, GitMetadataError) as exc:
        cache.set(key, {'status': 'failed', 'detail': str(exc)}, SOURCE_REVIEW_TTL)
        raise
    except Exception:
        logger.exception('Preparing source review failed for project %s', project_id)
        cache.set(key, {
            'status': 'failed',
            'detail': 'Preparing the source review failed; check the worker logs.',
        }, SOURCE_REVIEW_TTL)
        raise
    cache.set(key, {
        'status': 'ready', 'review': review, 'trusted_review': trusted_review,
    }, SOURCE_REVIEW_TTL)


@shared_task
def apply_source_review_task(project_id, user_id, review_id, decisions, provider_choices=None):
    """Apply one private review and report partial failures to its requester."""
    from django.core.cache import cache
    from backend.apps.projects.source_update import (
        SOURCE_REVIEW_APPLY_TTL, SOURCE_REVIEW_TTL, SourceUpdateApplyError, SourceUpdateError, apply_source_review,
        source_review_apply_lock_key, source_review_cache_key,
    )

    key = source_review_cache_key(project_id, user_id, review_id)
    lock_key = source_review_apply_lock_key(project_id)
    state = cache.get(key)
    if not state or state.get('status') != 'applying' or cache.get(lock_key) != review_id:
        logger.error('Cannot apply missing or unlocked source review %s for project %s', review_id, project_id)
        return
    if not cache.touch(lock_key, SOURCE_REVIEW_APPLY_TTL) or cache.get(lock_key) != review_id:
        logger.error('Source review lock expired before applying %s', review_id)
        return
    if not cache.touch(key, SOURCE_REVIEW_APPLY_TTL):
        logger.error('Source review expired before applying %s', review_id)
        if cache.get(lock_key) == review_id:
            cache.delete(lock_key)
        return
    try:
        result = apply_source_review(
            Project.objects.get(pk=project_id), state['trusted_review'], decisions, provider_choices,
        )
        cache.set(key, {'status': 'completed', 'result': result}, SOURCE_REVIEW_TTL)
    except SourceUpdateApplyError as exc:
        cache.set(key, {
            'status': 'failed', 'detail': str(exc),
            'result': {'applied': exc.applied, 'skipped': exc.skipped, 'failed': exc.failed,
                       'scheduling_errors': exc.scheduling_errors},
        }, SOURCE_REVIEW_TTL)
        raise
    except SourceUpdateError as exc:
        cache.set(key, {'status': 'failed', 'detail': str(exc)}, SOURCE_REVIEW_TTL)
        raise
    except Exception:
        logger.exception('Applying source review %s failed for project %s', review_id, project_id)
        cache.set(key, {
            'status': 'failed',
            'detail': 'Applying the source review failed; package state may have changed. Check worker logs.',
        }, SOURCE_REVIEW_TTL)
        raise
    finally:
        if cache.get(lock_key) == review_id:
            cache.delete(lock_key)


@shared_task
def process_pending_dependency_cleanups_task():
    from backend.apps.projects.cleanup_review import process_dependency_cleanup
    from backend.apps.projects.models import DependencyCleanupRequest

    ids = list(DependencyCleanupRequest.objects.filter(status='pending').values_list('pk', flat=True))
    for request_id in ids:
        try:
            request = process_dependency_cleanup(request_id)
        except DependencyCleanupRequest.DoesNotExist:
            continue
        if request.status != 'pending':
            log_project(request.project_id, 'error' if request.status == 'failed' else 'info', request.detail)
            scan_unused_dependencies_task.delay(request.project_id)
            send_project_update(request.project_id)


@shared_task
def scan_unused_dependencies_task(project_id: int):
    from backend.apps.packages.models import Package
    from backend.apps.packages.version_invalidation import lock_project_builds
    from backend.apps.projects.cleanup_review import unused_dependency_ids

    with lock_project_builds(project_id):
        project = Project.objects.get(pk=project_id)
        if project.status in ('cloning', 'analyzing'):
            log_project(project_id, 'warning', 'Skipped unused dependency scan while project is being analyzed')
            return
        candidates = unused_dependency_ids(project)
        packages = Package.objects.filter(project=project)
        packages.exclude(pk__in=candidates).filter(cleanup_candidate=True).update(cleanup_candidate=False)
        packages.filter(pk__in=candidates, cleanup_candidate=False).update(cleanup_candidate=True)
    log_project(project_id, 'info', f'Unused dependency scan found {len(candidates)} package(s) for review')
    send_project_update(project_id)
    return len(candidates)


@shared_task
def scan_all_unused_dependencies_task():
    for project_id in Project.objects.values_list('pk', flat=True).iterator():
        scan_unused_dependencies_task.delay(project_id)


@shared_task
def refresh_distribution_availability_task(
    project_id: int, force: bool = False, *, auto_select: bool = True,
    expected_fingerprint: str | None = None,
):
    from packaging.utils import canonicalize_name
    from backend.apps.packages.distribution import (
        DistributionQueryError, apply_local_consumer_evidence, availability_input_hash,
        distribution_consumer_inputs, effective_direct_requirements,
        effective_distribution_requirements, effective_incoming, evaluate_providers,
        local_consumer_evidence, query_distribution,
    )
    from backend.apps.packages.models import Package, PackageDependency
    from backend.apps.packages.list_cache import invalidate_project_package_lists
    from backend.apps.packages.distribution_conversion import _same_provider, dependency_satisfied
    from backend.apps.packages.version_invalidation import lock_project_builds

    if not auto_select and expected_fingerprint is None:
        raise ValueError('Reviewed distribution refresh requires a project fingerprint.')
    project = Project.objects.get(pk=project_id)
    target = (project.rhel_version, project.python_version, project.build_repositories, project.enable_epel)
    try:
        providers = query_distribution(
            project.rhel_version, enable_epel=project.enable_epel,
            repositories=project.build_repositories, force=force,
        )
        with lock_project_builds(project_id):
            project.refresh_from_db()
            if expected_fingerprint is not None:
                from backend.apps.projects.source_update import source_review_fingerprint

                if source_review_fingerprint(project) != expected_fingerprint:
                    raise ValueError('The project changed during reviewed distribution refresh; start a new review.')
            if project.status in ('cloning', 'analyzing') or target != (
                project.rhel_version, project.python_version, project.build_repositories, project.enable_epel,
            ):
                raise DistributionQueryError('Project configuration changed during the repository query; retry.')
            packages = list(Package.objects.filter(project=project).select_related('project').prefetch_related('extras'))
            consumers = {item.pk: item for item in packages}
            skipped_names = {canonicalize_name(name) for name in project.source_update_skipped}
            skipped_selections = {
                item.pk: item.distribution_selection for item in packages
                if canonicalize_name(item.python_name or item.name) in skipped_names
            }
            rpm_consumers = {}
            for item in packages:
                if not item.distribution_selection:
                    continue
                selected = item.distribution_selection['provider']
                rpm_consumers[item.pk] = next(
                    (provider for provider in providers.get(
                        canonicalize_name(item.python_name or item.name), [],
                    ) if _same_provider(provider, selected)),
                    {'name': selected.get('name', item.name)},
                )
                current = rpm_consumers[item.pk]
                item.distribution_selection = {
                    **item.distribution_selection,
                    'provider': {**selected, **{
                        key: current[key] for key in ('requires', 'provides') if key in current
                    }},
                }
                # A missing selected NEVRA must not reuse requirements from an
                # earlier refresh as if that RPM were still in the repositories.
                if 'requires' not in current:
                    item.distribution_selection['provider'].pop('requires', None)
                    item.distribution_selection['provider'].pop('provides', None)
            selections = {
                item.pk: item.distribution_selection for item in packages if item.distribution_selection
            }
            incoming = {}
            for package_id, dependent_id, requirement in PackageDependency.objects.filter(
                depends_on__project=project,
            ).values_list('depends_on_id', 'package_id', 'version_constraint'):
                incoming.setdefault(package_id, []).append((dependent_id, requirement))
            consumer_inputs = distribution_consumer_inputs(project_id, include_logs=True)
            checked_at = timezone.now()
            for package in packages:
                links = effective_incoming(package, incoming.get(package.pk, []), selections)
                package._distribution_selections = selections
                package._distribution_consumer_inputs = consumer_inputs
                requirements = effective_direct_requirements(package) + effective_distribution_requirements(
                    package, links, selections, consumers,
                )
                missing_direct = package.is_direct_dependency and not package.direct_requirements
                extras = set(package.requested_extras or [])
                extras.update(extra.name for extra in package.extras.all() if extra.enabled)
                name = package.python_name or package.name
                package.distribution_providers = evaluate_providers(
                    providers.get(canonicalize_name(name), []),
                    package_name=name, python_version=project.python_version,
                    requirements=requirements, extras=extras, git=bool(package.git_requirement),
                    missing_direct=missing_direct,
                    rpm_consumers=[rpm_consumers[pk] for pk, _ in links if pk in rpm_consumers],
                    selected=package.distribution_selection.get('provider'),
                )
                specs, errors, build_requirements = local_consumer_evidence(
                    package, links, selections, consumer_inputs,
                )
                package.distribution_providers = apply_local_consumer_evidence(
                    package.distribution_providers, package, specs, errors, build_requirements,
                )
                package.distribution_checked_at = checked_at
                package.distribution_error = ''
                package.distribution_config = {
                    'rhel_version': project.rhel_version,
                    'python_version': project.python_version,
                    'build_repositories': project.build_repositories,
                    'enable_epel': project.enable_epel,
                }
                package.distribution_input_hash = availability_input_hash(package, links, selections)
                selection = package.distribution_selection
                # Preserve pre-policy force approvals only for unchanged recorded inputs.
                selected_result = next((
                    provider for provider in package.distribution_providers
                    if selection.get('provider') and _same_provider(provider, selection['provider'])
                ), None)
                if selection.get('forced') and selected_result and (
                    selected_result['compatible'] is True or selected_result['can_force_version']
                ) and selection.get('input_hash') in (
                    availability_input_hash(package, links, selections, legacy=True),
                    availability_input_hash(package, links, selections, include_consumer_inputs=False),
                ):
                    selection['input_hash'] = package.distribution_input_hash
                package.distribution_update_available = any(
                    provider.get('newer_than_selected') for provider in package.distribution_providers
                )
            for package in packages:
                if package.pk in skipped_selections:
                    package.distribution_selection = skipped_selections[package.pk]
            Package.objects.bulk_update(packages, [
                'distribution_providers', 'distribution_checked_at', 'distribution_error', 'distribution_config',
                'distribution_input_hash',
                'distribution_update_available',
                'distribution_selection',
            ])
            invalidate_project_package_lists(project_id)
            refreshed_fingerprint = (
                source_review_fingerprint(project) if expected_fingerprint is not None else None
            )
    except (DistributionQueryError, OSError) as exc:
        Package.objects.filter(project_id=project_id).update(distribution_error=str(exc)[:2000])
        invalidate_project_package_lists(project_id)
        log_project(project_id, 'error', f'Distribution availability check failed: {exc}')
        send_project_update(project_id)
        raise
    log_project(project_id, 'info', f'Distribution availability checked for {len(packages)} package(s)')
    if not auto_select:
        send_project_update(project_id)
        return {'count': len(packages), 'fingerprint': refreshed_fingerprint}
    from backend.apps.packages.distribution_conversion import DistributionConversionError, convert_distribution
    from backend.apps.packages.tasks import send_package_update, trigger_waiting_builds
    available_id = None
    skipped_names = {canonicalize_name(name) for name in project.source_update_skipped}
    for candidate in packages:
        if available_id is None and candidate.distribution_selection and dependency_satisfied(candidate):
            available_id = candidate.pk
        if canonicalize_name(candidate.python_name or candidate.name) in skipped_names:
            continue
        if not candidate.distribution_auto_select_pending:
            continue
        compatible = next((provider for provider in candidate.distribution_providers if provider.get('compatible') is True), None)
        if compatible:
            try:
                selected, changed, errors = convert_distribution(candidate.pk, provider=compatible, automatic=True)
                if errors:
                    log_project(project_id, 'error', f'{candidate.name}: automatic distribution selection failed: {"; ".join(errors)}')
                else:
                    log_project(project_id, 'info', f'{candidate.name}: selected {compatible["name"]} from the distribution')
                    for package_id in changed:
                        send_package_update(package_id)
                    available_id = selected.pk
            except DistributionConversionError as exc:
                log_project(project_id, 'info', f'{candidate.name}: distribution provider needs review: {exc}')
        with lock_project_builds(project_id):
            current_project = Project.objects.get(pk=project_id)
            skipped_now = {canonicalize_name(name) for name in current_project.source_update_skipped}
            if canonicalize_name(candidate.python_name or candidate.name) not in skipped_now:
                Package.objects.filter(pk=candidate.pk, distribution_auto_select_pending=True).update(
                    distribution_auto_select_pending=False,
                )
    if available_id is not None:
        trigger_waiting_builds(available_id)
    send_project_update(project_id)
    return len(packages)


@shared_task
def refresh_all_distribution_availability_task():
    for project_id in Project.objects.values_list('pk', flat=True).iterator():
        refresh_distribution_availability_task.delay(project_id)


@shared_task
def refresh_stale_distribution_availability_task():
    """Refresh the projects where stale distribution availability keeps packages waiting."""
    from django.core.cache import cache
    from backend.apps.packages.distribution_conversion import snapshot_stale
    from backend.apps.packages.models import Package

    blocking = (Package.objects
                .filter(build_status='not_required', dependents__package__build_status__in=(
                    'waiting_for_deps', 'dep_build_pending', 'missing_packages'))
                .exclude(distribution_selection={})
                .select_related('project').prefetch_related('dependents').distinct())
    stale = set()
    for package in blocking:
        if package.project_id not in stale and snapshot_stale(package):
            stale.add(package.project_id)
    for project_id in stale:
        # A refresh that keeps failing leaves the project stale; do not repeat it on every run.
        if cache.add(f'distribution-stale-refresh:{project_id}', True, timeout=900):
            refresh_distribution_availability_task.delay(project_id)
    return sorted(stale)



@shared_task(bind=True, max_retries=3)
def clone_project_task(self, project_id: int, sync: bool = False, resume_stuck: bool = False):
    """
    Clone or update a Git repository for a project
    
    Args:
        project_id: ID of the project to clone
        sync: Periodic auto-sync. Skips re-analysis when the commit is unchanged
            and never regenerates existing spec files.
    """
    try:
        from backend.apps.packages.version_invalidation import lock_project_builds
        from datetime import timedelta
        with lock_project_builds(project_id):
            project = Project.objects.get(id=project_id)
            can_resume = (
                resume_stuck and project.status == 'cloning'
                and project.updated_at < timezone.now() - timedelta(minutes=30)
            )
            if project.status in ('cloning', 'analyzing') and not can_resume:
                logger.info("Project %s is already being updated; skipping clone", project_id)
                return
            previous_commit = project.git_commit
            project.status = 'cloning'
            project.save(update_fields=['status', 'updated_at'])
        
        log_project(project_id, 'info', f"Starting clone of repository: {project.git_url}")
        
        # Initialize Git manager
        git_manager = GitManager(settings.REQPM['GIT_CACHE_DIR'])
        
        # Clone or update repository
        log_project(project_id, 'info', f"Cloning branch '{project.git_branch}'...")
        success, repo_path, error = git_manager.clone_or_update(
            url=project.git_url,
            branch=project.git_branch,
            tag=project.git_tag,
            credential=project.access_credential(),
            cache_name=project_cache_name(project.pk, project.git_url),
        )
        
        if not success:
            project.status = 'failed'
            project.status_message = f"Git clone failed: {error}"
            project.save(update_fields=['status', 'status_message', 'updated_at'])
            log_project(project_id, 'error', f"Clone failed: {error}")
            logger.error(f"Failed to clone project {project_id}: {error}")
            return
        
        log_project(project_id, 'info', f"Repository cloned successfully to {repo_path}")
        project.last_pulled_at = timezone.now()
        
        # Get current commit hash
        commit_hash = git_manager.get_commit_hash(repo_path)
        if commit_hash:
            project.git_commit = commit_hash
            log_project(project_id, 'info', f"Current commit: {commit_hash[:8]}")
        
        # Update branches and tags
        log_project(project_id, 'info', "Fetching branches and tags...")
        branches, tags = git_manager.get_branches_and_tags(repo_path)
        
        # Store branches
        for branch_name in branches:
            ProjectBranch.objects.update_or_create(
                project=project,
                name=branch_name,
                defaults={'is_tag': False, 'commit_hash': commit_hash or ''}
            )
        
        # Store tags
        for tag_name in tags:
            ProjectBranch.objects.update_or_create(
                project=project,
                name=tag_name,
                defaults={'is_tag': True, 'commit_hash': ''}
            )
        
        log_project(project_id, 'info', f"Found {len(branches)} branches and {len(tags)} tags")
        
        project.status = 'ready'
        if sync and commit_hash and commit_hash == previous_commit:
            project.save(update_fields=['status', 'git_commit', 'last_pulled_at', 'updated_at'])
            log_project(project_id, 'info', f"Auto-sync: no new commits ({commit_hash[:8]}), nothing to update")
            return

        project.last_build_at = timezone.now()
        project.save(update_fields=['status', 'git_commit', 'last_build_at', 'last_pulled_at', 'updated_at'])
        
        log_project(project_id, 'info', "Clone completed successfully")
        logger.info(f"Successfully cloned project {project_id}")
        
        # Trigger requirements analysis
        log_project(project_id, 'info', "Triggering requirements analysis...")
        analyze_requirements_task.delay(project_id, sync=sync)
    
    except Project.DoesNotExist:
        logger.error(f"Project {project_id} not found")
    except Exception as e:
        project = Project.objects.get(id=project_id)
        project.status = 'failed'
        project.status_message = str(e)
        project.save(update_fields=['status', 'status_message', 'updated_at'])
        log_project(project_id, 'error', f"Clone error: {str(e)}")
        logger.error(f"Error cloning project {project_id}: {e}")
        raise self.retry(exc=e, countdown=60)


@shared_task(bind=True, max_retries=3)
def analyze_requirements_task(self, project_id: int, sync: bool = False):
    """
    Analyze requirements.txt and create package records
    
    Args:
        project_id: ID of the project to analyze
        sync: Called from periodic auto-sync; keep existing spec files.
    """
    import tempfile
    from pathlib import Path
    from backend.apps.packages.git_sources import (
        GitSourceConflict, apply_git_source, apply_requested_extras,
    )
    from backend.core.git_metadata import GitMetadataError
    from backend.core.git_sources import GitSource, GitSourceError, prepare_git_source

    git_temporary = None
    try:
        from backend.apps.packages.version_invalidation import lock_project_builds
        with lock_project_builds(project_id):
            project = Project.objects.get(id=project_id)
            if project.status != 'ready':
                logger.warning(f"Project {project_id} not ready for analysis")
                return
            project.status = 'analyzing'
            project.save(update_fields=['status', 'updated_at'])
        
        log_project(project_id, 'info', "Starting requirements analysis...")
        
        # Initialize Git manager and parser
        git_manager = GitManager(settings.REQPM['GIT_CACHE_DIR'])
        parser = RequirementsParser()
        
        # A project-specific cache prevents repositories with the same basename
        # from changing each other's checkout.
        repo_name = project_cache_name(project.pk, project.git_url)
        repo_path = os.path.join(settings.REQPM['GIT_CACHE_DIR'], repo_name)
        if not os.path.isdir(repo_path):
            success, repo_path, error = git_manager.clone_or_update(
                url=project.git_url, branch=project.git_branch, tag=project.git_tag,
                credential=project.access_credential(), cache_name=repo_name,
            )
            if not success:
                raise RequirementsParseError(f'Could not prepare project checkout: {error}')
            commit_hash = git_manager.get_commit_hash(repo_path)
            if not commit_hash:
                raise RequirementsParseError('Could not determine the project checkout commit.')
            project.git_commit = commit_hash
            project.last_pulled_at = timezone.now()
            project.save(update_fields=['git_commit', 'last_pulled_at'])
        if not project.git_commit:
            raise RequirementsParseError('Project checkout has no recorded commit; sync the project first.')
        
        # Get requirements files to process
        requirements_files = project.requirements_files if project.requirements_files else ['requirements.txt']
        log_project(project_id, 'info', f"Processing {len(requirements_files)} requirements file(s): {', '.join(requirements_files)}")
        
        all_requirements = []
        processed_files = []
        
        # Read and parse each requirements file
        for req_file in requirements_files:
            log_project(project_id, 'info', f"Reading {req_file}...")
            requirements_content = git_manager.read_file(repo_path, req_file, ref=project.git_commit)
            
            if not requirements_content:
                log_project(project_id, 'warning', f"Could not read {req_file}")
                logger.warning(f"Could not read requirements file: {req_file}")
                continue
            
            # Parse requirements
            requirements = parser.parse_string(requirements_content)
            if requirements:
                # Tag requirements with their source file
                for req in requirements:
                    req.source_file = req_file
                all_requirements.extend(requirements)
                processed_files.append(req_file)
                log_project(project_id, 'info', f"Found {len(requirements)} packages in {req_file}")
        
        if not all_requirements:
            project.status = 'failed'
            project.status_message = f"Could not find or read any requirements files: {', '.join(requirements_files)}"
            project.save(update_fields=['status', 'status_message', 'updated_at'])
            log_project(project_id, 'error', f"No valid requirements found in any file")
            logger.error(f"No requirements found for project {project_id}")
            return
        
        log_project(project_id, 'info', f"Total packages found: {len(all_requirements)}")
        logger.info(f"Processed {len(processed_files)} requirements files with {len(all_requirements)} packages")

        skipped_names = {normalize_package_name(name) for name in project.source_update_skipped}
        skipped_count = sum(normalize_package_name(req.name) in skipped_names for req in all_requirements)
        if skipped_count:
            all_requirements = [
                req for req in all_requirements if normalize_package_name(req.name) not in skipped_names
            ]
            log_project(project_id, 'info', f"Preserved {skipped_count} skipped source requirement(s)")

        imported_extras = {}
        direct_requirements = {}
        direct_references = {}
        direct_source_files = {}
        for req in all_requirements:
            name = normalize_package_name(req.name)
            imported_extras.setdefault(name, set()).update(req.extras)
            direct_requirements.setdefault(name, []).append(req.original_line)
            if req.source_url:
                previous = direct_references.setdefault(name, req.source_url)
                direct_source_files[name] = getattr(req, 'source_file', '')
                if previous != req.source_url:
                    raise GitSourceConflict(f'Conflicting direct source URLs for {name}')

        git_snapshots = {}
        if direct_references:
            git_temporary = tempfile.TemporaryDirectory(prefix='reqpm-project-git-')
            from backend.apps.packages.models import Package
            for name, url in direct_references.items():
                existing = Package.objects.filter(project=project, name=name).first()
                if existing and existing.git_requirement == url and existing.git_commit:
                    import hashlib
                    archive = Path(existing.source_path)
                    if not archive.is_file():
                        raise GitSourceConflict(f'{name}: stored Git archive is missing; fetch sources to refresh')
                    with archive.open('rb') as handle:
                        checksum = hashlib.file_digest(handle, 'sha256').hexdigest()
                    if checksum != existing.git_archive_sha256:
                        raise GitSourceConflict(f'{name}: stored Git archive checksum mismatch; fetch sources to refresh')
                    git_snapshots[name] = GitSource(
                        existing.git_commit, archive, f'{name}-{existing.git_commit}', existing.git_metadata,
                    )
                else:
                    git_snapshots[name] = prepare_git_source(url, name, Path(git_temporary.name) / name)
        
        # Create or update package records
        from backend.apps.packages.models import Package
        
        log_project(project_id, 'info', "Creating package records...")
        created_count = 0
        imported_packages = {}
        for req in all_requirements:
            # Normalize package name to prevent duplicates (case-insensitive)
            normalized_name = normalize_package_name(req.name)
            
            package, created = Package.objects.get_or_create(
                project=project,
                name=normalized_name,
                defaults={
                    'python_name': req.name,  # Store original name from requirements
                    'version': req.specs[0][1] if req.specs else '',
                    'package_type': 'dependency',
                    'requirements_file': getattr(req, 'source_file', ''),
                    'is_direct_dependency': True,
                    'distribution_auto_select_pending': True,
                }
            )
            
            # Update existing packages to mark as direct dependency
            if not created:
                package.is_direct_dependency = True
                package.requirements_file = getattr(req, 'source_file', '')
                # Update python_name if not set
                if not package.python_name:
                    package.python_name = req.name
                package.save()
            
            if created:
                created_count += 1
                logger.info(f"Created package: {normalized_name} for project {project_id}")
            imported_packages[normalized_name] = package

        for name, package in imported_packages.items():
            lines = list(dict.fromkeys(direct_requirements[name]))
            if package.direct_requirements != lines:
                package.direct_requirements = lines
                package.save(update_fields=['direct_requirements'])
            extras = sorted(imported_extras[name])
            if name in git_snapshots:
                apply_git_source(package, direct_references[name], git_snapshots[name], extras)
                if package.requirements_file != direct_source_files[name]:
                    package.requirements_file = direct_source_files[name]
                    package.save(update_fields=['requirements_file'])
                log_project(project_id, 'info', f'{name}: using Git commit {package.git_commit}')
            else:
                if package.git_requirement:
                    raise GitSourceConflict(
                        f'{name} was previously imported from Git; changing its source requires explicit handling'
                    )
                if extras or package.requested_extras:
                    apply_requested_extras(package, extras)
        
        project.status = 'ready'
        project.status_message = ''
        project.save(update_fields=['status', 'status_message', 'updated_at'])
        
        log_project(project_id, 'info', f"Analysis complete: {created_count} new packages, {len(all_requirements) - created_count} existing")
        logger.info(f"Analyzed requirements for project {project_id}: {created_count} packages created")

        if created_count > 0:
            from backend.apps.packages.tasks import refresh_missing_packages_state_task
            refresh_missing_packages_state_task.delay(project_id)
        
        # Trigger spec file generation for all packages
        log_project(project_id, 'info', "Triggering spec file generation...")
        from backend.apps.packages.tasks import generate_all_spec_files_task
        generate_all_spec_files_task.delay(project_id, only_missing=sync, respect_source_skips=True)
        
        # Trigger dependency resolution
        log_project(project_id, 'info', "Triggering dependency resolution...")
        resolve_dependencies_task.delay(project_id)
    
    except Project.DoesNotExist:
        logger.error(f"Project {project_id} not found")
    except (GitSourceConflict, GitSourceError, GitMetadataError, RequirementsParseError) as e:
        project = Project.objects.get(id=project_id)
        project.status = 'failed'
        project.status_message = str(e)
        project.save(update_fields=['status', 'status_message'])
        log_project(project_id, 'error', str(e))
        logger.error('Project %s requirements analysis failed: %s', project_id, e)
    except Exception as e:
        project = Project.objects.get(id=project_id)
        project.status = 'failed'
        project.status_message = str(e)
        project.save(update_fields=['status', 'status_message', 'updated_at'])
        logger.error(f"Error analyzing requirements for project {project_id}: {e}")
        raise self.retry(exc=e, countdown=60)
    finally:
        if git_temporary is not None:
            git_temporary.cleanup()


@shared_task(bind=True, max_retries=3)
def resolve_dependencies_task(
    self, project_id: int, recursive: bool = False, *, schedule_followups: bool = True,
    expected_fingerprint: str | None = None,
):
    """
    Resolve dependencies for all packages in a project.

    Structured in two phases to minimise SQLite write-lock contention:
      Phase 1 – collect all data from PyPI (no DB writes, network I/O only).
      Phase 2 – apply all DB changes inside a single transaction.atomic() block
                 so the write lock is held for milliseconds, not minutes.
    """
    try:
        from django.db import transaction
        from django.db.models import Count
        from packaging.requirements import InvalidRequirement, Requirement
        from packaging.version import InvalidVersion, Version
        from backend.apps.packages.models import Package, PackageDependency
        from backend.apps.packages.tasks import _extract_extras_from_pypi_info
        from backend.core.pypi_client import PyPIClient
        from backend.core.requirement_markers import project_marker_target, requirement_applies_to_project

        project = Project.objects.get(id=project_id)
        if not schedule_followups and (not recursive or expected_fingerprint is None):
            raise ValueError('Synchronous reviewed resolution requires a project fingerprint.')
        if project.source_update_graph_pending:
            if not schedule_followups:
                raise ValueError('Pending source transitions require scheduled dependency resolution.')
            from backend.apps.projects.source_update import source_review_fingerprint

            recursive = True
            if expected_fingerprint is None:
                expected_fingerprint = source_review_fingerprint(project)
        marker_target = project_marker_target(project)
        skipped_at_start = {normalize_package_name(name) for name in project.source_update_skipped}

        log_project(project_id, 'info', "Starting dependency resolution...")

        pypi_client = PyPIClient()
        resolver = DependencyResolver()

        packages = list(Package.objects.filter(project=project).exclude_releases().prefetch_related('extras'))

        # ------------------------------------------------------------------
        # Phase 1: collect PyPI data — no DB writes, all network I/O here.
        # pkg_resolved[package]: list of (dep_name, dep_version) tuples
        # ------------------------------------------------------------------
        pkg_resolved: dict = {}
        packages_by_name = {normalize_package_name(pkg.name): pkg for pkg in packages}
        if recursive:
            for package in packages:
                name = normalize_package_name(package.python_name or package.name)
                previous = packages_by_name.get(name)
                if previous and previous.pk != package.pk:
                    raise ValueError(f'{name}: multiple packages have the same normalized name')
                packages_by_name[name] = package
        unresolved_constraints = {}
        for package in packages:
            if normalize_package_name(package.python_name or package.name) in skipped_at_start:
                continue
            if package.git_requirement:
                if not package.git_commit or not package.git_metadata:
                    if recursive:
                        raise ValueError(f'{package.name}: Git source metadata not prepared')
                    log_project(project_id, 'error', f'{package.name}: Git source metadata not prepared')
                    continue
                dep_requirements = list(package.git_metadata['dependencies'])
            else:
                pkg_info = pypi_client.get_package_info(
                    package.python_name or package.name,
                    package.version or None,
                )
                if not pkg_info:
                    if recursive:
                        raise ValueError(f'{package.name}: package metadata is unavailable')
                    continue
                if recursive and package.version:
                    try:
                        matches_version = Version(pkg_info.version) == Version(package.version)
                    except (AttributeError, InvalidVersion, TypeError) as exc:
                        raise ValueError(f'{package.name}: invalid package metadata version') from exc
                    if not matches_version:
                        raise ValueError(f'{package.name}: package metadata does not match version {package.version}')
                dep_requirements = list(pkg_info.runtime_dependencies)
                pypi_extras = _extract_extras_from_pypi_info({'requires_dist': pkg_info.requires_dist})
            enabled_extras = [e for e in package.extras.all() if e.enabled]
            for extra in enabled_extras:
                if package.git_requirement:
                    dep_requirements.extend(package.git_metadata['extras'].get(
                        normalize_package_name(extra.name), [],
                    ))
                else:
                    for name, requirements in pypi_extras.items():
                        if normalize_package_name(name) == normalize_package_name(extra.name):
                            dep_requirements.extend(requirements)

            if enabled_extras:
                extra_names = [e.name for e in enabled_extras]
                log_project(project_id, 'debug',
                            f"{package.name}: including deps from extras: {extra_names}")

            seen: set = set()
            seen_requirements = {}
            dep_list: list = []
            for dep_req in dep_requirements:
                try:
                    requirement = Requirement(dep_req)
                except InvalidRequirement:
                    if recursive:
                        raise ValueError(f'{package.name}: invalid dependency requirement {dep_req}')
                    requirement = None
                if requirement and not requirement_applies_to_project(requirement, project):
                    continue
                dep_name = pypi_client._parse_package_name(dep_req)
                if recursive and dep_name:
                    normalized = normalize_package_name(dep_name)
                    if normalized in seen_requirements and seen_requirements[normalized] != dep_req:
                        raise ValueError(f'{package.name}: multiple requirements for {dep_name} need review')
                    seen_requirements[normalized] = dep_req
                if not dep_name or dep_name in seen:
                    continue
                seen.add(dep_name)
                existing = packages_by_name.get(normalize_package_name(dep_name))
                try:
                    dependency_url = Requirement(dep_req).url
                except InvalidRequirement:
                    dependency_url = None
                if dependency_url and (not existing or existing.git_requirement != dependency_url):
                    raise ValueError(
                        f'{package.name}: direct dependency {dep_name} must be imported from its declared source first'
                    )
                normalized_dep_name = normalize_package_name(dep_name)
                if recursive and not existing and normalized_dep_name in skipped_at_start:
                    raise ValueError(f'{dep_name}: accept this skipped dependency before resolving')
                if recursive and existing and requirement and not dependency_url and not package.distribution_selection:
                    effective = [dep_req]
                    provider = existing.distribution_selection
                    if provider:
                        from backend.apps.packages.distribution import effective_distribution_requirements

                        effective = effective_distribution_requirements(
                            existing, [(package.pk, dep_req)], {}, {package.pk: package},
                        )
                    version = (
                        provider.get('provider', {}).get('version') if provider else
                        existing.git_python_version or existing.version
                    )
                    if not version and (provider or existing.git_requirement or normalized_dep_name in skipped_at_start):
                        raise ValueError(f'{package.name}: cannot verify {dep_name} version')
                    if version:
                        try:
                            compatible = all(
                                Requirement(raw).specifier.contains(Version(version), prereleases=True)
                                for raw in effective
                            )
                        except (InvalidRequirement, InvalidVersion, TypeError) as exc:
                            raise ValueError(f'{package.name}: cannot verify {dep_name} version') from exc
                        if not compatible:
                            raise ValueError(
                                f'{package.name}: {dep_req} is incompatible with {dep_name} {version}'
                            )
                if existing and (existing.version or existing.git_requirement):
                    dep_version = existing.version or None
                else:
                    dep_info = pypi_client.get_package_info(dep_name)
                    dep_version = dep_info.version if dep_info else None
                    if recursive and not dep_version:
                        raise ValueError(f'{package.name}: cannot resolve dependency {dep_name}')
                if recursive and not dependency_url and (
                    not existing or (not existing.version and normalized_dep_name not in skipped_at_start)
                ):
                    if not requirement:
                        raise ValueError(f'{package.name}: invalid dependency requirement {dep_req}')
                    unresolved_constraints.setdefault(normalized_dep_name, []).append(dep_req)
                dep_list.append((dep_name, dep_version, dep_req))

            pkg_resolved[package] = dep_list

        if unresolved_constraints:
            from backend.apps.projects.source_update import _choose_version

            resolved_versions = {
                name: _choose_version(name, requirements, '', pypi_client)
                for name, requirements in unresolved_constraints.items()
            }
            pkg_resolved = {
                package: [
                    (name, resolved_versions.get(normalize_package_name(name), version), requirement)
                    for name, version, requirement in dependencies
                ]
                for package, dependencies in pkg_resolved.items()
            }

        # ------------------------------------------------------------------
        # Phase 2: all DB mutations in one atomic block.
        # SQLite holds a write lock only for this section, not during PyPI I/O.
        # ------------------------------------------------------------------
        new_packages: list = []
        dependency_tree: dict = {}

        from backend.apps.packages.version_invalidation import lock_project_builds
        with lock_project_builds(project_id):
            current_project = Project.objects.get(pk=project_id)
            if expected_fingerprint is not None:
                from backend.apps.projects.source_update import source_review_fingerprint

                if source_review_fingerprint(current_project) != expected_fingerprint:
                    raise ValueError('The project changed during reviewed dependency resolution; start a new review.')
            if project_marker_target(current_project) != marker_target:
                raise ValueError('Project build target changed during dependency resolution; retry.')
            skipped_names = {normalize_package_name(name) for name in current_project.source_update_skipped}
            if skipped_names != skipped_at_start:
                raise ValueError('Skipped source decisions changed during dependency resolution; retry.')
            existing_names = {
                normalize_package_name(python_name or name)
                for name, python_name in Package.objects.filter(project=project).exclude_releases().values_list(
                    'name', 'python_name',
                )
            }
            missing_skipped = {
                normalize_package_name(dep_name) for dep_list in pkg_resolved.values()
                for dep_name, _version, _requirement in dep_list
                if normalize_package_name(dep_name) in skipped_names
                and normalize_package_name(dep_name) not in existing_names
            }
            if missing_skipped:
                raise ValueError(
                    'Dependencies were skipped in source review; accept them before resolving: '
                    + ', '.join(sorted(missing_skipped))
                )
            skipped_package_names = {
                normalize_package_name(package.name) for package in packages
                if normalize_package_name(package.python_name or package.name) in skipped_names
            }
            # Rebuild only resolver-managed runtime links.
            # Keep build links discovered from failed RPM builds (auto_add_missing_dependencies),
            # otherwise they disappear on every dependency-resolution run.
            PackageDependency.objects.filter(
                package_id__in=[package.pk for package in pkg_resolved],
                dependency_type=PackageDependency.DependencyType.RUNTIME,
            ).delete()

            for package, dep_list in pkg_resolved.items():
                dep_names = []
                for dep_name, dep_version, dep_req in dep_list:
                    # Normalize package name to prevent duplicates (case-insensitive)
                    normalized_dep_name = normalize_package_name(dep_name)
                    dep_names.append(normalized_dep_name)

                    existing = packages_by_name.get(normalized_dep_name) if recursive else None
                    if existing:
                        dep_package, created = existing, False
                    else:
                        dep_package, created = Package.objects.get_or_create(
                            project=project,
                            name=normalized_dep_name,
                            defaults={
                                'python_name': dep_name,  # Store original name from PyPI
                                'version': dep_version or '',
                                'package_type': 'dependency',
                                'is_direct_dependency': False,
                                'distribution_auto_select_pending': True,
                            }
                        )
                    if created:
                        new_packages.append(dep_package.id)

                    # Update python_name if not set
                    if not dep_package.python_name and normalized_dep_name not in skipped_names:
                        dep_package.python_name = dep_name
                        dep_package.save(update_fields=['python_name'])
                    
                    if not dep_package.version and dep_version and normalized_dep_name not in skipped_names:
                        dep_package.version = dep_version
                        dep_package.save(update_fields=['version'])

                    dep_rel, _ = PackageDependency.objects.get_or_create(
                        package=package,
                        depends_on=dep_package,
                        defaults={
                            'dependency_type': 'runtime',
                            'version_constraint': (dep_req or '')[:255],
                        },
                    )

                    # Keep a compact copy of the original requirement string
                    # so extras markers (e.g. pyjwt[crypto]) are available for
                    # downstream dependency-blocking logic.
                    normalized_req = (dep_req or '')[:255]
                    if normalized_req and dep_rel.version_constraint != normalized_req:
                        dep_rel.version_constraint = normalized_req
                        dep_rel.save(update_fields=['version_constraint'])

                dependency_tree[package.name] = dep_names

            # Keep orphaned packages for review rather than silently deleting them.
            orphaned = Package.objects.filter(
                project=project,
                is_direct_dependency=False,
            ).exclude_releases().annotate(
                parent_count=Count('dependents'),
            ).filter(parent_count=0)
            orphaned_count = orphaned.count()
            if orphaned_count:
                log_project(project_id, 'info',
                            f"Found {orphaned_count} orphaned transitive package(s) for review")

            # Assign build order.
            for package in packages:
                if normalize_package_name(package.python_name or package.name) in skipped_names:
                    dependency_tree[package.name] = list(package.dependencies.filter(
                        dependency_type=PackageDependency.DependencyType.RUNTIME,
                    ).values_list('depends_on__name', flat=True))
            build_levels = resolver.calculate_build_order(dependency_tree)
            for level_index, level_packages in enumerate(build_levels):
                for pkg_name in level_packages:
                    if normalize_package_name(pkg_name) in skipped_package_names:
                        continue
                    Package.objects.filter(
                        project=project,
                        name=pkg_name,
                    ).update(build_order=level_index)
            pending_specs = []
            if current_project.source_update_graph_pending and recursive and not new_packages and schedule_followups:
                from django.core.cache import cache
                from backend.apps.projects.source_update import source_review_apply_lock_key

                if cache.get(source_review_apply_lock_key(project_id)):
                    raise ValueError('Source update is still applying; retry dependency resolution.')
                current_project.source_update_graph_pending = False
                current_project.save(update_fields=['source_update_graph_pending'])
                pending_specs = list(Package.objects.filter(
                    project=current_project, source_update_spec_pending=True,
                ).exclude_releases().values_list('pk', flat=True))
            resolved_fingerprint = (
                source_review_fingerprint(current_project) if expected_fingerprint is not None else None
            )

        # Generate specs for newly created transitive dependencies (outside
        # the transaction so spec-gen tasks aren't delayed by the lock).
        if not schedule_followups:
            return {'new_package_ids': new_packages, 'fingerprint': resolved_fingerprint}
        if pending_specs:
            send_project_update(project_id)
            from backend.apps.packages.tasks import generate_spec_file_task

            for package_id in pending_specs:
                generate_spec_file_task.delay(
                    package_id, force=True, auto_fetch=False, respect_source_skips=True,
                )
        if new_packages:
            log_project(project_id, 'info',
                        f"Generating specs for {len(new_packages)} new transitive dependencies")
            from backend.apps.packages.tasks import generate_spec_file_task
            for pkg_id in new_packages:
                generate_spec_file_task.delay(pkg_id, force=True, respect_source_skips=True)

            from backend.apps.packages.tasks import refresh_missing_packages_state_task
            refresh_missing_packages_state_task.delay(project_id)

        if recursive and new_packages:
            log_project(project_id, 'info', f"Resolving dependencies of {len(new_packages)} newly discovered package(s)")
            transaction.on_commit(lambda: resolve_dependencies_task.delay(project_id, recursive=True))
        else:
            log_project(project_id, 'info', f"Dependency resolution complete: {len(build_levels)} build levels, {len(new_packages)} new packages")
            transaction.on_commit(lambda: scan_unused_dependencies_task.delay(project_id))
            transaction.on_commit(lambda: refresh_distribution_availability_task.delay(project_id))
        logger.info(f"Resolved dependencies for project {project_id}: {len(build_levels)} build levels")
    
    except Exception as e:
        log_project(project_id, 'error', f"Dependency resolution failed: {str(e)}")
        logger.error(f"Error resolving dependencies for project {project_id}: {e}")
        if not schedule_followups:
            raise
        raise self.retry(exc=e, countdown=60)



@shared_task
def sync_all_projects_task():
    """
    Periodically sync idle projects with their Git repositories.

    Honours the "Auto-sync projects" system setting and its sync interval.
    """
    from django.core.cache import cache
    from backend.apps.core.models import SystemSettings

    system_settings = SystemSettings.load()
    if not system_settings.auto_sync_projects:
        return 0

    interval_seconds = max(1, int(system_settings.sync_interval_hours or 6)) * 3600
    projects = Project.objects.filter(
        status__in=['ready', 'completed', 'failed'],
    ).exclude(git_url='')

    triggered = 0
    for project in projects:
        # Small slack so an hourly beat does not drift a full hour past the interval.
        if not cache.add(f'project-auto-sync:{project.id}', True, timeout=interval_seconds - 60):
            continue
        clone_project_task.delay(project.id, sync=True)
        triggered += 1

    if triggered:
        logger.info(f"Triggered auto-sync for {triggered} project(s)")
    return triggered


@shared_task
def cleanup_old_repos_task(days: int = 7):
    """
    Clean up old cached repositories
    
    Args:
        days: Remove repositories older than this many days
    """
    from datetime import timedelta
    
    cutoff_date = timezone.now() - timedelta(days=days)
    old_projects = Project.objects.filter(
        updated_at__lt=cutoff_date,
        status__in=['failed', 'completed']
    )
    
    git_manager = GitManager(settings.REQPM['GIT_CACHE_DIR'])
    
    for project in old_projects:
        repo_name = project_cache_name(project.pk, project.git_url)
        git_manager.cleanup_cache(repo_name)
        logger.info(f"Cleaned up repository for project {project.id}")
    
    logger.info(f"Cleaned up {old_projects.count()} old repositories")


@shared_task
def resume_stuck_projects_task():
    """
    Resume projects that are stuck in pending or processing states.
    This is typically called on startup or periodically to handle cases
    where Celery was restarted while processing projects.
    """
    from datetime import timedelta
    
    # Find projects that have been in pending state for more than 5 minutes
    stuck_pending = Project.objects.filter(
        status='pending',
        created_at__lt=timezone.now() - timedelta(minutes=5)
    )
    
    for project in stuck_pending:
        logger.info(f"Resuming stuck pending project {project.id}: {project.name}")
        clone_project_task.delay(project.id)
    
    # Find projects stuck in cloning state for more than 30 minutes
    stuck_cloning = Project.objects.filter(
        status='cloning',
        updated_at__lt=timezone.now() - timedelta(minutes=30)
    )
    
    for project in stuck_cloning:
        logger.warning(f"Resuming stuck cloning project {project.id}: {project.name}")
        clone_project_task.delay(project.id, resume_stuck=True)
    
    # Find projects stuck in analyzing state for more than 15 minutes
    stuck_analyzing = Project.objects.filter(
        status='analyzing',
        updated_at__lt=timezone.now() - timedelta(minutes=15)
    )
    
    for project in stuck_analyzing:
        logger.warning(f"Resuming stuck analyzing project {project.id}: {project.name}")
        analyze_requirements_task.delay(project.id)
    
    total_resumed = stuck_pending.count() + stuck_cloning.count() + stuck_analyzing.count()
    if total_resumed > 0:
        logger.info(f"Resumed {total_resumed} stuck projects")
    
    return total_resumed

