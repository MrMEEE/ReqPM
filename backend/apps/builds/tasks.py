"""
Celery tasks for build operations
"""
from celery import shared_task
from django.conf import settings
from django.core.cache import cache
from django.utils import timezone
from pathlib import Path
import logging

from backend.plugins.builders import get_builder
from backend.plugins.builders.base import BuildResult
from backend.plugins.builders.mock import mock_target
from backend.apps.builds.concurrency import limiter
from backend.apps.builds.websocket_utils import send_build_job_update, send_queue_item_update

logger = logging.getLogger(__name__)


CLEANUP_STATUS_CACHE_KEY = 'reqpm:cleanup_status:v1'


def _record_cleanup_status(task_name: str, payload: dict) -> dict:
    """Persist latest cleanup task status for API/UI visibility."""
    snapshot = cache.get(CLEANUP_STATUS_CACHE_KEY, {})
    now = timezone.now().isoformat()
    snapshot[task_name] = {
        **(payload or {}),
        'task_name': task_name,
        'recorded_at': now,
    }
    snapshot['updated_at'] = now
    cache.set(CLEANUP_STATUS_CACHE_KEY, snapshot, timeout=None)
    return snapshot[task_name]


def get_cleanup_status_snapshot() -> dict:
    """Return latest cleanup status snapshot for API endpoints."""
    return cache.get(CLEANUP_STATUS_CACHE_KEY, {}) or {}


def _scrub_stale_unique_mock_roots(cutoff_ts: float) -> dict:
    """
    Scrub stale unique mock roots (build/bootstrap) under /var/lib/mock.

    Returns counters to report cleanup effectiveness.
    """
    import os
    import re
    import subprocess

    mock_root = Path('/var/lib/mock')
    unique_pat = re.compile(r'^(?P<target>.+?)-(?:bootstrap-)?(?P<unique>(pkg\d+|build\d+))$')

    scrubbed_mock_roots = 0
    failed_mock_scrubs = 0
    seen = set()

    if not mock_root.exists() or not mock_root.is_dir():
        return {
            'scrubbed_mock_roots': 0,
            'failed_mock_scrubs': 0,
            'eligible_unique_roots': 0,
        }

    eligible = 0
    for child in mock_root.iterdir():
        if not child.is_dir():
            continue
        m = unique_pat.match(child.name)
        if not m:
            continue
        try:
            mtime = child.stat().st_mtime
        except Exception:
            continue
        if mtime >= cutoff_ts:
            continue

        key = (m.group('target'), m.group('unique'))
        if key in seen:
            continue
        seen.add(key)
        eligible += 1

        target, unique_ext = key
        if os.geteuid() != 0:
            cmd = ['sudo', '-n', 'mock']
        else:
            cmd = ['mock']
        cmd += ['-r', target, '--uniqueext', unique_ext, '--scrub=all']

        try:
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=600,
            )
            if result.returncode == 0:
                scrubbed_mock_roots += 1
            else:
                failed_mock_scrubs += 1
                logger.warning(
                    "mock scrub failed for target=%s uniqueext=%s: %s",
                    target,
                    unique_ext,
                    (result.stderr or result.stdout or '').strip(),
                )
        except Exception as e:
            failed_mock_scrubs += 1
            logger.warning(
                "mock scrub exception for target=%s uniqueext=%s: %s",
                target,
                unique_ext,
                e,
            )

    return {
        'scrubbed_mock_roots': scrubbed_mock_roots,
        'failed_mock_scrubs': failed_mock_scrubs,
        'eligible_unique_roots': eligible,
    }


@shared_task(
    bind=True, max_retries=3,
    soft_time_limit=settings.BUILD_TASK_SOFT_TIME_LIMIT,
    time_limit=settings.BUILD_TASK_TIME_LIMIT,
)
def build_package_task(self, build_queue_id: int):
    """
    Build a single package
    
    Args:
        build_queue_id: ID of the BuildQueue entry
    """
    try:
        from backend.apps.builds.models import BuildQueue, BuildJob
        from backend.apps.packages.models import PackageBuild, SpecFileRevision
        
        queue_item = BuildQueue.objects.get(id=build_queue_id)
        
        # Acquire build slot with concurrency limiting
        try:
            with limiter.acquire(f"build_{build_queue_id}", timeout=300):  # Wait up to 5 min for slot
                from backend.apps.packages.version_invalidation import lock_project_builds
                with lock_project_builds(queue_item.package.project_id):
                    queue_item.refresh_from_db()
                    from django.core.cache import cache
                    from backend.apps.projects.source_update import source_review_apply_lock_key
                    if cache.get(source_review_apply_lock_key(queue_item.package.project_id)):
                        logger.info('Deferring queued build %s while a source update is applying.', build_queue_id)
                        build_package_task.apply_async(args=[build_queue_id], countdown=30)
                        return
                    from backend.apps.projects.cleanup_review import package_cleanup_pending
                    if package_cleanup_pending(queue_item.package):
                        logger.info("Ignoring queued build pending package removal: %s", build_queue_id)
                        build_package_task.apply_async(args=[build_queue_id], countdown=30)
                        return
                    if queue_item.status not in ('pending', 'queued'):
                        logger.info("Ignoring obsolete queued build %s (status=%s)", build_queue_id, queue_item.status)
                        return
                    package = queue_item.package
                    package.refresh_from_db()
                    if package.project.source_update_graph_pending:
                        logger.info('Deferring queued build %s until source dependency resolution.', build_queue_id)
                        build_package_task.apply_async(args=[build_queue_id], countdown=30)
                        return
                    if package.source_update_spec_pending:
                        from django.db import transaction
                        queue_item.status = 'failed'
                        queue_item.error_message = 'Source update requires a new spec before building.'
                        queue_item.save(update_fields=['status', 'error_message'])
                        send_queue_item_update(queue_item.id)
                        send_build_job_update(queue_item.build_job_id)
                        transaction.on_commit(lambda: check_build_job_completion.delay(queue_item.build_job_id))
                        return
                    if package.distribution_selection:
                        from django.db import transaction
                        queue_item.status = 'failed'
                        queue_item.error_message = 'Package is provided by the distribution; create a new build job.'
                        queue_item.save(update_fields=['status', 'error_message'])
                        send_queue_item_update(queue_item.id)
                        send_build_job_update(queue_item.build_job_id)
                        transaction.on_commit(lambda: check_build_job_completion.delay(queue_item.build_job_id))
                        return
                    from backend.apps.packages.distribution_conversion import dependency_satisfied
                    unavailable = [
                        relation.depends_on.name
                        for relation in package.dependencies.select_related('depends_on__project')
                        if relation.depends_on.distribution_selection and not dependency_satisfied(relation.depends_on)
                    ]
                    if unavailable:
                        from django.db import transaction
                        queue_item.status = 'failed'
                        queue_item.error_message = 'Distribution providers require review: ' + ', '.join(unavailable)
                        queue_item.save(update_fields=['status', 'error_message'])
                        send_queue_item_update(queue_item.id)
                        send_build_job_update(queue_item.build_job_id)
                        transaction.on_commit(lambda: check_build_job_completion.delay(queue_item.build_job_id))
                        return
                    if (package.git_requirement or queue_item.git_commit) and (
                        not package.git_requirement or not queue_item.git_commit
                        or queue_item.git_commit != package.git_commit
                        or queue_item.git_archive_sha256 != package.git_archive_sha256
                    ):
                        queue_item.status = 'failed'
                        queue_item.error_message = 'Git source changed after this build was queued; start a new build job.'
                        queue_item.save(update_fields=['status', 'error_message'])
                        send_queue_item_update(queue_item.id)
                        send_build_job_update(queue_item.build_job_id)
                        return
                    queue_item.status = 'building'
                    queue_item.started_at = timezone.now()
                    queue_item.build_log = ''
                    queue_item.error_message = ''
                    queue_item.analyzed_errors = []
                    queue_item.save()
                    if package.git_requirement:
                        from backend.apps.packages.models import GitBuildSource
                        GitBuildSource.objects.create(
                            package=package, requirement=package.git_requirement,
                            commit=queue_item.git_commit, archive_sha256=queue_item.git_archive_sha256,
                            python_version=package.git_python_version, started_at=queue_item.started_at,
                        )
                send_queue_item_update(queue_item.id)
                send_build_job_update(queue_item.build_job_id)
                
                package = queue_item.package
                build_job = queue_item.build_job
                rhel_version = queue_item.rhel_version
                
                # Get builder
                builder = get_builder('mock')
                
                if not builder or not builder.is_available():
                    queue_item.status = 'failed'
                    queue_item.error_message = (
                        "Mock builder is not available. "
                        "Mock is required for building RPM packages. "
                        "Please install Mock: sudo dnf install mock && sudo usermod -a -G mock $USER\n"
                        "See docs/MOCK_SETUP.md for complete setup instructions."
                    )
                    queue_item.save()
                    send_queue_item_update(queue_item.id)
                    send_build_job_update(queue_item.build_job_id)
                    logger.error(f"Mock builder not available for build {build_queue_id}")
                    return
                
                # Get spec file
                spec_revision = SpecFileRevision.objects.filter(
                    package=package
                ).order_by('-created_at').first()
                
                if not spec_revision:
                    queue_item.status = 'failed'
                    queue_item.error_message = "No spec file found"
                    queue_item.save()
                    send_queue_item_update(queue_item.id)
                    send_build_job_update(queue_item.build_job_id)
                    logger.error(f"No spec file for package {package.id}")
                    return

                if package.git_requirement:
                    from backend.core.git_spec import validate_git_source_spec
                    validate_git_source_spec(spec_revision.content, package.name, queue_item.git_commit)
                from backend.apps.packages.tasks import _ensure_dependency_spec_rules
                spec_revision = _ensure_dependency_spec_rules(package, spec_revision, rhel_version)
                
                # Prepare build directory
                build_dir = Path(settings.REQPM['BUILD_DIR']) / str(build_job.id) / package.name
                build_dir.mkdir(parents=True, exist_ok=True)
                
                # Write spec file
                spec_file = build_dir / f"{package.name}.spec"
                spec_file.write_text(spec_revision.content)
                
                # Copy sources from project source directory to build directory
                # NOTE: Sources must already be fetched at project level before build starts.
                # Build validation ensures all packages have sources before allowing build creation.
                import shutil
                sources_dir = package.source_directory
                
                if not sources_dir.exists():
                    queue_item.status = 'failed'
                    queue_item.error_message = f"Source directory not found: {sources_dir}. Sources must be fetched at project level before building."
                    queue_item.save()
                    send_queue_item_update(queue_item.id)
                    send_build_job_update(queue_item.build_job_id)
                    
                    # Log to package logs
                    from backend.apps.packages.tasks import log_package
                    log_package(package.id, 'error', f"Build failed for RHEL {rhel_version}: Sources not found")
                    
                    logger.error(f"Sources not found for {package.name} at {sources_dir}")
                    return
                
                # Copy all source files to build directory
                logger.info(f"Copying sources for {package.name} from {sources_dir} to {build_dir}")
                try:
                    if package.git_requirement:
                        import hashlib
                        source = Path(package.source_path)
                        with source.open('rb') as handle:
                            checksum = hashlib.file_digest(handle, 'sha256').hexdigest()
                        if checksum != queue_item.git_archive_sha256:
                            raise ValueError(f'Git source archive checksum mismatch for {queue_item.git_commit}')
                        source_files = [source]
                    else:
                        source_files = sources_dir.glob('*')
                    for source_file in source_files:
                        if source_file.is_file():
                            shutil.copy2(source_file, build_dir)
                            logger.debug(f"Copied {source_file.name}")
                except Exception as e:
                    queue_item.status = 'failed'
                    queue_item.error_message = f"Failed to copy sources: {str(e)}"
                    queue_item.save()
                    send_queue_item_update(queue_item.id)
                    send_build_job_update(queue_item.build_job_id)
                    
                    # Log to package logs
                    from backend.apps.packages.tasks import log_package
                    log_package(package.id, 'error', f"Build failed for RHEL {rhel_version}: Failed to copy sources")
                    
                    logger.error(f"Failed to copy sources for {package.name}: {e}")
                    return
                
                # Auto-derive mock config from RHEL version
                target = mock_target(rhel_version, package.project.enable_epel)
                
                logger.info(f"Building {package.name} with Mock config: {target}")
                
                # Validate target
                if not builder.validate_target(target):
                    queue_item.status = 'failed'
                    queue_item.error_message = f"Invalid build target: {target}"
                    queue_item.save()
                    logger.error(f"Invalid target {target} for build {build_queue_id}")
                    return
                
                # Build SRPM first
                logger.info(f"Building SRPM for {package.name}")
                srpm_result = builder.build_srpm(
                    spec_file=str(spec_file),
                    sources_dir=str(build_dir),
                    output_dir=str(build_dir / 'SRPMS'),
                    target=target
                )
                
                if not srpm_result.success:
                    queue_item.status = 'failed'
                    queue_item.error_message = f"SRPM build failed: {srpm_result.error_message}"
                    queue_item.build_log = srpm_result.log_output
                    queue_item.analyze_build_log()
                    queue_item.save()
                    send_queue_item_update(queue_item.id)
                    send_build_job_update(queue_item.build_job_id)
                    
                    # Log to package logs
                    from backend.apps.packages.tasks import log_package
                    log_package(package.id, 'error', f"Build failed for RHEL {rhel_version}: SRPM build failed")
                    
                    logger.error(f"SRPM build failed for {package.name}: {srpm_result.error_message}")
                    return
                
                # Build RPM
                logger.info(f"Building RPM for {package.name}")
                arch = 'x86_64'
                rpm_result = builder.build_rpm(
                    srpm_path=srpm_result.srpm_path,
                    output_dir=str(build_dir / 'RPMS'),
                    target=target,
                    arch=arch,
                    unique_ext=f"build{build_queue_id}",
                    external_repositories=package.project.build_repositories,
                    package_id=package.pk,
                )
                
                if not rpm_result.success:
                    queue_item.status = 'failed'
                    queue_item.error_message = f"RPM build failed: {rpm_result.error_message}"
                    queue_item.build_log = rpm_result.log_output
                    queue_item.analyze_build_log()
                    queue_item.save()
                    send_queue_item_update(queue_item.id)
                    send_build_job_update(queue_item.build_job_id)
                    
                    # Log to package logs
                    from backend.apps.packages.tasks import log_package
                    log_package(package.id, 'error', f"Build failed for RHEL {rhel_version}: RPM build failed")
                    
                    logger.error(f"RPM build failed for {package.name}: {rpm_result.error_message}")
                    return
                
                from backend.apps.packages.artifact_paths import retain_rpm_results
                srpm_result.srpm_path, rpm_result.rpm_paths = retain_rpm_results(
                    srpm_result.srpm_path, rpm_result.rpm_paths,
                )

                # Create or update PackageBuild record
                rpm_file = rpm_result.rpm_paths[0] if rpm_result.rpm_paths else None
                from backend.apps.packages.rpm_metadata import update_rpm_metadata
                from backend.apps.packages.tasks import log_package
                update_rpm_metadata(package, rpm_result.rpm_paths)
                package.save(update_fields=['rpm_metadata', 'rpm_metadata_error'])
                if package.rpm_metadata_error:
                    log_package(package.id, 'error', package.rpm_metadata_error)
                
                # Determine mock config from target
                mock_config = target
                
                package_build, created = PackageBuild.objects.update_or_create(
                    package=package,
                    rhel_version=rhel_version,
                    architecture=arch,
                    defaults={
                        'mock_config': mock_config,
                        'srpm_path': srpm_result.srpm_path,
                        'rpm_paths': rpm_result.rpm_paths if rpm_result.rpm_paths else [],
                        'build_log': rpm_result.log_output,
                        'status': 'completed',
                        'completed_at': timezone.now()
                    }
                )
                
                # Update queue item
                queue_item.status = 'completed'
                queue_item.completed_at = timezone.now()
                queue_item.build_log = rpm_result.log_output
                queue_item.srpm_path = srpm_result.srpm_path
                queue_item.rpm_path = rpm_file
                queue_item.save()
                send_queue_item_update(queue_item.id)
                send_build_job_update(queue_item.build_job_id)
                
                # Log success to package logs
                from backend.apps.packages.tasks import log_package
                log_package(package.id, 'info', f"Build succeeded for RHEL {rhel_version}")
                
                logger.info(f"Successfully built package {package.name} for {rhel_version}")
                
                # Check if all packages in build job are complete
                check_build_job_completion.delay(build_job.id)
        
        except TimeoutError as e:
            # Could not acquire build slot
            from backend.apps.packages.version_invalidation import lock_project_builds
            with lock_project_builds(queue_item.package.project_id):
                queue_item.refresh_from_db()
                queue_item.status = 'failed'
                queue_item.error_message = str(e)
                queue_item.save(update_fields=['status', 'error_message'])
            logger.warning(f"Build {build_queue_id} could not acquire slot: {e}")
            return
    
    except BuildQueue.DoesNotExist:
        logger.info("Ignoring removed queue item %s", build_queue_id)
        return
    except Exception as e:
        from backend.apps.builds.models import BuildQueue
        queue_item = BuildQueue.objects.filter(id=build_queue_id).first()
        if queue_item is None:
            logger.info("Queue item %s was removed before retry", build_queue_id)
            return
        queue_item.status = 'pending' if self.request.retries < self.max_retries else 'failed'
        queue_item.error_message = str(e)
        queue_item.save()
        logger.error(f"Error building package {build_queue_id}: {e}")
        raise self.retry(exc=e, countdown=60)
        queue_item.error_message = str(e)
        queue_item.save()
        logger.error(f"Error building package {build_queue_id}: {e}")
        raise self.retry(exc=e, countdown=60)


@shared_task(bind=True, max_retries=3)
def create_build_job_task(self, project_id: int, rhel_versions: list, triggered_by_id: int = None):
    """
    Create a build job for a project
    
    Args:
        project_id: ID of the project
        rhel_versions: List of RHEL versions to build for
        triggered_by_id: ID of user who triggered the build
    """
    try:
        from backend.apps.builds.models import BuildJob, BuildQueue
        from backend.apps.packages.models import Package
        from backend.apps.projects.models import Project
        from backend.apps.users.models import User
        
        project = Project.objects.get(id=project_id)
        triggered_by = User.objects.get(id=triggered_by_id) if triggered_by_id else None
        
        # Create build job
        build_job = BuildJob.objects.create(
            project=project,
            rhel_versions=rhel_versions,
            triggered_by=triggered_by,
            status='pending'
        )

        from backend.apps.packages.git_sources import refresh_git_source
        from backend.apps.packages.tasks import prepare_discovered_dependency_task
        try:
            for package in Package.objects.filter(project=project).exclude_releases().exclude(git_requirement=''):
                _, new_dependencies = refresh_git_source(package)
                if new_dependencies:
                    for dependency_id in new_dependencies:
                        prepare_discovered_dependency_task.delay(dependency_id, auto_build=False)
                    raise ValueError(
                        f'{package.name}: new dependencies need preparation before this build job can start'
                    )
        except Exception as exc:
            build_job.status = 'failed'
            build_job.status_message = f'Git source preparation failed: {exc}'
            build_job.completed_at = timezone.now()
            build_job.save(update_fields=['status', 'status_message', 'completed_at'])
            logger.exception('Could not prepare Git sources for build job %s', build_job.id)
            send_build_job_update(build_job.id)
            return
        
        from backend.apps.packages.distribution_conversion import dependency_satisfied
        from backend.apps.packages.version_invalidation import lock_project_builds
        with lock_project_builds(project_id):
            project.refresh_from_db()
            if project.source_update_graph_pending:
                build_job.status = 'failed'
                build_job.status_message = 'Source update dependency resolution is still pending; retry the build.'
                build_job.completed_at = timezone.now()
                build_job.save(update_fields=['status', 'status_message', 'completed_at'])
                send_build_job_update(build_job.id)
                return
            packages = list(Package.objects.filter(
                project=project,
            ).exclude_releases().select_related('project').order_by('build_order', 'name'))
            selected = [package for package in packages if package.distribution_selection]
            unavailable = [
                package.name for package in selected
                if not dependency_satisfied(package)
                or any(str(version) != project.rhel_version for version in rhel_versions)
            ]
            if unavailable:
                build_job.status = 'failed'
                build_job.status_message = 'Distribution providers require review for the build targets: ' + ', '.join(unavailable)
                build_job.completed_at = timezone.now()
                build_job.save(update_fields=['status', 'status_message', 'completed_at'])
                send_build_job_update(build_job.id)
                return
            packages = [package for package in packages if not package.distribution_selection]
            total_builds = 0
            for package in packages:
                for rhel_version in rhel_versions:
                    BuildQueue.objects.create(
                        build_job=build_job, package=package, rhel_version=rhel_version,
                        git_commit=package.git_commit, git_archive_sha256=package.git_archive_sha256,
                        status='pending',
                    )
                    total_builds += 1
            build_job.total_packages = len(packages)
            if not total_builds:
                build_job.status = 'completed'
                build_job.status_message = 'All packages are provided by the distribution.'
                build_job.completed_at = timezone.now()
            build_job.save()
        
        logger.info(f"Created build job {build_job.id} with {total_builds} builds")
        
        # Start building
        if total_builds:
            process_build_queue.delay(build_job.id)
        else:
            send_build_job_update(build_job.id)
    
    except Exception as e:
        logger.error(f"Error creating build job for project {project_id}: {e}")
        raise self.retry(exc=e, countdown=60)


@shared_task
def process_build_queue(build_job_id: int):
    """
    Process build queue for a build job
    
    Args:
        build_job_id: ID of the build job
    """
    from backend.apps.builds.models import BuildJob, BuildQueue
    
    try:
        build_job = BuildJob.objects.get(id=build_job_id)
        from django.core.cache import cache
        from backend.apps.projects.source_update import source_review_apply_lock_key
        if cache.get(source_review_apply_lock_key(build_job.project_id)):
            process_build_queue.apply_async(args=[build_job_id], countdown=30)
            return
        if not BuildJob.objects.filter(
            pk=build_job_id, status__in=('pending', 'preparing', 'queued', 'running', 'building'),
        ).update(status='running', started_at=timezone.now()):
            return
        
        # Get pending builds ordered by package build_order
        pending_builds = BuildQueue.objects.filter(
            build_job=build_job,
            status='pending'
        ).select_related('package').order_by('package__build_order', 'package__name')
        
        # Start builds for packages at the lowest build order level
        # This allows building independent packages in parallel
        if pending_builds.exists():
            min_order = pending_builds.first().package.build_order
            builds_to_start = pending_builds.filter(package__build_order=min_order)
            
            for build in builds_to_start:
                build_package_task.delay(build.id)
            
            logger.info(f"Started {builds_to_start.count()} builds for build job {build_job_id}")
    
    except Exception as e:
        logger.error(f"Error processing build queue for job {build_job_id}: {e}")


@shared_task
def check_build_job_completion(build_job_id: int):
    """
    Check if a build job is complete
    
    Args:
        build_job_id: ID of the build job
    """
    from backend.apps.builds.models import BuildJob, BuildQueue
    from backend.apps.packages.version_invalidation import lock_project_builds
    
    try:
        build_job = BuildJob.objects.get(id=build_job_id)
        with lock_project_builds(build_job.project_id):
            build_job.refresh_from_db()
            if build_job.status in ('cancelled', 'completed', 'failed'):
                return
            queue = BuildQueue.objects.filter(build_job=build_job)
            build_job.total_packages = queue.count()
            build_job.completed_packages = queue.filter(status='completed').count()
            build_job.failed_packages = queue.filter(status='failed').count()
            unfinished = queue.filter(status__in=('pending', 'queued', 'building', 'blocked')).exists()
            if not unfinished:
                build_job.status = 'failed' if build_job.failed_packages else (
                    'cancelled' if queue.filter(status='cancelled').exists() else 'completed'
                )
                build_job.completed_at = timezone.now()
            build_job.save(update_fields=[
                'total_packages', 'completed_packages', 'failed_packages', 'status', 'completed_at',
            ])
            send_build_job_update(build_job_id)
            if unfinished:
                process_build_queue.delay(build_job_id)
            else:
                logger.info("Build job %s completed: %s successful, %s failed",
                            build_job_id, build_job.completed_packages, build_job.failed_packages)
    
    except Exception as e:
        logger.error(f"Error checking completion for build job {build_job_id}: {e}")


@shared_task
def cleanup_old_builds_task(days: int = 30):
    """
    Clean up old build artifacts
    
    Args:
        days: Remove builds older than this many days
    """
    from datetime import timedelta
    from backend.apps.builds.models import BuildJob
    from backend.apps.packages.models import Package, PackageBuild
    from backend.apps.core.models import SystemSettings
    import shutil
    
    # Respect runtime system setting when available.
    try:
        cfg_days = SystemSettings.load().cleanup_builds_after_days
        if cfg_days:
            days = int(cfg_days)
    except Exception:
        pass

    cutoff_date = timezone.now() - timedelta(days=days)
    old_builds = BuildJob.objects.filter(
        completed_at__lt=cutoff_date,
        status__in=['completed', 'failed']
    )

    deleted_build_job_dirs = 0
    deleted_package_build_dirs = 0
    scrubbed_mock_roots = 0
    failed_mock_scrubs = 0
    eligible_unique_roots = 0

    build_root = Path(settings.REQPM['BUILD_DIR'])
    package_builds_root = build_root / 'package_builds'
    
    for build_job in old_builds:
        # Clean up build directory
        build_dir = Path(settings.REQPM['BUILD_DIR']) / str(build_job.id)
        if build_dir.exists():
            shutil.rmtree(build_dir)
            logger.info(f"Cleaned up build directory for job {build_job.id}")
            deleted_build_job_dirs += 1

    # Clean orphaned package_builds dirs older than retention threshold.
    # Keep directories referenced by current Package / PackageBuild artifact paths.
    referenced_dirs = set()

    for p in Package.objects.exclude(srpm_path__isnull=True).exclude(srpm_path='').only('srpm_path'):
        try:
            referenced_dirs.add(str(Path(p.srpm_path).resolve().parent))
        except Exception:
            pass
    for p in Package.objects.exclude(rpm_path__isnull=True).exclude(rpm_path='').only('rpm_path'):
        try:
            referenced_dirs.add(str(Path(p.rpm_path).resolve().parent))
        except Exception:
            pass

    for b in PackageBuild.objects.exclude(srpm_path='').only('srpm_path', 'rpm_paths'):
        if b.srpm_path:
            try:
                referenced_dirs.add(str(Path(b.srpm_path).resolve().parent))
            except Exception:
                pass
        for rpm in (b.rpm_paths or []):
            if not rpm:
                continue
            try:
                referenced_dirs.add(str(Path(rpm).resolve().parent))
            except Exception:
                pass

    cutoff_ts = cutoff_date.timestamp()
    if package_builds_root.exists():
        for pkg_dir in package_builds_root.iterdir():
            if not pkg_dir.is_dir():
                continue
            try:
                mtime = pkg_dir.stat().st_mtime
            except Exception:
                continue
            if mtime >= cutoff_ts:
                continue
            try:
                if str(pkg_dir.resolve()) in referenced_dirs:
                    continue
            except Exception:
                pass
            try:
                shutil.rmtree(pkg_dir)
                deleted_package_build_dirs += 1
            except Exception as e:
                logger.warning(f"Could not remove package build dir {pkg_dir}: {e}")

    scrub = _scrub_stale_unique_mock_roots(cutoff_ts)
    scrubbed_mock_roots = scrub['scrubbed_mock_roots']
    failed_mock_scrubs = scrub['failed_mock_scrubs']
    eligible_unique_roots = scrub['eligible_unique_roots']

    summary = {
        'days': days,
        'deleted_build_job_dirs': deleted_build_job_dirs,
        'deleted_package_build_dirs': deleted_package_build_dirs,
        'scrubbed_mock_roots': scrubbed_mock_roots,
        'failed_mock_scrubs': failed_mock_scrubs,
        'eligible_unique_roots': eligible_unique_roots,
    }

    _record_cleanup_status('cleanup_old_builds_task', summary)

    logger.info(
        "cleanup_old_builds_task(days=%s): build_job_dirs=%s package_build_dirs=%s "
        "mock_scrubbed=%s mock_scrub_failed=%s eligible_unique_roots=%s",
        summary['days'],
        summary['deleted_build_job_dirs'],
        summary['deleted_package_build_dirs'],
        summary['scrubbed_mock_roots'],
        summary['failed_mock_scrubs'],
        summary['eligible_unique_roots'],
    )
    return summary


@shared_task
def cleanup_mock_roots_task(days: int = 3):
    """
    Dedicated cleanup task for stale mock unique roots.

    Runs more frequently than full build artifact cleanup to prevent
    /var/lib/mock growth spikes during active build periods.
    """
    from datetime import timedelta

    cutoff_date = timezone.now() - timedelta(days=days)
    scrub = _scrub_stale_unique_mock_roots(cutoff_date.timestamp())
    summary = {
        'days': days,
        **scrub,
    }

    _record_cleanup_status('cleanup_mock_roots_task', summary)
    logger.info(
        "cleanup_mock_roots_task(days=%s): mock_scrubbed=%s mock_scrub_failed=%s eligible_unique_roots=%s",
        summary['days'],
        summary['scrubbed_mock_roots'],
        summary['failed_mock_scrubs'],
        summary['eligible_unique_roots'],
    )
    return summary


@shared_task
def monitor_pending_work():
    """
    Unified monitor for all pending work that hasn't started.
    Monitors:
    - Pending builds (BuildQueue with status='pending')
    - Pending spec generation (Package with status='pending', no spec)
    - Dependency-blocked package builds whose blockers are now resolved
    
    This task runs periodically to ensure no work gets stuck in pending state.
    """
    from backend.apps.builds.models import BuildQueue
    from backend.apps.packages.distribution_conversion import dependency_satisfied
    from backend.apps.packages.models import Package
    from backend.apps.packages.tasks import (
        generate_spec_file_task,
        _analyze_missing_item_resolution,
        _is_self_dependency_item,
        build_single_package_task,
        ai_fix_package_task,
        _defer_known_dependency_blockers,
        log_package,
        send_package_update,
    )
    from celery import current_app
    from datetime import timedelta
    from kombu.exceptions import ChannelError
    
    # Get all active/reserved tasks
    inspector = current_app.control.inspect()
    active_reply = inspector.active()
    active_tasks = active_reply or {}
    reserved_tasks = inspector.reserved() or {}
    scheduled_tasks = inspector.scheduled() or {}

    if settings.REQPM.get('BUILD_EXECUTOR') == 'kubernetes':
        try:
            from backend.plugins.builders.pod import active_build_package_ids
            from backend.apps.builds.concurrency import limiter
            from backend.apps.builds.remote import active_package_ids
            pod_package_ids = active_build_package_ids() | active_package_ids()
            limiter.preserve_build_slots(pod_package_ids)
        except Exception:
            logger.exception("Could not verify live build pods; skipping recovery to preserve active builds")
            return 0
        active_tasks['kubernetes-build-pods'] = [
            {'name': 'backend.apps.packages.tasks.build_single_package_task', 'args': [pk]}
            for pk in pod_package_ids
        ]

    try:
        with current_app.connection_for_read() as connection:
            queue = connection.default_channel.queue_declare(queue='builds', passive=True)
            builds_queued = queue.message_count > 0
    except ChannelError as exc:
        # Redis removes empty lists, so an empty queue is reported as missing.
        builds_queued = str(exc.reply_code) != '404'
        if builds_queued:
            logger.exception("Could not inspect build queue; skipping pending build recovery")
    except Exception:
        logger.exception("Could not inspect build queue; skipping pending build recovery")
        builds_queued = True

    if active_reply is not None:
        executing = {}
        for worker_tasks in active_tasks.values():
            for task in worker_tasks:
                if task.get('args'):
                    executing.setdefault(task['name'], set()).add(task['args'][0])
        try:
            from backend.apps.builds.concurrency import limiter, task_limiter
            limiter.reclaim_orphaned_slots(executing)
            task_limiter.reclaim_orphaned_slots(executing)
        except Exception:
            logger.exception("Failed to reclaim orphaned job slots")
    
    # Extract active task arguments for all task types
    active_task_map = {}  # task_name -> set of first arg (id)
    
    for worker_tasks in active_tasks.values():
        for task in worker_tasks:
            task_name = task['name']
            if task_name not in active_task_map:
                active_task_map[task_name] = set()
            if task.get('args'):
                active_task_map[task_name].add(task['args'][0])
    
    for worker_tasks in reserved_tasks.values():
        for task in worker_tasks:
            task_name = task['name']
            if task_name not in active_task_map:
                active_task_map[task_name] = set()
            if task.get('args'):
                active_task_map[task_name].add(task['args'][0])

    for worker_tasks in scheduled_tasks.values():
        for scheduled in worker_tasks:
            task = scheduled['request']
            if task.get('args'):
                active_task_map.setdefault(task['name'], set()).add(task['args'][0])
    
    triggered_count = 0

    active_ai_ids = active_task_map.get('backend.apps.packages.tasks.ai_fix_package_task', set())
    if active_reply is not None:
        from django.core.cache import cache
        for pkg in Package.objects.filter(build_status='fixing').exclude(autofix_context={}):
            context = pkg.autofix_context
            if context.get('phase') != 'ai':
                continue
            lock_key = f"package-ai-fix:{context['token']}"
            suspect_key = f'{lock_key}:orphan'
            if pkg.id in active_ai_ids:
                cache.delete(suspect_key)
                continue
            if cache.get(lock_key):
                # Require two observations and a responding AI worker before
                # discarding a lock left behind by a killed worker child.
                if not any(worker.startswith('ai@') for worker in active_reply):
                    continue
                if cache.add(suspect_key, True, timeout=600):
                    continue
                cache.delete(lock_key)
                cache.delete(suspect_key)
                logger.warning("Recovering abandoned AI fix for package %s", pkg.id)
            if pkg.id not in active_ai_ids:
                ai_fix_package_task.delay(pkg.id, context['token'])
                triggered_count += 1
    
    # 1. Monitor pending builds
    threshold_time = timezone.now() - timedelta(seconds=30)
    pending_builds = BuildQueue.objects.filter(
        status='pending',
        created_at__lt=threshold_time,
        started_at__isnull=True
    )
    
    active_build_ids = active_task_map.get('backend.apps.builds.tasks.build_package_task', set())
    
    for queue_item in pending_builds:
        if not builds_queued and queue_item.id not in active_build_ids:
            logger.info(f"Triggering stuck pending build for queue item {queue_item.id}")
            build_package_task.delay(queue_item.id)
            triggered_count += 1
    
    # 2. Monitor pending spec generation
    pending_packages = Package.objects.filter(
        status='pending',
        spec_revisions__isnull=True
    ).exclude_releases()[:50]  # Limit to 50
    
    active_spec_ids = active_task_map.get('backend.apps.packages.tasks.generate_spec_file_task', set())
    
    for package in pending_packages:
        if package.id not in active_spec_ids:
            logger.info(f"Triggering stuck pending spec generation for package {package.id} ({package.name})")
            generate_spec_file_task.delay(package.id)
            triggered_count += 1

    # 3. Recover ordinary package builds stuck in build_status='pending'.
    active_single_build_ids = active_task_map.get('backend.apps.packages.tasks.build_single_package_task', set())

    waiting_packages = Package.objects.filter(
        build_status='waiting_for_deps',
        status='ready',
        spec_revisions__isnull=False,
    ).distinct().prefetch_related('dependencies__depends_on')

    for pkg in waiting_packages:
        if pkg.id in active_single_build_ids or not pkg.source_fetched:
            continue
        if any(
            not dependency_satisfied(dep.depends_on)
            for dep in pkg.dependencies.all()
        ):
            continue
        updated = Package.objects.filter(
            pk=pkg.pk, build_status='waiting_for_deps',
        ).update(build_status='pending')
        if not updated:
            continue
        log_package(pkg.id, 'info', 'All dependencies are now built — monitor is queueing build...')
        send_package_update(pkg.id)
        build_single_package_task.delay(pkg.id)
        active_single_build_ids.add(pkg.id)
        triggered_count += 1

    pending_package_builds = Package.objects.filter(
        build_status='pending',
        status__in=['ready', 'pending'],
        spec_revisions__isnull=False,
        updated_at__lt=threshold_time,
    ).distinct()[:100]

    for pkg in pending_package_builds:
        if builds_queued:
            break
        if pkg.id in active_single_build_ids:
            continue
        if pkg.id in active_spec_ids or (pkg.status == 'pending' and not pkg.source_fetched):
            continue
        if _defer_known_dependency_blockers(pkg):
            continue

        logger.info(f"Monitor triggering stuck pending package build for {pkg.id} ({pkg.name})")
        log_package(pkg.id, 'info', 'Build monitor detected a stuck pending build and is restarting it...')
        build_single_package_task.delay(pkg.id)
        triggered_count += 1

    # 4. Recover dependency-blocked package builds when blockers are already resolved.
    dep_candidates = Package.objects.filter(
        build_status__in=['dep_build_pending', 'missing_packages'],
    )[:100]

    missing_cats = {
        'Missing Packages', 'Missing Dependencies', 'Missing Python Modules',
        'Missing Header Files', 'Missing Rust/Cargo', 'Missing Python Wheel', 'Missing GCC'
    }

    for pkg in dep_candidates:
        # Avoid duplicate dispatch if already active/reserved.
        if pkg.id in active_single_build_ids:
            continue

        missing_items = []
        for e in (pkg.analyzed_errors or []):
            if e.get('category') in missing_cats:
                missing_items.extend(e.get('items', []))

        missing_items = [i for i in missing_items if not _is_self_dependency_item(pkg, i)]
        if not missing_items:
            continue

        resolution = _analyze_missing_item_resolution(pkg, pkg.project, missing_items)
        unresolved_items = (
            resolution['unresolved_with_project_match']
            + resolution['unresolved_without_project_match']
        )
        if unresolved_items:
            continue

        logger.info(f"Monitor waking dependency-blocked package {pkg.id} ({pkg.name})")
        log_package(pkg.id, 'info', 'Dependency blockers resolved — monitor is starting build...')
        pkg.build_status = 'pending'
        pkg.save(update_fields=['build_status'])
        send_package_update(pkg.id)
        build_single_package_task.delay(pkg.id)
        triggered_count += 1
    
    if triggered_count > 0:
        logger.info(f"Monitor triggered {triggered_count} stuck pending tasks")
