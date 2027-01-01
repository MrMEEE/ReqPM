"""
Celery tasks for package operations
"""
from celery import shared_task
from celery.exceptions import SoftTimeLimitExceeded
from contextlib import ExitStack, contextmanager
from django.conf import settings
import logging
import os
import time

from backend.core.spec_generator import SpecFileGenerator
from backend.core.pypi_client import PyPIClient
from backend.apps.core.ai_worker import AIWorkTask
from backend.plugins.builders.mock import mock_target

logger = logging.getLogger(__name__)


def _normalize_source0_to_pypi_macro(spec_content: str, package) -> tuple[str, bool]:
    """
    Normalize Source0 to use %{pypi_source <name>} when Source0 is a literal
    PyPI tarball path/name. Returns (content, changed).
    """
    import re

    content = spec_content or ""
    pypi_name = (getattr(package, 'python_name', '') or getattr(package, 'name', '') or '').strip()
    if not content or not pypi_name:
        return content, False

    m = re.search(r'^Source0:\s*(.+)$', content, flags=re.MULTILINE)
    if not m:
        return content, False

    source_expr = m.group(1).strip()
    if source_expr.startswith('%{pypi_source'):
        if not re.fullmatch(r'%\{pypi_source(?:\s+[A-Za-z0-9._+-]+)?\}', source_expr):
            return content, False
        desired = f'Source0:        %{{pypi_source {pypi_name}}}'
        new_content = re.sub(r'^Source0:\s*.+$', desired, content, flags=re.MULTILINE, count=1)
        return new_content, new_content != content

    # Convert only clearly PyPI-style literal source definitions.
    if source_expr.split('?', 1)[0].endswith('.zip'):
        return content, False
    is_pypi_literal = (
        ('%{version}' in source_expr and re.search(r'\.tar\.(gz|bz2|xz)|\.zip', source_expr))
        or 'pythonhosted.org' in source_expr
        or '/packages/' in source_expr
    )
    if not is_pypi_literal:
        return content, False

    desired = f'Source0:        %{{pypi_source {pypi_name}}}'
    new_content = re.sub(r'^Source0:\s*.+$', desired, content, flags=re.MULTILINE, count=1)
    return new_content, new_content != content


def _ensure_spec_source0_macro(package, spec_revision, reason: str = 'runtime'):
    """
    Ensure the provided spec revision uses %{pypi_source ...} in Source0.
    If normalized, persist a new SpecFileRevision and return it.
    """
    from backend.apps.packages.models import SpecFileRevision

    if not spec_revision or getattr(package, 'is_release', False) or getattr(package, 'git_requirement', ''):
        return spec_revision

    normalized_content, changed = _normalize_source0_to_pypi_macro(spec_revision.content, package)
    if not changed:
        return spec_revision

    new_rev = SpecFileRevision.objects.create(
        package=package,
        content=normalized_content,
        commit_message=f'Auto-normalized Source0 to %{{pypi_source ...}} ({reason})',
    )
    log_package(package.id, 'info', 'Auto-normalized Source0 to pypi_source macro')
    logger.info(f"Auto-normalized Source0 for {package.name} (rev {spec_revision.id} -> {new_rev.id})")
    return new_rev


def _ensure_dependency_spec_rules(package, spec_revision, rhel_version=None):
    """Apply narrowly scoped RPM naming and compatibility rules before building."""
    if not spec_revision or package.is_release:
        return spec_revision
    from backend.apps.packages.models import SpecFileRevision
    from backend.core.rpm_naming import normalize_python_rpm_names
    from backend.core.setuptools_scm_compat import fix_setuptools_scm_compat

    content = normalize_python_rpm_names(spec_revision.content)
    content = fix_setuptools_scm_compat(content, package.python_name or package.name,
                                         package.version, rhel_version or package.project.rhel_version)
    if content == spec_revision.content:
        return spec_revision
    revision = SpecFileRevision.objects.create(
        package=package, content=content,
        commit_message='Auto-fix RPM names and verified compatibility rules',
    )
    log_package(package.id, 'info', 'Applied RPM naming and compatibility rules before build')
    return revision


def _extract_extras_from_pypi_info(info: dict) -> dict[str, list[str]]:
    """
    Build a normalized extras->dependencies mapping from PyPI JSON metadata.
    """
    import re

    extras_data: dict[str, list[str]] = {}

    provides_extra = info.get('provides_extra') or []
    for extra in provides_extra:
        extra_name = (extra or '').strip().lower()
        if extra_name:
            extras_data.setdefault(extra_name, [])

    requires_dist = info.get('requires_dist') or []
    for req in requires_dist:
        if not req:
            continue
        extra_names = re.findall(r"extra\s*==\s*['\"]([^'\"]+)['\"]", req, flags=re.IGNORECASE)
        if not extra_names:
            continue

        dep = req.split(';', 1)[0].strip()
        if not dep:
            continue

        for extra_name in extra_names:
            normalized_extra = (extra_name or '').strip().lower()
            if not normalized_extra:
                continue
            extras_data.setdefault(normalized_extra, [])
            if dep not in extras_data[normalized_extra]:
                extras_data[normalized_extra].append(dep)

    return extras_data


def send_package_update(package_id: int):
    """Send the full WebSocket update for a package once its changes are committed."""
    from backend.apps.packages.realtime import on_commit_once

    on_commit_once(('full', package_id), lambda: _deliver_package_update(package_id))


def _deliver_package_update(package_id: int):
    try:
        from channels.layers import get_channel_layer
        from asgiref.sync import async_to_sync
        from backend.apps.packages.models import Package
        
        from backend.apps.packages.serializers import PackageStatusSerializer
        from backend.apps.packages.distribution_conversion import dependency_satisfied

        package = Package.objects.get(id=package_id)
        channel_layer = get_channel_layer()
        
        if channel_layer:
            status_serializer = PackageStatusSerializer(context={})
            try:
                dependency_blockers = status_serializer.get_dependency_blockers(package)
                status_detail = status_serializer.get_status_detail(package)
            except Exception as blocker_err:
                logger.warning(f"Failed to compute dependency blockers for package {package_id}: {blocker_err}")
                dependency_blockers = []
                status_detail = package.get_build_status_display()
            async_to_sync(channel_layer.group_send)(
                f'project_{package.project_id}',
                {
                    'type': 'package_update',
                    'package': {
                        'id': package.id,
                        'name': package.name,
                        'version': package.version,
                        'status': package.status,
                        'status_message': package.status_message,
                        'package_type': package.package_type,
                        'build_order': package.build_order,
                        'has_spec': package.spec_revisions.exists(),
                        'source_fetched': package.source_fetched,
                        'source_path': package.source_path,
                        'build_status': package.build_status,
                        'distribution_selection': package.distribution_selection,
                        'distribution_providers': package.distribution_providers,
                        'distribution_checked_at': package.distribution_checked_at.isoformat() if package.distribution_checked_at else None,
                        'distribution_error': package.distribution_error,
                        'distribution_stale': status_serializer.get_distribution_stale(package),
                        'distribution_usable': status_serializer.get_distribution_usable(package),
                        'distribution_update_available': package.distribution_update_available,
                        'distribution_newer': status_serializer.get_distribution_newer(package),
                        'build_started_at': package.build_started_at.isoformat() if package.build_started_at else None,
                        'build_completed_at': package.build_completed_at.isoformat() if package.build_completed_at else None,
                        'build_error_message': package.build_error_message,
                        'analyzed_errors': package.analyzed_errors or [],
                        'srpm_path': package.srpm_path,
                        'rpm_path': package.rpm_path,
                        'waiting_for_dep_names': [
                            dep.depends_on.name
                            for dep in package.dependencies.select_related('depends_on').all()
                            if dep.depends_on
                            and not dependency_satisfied(dep.depends_on)
                        ] if package.build_status == 'waiting_for_deps' else [],
                        'dependency_blockers': dependency_blockers,
                        'status_detail': status_detail,
                    }
                }
            )
    except Exception as e:
        logger.warning(f"Failed to send WebSocket update for package {package_id}: {e}")


def log_package(package_id: int, level: str, message: str):
    """
    Create a log entry for a package
    
    Args:
        package_id: ID of the package
        level: Log level (debug, info, warning, error)
        message: Log message
    """
    from backend.apps.packages.models import PackageLog
    
    try:
        PackageLog.objects.create(
            package_id=package_id,
            level=level,
            message=message
        )
    except Exception as e:
        logger.error(f"Failed to create package log: {e}")


def _source_update_skipped(package):
    from packaging.utils import canonicalize_name
    from backend.apps.projects.models import Project

    skipped = Project.objects.values_list('source_update_skipped', flat=True).get(pk=package.project_id)
    return canonicalize_name(package.python_name or package.name) in {
        canonicalize_name(name) for name in skipped
    }


@shared_task(bind=True, max_retries=3)
def generate_spec_file_task(
    self, package_id: int, force: bool = False, auto_build: bool = False, auto_fetch: bool = True,
    respect_source_skips: bool = False,
):
    """
    Generate RPM spec file for a package
    
    Args:
        package_id: ID of the package
        force: Force regeneration even if spec file exists
        auto_build: If True, queue a build task after successful spec generation (or after fetch if auto_fetch is also True)
        auto_fetch: If True (default), automatically fetch sources after spec generation
    """
    from backend.apps.builds.concurrency import task_limiter

    def defer_for_source_graph():
        logger.info('Deferring spec generation until source dependency resolution: %s', package_id)
        generate_spec_file_task.apply_async(
            args=[package_id],
            kwargs={
                'force': force, 'auto_build': auto_build, 'auto_fetch': auto_fetch,
                'respect_source_skips': respect_source_skips,
            },
            countdown=30,
        )
    
    try:
        # Acquire job slot with concurrency limiting
        with task_limiter.try_acquire(f"spec_{package_id}"):
            from backend.apps.packages.models import Package, SpecFileRevision
            from backend.apps.projects.tasks import log_project
            from backend.apps.packages.version_invalidation import lock_project_builds
            
            package = Package.objects.get(id=package_id)
            if package.project.source_update_graph_pending:
                defer_for_source_graph()
                return
            if respect_source_skips and _source_update_skipped(package):
                logger.info("Skipping automatic spec generation for deferred source update: %s", package_id)
                return
            initial_version = package.version
            initial_source_generation = package.source_cache_generation
            from backend.apps.projects.cleanup_review import package_cleanup_pending
            if package_cleanup_pending(package):
                logger.info("Skipping spec generation pending package removal: %s", package_id)
                return

            if package.distribution_selection:
                logger.info("Skipping spec generation for distribution package %s", package_id)
                return
            if package.is_release:
                log_package(package_id, 'info', "Release packages use their own spec; skipping PyPI spec generation")
                return
            
            # Check if spec file already exists
            if not force and not package.source_update_spec_pending and SpecFileRevision.objects.filter(package=package).exists():
                logger.info(f"Spec file already exists for package {package_id}")
                log_package(package_id, 'info', "Spec file already exists, skipping generation")
                return

            if package.git_requirement:
                from backend.core.git_spec import generate_git_spec
                if not package.git_commit or not package.git_metadata:
                    raise ValueError('Git source metadata has not been prepared; fetch sources first')
                initial_git_commit = package.git_commit
                initial_git_requirement = package.git_requirement
                initial_git_metadata = package.git_metadata
                initial_extras = sorted(package.enabled_extras)
                content = generate_git_spec(
                    package.name, initial_git_commit, initial_git_metadata, initial_extras,
                )
                with lock_project_builds(package.project_id):
                    package.refresh_from_db()
                    if package.project.source_update_graph_pending:
                        defer_for_source_graph()
                        return
                    if (
                        package.distribution_selection or package.git_requirement != initial_git_requirement
                        or package.git_commit != initial_git_commit or package.git_metadata != initial_git_metadata
                        or sorted(package.enabled_extras) != initial_extras
                        or (respect_source_skips and _source_update_skipped(package))
                    ):
                        logger.info("Skipping superseded Git spec generation for package %s", package_id)
                        return
                    SpecFileRevision.objects.create(
                        package=package, content=content,
                        commit_message=f'Git source {package.git_commit}',
                    )
                    package.status = 'ready'
                    package.status_message = f'Git spec generated for commit {package.git_commit}'
                    package.source_update_spec_pending = False
                    package.save(update_fields=['status', 'status_message', 'source_update_spec_pending'])
                send_package_update(package_id)
                log_package(package_id, 'info', package.status_message)
                if auto_fetch and not package.source_fetched:
                    fetch_package_source_task.delay(package_id, auto_build=auto_build)
                elif auto_build:
                    Package.objects.filter(pk=package_id, build_status='not_built').update(build_status='pending')
                    build_single_package_task.delay(package_id)
                return
            
            log_project(package.project_id, 'debug', f"Generating spec file for {package.name}...")
            log_package(package_id, 'info', f"Starting spec file generation...")
            
            # Get project's Python version
            python_version = package.project.python_version if package.project else "3.11"
            
            # Initialize generators
            spec_gen = SpecFileGenerator()
            pypi_client = PyPIClient()
            
            # Fetch metadata from PyPI
            log_package(package_id, 'debug', f"Fetching metadata from PyPI...")
            pkg_info = pypi_client.get_package_info(package.name, package.version or None)
            
            if not pkg_info:
                log_project(package.project_id, 'warning', f"Could not fetch metadata for {package.name} from PyPI")
                log_package(package_id, 'error', "Could not fetch metadata from PyPI")
                logger.error(f"Could not fetch metadata for package {package.name}")
                return
            
            with lock_project_builds(package.project_id):
                package.refresh_from_db()
                if package.project.source_update_graph_pending:
                    defer_for_source_graph()
                    return
                if (
                    package.distribution_selection or package.version != initial_version
                    or package.source_cache_generation != initial_source_generation
                    or (respect_source_skips and _source_update_skipped(package))
                ):
                    logger.info("Skipping superseded spec generation for package %s", package_id)
                    return
                if initial_version:
                    from packaging.version import InvalidVersion, Version
                    try:
                        same_version = Version(pkg_info.version) == Version(initial_version)
                    except InvalidVersion:
                        same_version = pkg_info.version == initial_version
                    if not same_version:
                        message = f'PyPI returned version {pkg_info.version} instead of {initial_version}.'
                        log_package(package_id, 'error', message)
                        logger.error('%s Package %s', message, package_id)
                        return
                if not package.version and pkg_info.version:
                    package.version = pkg_info.version
                    package.save(update_fields=['version'])
                    log_package(package_id, 'debug', f"Updated package version to {pkg_info.version}")
                if not package.python_name and pkg_info.source_url:
                    import re
                    tarball_name = os.path.basename(pkg_info.source_url)
                    match = re.match(r'^(.+?)-(\d+.*?)\.tar\.gz$', tarball_name)
                    if match:
                        package.python_name = match.group(1)
                        package.save(update_fields=['python_name'])
                        log_package(package_id, 'debug', f"Stored Python package name from tarball: {package.python_name}")
                    else:
                        log_package(package_id, 'warning', f"Could not parse tarball name: {tarball_name}")
                generation_version = package.version

            # Detect build system (only if not already set by user)
            build_system = package.build_system if package.build_system != 'unknown' else 'unknown'
            if build_system == 'unknown':
                log_package(package_id, 'debug', "Detecting build system from PyPI...")
                build_system = pypi_client.detect_build_system(package.name, pkg_info.version)
                with lock_project_builds(package.project_id):
                    package.refresh_from_db()
                    if package.project.source_update_graph_pending:
                        defer_for_source_graph()
                        return
                    if (
                        package.distribution_selection or package.version != generation_version
                        or package.source_cache_generation != initial_source_generation
                        or package.project.python_version != python_version
                        or (respect_source_skips and _source_update_skipped(package))
                    ):
                        logger.info("Skipping superseded spec generation for package %s", package_id)
                        return
                    if package.build_system == 'unknown':
                        package.build_system = build_system
                        package.save(update_fields=['build_system'])
                    else:
                        build_system = package.build_system
                log_package(package_id, 'info', f"Detected build system: {build_system}")
            else:
                log_package(package_id, 'debug', f"Using stored build system: {build_system}")
            
            # Generate spec file with project's Python version
            log_package(package_id, 'debug', f"Generating RPM spec file for version {pkg_info.version} with Python {python_version} (build system: {build_system})...")
            spec_content = spec_gen.generate_spec(
                package_name=package.name,
                version=pkg_info.version,
                python_version=python_version,
                build_system=build_system,
                python_name=package.python_name,
                pypi_metadata={'info': pkg_info.__dict__, 'urls': []}
            )
            
            if not spec_content:
                log_project(package.project_id, 'error', f"Failed to generate spec file for {package.name}")
                log_package(package_id, 'error', "Failed to generate spec file content")
                logger.error(f"Failed to generate spec file for package {package_id}")
                return
            
            # Create spec file revision
            from backend.core.spec_generator import ensure_enabled_extras
            with lock_project_builds(package.project_id):
                package.refresh_from_db()
                if package.project.source_update_graph_pending:
                    defer_for_source_graph()
                    return
                if (
                    package.distribution_selection or package.version != generation_version
                    or package.source_cache_generation != initial_source_generation
                    or package.project.python_version != python_version
                    or (respect_source_skips and _source_update_skipped(package))
                ):
                    logger.info("Skipping superseded spec generation for package %s", package_id)
                    return
                spec_content = ensure_enabled_extras(
                    spec_content, list(package.extras.filter(enabled=True).values_list('name', flat=True)),
                )
                SpecFileRevision.objects.create(
                    package=package,
                    content=spec_content,
                    commit_message=f"Initial spec file generated from PyPI metadata for version {pkg_info.version}",
                    created_by=None,
                )
                package.status = 'ready'
                package.status_message = f"Spec file generated for version {pkg_info.version}"
                package.source_update_spec_pending = False
                package.save(update_fields=['status', 'status_message', 'source_update_spec_pending'])
            
            # Send WebSocket update
            send_package_update(package_id)
            
            log_project(package.project_id, 'debug', f"Spec file generated for {package.name} v{pkg_info.version}")
            log_package(package_id, 'info', f"Spec file successfully generated for version {pkg_info.version}")
            logger.info(f"Generated spec file for package {package_id}")
            
            # Automatically sync extras from PyPI after spec generation
            log_package(package_id, 'debug', f"Syncing package extras from PyPI...")
            try:
                if respect_source_skips:
                    sync_package_extras_task.delay(package_id, respect_source_skips=True)
                else:
                    sync_package_extras_task.delay(package_id)
                log_package(package_id, 'debug', f"Extras sync task queued")
            except Exception as sync_error:
                logger.warning(f"Failed to queue extras sync for package {package_id}: {sync_error}")
                # Don't fail the entire task if extras sync fails

            # Auto-fetch sources unless they are already present
            if auto_fetch and not package.source_fetched:
                try:
                    fetch_package_source_task.delay(package_id, auto_build=auto_build)
                    log_package(package_id, 'info', 'Spec generated; automatically fetching sources...')
                    logger.info(f"Auto-queued source fetch for package {package_id}")
                except Exception as fetch_err:
                    logger.warning(f"Failed to auto-queue fetch for package {package_id}: {fetch_err}")
            elif auto_build:
                # Sources already fetched — queue build directly
                try:
                    Package.objects.filter(pk=package_id, build_status='not_built').update(build_status='pending')
                    build_single_package_task.apply_async(args=[package_id], countdown=5)
                    log_package(package_id, 'info', 'Spec generated; build queued automatically')
                    logger.info(f"Auto-queued build for new dependency package {package_id}")
                except Exception as build_err:
                    logger.warning(f"Failed to auto-queue build for package {package_id}: {build_err}")
    
    except TimeoutError as e:
        # Could not acquire job slot
        log_package(package_id, 'warning', f"Waiting for available job slot: {str(e)}")
        logger.warning(f"Spec generation {package_id} could not acquire slot: {e}")
        # Retry the task
        raise self.retry(exc=e, countdown=60)
    
    except Exception as e:
        log_package(package_id, 'error', f"Error during spec generation: {str(e)}")
        logger.error(f"Error generating spec file for package {package_id}: {e}")
        raise self.retry(exc=e, countdown=60)


@shared_task(bind=True, max_retries=3)
def update_package_metadata_task(self, package_id: int):
    """
    Update package metadata from PyPI
    
    Args:
        package_id: ID of the package
    """
    try:
        from backend.apps.packages.models import Package
        
        package = Package.objects.get(id=package_id)
        if package.git_requirement:
            log_package(package_id, 'info', 'Git metadata is pinned to its source commit; fetch sources to refresh')
            return
        
        # Fetch latest metadata
        pypi_client = PyPIClient()
        pkg_info = pypi_client.get_package_info(package.name)
        
        if not pkg_info:
            logger.error(f"Could not fetch metadata for package {package.name}")
            return
        
        # Update package fields
        package.latest_version = pkg_info.version
        package.description = pkg_info.summary
        package.license = pkg_info.license
        package.homepage = pkg_info.home_page
        package.save(update_fields=['latest_version', 'description', 'license', 'homepage'])
        
        logger.info(f"Updated metadata for package {package_id}")
    
    except Exception as e:
        logger.error(f"Error updating metadata for package {package_id}: {e}")
        raise self.retry(exc=e, countdown=60)


@shared_task(bind=True, max_retries=3)
def sync_package_extras_task(self, package_id: int, respect_source_skips: bool = False):
    """
    Sync package extras from PyPI metadata
    
    Fetches the package metadata from PyPI and creates/updates PackageExtra
    records for each extra defined in the package (e.g., requests[security]).
    
    Args:
        package_id: ID of the package
    """
    try:
        from backend.apps.packages.models import Package, PackageExtra
        import requests
        
        package = Package.objects.get(id=package_id)
        if respect_source_skips and _source_update_skipped(package):
            logger.info("Skipping automatic extras sync for deferred source update: %s", package_id)
            return
        initial_source = (package.version, package.git_requirement, package.source_cache_generation)
        from backend.apps.packages.version_invalidation import lock_project_builds
        if package.git_requirement:
            with lock_project_builds(package.project_id):
                package.refresh_from_db()
                if (
                    (respect_source_skips and _source_update_skipped(package))
                    or (package.version, package.git_requirement, package.source_cache_generation) != initial_source
                ):
                    logger.info("Skipping superseded extras sync for package %s", package_id)
                    return
                if not package.git_commit or not package.git_metadata:
                    raise ValueError('Git source metadata has not been prepared')
                for name, dependencies in package.git_metadata['extras'].items():
                    extra, _ = PackageExtra.objects.get_or_create(package=package, name=name)
                    extra.dependencies = ', '.join(dependencies)
                    extra.save(update_fields=['dependencies'])
            log_package(package_id, 'info', f'Extras synchronized from Git commit {package.git_commit}')
            return
        log_package(package_id, 'info', f"Syncing extras from PyPI...")
        
        # Fetch metadata from PyPI JSON API
        pypi_url = f"https://pypi.org/pypi/{package.name}/json"
        if package.version:
            pypi_url = f"https://pypi.org/pypi/{package.name}/{package.version}/json"
        
        response = requests.get(pypi_url, timeout=10)
        response.raise_for_status()
        data = response.json()
        
        # Extract extras from provides_extra and requires_dist markers.
        info = data.get('info', {})
        extras_data = _extract_extras_from_pypi_info(info)
        from packaging.utils import canonicalize_name
        normalized_extras = {canonicalize_name(name): dependencies for name, dependencies in extras_data.items()}
        extras_data = normalized_extras

        with lock_project_builds(package.project_id):
            package.refresh_from_db()
            if (
                (respect_source_skips and _source_update_skipped(package))
                or (package.version, package.git_requirement, package.source_cache_generation) != initial_source
            ):
                logger.info("Skipping superseded extras sync for package %s", package_id)
                return
            requested = {canonicalize_name(name) for name in package.requested_extras}
            missing_requested = requested - set(extras_data)
            if missing_requested:
                raise ValueError(f"PyPI metadata does not define requested extras: {', '.join(sorted(missing_requested))}")
            created_count = 0
            updated_count = 0
            existing_by_name = {}
            for extra in PackageExtra.objects.filter(package=package):
                name = canonicalize_name(extra.name)
                if name in existing_by_name:
                    raise ValueError(f'Conflicting existing extras: {name}')
                existing_by_name[name] = extra

            for extra_name, dependencies in extras_data.items():
                deps_str = ', '.join(dependencies) if dependencies else ''
                extra = existing_by_name.get(extra_name)
                if extra is None:
                    PackageExtra.objects.create(package=package, name=extra_name, dependencies=deps_str)
                    created_count += 1
                    log_package(package_id, 'debug', f"Created extra: {extra_name}")
                elif extra.dependencies != deps_str or extra.name != extra_name:
                    extra.name = extra_name
                    extra.dependencies = deps_str
                    extra.save()
                    updated_count += 1
                    log_package(package_id, 'debug', f"Updated extra: {extra_name}")

            deleted_count = 0
            for extra in PackageExtra.objects.filter(package=package):
                if canonicalize_name(extra.name) not in extras_data:
                    extra.delete()
                    deleted_count += 1
                    log_package(package_id, 'debug', f"Removed extra: {extra.name}")

        cleanup = None
        if created_count > 0 or deleted_count > 0:
            from backend.apps.packages.artifact_cleanup import (
                wipe_package_artifacts_for_rebuild,
                reset_package_build_state,
            )
            from backend.apps.projects.tasks import resolve_dependencies_task

            from backend.apps.packages.version_invalidation import lock_project_builds
            with lock_project_builds(package.project_id):
                package.refresh_from_db()
                if not package.distribution_selection:
                    cleanup = wipe_package_artifacts_for_rebuild(package, reason='sync-extras-added-removed')
                    reset_package_build_state(package)
                    if respect_source_skips:
                        generate_spec_file_task.delay(package.id, force=True, respect_source_skips=True)
                    else:
                        generate_spec_file_task.delay(package.id, force=True)
            resolve_dependencies_task.delay(package.project.id)
        
        log_message = f"Synced extras: {created_count} created, {updated_count} updated, {deleted_count} removed"
        log_package(package_id, 'info', log_message)
        logger.info(f"Package {package_id}: {log_message}")
        
        return {
            'created': created_count,
            'updated': updated_count,
            'deleted': deleted_count,
            'total': len(extras_data),
            'cleanup': cleanup,
        }
    
    except requests.RequestException as e:
        log_package(package_id, 'error', f"Failed to fetch PyPI metadata: {str(e)}")
        logger.error(f"Error fetching PyPI metadata for package {package_id}: {e}")
        raise self.retry(exc=e, countdown=60)
    
    except Exception as e:
        log_package(package_id, 'error', f"Error syncing extras: {str(e)}")
        logger.error(f"Error syncing extras for package {package_id}: {e}")
        raise self.retry(exc=e, countdown=60)


@shared_task(bind=True)
def scan_packages_for_missing_extras_task(self, project_id: int | None = None):
    """
    Scan packages and queue extras sync for packages missing one or more extras
    compared to PyPI metadata.

    This task is intended to run periodically from Celery beat.
    """
    from backend.apps.packages.models import Package, PackageExtra
    import requests

    timeout = int(settings.REQPM.get('EXTRAS_SCAN_REQUEST_TIMEOUT', 8))
    max_requeues = int(settings.REQPM.get('EXTRAS_SCAN_MAX_REQUEUES', 0))

    packages_qs = Package.objects.exclude_releases().filter(git_requirement='').only('id', 'name', 'version', 'project_id')
    if project_id is not None:
        packages_qs = packages_qs.filter(project_id=project_id)

    packages = list(packages_qs)
    if not packages:
        return {
            'scanned': 0,
            'with_remote_extras': 0,
            'missing_extras': 0,
            'queued_syncs': 0,
            'errors': 0,
        }

    package_ids = [p.id for p in packages]
    local_extras_map: dict[int, set[str]] = {}
    for pkg_id, extra_name in PackageExtra.objects.filter(
        package_id__in=package_ids
    ).values_list('package_id', 'name'):
        local_extras_map.setdefault(pkg_id, set()).add((extra_name or '').strip().lower())

    scanned = 0
    with_remote_extras = 0
    missing_extras = 0
    queued_syncs = 0
    errors = 0

    for package in packages:
        scanned += 1
        urls = []
        if package.version:
            urls.append(f'https://pypi.org/pypi/{package.name}/{package.version}/json')
        urls.append(f'https://pypi.org/pypi/{package.name}/json')

        info = None
        for url in urls:
            try:
                response = requests.get(url, timeout=timeout)
                if response.status_code == 200:
                    info = response.json().get('info', {})
                    break
            except Exception:
                continue

        if info is None:
            errors += 1
            continue

        remote_extras = set(_extract_extras_from_pypi_info(info).keys())
        if not remote_extras:
            continue

        with_remote_extras += 1
        local_extras = local_extras_map.get(package.id, set())
        if remote_extras.issubset(local_extras):
            continue

        missing_extras += 1
        sync_package_extras_task.delay(package.id)
        queued_syncs += 1

        if max_requeues > 0 and queued_syncs >= max_requeues:
            logger.info(
                f"Extras scan reached EXTRAS_SCAN_MAX_REQUEUES={max_requeues}; stopping early"
            )
            break

    logger.info(
        "Extras scan complete: "
        f"scanned={scanned}, with_remote_extras={with_remote_extras}, "
        f"missing_extras={missing_extras}, queued_syncs={queued_syncs}, errors={errors}"
    )
    return {
        'scanned': scanned,
        'with_remote_extras': with_remote_extras,
        'missing_extras': missing_extras,
        'queued_syncs': queued_syncs,
        'errors': errors,
        'project_id': project_id,
    }


@shared_task
def generate_all_spec_files_task(
    project_id: int, only_missing: bool = False, exclude_names=None, respect_source_skips: bool = False,
):
    """
    Generate spec files for all packages in a project
    
    Args:
        project_id: ID of the project
        only_missing: Only generate specs for packages that have none yet,
            preserving existing (possibly hand- or AI-fixed) spec revisions.
    """
    from backend.apps.packages.models import Package
    from backend.apps.projects.models import ProjectLog
    
    packages = Package.objects.filter(project_id=project_id).exclude_releases()
    if respect_source_skips:
        from backend.apps.projects.models import Project
        excluded_now = Project.objects.values_list('source_update_skipped', flat=True).get(pk=project_id)
        exclude_names = [*(exclude_names or []), *excluded_now]
    if exclude_names:
        from packaging.utils import canonicalize_name
        excluded = {canonicalize_name(name) for name in exclude_names}
        ids = [
            pk for pk, name, python_name in packages.values_list('pk', 'name', 'python_name')
            if canonicalize_name(python_name or name) in excluded
        ]
        packages = packages.exclude(pk__in=ids)
    if only_missing:
        packages = packages.filter(spec_revisions__isnull=True).distinct()
    
    ProjectLog.objects.create(
        project_id=project_id,
        level='info',
        message=f"Starting spec file generation for {packages.count()} packages"
    )
    
    for package in packages:
        # Force regeneration to update existing specs; don't auto-fetch (sources already present)
        if respect_source_skips:
            generate_spec_file_task.delay(
                package.id, force=True, auto_fetch=False, respect_source_skips=True,
            )
        else:
            generate_spec_file_task.delay(package.id, force=True, auto_fetch=False)
    
    logger.info(f"Triggered spec file generation for {packages.count()} packages in project {project_id}")


@shared_task
def check_package_updates_task(project_id: int):
    """
    Check for updates to packages in a project
    
    Args:
        project_id: ID of the project
    """
    from backend.apps.packages.models import Package
    
    packages = Package.objects.filter(project_id=project_id).exclude_releases().filter(git_requirement='')
    
    pypi_client = PyPIClient()
    updates_found = 0
    
    for package in packages:
        latest_version = pypi_client.get_latest_version(package.name)
        
        if latest_version and latest_version != package.version:
            package.latest_version = latest_version
            package.save()
            updates_found += 1
            logger.info(f"Update available for {package.name}: {package.version} -> {latest_version}")
    
    logger.info(f"Found {updates_found} package updates for project {project_id}")
    return updates_found


@shared_task(bind=True, name='fetch_package_source_task', max_retries=12)
def fetch_package_source_task(self, package_id: int, auto_build: bool = False):
    """
    Fetch source files for a package
    
    Args:
        package_id: ID of the package
        auto_build: If True, queue a build task after successful source fetch
    """
    from backend.apps.builds.concurrency import task_limiter
    from backend.apps.packages.models import Package, SpecFileRevision
    from backend.apps.projects.tasks import log_project
    from django.conf import settings
    from pathlib import Path
    from backend.plugins.builders.mock import MockBuilder
    
    try:
        # Acquire job slot with concurrency limiting
        with task_limiter.try_acquire(f"fetch_{package_id}"):
            package = Package.objects.get(id=package_id)
            from backend.apps.projects.cleanup_review import package_cleanup_pending
            if package_cleanup_pending(package):
                logger.info("Skipping source fetch pending package removal: %s", package_id)
                return

            if package.distribution_selection:
                logger.info("Skipping source fetch for distribution package %s", package_id)
                return
            if package.source_update_spec_pending:
                message = 'Source update requires a new spec before fetching sources.'
                log_package(package_id, 'warning', message)
                logger.warning('%s Package %s', message, package_id)
                return
            if package.is_release:
                from backend.apps.releases.tasks import prepare_release_sources_task
                prepare_release_sources_task.delay(package_id=package_id, auto_build=auto_build)
                return

            if package.git_requirement:
                from backend.apps.packages.git_sources import refresh_git_source
                _, new_dependencies = refresh_git_source(package)
                for dependency_id in new_dependencies:
                    prepare_discovered_dependency_task.delay(dependency_id, auto_build=False)
                log_package(package_id, 'info', f'Fetched Git commit {package.git_commit}')
                send_package_update(package_id)
                if auto_build:
                    Package.objects.filter(pk=package_id, build_status='not_built').update(build_status='pending')
                    build_single_package_task.delay(package_id)
                return
            
            # Check if spec file exists
            spec_revision = SpecFileRevision.objects.filter(
                package=package
            ).order_by('-created_at').first()
            
            if not spec_revision:
                log_package(package_id, 'error', "No spec file found, generate one first")
                logger.error(f"No spec file for package {package_id}")
                return

            spec_revision = _ensure_spec_source0_macro(package, spec_revision, reason='source-fetch')
            
            log_project(package.project_id, 'debug', f"Fetching sources for {package.name}...")
            log_package(package_id, 'info', f"Starting source fetching...")
            
            # Prepare directory for sources
            sources_dir = package.source_directory
            sources_dir.mkdir(parents=True, exist_ok=True)
            
            # Write spec file temporarily
            spec_file = sources_dir / f"{package.name}.spec"
            spec_file.write_text(spec_revision.content)
            
            # Initialize builder and fetch sources
            builder = MockBuilder(settings)
            
            log_package(package_id, 'debug', f"Fetching sources from spec file...")
            fetch_result = builder.fetch_sources(
                spec_file=str(spec_file),
                sources_dir=str(sources_dir)
            )
            
            from backend.core.source_archives import is_source_archive, valid_source_archive

            has_source_archive = any(
                path.is_file() and is_source_archive(path.name) and valid_source_archive(path)
                for path in sources_dir.iterdir()
            )
            if fetch_result.success and has_source_archive:
                log_project(package.project_id, 'debug', f"Sources fetched for {package.name}")
                log_package(package_id, 'info', f"Sources successfully fetched")
                logger.info(f"Sources fetched for package {package_id}")

                # Persist fetch timestamp so source_fetched returns True from the DB
                from django.utils import timezone as _tz
                package.sources_fetched_at = _tz.now()
                package.save(update_fields=['sources_fetched_at'])

                # Send WebSocket update to refresh UI with new source status
                send_package_update(package_id)

                if auto_build:
                    try:
                        Package.objects.filter(pk=package_id, build_status='not_built').update(build_status='pending')
                        build_single_package_task.delay(package_id)
                        log_package(package_id, 'info', 'Sources fetched; build queued automatically')
                        logger.info(f"Auto-queued build after fetch for package {package_id}")
                    except Exception as build_err:
                        logger.warning(f"Failed to auto-queue build after fetch for package {package_id}: {build_err}")
            else:
                error_message = fetch_result.error_message or (
                    'Source fetch completed without producing a valid source archive'
                    if fetch_result.success
                    else 'Unknown source fetch error'
                )
                log_project(package.project_id, 'error', f"Failed to fetch sources for {package.name}: {error_message}")
                log_package(package_id, 'error', f"Source fetching failed: {error_message}")
                logger.error(f"Source fetching failed for package {package.name}: {error_message}")
    
    except TimeoutError as e:
        # Could not acquire job slot
        log_package(package_id, 'warning', f"Waiting for available job slot: {str(e)}")
        logger.warning(f"Source fetch {package_id} could not acquire slot: {e}")
        raise self.retry(
            exc=e,
            countdown=min(30 * (2 ** self.request.retries), 300),
            max_retries=12,
        )
        
    except Package.DoesNotExist:
        logger.error(f"Package {package_id} not found")
    except Exception as e:
        logger.exception(f"Error fetching sources for package {package_id}: {e}")
        log_package(package_id, 'error', f"Error fetching sources: {str(e)}")


_SLOT_WAIT_STATUSES = ('pending', 'waiting_for_deps', 'dep_build_pending', 'missing_packages')


@shared_task
def delete_build_pods_task(package_id: int):
    """Stop a cancelled build's pod (the web pod has no Kubernetes credentials)."""
    from backend.plugins.builders.pod import delete_build_pods
    delete_build_pods(package_id)


class _BuildSlotUnavailable(Exception):
    pass


@contextmanager
def _claim_build_slot(package_id):
    from backend.apps.builds.concurrency import limiter

    with ExitStack() as stack:
        try:
            stack.enter_context(limiter.try_acquire(f"build_package_{package_id}"))
        except TimeoutError as exc:
            raise _BuildSlotUnavailable from exc
        yield


def _still_waiting_for_build_slot(package_id: int) -> bool:
    """A re-queued slot wait continues only while the package is still queued.

    Cancelling a waiting build resets it to ``not_built``; that must end the
    wait instead of being overwritten back to ``pending``.
    """
    from backend.apps.packages.models import Package

    status = Package.objects.filter(id=package_id).values_list('build_status', flat=True).first()
    if status not in _SLOT_WAIT_STATUSES:
        logger.info(f"Build {package_id}: stopped waiting for build slot (status={status})")
        return False
    return True


@shared_task(
    bind=True, max_retries=3,
    soft_time_limit=settings.BUILD_TASK_SOFT_TIME_LIMIT,
    time_limit=settings.BUILD_TASK_TIME_LIMIT,
)
def build_single_package_task(self, package_id: int, slot_wait: bool = False, autofix_token: str = ''):
    """
    Build a single package and update its build status
    
    Args:
        package_id: ID of the package to build
        slot_wait: True when re-queued while waiting for a free build slot
        autofix_token: Identifies a queued AI rebuild; stale requests are ignored.
    """
    from backend.plugins.builders import get_builder
    from backend.core.error_analyzer import BuildErrorAnalyzer
    from pathlib import Path
    import shutil
    from django.utils import timezone
    
    if autofix_token:
        from .models import Package
        if not Package.objects.filter(
            pk=package_id, build_status='pending',
            autofix_context__token=autofix_token, autofix_context__phase='rebuild',
        ).exists():
            logger.info("Ignoring obsolete AI rebuild for package %s", package_id)
            return

    if slot_wait and not _still_waiting_for_build_slot(package_id):
        return

    try:
        # Non-blocking slot acquisition — don't tie up the Celery worker waiting
        with _claim_build_slot(package_id):
            from backend.apps.packages.models import Package, SpecFileRevision
            from backend.apps.projects.tasks import log_project
            
            from backend.apps.packages.version_invalidation import lock_project_builds
            from backend.apps.projects.cleanup_review import package_cleanup_pending
            project_id = Package.objects.values_list('project_id', flat=True).get(pk=package_id)
            with lock_project_builds(project_id):
                from django.core.cache import cache
                from backend.apps.projects.source_update import source_review_apply_lock_key
                if cache.get(source_review_apply_lock_key(project_id)):
                    logger.info('Deferring package build %s while a source update is applying.', package_id)
                    build_single_package_task.apply_async(
                        args=[package_id],
                        kwargs={'slot_wait': True, 'autofix_token': autofix_token},
                        countdown=30,
                    )
                    return
                package = Package.objects.get(pk=package_id)
                if package.project.source_update_graph_pending:
                    logger.info('Deferring build %s until source dependency resolution.', package_id)
                    build_single_package_task.apply_async(
                        args=[package_id],
                        kwargs={'slot_wait': True, 'autofix_token': autofix_token},
                        countdown=30,
                    )
                    return
                if package_cleanup_pending(package):
                    logger.info("Ignoring build pending package removal: %s", package_id)
                    build_single_package_task.apply_async(
                        args=[package_id],
                        kwargs={'slot_wait': True, 'autofix_token': autofix_token},
                        countdown=30,
                    )
                    return
                if package.source_update_spec_pending:
                    message = 'Source update requires a new spec before building.'
                    if package.build_status in _SLOT_WAIT_STATUSES:
                        package.build_status = 'failed'
                        package.build_error_message = message
                        package.save(update_fields=['build_status', 'build_error_message'])
                        log_package(package_id, 'error', message)
                        send_package_update(package_id)
                    logger.warning('%s Package %s', message, package_id)
                    return
            if package.distribution_selection:
                logger.info("Ignoring build for distribution-provided package %s", package_id)
                return
            if package.build_status not in _SLOT_WAIT_STATUSES:
                logger.info("Ignoring unqueued build for package %s", package_id)
                return
            continuation = package.autofix_context
            if autofix_token and (
                continuation.get('token') != autofix_token
                or continuation.get('phase') != 'rebuild'
                or package.build_status != 'pending'
            ):
                logger.info("Ignoring obsolete AI rebuild for package %s", package_id)
                return
            if continuation.get('phase') != 'rebuild':
                continuation = {}
            package.autofix_context = {}
            project = package.project
            rhel_version = project.rhel_version

            if package.git_requirement:
                from backend.apps.packages.git_sources import refresh_git_source
                changed, new_dependencies = refresh_git_source(package, allow_queued_package=True)
                for dependency_id in new_dependencies:
                    prepare_discovered_dependency_task.delay(dependency_id, auto_build=False)
                if changed:
                    autofix_token = ''
                    continuation = {}
                log_package(package_id, 'info', f'Building Git commit {package.git_commit}')

            if _defer_known_dependency_blockers(package):
                return
            previous_version = package.version
            previous_git_commit = package.git_commit
            with lock_project_builds(project.id):
                package.refresh_from_db()
                from django.core.cache import cache
                from backend.apps.projects.source_update import source_review_apply_lock_key
                if (
                    package.project.source_update_graph_pending
                    or cache.get(source_review_apply_lock_key(project.id))
                ):
                    build_single_package_task.apply_async(
                        args=[package_id],
                        kwargs={'slot_wait': True, 'autofix_token': autofix_token},
                        countdown=30,
                    )
                    return
                if package_cleanup_pending(package):
                    build_single_package_task.apply_async(
                        args=[package_id],
                        kwargs={'slot_wait': True, 'autofix_token': autofix_token},
                        countdown=30,
                    )
                    return
                if package.source_update_spec_pending:
                    message = 'Source update requires a new spec before building.'
                    package.build_status = 'failed'
                    package.build_error_message = message
                    package.save(update_fields=['build_status', 'build_error_message'])
                    log_package(package_id, 'error', message)
                    send_package_update(package_id)
                    return
                if (
                    package.version != previous_version
                    or package.git_commit != previous_git_commit
                    or package.distribution_selection
                    or package.build_status not in _SLOT_WAIT_STATUSES
                    or (autofix_token and (
                        package.build_status != 'pending'
                        or package.autofix_context.get('token') != autofix_token
                        or package.autofix_context.get('phase') != 'rebuild'
                    ))
                ):
                    logger.info("Ignoring superseded build for package %s", package_id)
                    return
                from backend.apps.packages.distribution_conversion import dependency_satisfied
                unavailable = [
                    relation.depends_on.name
                    for relation in package.dependencies.select_related('depends_on__project')
                    if relation.depends_on.distribution_selection
                    and not dependency_satisfied(relation.depends_on)
                ]
                if unavailable:
                    package.build_status = 'waiting_for_deps'
                    package.build_error_message = 'Distribution provider requires review: ' + ', '.join(unavailable)
                    package.save(update_fields=['build_status', 'build_error_message'])
                    send_package_update(package_id)
                    return
                package.archive_build_logs()
                package.autofix_context = {}
                package.build_status = 'building'
                package.build_started_at = timezone.now()
                package.build_completed_at = None
                package.build_error_message = ''
                package.build_dependency_repo_url = ''
                package.srpm_path = ''
                package.rpm_path = ''
                package.rpm_metadata = []
                package.rpm_metadata_error = ''
                package.save()
                if package.git_requirement:
                    from backend.apps.packages.models import GitBuildSource
                    GitBuildSource.objects.create(
                        package=package, requirement=package.git_requirement,
                        commit=package.git_commit, archive_sha256=package.git_archive_sha256,
                        python_version=package.git_python_version, started_at=package.build_started_at,
                    )

            log_project(project.id, 'info', f"Starting build for {package.name} (RHEL {rhel_version})...")
            log_package(package_id, 'info', f"Starting build for RHEL {rhel_version}...")
            send_package_update(package_id)
            
            # Get builder
            builder = get_builder('mock')
            
            if not builder or not builder.is_available():
                package.build_status = 'failed'
                package.build_completed_at = timezone.now()
                package.build_error_message = (
                    "Mock builder is not available. "
                    "Mock is required for building RPM packages. "
                    "Please install Mock: sudo dnf install mock && sudo usermod -a -G mock $USER\n"
                    "See docs/MOCK_SETUP.md for complete setup instructions."
                )
                package.save()
                send_package_update(package_id)
                log_project(project.id, 'error', f"Build failed for {package.name}: Mock not available")
                log_package(package_id, 'error', "Mock builder not available")
                logger.error(f"Mock builder not available for package {package_id}")
                return
            
            # Get spec file
            spec_revision = SpecFileRevision.objects.filter(
                package=package
            ).order_by('-created_at').first()
            
            if not spec_revision:
                package.build_status = 'pending'
                package.build_completed_at = timezone.now()
                package.build_error_message = 'No spec file found - queued spec generation'
                package.save()
                send_package_update(package_id)
                log_project(project.id, 'warning', f"Spec missing for {package.name}; queued spec generation and rebuild")
                log_package(package_id, 'warning', 'No spec file found - queued spec generation and rebuild')
                logger.warning(f"No spec file for package {package_id}; queuing generation")
                generate_spec_file_task.delay(package_id, force=True, auto_fetch=False, auto_build=True)
                return

            if package.git_requirement:
                from backend.core.git_spec import validate_git_source_spec
                validate_git_source_spec(spec_revision.content, package.name, package.git_commit)
            spec_revision = _ensure_spec_source0_macro(package, spec_revision, reason='build-start')
            spec_revision = _ensure_dependency_spec_rules(package, spec_revision)
            
            # Prepare build directory
            build_dir = Path(settings.REQPM['BUILD_DIR']) / 'package_builds' / str(package_id)
            build_dir.mkdir(parents=True, exist_ok=True)

            # Delete any stale log files from a previous build so the live consumer
            # doesn't re-stream old content on this fresh build.
            _delete_build_log_files(build_dir)

            # The RPMs carry the build number as their release, so that a new
            # build replaces an installed one. It only counts once the build succeeds.
            from backend.apps.packages.build_retention import (
                adopt_existing_build, record_build, remove_from_project_repository,
                remove_other_results, stamp_build_number,
            )
            adopt_existing_build(package)
            build_number = package.build_number + 1
            # Results are named after their build, so leftovers would be taken for this build's.
            for leftover in [*build_dir.glob('RPMS/*.rpm'), *build_dir.glob('SRPMS/*.rpm')]:
                leftover.unlink(missing_ok=True)

            spec_file = build_dir / f"{package.name}.spec"
            
            # Copy sources from project source directory to build directory
            # NOTE: skip .spec files — the authoritative spec comes from SpecFileRevision,
            # and any stale .spec in the sources dir must not overwrite it.
            sources_dir = package.source_directory

            if package.git_requirement:
                import hashlib
                source_path = Path(package.source_path)
                if not source_path.is_file():
                    raise ValueError(f'Git source archive is missing for commit {package.git_commit}')
                with source_path.open('rb') as source_file:
                    checksum = hashlib.file_digest(source_file, 'sha256').hexdigest()
                if checksum != package.git_archive_sha256:
                    raise ValueError(f'Git source archive checksum mismatch for commit {package.git_commit}')

            if package.is_release and not package.source_fetched:
                from backend.apps.releases.models import Release
                from backend.apps.releases.tasks import prepare_release_sources
                _release = Release.objects.filter(package_id=package.id).first()
                if _release is not None:
                    log_package(package_id, 'info', "Release sources missing; preparing them from git")
                    try:
                        prepare_release_sources(_release)
                    except Exception as prep_exc:
                        package.build_status = 'failed'
                        package.build_completed_at = timezone.now()
                        package.build_error_message = f"Release source preparation failed: {prep_exc}"
                        package.save()
                        send_package_update(package_id)
                        log_package(package_id, 'error', package.build_error_message)
                        return
            
            if not sources_dir.exists():
                logger.warning(f"Sources not found for {package.name} at {sources_dir}; creating and fetching")
                log_package(package_id, 'warning', "Sources not found locally; fetching from spec")
                sources_dir.mkdir(parents=True, exist_ok=True)
                try:
                    temp_spec = sources_dir / f"{package.name}.spec"
                    temp_spec.write_text(spec_revision.content)
                    fetch_result = builder.fetch_sources(
                        spec_file=str(temp_spec),
                        sources_dir=str(sources_dir),
                    )
                    if not fetch_result.success:
                        package.build_status = 'failed'
                        package.build_completed_at = timezone.now()
                        package.build_error_message = (
                            f"Failed to fetch sources for missing source directory: {fetch_result.error_message}"
                        )
                        package.save()
                        send_package_update(package_id)
                        log_project(project.id, 'error', f"Build failed for {package.name}: Source fetch failed")
                        log_package(package_id, 'error', f"Source fetch failed: {fetch_result.error_message}")
                        logger.error(f"Source fetch failed for {package.name}: {fetch_result.error_message}")
                        return
                except Exception as fetch_exc:
                    package.build_status = 'failed'
                    package.build_completed_at = timezone.now()
                    package.build_error_message = f"Failed to fetch sources for missing source directory: {fetch_exc}"
                    package.save()
                    send_package_update(package_id)
                    log_project(project.id, 'error', f"Build failed for {package.name}: Source fetch raised exception")
                    log_package(package_id, 'error', f"Source fetch exception: {fetch_exc}")
                    logger.error(f"Source fetch exception for {package.name}: {fetch_exc}")
                    return
            
            # Release templates may need to fetch or vendor sources with network access.
            if package.is_release:
                from backend.apps.releases.tasks import run_release_prepare
                try:
                    spec_revision = run_release_prepare(
                        package, spec_revision, sources_dir, builder,
                        mock_target(rhel_version, project.enable_epel),
                    )
                except Exception as prep_exc:
                    logger.warning("Release prepare failed for %s", package.name, exc_info=True)
                    package.build_status = 'failed'
                    package.build_completed_at = timezone.now()
                    package.build_error_message = str(prep_exc)
                    package.save()
                    send_package_update(package_id)
                    log_package(package_id, 'error', package.build_error_message)
                    return

            # Copy all source files to build directory (excluding .spec files).
            # Then ensure SourceN filenames expected by the spec are present as aliases.
            # This avoids failures where fetched source filenames (often normalized by PyPI)
            # differ from the tarball name referenced by Source0 in the spec.
            logger.info(f"Copying sources for {package.name} from {sources_dir} to {build_dir}")
            import re
            from backend.core.source_archives import ARCHIVE_SUFFIXES, is_source_archive, parse_pypi_source, valid_source_archive
            try:
                def _copy_sources_and_create_aliases() -> tuple[list[Path], list[str]]:
                    copied = []
                    for source_file in sources_dir.glob('*'):
                        if source_file.is_file() and source_file.suffix != '.spec' \
                                and not source_file.name.startswith('.reqpm'):
                            if is_source_archive(source_file.name) and not valid_source_archive(source_file):
                                log_package(package_id, 'warning', f"Invalid source archive: {source_file.name}")
                                logger.warning("Skipping invalid source archive: %s", source_file)
                                continue
                            dest_path = build_dir / source_file.name
                            shutil.copy2(source_file, dest_path)
                            copied.append(dest_path)
                            logger.debug(f"Copied {source_file.name}")

                    # Derive expected SourceN filenames from spec content.
                    expected_source_names = []
                    for line in spec_revision.content.splitlines():
                        m = re.match(r'^Source\d*:\s*(.+)$', line.strip())
                        if not m:
                            continue
                        source_expr = m.group(1).strip()

                        if source_expr.startswith('%{pypi_source'):
                            pypi_name, source_version, extension, _ = parse_pypi_source(
                                source_expr, package.python_name or package.name, package.version,
                            )
                            expected_source_names.append(f"{pypi_name}-{source_version}.{extension}")
                            continue

                        # Ignore unsupported macros we cannot expand reliably.
                        if source_expr.startswith('%{'):
                            continue

                        # Plain path or URL basename.
                        source_token = source_expr.split()[0]
                        source_token = source_token.split('?', 1)[0].split('#', 1)[0]
                        expected_source_names.append(Path(source_token).name)

                    # Ensure expected source filenames exist by creating aliases when needed.
                    if expected_source_names:
                        tar_candidates = [p for p in copied if is_source_archive(p.name)]
                        copied_names = {p.name for p in copied}

                        def normalized_archive_name(name):
                            lower = name.lower()
                            suffix = next((ext for ext in ARCHIVE_SUFFIXES if lower.endswith(ext)), None)
                            if not suffix:
                                return None
                            return re.sub(r'[-_.]+', '-', lower[:-len(suffix)]), suffix

                        for expected in dict.fromkeys(expected_source_names):
                            expected_path = build_dir / expected
                            if expected in copied_names:
                                continue
                            normalized = normalized_archive_name(expected)
                            candidates = [
                                p for p in tar_candidates
                                if normalized and normalized_archive_name(p.name) == normalized
                            ]
                            if len(candidates) == 1:
                                candidate = candidates[0]
                                shutil.copy2(candidate, expected_path)
                                logger.info(f"Created source alias: {candidate.name} -> {expected}")
                                log_package(package_id, 'debug', f"Created source alias: {candidate.name} -> {expected}")
                                copied.append(expected_path)

                    return copied, list(dict.fromkeys(expected_source_names))

                def _missing_expected(copied, expected):
                    copied_names = {path.name for path in copied}
                    return [name for name in expected if name not in copied_names]

                copied_sources, expected_names = _copy_sources_and_create_aliases()
                missing_expected = _missing_expected(copied_sources, expected_names)
                if missing_expected or not any(is_source_archive(p.name) for p in copied_sources):
                    # Some failed packages have an existing sources directory but no
                    # source archives in it (or only stale wrong-version archives);
                    # fetch the correct version directly from SourceN spec entries.
                    reason = f"missing expected archives: {missing_expected}" if missing_expected else "no source archives found"
                    log_package(package_id, 'warning', f"Sources stale or missing ({reason}); fetching from spec")
                    temp_spec = sources_dir / f"{package.name}.spec"
                    temp_spec.write_text(spec_revision.content)
                    fetch_result = builder.fetch_sources(
                        spec_file=str(temp_spec),
                        sources_dir=str(sources_dir),
                    )
                    if not fetch_result.success:
                        raise RuntimeError(fetch_result.error_message or "Source fetch failed")

                    copied_sources, expected_names = _copy_sources_and_create_aliases()
                    missing_expected = _missing_expected(copied_sources, expected_names)
                    if missing_expected:
                        raise RuntimeError(f"Expected sources not found after source fetch: {', '.join(missing_expected)}")
                    if not any(is_source_archive(p.name) for p in copied_sources):
                        raise RuntimeError("No source archives found after source fetch")

            except Exception as e:
                package.build_status = 'failed'
                package.build_completed_at = timezone.now()
                package.build_error_message = f"Failed to copy sources: {str(e)}"
                package.save()
                send_package_update(package_id)
                log_project(project.id, 'error', f"Build failed for {package.name}: Failed to copy sources")
                log_package(package_id, 'error', f"Failed to copy sources: {str(e)}")
                logger.error(f"Failed to copy sources for {package.name}: {e}")
                return
            
            # Write spec file AFTER copying sources so it is never overwritten by a
            # stale .spec that may exist in the sources directory.
            spec_file.write_text(stamp_build_number(spec_revision.content, build_number))
            logger.info(f"Wrote spec file: {spec_file} (revision {spec_revision.id})")
            
            # Auto-derive mock config from RHEL version
            target = mock_target(rhel_version, project.enable_epel)
            
            logger.info(f"Building {package.name} with Mock config: {target}")
            
            # Validate target
            if not builder.validate_target(target):
                package.build_status = 'failed'
                package.build_completed_at = timezone.now()
                package.build_error_message = f"Invalid build target: {target}"
                package.save()
                send_package_update(package_id)
                log_project(project.id, 'error', f"Build failed for {package.name}: Invalid target {target}")
                log_package(package_id, 'error', f"Invalid build target: {target}")
                logger.error(f"Invalid target {target} for package {package_id}")
                return
            
            # Build SRPM first
            logger.info(f"Building SRPM for {package.name}")
            log_package(package_id, 'info', "Building SRPM...")
            
            srpm_result = builder.build_srpm(
                spec_file=str(spec_file),
                sources_dir=str(build_dir),
                output_dir=str(build_dir / 'SRPMS'),
                target=target
            )
            
            if not srpm_result.success:
                # Check if this is a spec-stage issue that can be auto-fixed
                srpm_log = srpm_result.log_output or ''
                fixed_srpm_spec_issue = package.autofix_enabled and not _has_unavailable_build_dependencies(
                    package, srpm_log, srpm_result.root_log_output or '',
                ) and (
                    _detect_and_fix_directory_mismatch(package_id, srpm_log)
                    or _detect_and_fix_pyproject_save_files_invalid_m_option(package_id, srpm_log)
                )
                if fixed_srpm_spec_issue:
                    # Spec file was regenerated, retry the build
                    logger.info(f"Retrying build for {package.name} after fixing SRPM-stage spec issue")
                    log_package(package_id, 'info', 'Retrying build with regenerated spec file...')
                    
                    # Preserve the failed attempt before starting a clean retry.
                    package.build_log = srpm_result.log_output or ''
                    package.build_root_log = srpm_result.root_log_output or ''
                    package.build_state_log = srpm_result.state_log_output or ''
                    package.archive_build_logs()
                    package.save()
                    _delete_build_log_files(build_dir)
                    
                    # Re-fetch the package and spec
                    package.refresh_from_db()
                    spec_revision = SpecFileRevision.objects.filter(
                        package=package
                    ).order_by('-created_at').first()
                    
                    if spec_revision:
                        spec_revision = _ensure_spec_source0_macro(package, spec_revision, reason='build-retry-srpm')
                        # Write the new spec file
                        spec_file = build_dir / f"{package.name}.spec"
                        spec_file.write_text(stamp_build_number(spec_revision.content, build_number))
                        logger.info(f"Updated spec file for {package.name}")
                        
                        # Retry SRPM build with new spec
                        logger.info(f"Retrying SRPM build for {package.name}")
                        log_package(package_id, 'info', "Rebuilding SRPM with fixed spec...")
                        
                        srpm_result = builder.build_srpm(
                            spec_file=str(spec_file),
                            sources_dir=str(build_dir),
                            output_dir=str(build_dir / 'SRPMS'),
                            target=target
                        )
                        
                        # If it still fails after retry, fall through to normal error handling
                        if not srpm_result.success:
                            logger.warning(f"SRPM build still failed after SRPM-stage spec fix for {package.name}")
                
                # If still failing (or wasn't a directory mismatch), handle as normal error
                if not srpm_result.success:
                    package.build_completed_at = timezone.now()
                    package.build_error_message = f"SRPM build failed: {srpm_result.error_message}"
                    package.build_log = srpm_result.log_output
                    package.build_root_log = srpm_result.root_log_output
                    package.build_state_log = srpm_result.state_log_output or ''
                    # Analyze build log for structured errors (combine build.log + root.log)
                    try:
                        analyzer = BuildErrorAnalyzer()
                        combined_log = (srpm_result.log_output or '') + '\n' + (srpm_result.root_log_output or '')
                        errors = analyzer.analyze(combined_log)
                        package.analyzed_errors = [
                            {'category': e.category, 'message': e.message, 'suggestion': e.suggestion, 'items': e.items}
                            for e in errors
                        ]
                    except Exception as analyze_err:
                        logger.warning(f"Error analyzing build log for {package.name}: {analyze_err}")
                        package.analyzed_errors = []
                    # Use specific status if missing packages were detected
                    missing_cats = {'Missing Packages', 'Missing Dependencies', 'Missing Python Modules', 'Missing Header Files', 'Missing Rust/Cargo', 'Missing Python Wheel', 'Missing GCC'}
                    if any(e.get('category') in missing_cats for e in package.analyzed_errors):
                        package.build_status = _resolve_missing_dep_status(package, project)
                        package.save()
                        # Auto-add missing dependencies to transitive dependency list
                        try:
                            auto_add_missing_dependencies(package_id)
                        except Exception as auto_add_err:
                            logger.warning(f"Error auto-adding dependencies for {package.name}: {auto_add_err}")
                    else:
                        package.build_status = 'failed'
                        package.save()
                    send_package_update(package_id)
                    log_project(project.id, 'error', f"Build failed for {package.name}: SRPM build failed")
                    log_package(package_id, 'error', f"SRPM build failed: {srpm_result.error_message}")
                    logger.error(f"SRPM build failed for {package.name}: {srpm_result.error_message}")
                    return
            
            # Build RPM
            logger.info(f"Building RPM for {package.name}")
            log_package(package_id, 'info', "Building RPM...")

            # Ensure all already-built packages in this project are available
            # as build dependencies by pointing mock at the project-local repo.
            local_repo_dir = _update_project_local_repo(project.id, [], rhel_version=rhel_version)

            if local_repo_dir and Path(local_repo_dir).exists():
                package.build_dependency_repo_url = f"file://{Path(local_repo_dir).resolve()}"
            else:
                package.build_dependency_repo_url = ''
            package.save(update_fields=['build_dependency_repo_url'])
            send_package_update(package_id)

            arch = 'x86_64'
            _release_network = True
            if package.is_release:
                _release = getattr(package, 'owning_release', None)
                _release_network = bool(_release and _release.enable_network)
            build_unique_ext = f"pkg{package_id}-{int(time.time() * 1000)}"
            rpm_result = builder.build_rpm(
                srpm_path=srpm_result.srpm_path,
                output_dir=str(build_dir / 'RPMS'),
                target=target,
                arch=arch,
                unique_ext=build_unique_ext,
                local_repo_dir=local_repo_dir,
                project_id=project.id,
                package_id=package_id,
                enable_network=_release_network,
                prefer_local_repo=package.is_release,
                external_repositories=project.build_repositories,
                **({'build_target': package.build_target} if package.build_target != 'auto' else {}),
            )
            
            # Fixer loop — keep applying rule-based and AI fixes until the build
            # succeeds, no fixer applies, or SRPM reconstruction fails.
            # _ai_fix_count tracks AI attempts this rebuild; AI's own max_attempts
            # setting caps how many AI revisions are created per build run.
            _ai_fix_count = continuation.get('ai_attempt', 0)
            _fix_attempt = continuation.get('fix_attempt', 0)
            _MAX_FIX_ATTEMPTS = 10  # safety cap
            ai_fix_revision_ids: list[int] = continuation.get('revision_ids', [])
            _autofix_state = _restore_autofix_state(continuation['state']) if continuation else _new_autofix_state(package)
            if not rpm_result.success and not package.autofix_enabled:
                log_package(
                    package_id, 'info',
                    'Autofixing is deactivated for this package; skipping automatic fixes',
                )
            while (
                not rpm_result.success
                and not rpm_result.resource_failure
                and package.autofix_enabled
                and _fix_attempt < _MAX_FIX_ATTEMPTS
            ):
                if _has_unavailable_build_dependencies(
                    package, rpm_result.log_output or '', rpm_result.root_log_output or '',
                ):
                    log_package(
                        package_id, 'info',
                        'Build dependencies are unavailable; resolving dependencies before spec or AI fixes',
                    )
                    break

                if package.build_status != 'fixing':
                    package.build_status = 'fixing'
                    package.save(update_fields=['build_status'])
                    send_package_update(package_id)

                package.build_log = rpm_result.log_output or ''
                package.build_root_log = rpm_result.root_log_output or ''
                package.build_state_log = rpm_result.state_log_output or ''
                package.save(update_fields=['build_log', 'build_root_log', 'build_state_log'])

                if not _has_fixable_build_signals(rpm_result.log_output or '', rpm_result.root_log_output or ''):
                    logger.warning(
                        f"Skipping auto-fix loop for {package.name}: logs do not contain fixable failure signals"
                    )
                    break

                _log = rpm_result.log_output or ''
                _root = rpm_result.root_log_output or ''
                _both = _log + '\n' + _root
                fixers = [
                    ('directory_mismatch', lambda: _detect_and_fix_directory_mismatch(package_id, _log)),
                    ('missing_build_files', lambda: _detect_and_fix_missing_build_files(package_id, _log)),
                    ('unpackaged_files', lambda: _detect_and_fix_unpackaged_files(package_id, _log)),
                    ('missing_files_section_paths', lambda: _detect_and_fix_missing_files_section_paths(package_id, _log)),
                    ('invalid_buildrequires', lambda: _detect_and_fix_invalid_buildrequires(package_id, _both)),
                    ('missing_distinfo_glob', lambda: _detect_and_fix_missing_distinfo_glob(package_id, _log)),
                    ('standard_rpath', lambda: _detect_and_fix_standard_rpath(package_id, _log)),
                    ('poetry_union_requirement', lambda: _detect_and_fix_poetry_union_requirement(package_id, _log)),
                    ('pyproject_save_files_invalid_m', lambda: _detect_and_fix_pyproject_save_files_invalid_m_option(package_id, _log)),
                    ('wrong_module_glob', lambda: _detect_and_fix_wrong_module_glob(package_id, _log)),
                    ('missing_header_files', lambda: _detect_and_fix_missing_header_files(package_id, _log)),
                    ('noarch_sitearch_mismatch', lambda: _detect_and_fix_noarch_sitearch_mismatch(package_id, _log)),
                    ('pyproject_save_files_auto', lambda: _detect_and_fix_pyproject_save_files_auto(package_id, _log)),
                    ('sitearch_files_entry', lambda: _detect_and_fix_sitearch_files_entry(package_id, _log)),
                    ('ambiguous_python_shebang', lambda: _detect_and_fix_ambiguous_python_shebang(package_id, _log)),
                    ('duplicate_files_empty_debugsource', lambda: _detect_and_fix_duplicate_files_and_empty_debugsource(package_id, _log)),
                    ('spec_errors', lambda: _detect_and_fix_spec_errors(package_id, _log)),
                    ('self_buildrequires', lambda: _detect_and_fix_self_buildrequires(package_id, _log, _root)),
                    ('bad_setuptools_requires', lambda: _detect_and_fix_bad_setuptools_requires(package_id, _log, _root)),
                    ('no_pip_in_chroot', lambda: _detect_and_fix_no_pip_in_chroot(package_id, _log)),
                    ('pyproject_buildrequires_no_runtime', lambda: _detect_and_fix_pyproject_buildrequires_no_runtime(package_id, _both)),
                    ('pyproject_license_keyerror', lambda: _detect_and_fix_pyproject_license_keyerror(package_id, _both)),
                    ('extras_in_buildrequires', lambda: _detect_and_fix_extras_in_buildrequires(package_id, _both, _root)),
                    ('dependency_runtime_requires', lambda: _detect_and_fix_dependency_runtime_requires(package_id, _log, _root)),
                    ('vcs_version_failure', lambda: _detect_and_fix_vcs_version_failure(package_id, _log)),
                    ('platformdirs_version_tuple', lambda: _detect_and_fix_platformdirs_version_tuple(package_id, _log)),
                    ('rustc_version_mismatch', lambda: _detect_and_fix_rustc_version_mismatch(package_id, _both)),
                    ('missing_cc_linker', lambda: _detect_and_fix_missing_cc_linker(package_id, _log)),
                    ('missing_c_compiler', lambda: _detect_and_fix_missing_c_compiler(package_id, _both)),
                    ('system_build_tools', lambda: _detect_and_fix_system_build_tools(package_id, _log, _root)),
                ]
                applied_fixer = _run_autofix_round(package, fixers, _autofix_state)
                fixed = applied_fixer is not None
                if not fixed:
                    from backend.core.ai_fixer import get_config, is_enabled
                    if (
                        is_enabled()
                        and _AI_FIXER_NAME not in _autofix_state['exhausted']
                        and _ai_fix_count < get_config()['max_attempts']
                    ):
                        _queue_ai_fix(
                            package, _autofix_state, _ai_fix_count,
                            _fix_attempt, ai_fix_revision_ids,
                        )
                        return
                    break

                _fix_attempt += 1
                logger.info(f"Retrying build for {package.name} after auto-fix (attempt {_fix_attempt})")
                log_package(package_id, 'info', f'Retrying full build with regenerated spec file (attempt {_fix_attempt})...')

                # Preserve the failed attempt and clear old disk logs before retry.
                package.archive_build_logs()
                package.save()
                _delete_build_log_files(build_dir)

                # Re-fetch the package and spec
                package.refresh_from_db()
                spec_revision = SpecFileRevision.objects.filter(
                    package=package
                ).order_by('-created_at').first()

                if not spec_revision:
                    break

                spec_revision = _ensure_spec_source0_macro(package, spec_revision, reason='build-retry-loop')

                # Write the new spec file
                spec_file = build_dir / f"{package.name}.spec"
                spec_file.write_text(stamp_build_number(spec_revision.content, build_number))
                logger.info(f"Updated spec file for {package.name}")

                if 'BUILD_SUBDIR' in spec_revision.content:
                    logger.info(f"✓ Spec has BUILD_SUBDIR subdirectory search logic")
                    log_package(package_id, 'info', 'Using spec with subdirectory search logic')
                else:
                    logger.warning(f"✗ Spec does NOT have BUILD_SUBDIR logic!")
                    log_package(package_id, 'warning', 'Spec missing subdirectory search logic')

                logger.info(f"Rebuilding SRPM for {package.name} from {spec_file}")
                if package.build_status != 'building':
                    package.build_status = 'building'
                    package.save(update_fields=['build_status'])
                    send_package_update(package_id)
                log_package(package_id, 'info', "Rebuilding SRPM with fixed spec...")
                srpm_result = builder.build_srpm(
                    spec_file=str(spec_file),
                    sources_dir=str(build_dir),
                    output_dir=str(build_dir / 'SRPMS'),
                    target=target
                )

                if not srpm_result.success:
                    logger.warning(f"SRPM rebuild failed after auto-fix for {package.name}")
                    rpm_result = srpm_result
                    break

                logger.info(f"Rebuilding RPM for {package.name}")
                log_package(package_id, 'info', "Rebuilding RPM...")
                build_unique_ext = f"pkg{package_id}-{int(time.time() * 1000)}"
                rpm_result = builder.build_rpm(
                    srpm_path=srpm_result.srpm_path,
                    output_dir=str(build_dir / 'RPMS'),
                    target=target,
                    arch=arch,
                    unique_ext=build_unique_ext,
                    local_repo_dir=local_repo_dir,
                    project_id=project.id,
                    package_id=package_id,
                    enable_network=_release_network,
                    prefer_local_repo=package.is_release,
                    external_repositories=project.build_repositories,
                    **({'build_target': package.build_target} if package.build_target != 'auto' else {}),
                )
                if not rpm_result.success:
                    logger.warning(f"RPM build still failed after auto-fix attempt {_fix_attempt} for {package.name}")

            # If still failing after all fix attempts, handle as normal error
            if not rpm_result.success:
                package.build_completed_at = timezone.now()
                package.build_error_message = f"RPM build failed: {rpm_result.error_message}"
                package.build_log = rpm_result.log_output
                package.build_root_log = rpm_result.root_log_output
                package.build_state_log = rpm_result.state_log_output or ''
                # A build stopped by a time or memory limit says nothing about
                # the spec or its dependencies, so the logs are not analyzed.
                if rpm_result.resource_failure:
                    package.build_error_message = rpm_result.error_message
                    package.analyzed_errors = [_resource_failure_error(rpm_result)]
                else:
                    # Analyze build log for structured errors (combine build.log + root.log)
                    try:
                        analyzer = BuildErrorAnalyzer()
                        combined_log = (rpm_result.log_output or '') + '\n' + (rpm_result.root_log_output or '')
                        errors = analyzer.analyze(combined_log)
                        package.analyzed_errors = [
                            {'category': e.category, 'message': e.message, 'suggestion': e.suggestion, 'items': e.items}
                            for e in errors
                        ]
                    except Exception as analyze_err:
                        logger.warning(f"Error analyzing build log for {package.name}: {analyze_err}")
                        package.analyzed_errors = []
                # Use specific status if missing packages were detected
                missing_cats = {'Missing Packages', 'Missing Dependencies', 'Missing Python Modules', 'Missing Header Files', 'Missing Rust/Cargo', 'Missing Python Wheel', 'Missing GCC'}
                if any(e.get('category') in missing_cats for e in package.analyzed_errors):
                    package.build_status = _resolve_missing_dep_status(package, project)
                    package.save()
                    # Auto-add missing dependencies to transitive dependency list
                    try:
                        auto_add_missing_dependencies(package_id)
                    except Exception as auto_add_err:
                        logger.warning(f"Error auto-adding dependencies for {package.name}: {auto_add_err}")
                else:
                    package.build_status = 'failed'
                    package.save()
                send_package_update(package_id)
                log_project(project.id, 'error', f"Build failed for {package.name}: RPM build failed")
                log_package(package_id, 'error', f"RPM build failed: {rpm_result.error_message}")
                logger.error(f"RPM build failed for {package.name}: {rpm_result.error_message}")
                return
            
            # Update package with success
            # Prefer the main package RPM over debug/debugsource/debuginfo as
            # rpm_path — this is the path used for local-repo hydration.
            def _pick_main_rpm(paths):
                """Return the first non-debug, non-src RPM; fall back to paths[0]."""
                from pathlib import Path as _Path
                main = [p for p in paths
                        if not any(x in _Path(p).name
                                   for x in ('debuginfo', 'debugsource', 'debug-'))]
                return (sorted(main) or sorted(paths) or [None])[0]

            from backend.apps.packages.artifact_paths import retain_rpm_results
            srpm_result.srpm_path, rpm_result.rpm_paths = retain_rpm_results(
                srpm_result.srpm_path, rpm_result.rpm_paths,
            )
            remove_other_results(package, [srpm_result.srpm_path, *rpm_result.rpm_paths])
            no_longer_kept = record_build(package, build_number, rpm_result.rpm_paths)
            rpm_file = _pick_main_rpm(rpm_result.rpm_paths) if rpm_result.rpm_paths else None
            package.build_status = 'completed'
            package.build_completed_at = timezone.now()
            package.build_log = rpm_result.log_output
            package.build_root_log = rpm_result.root_log_output or ''
            package.build_state_log = rpm_result.state_log_output or ''
            package.srpm_path = srpm_result.srpm_path
            package.rpm_path = rpm_file
            from backend.apps.packages.rpm_metadata import update_rpm_metadata
            update_rpm_metadata(package, rpm_result.rpm_paths)
            if package.rpm_metadata_error:
                log_package(package_id, 'error', package.rpm_metadata_error)
            # Analyze build log for warnings/issues even on success
            try:
                analyzer = BuildErrorAnalyzer()
                errors = analyzer.analyze(rpm_result.log_output or '')
                package.analyzed_errors = [
                    {'category': e.category, 'message': e.message, 'suggestion': e.suggestion, 'items': e.items}
                    for e in errors
                ]
            except Exception as analyze_err:
                logger.warning(f"Error analyzing build log for {package.name}: {analyze_err}")
                package.analyzed_errors = []
            package.save()
            try:
                _confirm_successful_ai_fixes(package_id, ai_fix_revision_ids)
            except Exception:
                logger.exception(
                    f"Build succeeded for {package.name}, but AI fix feedback could not be confirmed"
                )
            send_package_update(package_id)

            if package.is_release:
                # Release RPMs go into the release repository, never the project repo.
                try:
                    from backend.apps.releases.tasks import on_release_package_built
                    on_release_package_built(package_id, rpm_result.rpm_paths or [], srpm_result.srpm_path, rhel_version)
                except Exception as e:
                    logger.exception(f"Could not record release build for {package.name}: {e}")
                    log_package(package_id, 'error', f"Release repository assembly failed: {e}")
            else:
                # Add newly built RPMs to the project-local repo so subsequent
                # builds in the same project can depend on them.
                try:
                    remove_from_project_repository(project.id, no_longer_kept)
                    _update_project_local_repo(project.id, rpm_result.rpm_paths or [], rhel_version=rhel_version)
                    log_package(package_id, 'info', "RPMs added to project local repo")
                except Exception as e:
                    logger.warning(f"Could not update project local repo after build of {package.name}: {e}")
                    log_package(package_id, 'error', f"Could not update project local repo: {e}")
                    raise
                try:
                    from backend.apps.releases.tasks import refresh_release_repositories
                    refresh_release_repositories(package)
                except Exception as e:
                    logger.exception(f"Could not refresh release repositories after build of {package.name}: {e}")

            log_project(project.id, 'info', f"Build completed for {package.name}")
            log_package(package_id, 'info', f"Build completed successfully")
            logger.info(f"Build completed for package {package_id}: {rpm_file}")
            
            # Check if any packages waiting for this dependency can now build
            trigger_waiting_builds(package_id)
    
    except _BuildSlotUnavailable:
        # A duplicate task must not reset an active or completed build.
        try:
            from backend.apps.packages.models import Package
            pkg = Package.objects.get(id=package_id)
            if pkg.build_status not in _SLOT_WAIT_STATUSES:
                logger.info("Not retrying build %s in state %s", package_id, pkg.build_status)
                return
        except Package.DoesNotExist:
            logger.info("Package %s was removed while waiting for a build slot", package_id)
            return
        if not slot_wait:
            log_package(package_id, 'info', "Waiting for available build slot...")
        logger.info(f"Build {package_id}: no slot available, retrying in 15s")
        # Re-queue instead of self.retry(): waiting for a slot is not a failure
        # and must not consume the task's max_retries budget (max_retries=None
        # in retry() falls back to the decorator's limit, not "unlimited").
        retry_kwargs = {'slot_wait': True}
        if autofix_token:
            retry_kwargs['autofix_token'] = autofix_token
        build_single_package_task.apply_async(
            args=[package_id], kwargs=retry_kwargs, countdown=15,
        )
        return
    
    except Package.DoesNotExist:
        logger.error(f"Package {package_id} not found")
    except Exception as e:
        logger.exception(f"Error building package {package_id}: {e}")
        message = (
            'Build timed out' if isinstance(e, SoftTimeLimitExceeded)
            else f"Unexpected error: {str(e)}"
        )
        try:
            package = Package.objects.get(id=package_id)
            package.build_status = 'failed'
            package.build_completed_at = timezone.now()
            package.build_error_message = message
            package.save()
            send_package_update(package_id)
            log_package(package_id, 'error', f"Build error: {message}")
        except:
            pass


def _resource_failure_error(result) -> dict:
    """Structured error for a build stopped by a resource limit."""
    if result.resource_failure == 'oom':
        category = 'Out of Memory'
        suggestion = 'Raise the per-build memory limit in Settings and rebuild.'
    elif result.resource_failure == 'disk':
        category = 'Out of Disk Space'
        suggestion = 'Raise BUILD_POD_DISK_LIMIT or free disk space on the node and rebuild.'
    elif result.resource_failure == 'builder':
        category = 'Builder Unavailable'
        suggestion = 'Check the selected build machine or choose another destination and rebuild.'
    else:
        category = 'Build Timeout'
        suggestion = 'Raise BUILD_TIMEOUT_SECONDS or the build CPU limit and rebuild.'
    return {'category': category, 'message': result.error_message,
            'suggestion': suggestion, 'items': []}


def _delete_build_log_files(build_dir):
    """Delete old disk log files before a retry so the consumer doesn't re-stream stale content."""
    for log_name in ('build.log', 'root.log', 'state.log'):
        for sub in ('RPMS', 'SRPMS', ''):
            log_path = (build_dir / sub / log_name) if sub else (build_dir / log_name)
            if log_path.exists():
                try:
                    log_path.unlink()
                    logger.info(f"Deleted stale log file before retry: {log_path}")
                except Exception as e:
                    logger.warning(f"Could not delete {log_path}: {e}")


_AI_FIXER_NAME = 'ai'
# A rule-based fixer may fire at most this many times per build run; after
# that the loop moves on to other fixers (and finally the AI fixer).
_MAX_APPLICATIONS_PER_FIXER = 3
_TRIED_SPEC_HISTORY = 30


def _spec_fingerprint(content: str) -> str:
    import hashlib
    normalized = '\n'.join(line.rstrip() for line in (content or '').strip().splitlines())
    return hashlib.sha256(normalized.encode('utf-8')).hexdigest()


def _new_autofix_state(package) -> dict:
    """Build per-run autofix state seeded with spec states already tried.

    Seeds from revisions since the latest freshly generated spec so fixes that
    already failed in earlier build runs are not reapplied either.
    """
    from backend.apps.packages.models import SpecFileRevision

    revisions = SpecFileRevision.objects.filter(package=package)
    latest_initial = revisions.filter(
        commit_message__startswith='Initial spec file generated',
    ).order_by('-created_at').values_list('created_at', flat=True).first()
    if latest_initial:
        revisions = revisions.filter(created_at__gte=latest_initial)
    contents = revisions.order_by('-created_at').values_list('content', flat=True)[:_TRIED_SPEC_HISTORY]
    return {
        'tried_specs': {_spec_fingerprint(c) for c in contents},
        'fixer_counts': {},
        'exhausted': set(),
    }


def _restore_autofix_state(state: dict) -> dict:
    return {
        'tried_specs': set(state['tried_specs']),
        'fixer_counts': dict(state['fixer_counts']),
        'exhausted': set(state['exhausted']),
    }


def _queue_ai_fix(package, state, ai_attempt, fix_attempt, revision_ids):
    from uuid import uuid4
    from .models import SpecFileRevision

    revision = SpecFileRevision.objects.filter(package=package).order_by('-created_at', '-id').first()
    context = {
        'token': str(uuid4()),
        'phase': 'ai',
        'spec_revision_id': revision.id if revision else None,
        'state': {
            'tried_specs': sorted(state['tried_specs']),
            'fixer_counts': state['fixer_counts'],
            'exhausted': sorted(state['exhausted']),
        },
        'ai_attempt': ai_attempt,
        'fix_attempt': fix_attempt,
        'revision_ids': revision_ids,
    }
    package.autofix_context = context
    package.build_status = 'fixing'
    from backend.core.error_analyzer import BuildErrorAnalyzer
    package.analyzed_errors = [
        {'category': e.category, 'message': e.message, 'suggestion': e.suggestion, 'items': e.items}
        for e in BuildErrorAnalyzer().analyze(package.build_log + '\n' + package.build_root_log)
    ]
    package.save(update_fields=['autofix_context', 'build_status', 'analyzed_errors'])
    log_package(package.id, 'info', 'Queued AI fix on dedicated worker; releasing build slot')
    send_package_update(package.id)
    ai_fix_package_task.delay(package.id, context['token'])


@shared_task(base=AIWorkTask)
def ai_fix_package_task(package_id: int, token: str):
    """Run model requests without acquiring an RPM build slot."""
    from django.core.cache import cache
    from .models import Package, SpecFileRevision

    package = Package.objects.get(pk=package_id)
    context = package.autofix_context
    if package.build_status != 'fixing' or context.get('token') != token or context.get('phase') != 'ai':
        logger.info("Ignoring obsolete AI fix for package %s", package_id)
        return
    lock_key = f'package-ai-fix:{token}'
    if not cache.add(lock_key, True, timeout=7200):
        logger.info("AI fix already executing for package %s", package_id)
        return
    try:
        latest = SpecFileRevision.objects.filter(package=package).order_by('-created_at', '-id').first()
        if not package.autofix_enabled or not latest or latest.id != context['spec_revision_id']:
            _finish_queued_ai_fix(package, token, 'AI fix skipped: autofixing disabled or spec changed')
            return
        state = _restore_autofix_state(context['state'])
        applied = _run_autofix_round(package, [
            (_AI_FIXER_NAME, lambda: _detect_and_fix_with_ai(
                package_id, package.build_log, package.build_root_log, context['ai_attempt'],
            )),
        ], state)
        package.refresh_from_db()
        if package.build_status != 'fixing' or package.autofix_context.get('token') != token:
            log_package(package_id, 'info', 'AI request finished after cancellation or replacement; not rebuilding')
            return
        if not applied:
            _finish_queued_ai_fix(package, token, 'AI fixer did not produce a new, untried spec; build failed')
            return
        revision = SpecFileRevision.objects.filter(package=package).order_by('-created_at', '-id').first()
        context.update(
            phase='rebuild',
            ai_attempt=context['ai_attempt'] + 1,
            fix_attempt=context['fix_attempt'] + 1,
            revision_ids=context['revision_ids'] + [revision.id],
            state={
                'tried_specs': sorted(state['tried_specs']),
                'fixer_counts': state['fixer_counts'],
                'exhausted': sorted(state['exhausted']),
            },
        )
        updated = Package.objects.filter(
            pk=package_id, build_status='fixing', autofix_context__token=token,
        ).update(autofix_context=context, build_status='pending', build_completed_at=None)
        if not updated:
            log_package(package_id, 'info', 'AI fix superseded before rebuild dispatch; not rebuilding')
            return
        log_package(package_id, 'info', 'AI fix applied; queueing rebuild on build worker')
        send_package_update(package_id)
        build_single_package_task.apply_async(args=[package_id], kwargs={'autofix_token': token})
    except Exception as exc:
        logger.exception("Dedicated AI fix failed for package %s", package_id)
        _finish_queued_ai_fix(package, token, f'AI fix failed: {exc}')
        raise
    finally:
        cache.delete(lock_key)


def _finish_queued_ai_fix(package, token, message):
    from django.utils import timezone
    from .models import Package

    package.refresh_from_db()
    if package.build_status != 'fixing' or package.autofix_context.get('token') != token:
        return
    updated = Package.objects.filter(
        pk=package.pk, build_status='fixing', autofix_context__token=token,
    ).update(
        build_status='failed', build_completed_at=timezone.now(), build_error_message=message,
        autofix_context={},
    )
    if not updated:
        return
    log_package(package.id, 'error', message)
    send_package_update(package.id)


def _run_autofix_round(package, fixers, state) -> str | None:
    """Run fixers in order and return the name of the first one that made progress.

    A fixer that recreates a spec already tried (in this or earlier runs) has its
    revision discarded and is skipped for the rest of the run, so the loop falls
    through to the next fixer and ultimately to the AI fixer.
    """
    from backend.apps.packages.models import SpecFileRevision

    def _latest():
        return SpecFileRevision.objects.filter(package=package).order_by('-created_at', '-id').first()

    for name, fixer in fixers:
        if name in state['exhausted']:
            continue
        if name != _AI_FIXER_NAME and state['fixer_counts'].get(name, 0) >= _MAX_APPLICATIONS_PER_FIXER:
            state['exhausted'].add(name)
            log_package(package.id, 'warning',
                        f'Auto-fixer "{name}" already applied {_MAX_APPLICATIONS_PER_FIXER} times without success; trying other fixes')
            continue

        before = _latest()
        try:
            applied = fixer()
        except Exception as e:
            logger.error(f'Auto-fixer {name} raised for {package.name}: {e}')
            applied = False
        if not applied:
            continue

        after = _latest()
        if after and (before is None or after.id != before.id):
            fingerprint = _spec_fingerprint(after.content)
            if fingerprint in state['tried_specs']:
                logger.warning(f'Auto-fixer {name} recreated an already-tried spec for {package.name}; discarding')
                log_package(package.id, 'warning',
                            f'Auto-fixer "{name}" produced a spec that was already tried; skipping it and trying other fixes')
                after.ai_attempts.filter(status='applied').update(
                    status='unchanged',
                    error_message='The proposed spec was already tried; it was discarded without queueing another build.',
                )
                after.delete()
                state['exhausted'].add(name)
                continue
            state['tried_specs'].add(fingerprint)

        state['fixer_counts'][name] = state['fixer_counts'].get(name, 0) + 1
        return name
    return None


def _find_package_source_archives(package) -> list:
    """Return source archives for the package's current version (build dir first)."""
    from pathlib import Path

    build_dir = Path(settings.REQPM['BUILD_DIR']) / 'package_builds' / str(package.id)
    source_dir = package.source_directory
    archive_suffixes = ('.tar.gz', '.tar.bz2', '.tar.xz', '.tgz', '.zip')
    archives = []
    for directory in (build_dir, source_dir):
        if not directory.is_dir():
            continue
        archives.extend(
            path for path in sorted(directory.iterdir())
            if path.is_file()
            and (package.git_commit if package.git_requirement else package.version) in path.name
            and path.name.lower().endswith(archive_suffixes)
        )
    return list(dict.fromkeys(archives))


def _detect_and_fix_directory_mismatch(package_id: int, build_log: str):
    """
    Detect if build failed due to directory name mismatch (cd: <dir>: No such file).
    Update the spec's %setup directory from the source archive instead of
    regenerating the same spec from PyPI metadata.
    Returns False if not a directory mismatch error or fix failed.
    """
    import re
    from pathlib import Path
    from backend.apps.packages.models import Package, SpecFileRevision
    from backend.core.spec_generator import fix_setup_directory, get_source_archive_root
    
    logger.info(f"Checking for directory mismatch in package {package_id}")
    
    # Check if this is a directory mismatch error
    # Pattern matches: "cd: <dirname>: No such file" or "line X: cd: <dirname>: No such file"
    match = re.search(r'cd:\s+([^:]+):\s+No such file', build_log)
    if not match:
        logger.info(f"No directory mismatch detected for package {package_id}")
        return False
    
    expected_dir = match.group(1)
    logger.info(f"Detected directory mismatch for package {package_id}: expected '{expected_dir}'")
    log_package(package_id, 'info', f'Detected directory mismatch: expected {expected_dir}')
    
    try:
        package = Package.objects.get(id=package_id)

        current_revision = SpecFileRevision.objects.filter(
            package=package
        ).order_by('-created_at').first()
        if not current_revision:
            return False

        archive_root = None
        for archive in _find_package_source_archives(package):
            archive_root = get_source_archive_root(archive)
            if archive_root:
                break

        if not archive_root:
            logger.warning(f'Could not determine a safe source directory for {package.name}')
            log_package(package_id, 'warning', 'Could not fix directory mismatch: source directory is unknown')
            return False

        new_spec_content = fix_setup_directory(
            current_revision.content,
            expected_dir,
            archive_root,
            package.version,
        )
        if new_spec_content is None:
            logger.warning(f'Could not update %setup directory for {package.name}')
            log_package(package_id, 'warning', 'Could not fix directory mismatch in the current spec; stopping retries')
            return False

        SpecFileRevision.objects.create(
            package=package,
            content=new_spec_content,
            commit_message=f'Auto-fixed %setup directory to match source archive ({archive_root})',
        )
        logger.info(f'Corrected %setup directory for {package.name} to match source archive {archive_root}')
        log_package(
            package_id,
            'info',
            f'Auto-fixed %setup directory to match source archive: {archive_root}',
        )
        return True

    except Exception as e:
        logger.error(f"Error in directory mismatch detection/fix for package {package_id}: {e}")
        log_package(package_id, 'error', f'Error in auto-fix: {e}')
        return False


def _detect_and_fix_missing_build_files(package_id: int, build_log: str):
    """
    Detect if build failed because pyproject.toml/setup.py weren't found in the expected location.
    This happens when build files are in a subdirectory of the extracted tarball.
    
    If detected, regenerates the spec file with subdirectory search logic and returns True.
    Returns False if not this error type or fix failed.
    """
    import re
    import importlib
    from backend.apps.packages.models import Package, SpecFileRevision
    import backend.core.spec_generator as spec_gen_module
    
    # Force reload to pick up any code changes
    importlib.reload(spec_gen_module)
    
    logger.info(f"Checking for missing build files in package {package_id}")
    
    # Check if this is a missing build files error
    # Pattern matches: "Neither pyproject.toml nor setup.py found"
    if 'Neither pyproject.toml nor setup.py found' not in build_log:
        logger.info(f"No missing build files error detected for package {package_id}")
        return False
    
    logger.info(f"Detected missing build files for package {package_id}")
    log_package(package_id, 'info', 'Detected missing build files (may be in subdirectory)')
    
    try:
        package = Package.objects.get(id=package_id)
        
        # Regenerate spec with subdirectory search logic
        logger.info(f"Regenerating spec file for {package.name} with build file search...")
        log_package(package_id, 'info', 'Regenerating spec to handle nested build files...')
        
        # Regenerate spec file synchronously using SpecFileGenerator
        generator = spec_gen_module.SpecFileGenerator()
        new_spec_content = generator.generate_spec(
            package_name=package.name,
            version=package.version,
            python_name=package.python_name
        )
        
        if new_spec_content:
            # Create a new spec revision
            new_revision = SpecFileRevision.objects.create(
                package=package,
                content=new_spec_content,
                commit_message='Auto-regenerated to handle build files in subdirectories'
            )
            logger.info(f"Successfully regenerated spec file for {package.name}")
            log_package(package_id, 'info', 'Auto-regenerated spec with subdirectory build file search')
            return True
        else:
            logger.warning(f"Failed to generate new spec content for {package.name}")
            return False
        
    except Exception as e:
        logger.error(f"Error in missing build files detection/fix for package {package_id}: {e}")
        log_package(package_id, 'error', f'Error in auto-fix: {e}')
        return False


def _detect_and_fix_unpackaged_files(package_id: int, build_log: str):
    """
    Detect if build failed because some installed files were not included in %files section.
    This commonly happens when packages install scripts to /usr/bin or other system directories.
    
    If detected, regenerates the spec file with additional files in %files section and returns True.
    Returns False if not this error type or fix failed.
    """
    import re
    import importlib
    from backend.apps.packages.models import Package, SpecFileRevision
    
    logger.info(f"Checking for unpackaged files in package {package_id}")
    
    # Check if this is an unpackaged files error (case-insensitive, handles "build.log - " prefix)
    if not re.search(r'installed \(but unpackaged\) file\(s\) found:', build_log, re.IGNORECASE):
        logger.info(f"No unpackaged files error detected for package {package_id}")
        return False
    
    logger.info(f"Detected unpackaged files error for package {package_id}")
    log_package(package_id, 'info', 'Detected unpackaged files error')
    
    # Strip "filename.log - " prefix used in merged log format (e.g. "build.log - content")
    _prefix_re = re.compile(r'^[\w.-]+\.log\s*-\s*')
    def _strip_prefix(line):
        m = _prefix_re.match(line)
        return line[m.end():] if m else line
    
    try:
        # Extract the unpackaged file paths from the log
        # Pattern: After "Installed (but unpackaged) file(s) found:", there are indented file paths
        unpackaged_files = []
        lines = build_log.split('\n')
        in_unpackaged_section = False
        
        for line in lines:
            stripped_line = _strip_prefix(line)
            if re.search(r'installed \(but unpackaged\) file\(s\) found:', stripped_line, re.IGNORECASE):
                in_unpackaged_section = True
                continue
            
            if in_unpackaged_section:
                # Unpackaged files are indented (may have "build.log -     /path" format)
                raw_stripped = stripped_line.strip()
                if raw_stripped and raw_stripped.startswith('/'):
                    if re.search(r'/__pycache__/[^/]+\.cpython-\d+(?:\.opt-\d+)?\.$', raw_stripped):
                        logger.warning("Ignoring incomplete bytecode path in unpackaged-file log: %s", raw_stripped)
                        continue
                    unpackaged_files.append(raw_stripped)
                    logger.info(f"Found unpackaged file: {raw_stripped}")
                elif raw_stripped and not raw_stripped.startswith('/'):
                    # Any non-empty, non-path line ends the unpackaged files section
                    break
        
        if not unpackaged_files:
            logger.warning("Unpackaged files error detected but couldn't extract file paths")
            return False

        # Deduplicate while preserving order
        unpackaged_files = list(dict.fromkeys(unpackaged_files))

        logger.info(f"Found {len(unpackaged_files)} unpackaged file(s): {unpackaged_files}")
        log_package(package_id, 'info', f'Found {len(unpackaged_files)} unpackaged file(s)')
        
        package = Package.objects.get(id=package_id)
        
        # Get the current spec file
        current_spec = SpecFileRevision.objects.filter(
            package=package
        ).order_by('-created_at').first()
        
        if not current_spec:
            logger.warning(f"No spec file found for package {package_id}")
            return False
        
        # Modify the %files section to include the unpackaged files
        spec_content = current_spec.content

        # If the spec uses %pyproject_save_files +auto, all site-packages files
        # are already covered by %{pyproject_files} via the RECORD.
        # If it uses %pyproject_save_files <module_name> (not +auto), the explicit
        # module glob may not catch sibling packages installed by the same dist
        # (e.g. setuptools also installs pkg_resources and _distutils_hack).
        # In that case we extract the top-level module names from unpackaged paths
        # and add them to the %pyproject_save_files line.
        pyproject_save_line = ''
        if '%pyproject_save_files' in spec_content:
            m_ps = re.search(r'%pyproject_save_files[^\n]*', spec_content)
            if m_ps:
                pyproject_save_line = m_ps.group(0)
        uses_pyproject_save_auto = '%pyproject_save_files' in spec_content and '+auto' in pyproject_save_line
        uses_pyproject_save_named = '%pyproject_save_files' in spec_content and not uses_pyproject_save_auto

        # Already-listed module names in %pyproject_save_files (for de-dup)
        existing_save_modules = set()
        if uses_pyproject_save_named and pyproject_save_line:
            for token in pyproject_save_line.split()[1:]:   # skip the macro name itself
                existing_save_modules.add(token)

        # Convert file paths to RPM macros where applicable
        # Also collect top-level site-packages module names that are missing from save_files
        files_to_add = []
        missing_save_modules = []        # new module names to inject into %pyproject_save_files
        needs_save_auto = False
        sitelib_pth_files = []           # loose .pth files in site-packages (not modules)
        _seen_missing_modules = set()
        unpkgd_sitelib_rels = []         # site-package-relative paths missed by +auto

        _sitelib_re = re.compile(r'^/usr/lib(?:64)?/python[^/]+/site-packages/')

        for file_path in unpackaged_files:
            if file_path.startswith('/usr/bin/'):
                script_name = file_path[len('/usr/bin/'):]
                files_to_add.append(f'%{{_bindir}}/{script_name}')

            elif _sitelib_re.match(file_path) and uses_pyproject_save_auto:
                # +auto uses the wheel RECORD to detect packages.  Namespace
                # packages (e.g. coherent/licensed/) live 2 levels deep: the
                # top-level namespace dir has no __init__.py and isn't in the
                # RECORD, so +auto misses them.  Collect for directory-level
                # processing below instead of silently skipping.
                rel = _sitelib_re.sub('', file_path)
                macro = '%{python3_sitearch}' if file_path.startswith('/usr/lib64/') else '%{python3_sitelib}'
                unpkgd_sitelib_rels.append((macro, rel))
                logger.info(f"Queuing sitelib path missed by +auto: {file_path}")

            elif _sitelib_re.match(file_path) and uses_pyproject_save_named:
                # Named save_files — extract the top-level module/package to add
                rel = _sitelib_re.sub('', file_path)    # strip /usr/lib/pythonX.Y/site-packages/
                top = rel.split('/')[0]                  # first path component
                if top.endswith('.pth'):
                    # Loose .pth file — needs explicit %files entry
                    sitelib_pth_files.append(file_path)
                elif not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', top):
                    needs_save_auto = True
                elif top not in existing_save_modules and top not in _seen_missing_modules:
                    missing_save_modules.append(top)
                    _seen_missing_modules.add(top)
                    logger.info(f"Will add module '{top}' to %pyproject_save_files for {package_id}")
                # else: already listed or already queued

            elif file_path.startswith('/usr/lib/'):
                files_to_add.append(file_path)

            elif file_path.startswith('/usr/share/'):
                rel_path = file_path[len('/usr/share/'):]
                files_to_add.append(f'%{{_datadir}}/{rel_path}')

            else:
                files_to_add.append(file_path)

        # Add explicit entries for loose .pth files to %files
        files_to_add.extend(sitelib_pth_files)

        # Process sitelib paths missed by +auto (namespace packages).
        # Group by top-level component, then find the minimal directory entry:
        # - If all files under a top-level namespace share a single 2nd-level
        #   directory (e.g. coherent/licensed/*), use that as the entry so we
        #   don't grab the entire namespace (coherent/) — that could conflict
        #   with other coherent.* packages.
        # - Otherwise fall back to the top-level directory.
        if unpkgd_sitelib_rels:
            from collections import defaultdict
            by_top: dict = defaultdict(set)
            for macro, rel in unpkgd_sitelib_rels:
                parts = [p for p in rel.split('/') if p]
                if not parts:
                    continue
                top = parts[0]
                level2 = parts[1] if len(parts) > 1 else None
                by_top[(macro, top)].add(level2)

            for (macro, top), level2_set in by_top.items():
                if top.endswith('.dist-info') or top.endswith('.pth'):
                    # dist-info and .pth files are already handled by +auto/pyproject_files
                    continue
                # Real sub-directories at level 2 (no extension, not __pycache__)
                real_dirs = {
                    p for p in level2_set
                    if p and '.' not in p and not p.startswith('__')
                }
                if len(real_dirs) == 1:
                    sub = real_dirs.pop()
                    entry = f'{macro}/{top}/{sub}/'
                else:
                    entry = f'{macro}/{top}/'
                if entry not in files_to_add:
                    files_to_add.append(entry)
                    logger.info(f"Adding namespace dir to %%files for +auto package: {entry}")

        # If named %pyproject_save_files misses some site-packages siblings,
        # add the missing module names to the %pyproject_save_files line.
        if (missing_save_modules or needs_save_auto) and uses_pyproject_save_named:
            if needs_save_auto:
                new_save_line = pyproject_save_line + ' +auto'
                message = 'Including unclassified wheel files with %pyproject_save_files +auto'
            else:
                new_save_line = pyproject_save_line + ' ' + ' '.join(missing_save_modules)
                message = f'Adding missing modules to %pyproject_save_files: {missing_save_modules}'
            logger.info(message)
            log_package(package_id, 'info', message)
            new_spec_content = spec_content.replace(pyproject_save_line, new_save_line, 1)
            # Also add any loose .pth files to %files if needed
            if files_to_add:
                extra_entries = '\n'.join(files_to_add)
                files_pattern_inner = r'(%files\s+-f\s+%\{pyproject_files\})'
                if re.search(files_pattern_inner, new_spec_content):
                    new_spec_content = re.sub(
                        files_pattern_inner,
                        lambda match: f'{match.group(1)}\n{extra_entries}',
                        new_spec_content,
                        count=1,
                    )
            package = Package.objects.get(id=package_id)
            SpecFileRevision.objects.create(
                package=package,
                content=new_spec_content,
                commit_message=(
                    'Auto-fixed: include unclassified wheel files with %pyproject_save_files +auto'
                    if needs_save_auto else f'Auto-fixed: Added {missing_save_modules} to %%pyproject_save_files'
                )
            )
            logger.info(f"Updated %%pyproject_save_files with missing modules for {package.name}")
            return True
        
        # Find and replace the %files section
        # Current: %files -f %{pyproject_files}
        # New: %files -f %{pyproject_files}\n<additional files>
        files_pattern = r'(%files\s+-f\s+%\{pyproject_files\})'

        if not files_to_add:
            logger.info(f"All unpackaged files already covered or handled for {package_id}")
            return False

        if re.search(files_pattern, spec_content):
            # Add the unpackaged files after the %files line
            additional_files = '\n'.join(files_to_add)
            new_files_section = f'%files -f %{{pyproject_files}}\n{additional_files}'
            new_spec_content = re.sub(
                files_pattern,
                new_files_section,
                spec_content
            )
            
            logger.info(f"Updated %files section with {len(files_to_add)} additional file(s)")
            log_package(package_id, 'info', f'Adding {len(files_to_add)} file(s) to %files section')
            
            # Create a new spec revision with the modified content
            new_revision = SpecFileRevision.objects.create(
                package=package,
                content=new_spec_content,
                commit_message=f'Auto-fixed: Added {len(files_to_add)} unpackaged file(s) to %files section'
            )
            logger.info(f"Successfully updated spec file for {package.name}")
            log_package(package_id, 'info', 'Auto-regenerated spec with additional files in %files section')
            return True
        else:
            logger.warning(f"Could not find %files section pattern in spec for {package.name}")
            return False
        
    except Exception as e:
        logger.error(f"Error in unpackaged files detection/fix for package {package_id}: {e}")
        log_package(package_id, 'error', f'Error in auto-fix: {e}')
        return False


def _detect_and_fix_spec_errors(package_id: int, build_log: str) -> bool:
    """
    General-purpose catch-all: run the build log through SpecFixer.apply_fixes()
    and create a new spec revision if any AUTO_FIXABLE_CATEGORIES errors are found
    and the fixer makes at least one change.

    Covers categories not handled by the more specific detectors above:
    - Invalid Pyproject License
    - Architecture Mismatch (noarch binary)
    - Ambiguous Python Shebang
    - Empty Debug Info
    - Missing GCC (gcc missing)
    - Missing G++ Compiler

    Returns True when a new spec revision was created.
    """
    from backend.apps.packages.models import Package, SpecFileRevision
    from backend.core.error_analyzer import BuildErrorAnalyzer
    from backend.core.spec_fixer import SpecFixer, AUTO_FIXABLE_CATEGORIES

    # Quick guard: at least one fixable keyword must appear in the log before
    # paying the cost of a full analysis + DB round-trip.
    _FAST_KEYWORDS = [
        'invalid pyproject.toml config',
        'arch dependent binaries in noarch',
        'ambiguous python shebang',
        'empty debuginfo',
        'empty %files file',
        "command 'gcc' failed",
        "FileNotFoundError.*'g\\+\\+'",
    ]
    if not any(kw.lower() in build_log.lower() for kw in [
        'invalid pyproject.toml config',
        'arch dependent binaries in noarch',
        'ambiguous python shebang',
        'empty debuginfo',
        "command 'gcc' failed",
        "command 'g++' failed",
        'filenotfounderror',
    ]):
        return False

    try:
        package = Package.objects.get(id=package_id)

        analyzer = BuildErrorAnalyzer()
        errors = analyzer.analyze(build_log)
        fixable = [
            {'category': e.category, 'items': e.items, 'message': e.message, 'suggestion': e.suggestion}
            for e in errors
            if e.category in AUTO_FIXABLE_CATEGORIES
            # Skip categories handled by dedicated detectors
            and e.category not in (
                'Missing Header Files',
                'Missing Packages',
                'Missing Dependencies',
                'Missing Python Modules',
                'Missing Python Wheel',
                'Unpackaged Files',
                'Wrong Module Glob',
                'Missing Setup.py',
            )
        ]
        if not fixable:
            return False

        current_spec = SpecFileRevision.objects.filter(
            package=package
        ).order_by('-created_at').first()
        if not current_spec:
            return False

        fixer = SpecFixer()
        new_spec, applied = fixer.apply_fixes(current_spec.content, fixable)
        if not applied:
            return False

        SpecFileRevision.objects.create(
            package=package,
            content=new_spec,
            commit_message=f'Auto-fix: {"; ".join(applied)}'
        )
        log_package(package_id, 'info', f'Auto-fixed spec: {"; ".join(applied)}')
        logger.info(f'Auto-fixed spec errors for {package.name}: {applied}')
        return True

    except Exception as e:
        logger.error(f'Error in _detect_and_fix_spec_errors for {package_id}: {e}')
        return False


def _detect_and_fix_wrong_module_glob(package_id: int, build_log: str) -> bool:
    """
    Detect pyproject_save_files module-glob failures and rewrite to a better
    module guess derived from build logs/spec context.

    This happens for namespace packages (e.g. poetry-core installs as
    poetry/core/ not poetry_core/) where the dist-info name doesn't match
    the actual installed module directory.

    Returns True if the fix was applied, False otherwise.
    """
    import re
    from backend.apps.packages.models import Package, SpecFileRevision
    from backend.core.spec_fixer import SpecFixer

    _GLOB_ERRORS = (
        'Globs did not match any module',
        'Attempted to use a namespaced package with . in the glob',
        'At least one module glob needs to be provided to %pyproject_save_files',
    )
    if not any(s in build_log for s in _GLOB_ERRORS):
        return False

    logger.info(f"Detected wrong module glob error for package {package_id}")
    log_package(package_id, 'info', 'Detected wrong %pyproject_save_files glob — will try with +auto')

    try:
        package = Package.objects.get(id=package_id)
        current_spec = SpecFileRevision.objects.filter(
            package=package
        ).order_by('-created_at').first()

        if not current_spec:
            logger.warning(f"No spec file found for package {package_id}")
            return False

        # Script-only distributions have no importable module at all; '*'
        # tolerates that and +auto keeps their scripts/metadata in %files.
        try:
            from backend.core.spec_generator import source_declares_no_modules
            no_modules = any(
                source_declares_no_modules(a) for a in _find_package_source_archives(package)
            )
        except Exception as e:
            logger.warning(f"Could not inspect source archive for {package.name}: {e}")
            no_modules = False
        if no_modules:
            script_only_spec, n = re.subn(
                r'^\s*%pyproject_save_files\b[^\n]*$',
                "%pyproject_save_files '*' +auto",
                current_spec.content,
                flags=re.MULTILINE,
                count=1,
            )
            if n and script_only_spec != current_spec.content:
                SpecFileRevision.objects.create(
                    package=package,
                    content=script_only_spec,
                    commit_message=(
                        "Auto-fixed: corrected %pyproject_save_files module glob "
                        "(source ships no Python modules; using '*' +auto)"
                    ),
                )
                log_package(
                    package_id, 'info',
                    "Auto-fixed spec: source ships no Python modules; using %pyproject_save_files '*' +auto",
                )
                return True

        # Common broken shape produced by previous fix attempts:
        #   %pyproject_save_files +auto <module>
        # Keep normalizing this first so we can rebuild the line from a better
        # module inference below.
        normalized_auto_spec, normalized_auto_count = re.subn(
            r'^\s*%pyproject_save_files\s+\+auto\s+[^\s#]+\s*$',
            '%pyproject_save_files +auto',
            current_spec.content,
            flags=re.MULTILINE,
            count=1,
        )
        working_spec = normalized_auto_spec if normalized_auto_count else current_spec.content

        fixer = SpecFixer()
        recent_specs = list(
            SpecFileRevision.objects.filter(package=package)
            .order_by('-created_at')
            .values_list('content', flat=True)[:8]
        )

        # Parse the failing module glob directly from build log lines such as:
        # "Globs did not match any module: awx_plugins_interfaces"
        matched_items = [
            m.strip()
            for m in re.findall(r'Globs did not match any module:\s*([^\n]+)', build_log)
            if m.strip()
        ]
        # Ignore templated/garbage placeholders sometimes emitted in logs.
        matched_items = [
            m for m in matched_items
            if '{' not in m and '}' not in m and '"' not in m and "'" not in m
        ]
        seen = set()
        matched_items = [i for i in matched_items if not (i in seen or seen.add(i))]

        failed_globs = {
            token.strip().lower()
            for item in matched_items
            for token in item.split(',')
            if re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', token.strip())
        }
        save_line = re.search(r'^%pyproject_save_files[ \t]+([^\n]+)$', working_spec, re.MULTILINE)
        if failed_globs and save_line:
            tokens = save_line.group(1).split()
            remaining = [token for token in tokens if token.lower() not in failed_globs]
            remaining_globs = [
                token for token in remaining
                if re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', token)
            ]
            if len(remaining) < len(tokens) and remaining_globs:
                repaired = working_spec[:save_line.start(1)] + ' '.join(remaining) + working_spec[save_line.end(1):]
                if repaired != current_spec.content and repaired not in recent_specs[1:]:
                    SpecFileRevision.objects.create(
                        package=package, content=repaired,
                        commit_message='Auto-fixed: removed unmatched %pyproject_save_files module globs',
                    )
                    log_package(package_id, 'info', 'Removed unmatched module globs; kept remaining module globs.')
                    return True

        new_spec, fixes = fixer._fix_wrong_module_glob(working_spec, matched_items)

        # Dist-info directory names are often the best module clue for these
        # failures, e.g. "python_tss_sdk-2.0.0.dist-info" -> python_tss_sdk.
        dist_info_candidates = []
        for m in re.findall(r'/site-packages/([A-Za-z0-9_.+-]+)\.dist-info/INSTALLER', build_log):
            # Strip trailing version segment from the dist-info directory name.
            m = re.sub(r'-\d[^/]*$', '', m)
            cand = re.sub(r'[-.]', '_', m).strip('_')
            if cand and re.match(r'^[A-Za-z_][A-Za-z0-9_]*$', cand):
                dist_info_candidates.append(cand)

        # Infer an actual module root from build output so +auto still has a
        # module glob (required by pyproject_save_files on newer RPM macros).
        module_roots = re.findall(
            r"(?:copying\s+build/lib/|adding\s+')([A-Za-z_][A-Za-z0-9_]*)(?:/|\.py)",
            build_log,
        )
        module_root = None
        if module_roots:
            # Keep first-seen order, then prefer the most frequent root.
            counts = {}
            for r in module_roots:
                counts[r] = counts.get(r, 0) + 1
            module_root = max(counts, key=counts.get)

        bad_globs = failed_globs | {m.lower() for m in matched_items}

        # Globs this fixer already tried for the current version and that still
        # ended in a glob error must not be suggested again (prevents A->B->A).
        tried_glob_qs = SpecFileRevision.objects.filter(
            package=package,
            commit_message__startswith='Auto-fixed: corrected %pyproject_save_files module glob',
        )
        latest_initial = SpecFileRevision.objects.filter(
            package=package, commit_message__startswith='Initial spec file generated',
        ).order_by('-created_at').values_list('created_at', flat=True).first()
        if latest_initial:
            tried_glob_qs = tried_glob_qs.filter(created_at__gte=latest_initial)
        tried_glob_specs = tried_glob_qs.order_by('-created_at').values_list('content', flat=True)[:20]
        for tried_content in tried_glob_specs:
            m = re.search(r'^\s*%pyproject_save_files\s+([A-Za-z_][A-Za-z0-9_]*)\s*$',
                          tried_content, flags=re.MULTILINE)
            if m:
                bad_globs.add(m.group(1).lower())
        current_glob = re.search(r'^\s*%pyproject_save_files\s+([A-Za-z_][A-Za-z0-9_]*)\s*$',
                                 current_spec.content, flags=re.MULTILINE)
        if current_glob:
            bad_globs.add(current_glob.group(1).lower())

        # The sdist itself is the most reliable source for the real import
        # name (e.g. googleapis-common-protos ships the "google" namespace).
        archive_modules = []
        try:
            from backend.core.spec_generator import get_source_top_level_modules
            for archive in _find_package_source_archives(package):
                archive_modules = get_source_top_level_modules(archive)
                if archive_modules:
                    break
        except Exception as e:
            logger.warning(f"Could not inspect source archive modules for {package.name}: {e}")
        archive_modules = [m for m in archive_modules if m.lower() not in bad_globs]
        if archive_modules:
            module_root = archive_modules[0]
        elif module_root and module_root.lower() in bad_globs:
            module_root = None

        def _candidate_variants(raw: str) -> list[str]:
            raw = (raw or '').strip()
            base = re.sub(r'[-.]', '_', raw).strip()
            if not base:
                return []

            variants = [base]
            lowered = base.lower()
            if lowered != base:
                variants.append(lowered)

            stripped = re.sub(r'^python3?_', '', base, flags=re.IGNORECASE)
            stripped = re.sub(r'^python_', '', stripped, flags=re.IGNORECASE)
            if stripped and stripped != base:
                variants.append(stripped)
                stripped_lower = stripped.lower()
                if stripped_lower != stripped:
                    variants.append(stripped_lower)

            parts = [p for p in stripped.split('_') if p]
            if len(parts) >= 2:
                variants.append('_'.join(parts[:2]))
            if len(parts) >= 1:
                variants.append(parts[0])

            # Common import-name aliases where dist/rpm naming differs from
            # import module casing or top-level package.
            alias_map = {
                'pyopenssl': 'OpenSSL',
                'openssl': 'OpenSSL',
                'poetry_core': 'poetry',
            }
            alias_key = lowered
            if alias_key in alias_map:
                variants.append(alias_map[alias_key])

            seen_local = set()
            cleaned = []
            for cand in variants:
                if not cand or cand in seen_local:
                    continue
                seen_local.add(cand)
                if not re.match(r'^[A-Za-z_][A-Za-z0-9_]*$', cand):
                    continue
                if cand in ('build', 'python', 'python3'):
                    continue
                cleaned.append(cand)
            return cleaned

        if not module_root:
            # Fallback for logs that only show pyproject_save_files errors and
            # don't include module copy lines. Prefer a conservative top-level
            # module guess derived from package/dist naming.
            normalized_pkg = re.sub(r'[-.]', '_', (package.name or '')).lower()
            dotted_pkg_top = None
            if package.name and '.' in package.name:
                dotted_pkg_top = package.name.split('.', 1)[0].strip().lower()
            dist_from_specifier = None
            m = re.search(r'specifier=([A-Za-z0-9_.-]+)==', build_log)
            if m:
                dist_from_specifier = re.sub(r'[-.]', '_', m.group(1)).lower()

            raw_candidates = []
            raw_candidates.extend(dist_info_candidates)
            raw_candidates.extend(matched_items)
            raw_candidates.extend([
                package.python_name or '',
                package.name or '',
                dotted_pkg_top or '',
                dist_from_specifier or '',
                normalized_pkg or '',
            ])

            expanded_candidates = []
            seen_expanded = set()
            for raw in raw_candidates:
                for cand in _candidate_variants(raw):
                    if cand in seen_expanded:
                        continue
                    seen_expanded.add(cand)
                    expanded_candidates.append(cand)

            for c in expanded_candidates:
                if c not in bad_globs:
                    module_root = c
                    break

        missing_module_glob_only = 'At least one module glob needs to be provided to %pyproject_save_files' in build_log

        # In this environment, bare +auto is rejected by pyproject_save_files.
        # Convert any +auto form to a concrete module glob when we can infer one.
        if '%pyproject_save_files +auto' in new_spec:
            fallback_candidates = list(archive_modules)
            for raw in (
                module_root or '',
                *dist_info_candidates,
                *matched_items,
                package.python_name or '',
                package.name or '',
            ):
                fallback_candidates.extend(_candidate_variants(raw))

            forced_root = None
            for cand in fallback_candidates:
                if not cand:
                    continue
                if cand.lower() in bad_globs:
                    continue
                if re.match(r'^[A-Za-z_][A-Za-z0-9_]*$', cand):
                    forced_root = cand
                    break

            if forced_root:
                converted_spec, n = re.subn(
                    r'^\s*%pyproject_save_files\s+\+auto(?:\s+[^\n\s]+)?\s*$',
                    f'%pyproject_save_files {forced_root}',
                    new_spec,
                    flags=re.MULTILINE,
                    count=1,
                )
                if n:
                    new_spec = converted_spec
                    if missing_module_glob_only:
                        fixes.append(f'Replaced %pyproject_save_files +auto with module glob: {forced_root}')
                    else:
                        fixes.append(f'Normalized %pyproject_save_files +auto to module glob for this build env: {forced_root}')

        # If the spec still points to a bad glob, force it to the best
        # dist-info-derived candidate as a final deterministic fallback.
        if archive_modules:
            # Authoritative module list from the sdist overrides name guesses.
            module_globs = ' '.join(archive_modules)
            replaced_spec, n = re.subn(
                r'^\s*%pyproject_save_files\s+[^\n]+$',
                f'%pyproject_save_files {module_globs}',
                new_spec,
                flags=re.MULTILINE,
                count=1,
            )
            if n and replaced_spec != new_spec:
                new_spec = replaced_spec
                fixes.append(f'Set %pyproject_save_files module from source archive: {module_globs}')
        elif dist_info_candidates and matched_items:
            bad_glob_set = set(bad_globs)
            forced_root = None
            for cand in dist_info_candidates:
                if cand.lower() not in bad_glob_set:
                    forced_root = cand
                    break
            if forced_root and re.search(r'^\s*%pyproject_save_files\s+[^\n]+$', new_spec, flags=re.MULTILINE):
                replaced_spec, n = re.subn(
                    r'^\s*%pyproject_save_files\s+[^\n]+$',
                    f'%pyproject_save_files {forced_root}',
                    new_spec,
                    flags=re.MULTILINE,
                    count=1,
                )
                if n:
                    new_spec = replaced_spec
                    fixes.append(f'Set %pyproject_save_files module from dist-info: {forced_root}')

        # Avoid creating duplicate revisions when the final content is unchanged.
        if new_spec == current_spec.content:
            logger.info(f"Wrong module glob fixer produced no net spec changes for {package.name}")
            return False

        # Guard against a ping-pong loop where this fixer alternates between
        # previously tried %pyproject_save_files forms.
        if new_spec in recent_specs[1:]:
            logger.warning(
                f"Wrong module glob fixer refusing to recreate a recent spec state for {package.name}"
            )
            log_package(
                package_id,
                'warning',
                'Detected %pyproject_save_files auto-fix loop; refusing to recreate a recent spec revision',
            )
            return False

        if not fixes:
            logger.warning(f"Wrong module glob detected but no spec change was required for {package.name}")
            return False

        SpecFileRevision.objects.create(
            package=package,
            content=new_spec,
            commit_message=f'Auto-fixed: corrected %pyproject_save_files module glob ({"; ".join(fixes)})'
        )
        log_package(package_id, 'info', f'Auto-fixed spec: {"; ".join(fixes)}')
        return True

    except Exception as e:
        logger.error(f"Error in wrong_module_glob fix for package {package_id}: {e}")
        return False


def _detect_and_fix_missing_files_section_paths(package_id: int, build_log: str) -> bool:
    """
    Detect RPM failures caused by literal file entries in %files that do not
    exist in the buildroot, and remove those stale entries from the spec.

    This covers cases like:
    - /usr/bin/string_utils
    - %{_bindir}/string_utils
    - .../debugsourcefiles.list accidentally emitted into %files
    """
    import re
    from backend.apps.packages.models import Package, SpecFileRevision

    missing_paths = [
        m.strip()
        for m in re.findall(r'error:\s+File not found:\s+([^\n]+)', build_log, flags=re.IGNORECASE)
        if m.strip()
    ]
    if not missing_paths:
        return False

    try:
        package = Package.objects.get(id=package_id)
        current_spec = SpecFileRevision.objects.filter(package=package).order_by('-created_at').first()
        if not current_spec:
            return False

        spec_lines = current_spec.content.splitlines()
        removal_targets = set()

        for path in missing_paths:
            removal_targets.add(path)
            if path.startswith('/usr/bin/'):
                removal_targets.add(f'%{{_bindir}}/{path.split("/usr/bin/", 1)[1]}')
            # Map concrete buildroot site-packages paths back to common RPM macros.
            marker = '/site-packages/'
            if marker in path:
                rel = path.split(marker, 1)[1].lstrip('/')
                if rel:
                    removal_targets.add(f'%{{python3_sitearch}}/{rel}')
                    removal_targets.add(f'%{{python3_sitelib}}/{rel}')
            if 'debugsourcefiles.list' in path:
                for line in spec_lines:
                    if 'debugsourcefiles.list' in line:
                        removal_targets.add(line.strip())

        new_lines = []
        removed_lines = []
        for line in spec_lines:
            stripped = line.strip()
            if stripped in removal_targets:
                removed_lines.append(stripped)
                continue
            new_lines.append(line)

        if not removed_lines:
            return False

        new_spec = '\n'.join(new_lines).rstrip() + '\n'
        SpecFileRevision.objects.create(
            package=package,
            content=new_spec,
            commit_message='Auto-fixed: removed stale literal %files entries for missing paths',
        )
        log_package(package_id, 'info', f'Auto-fixed spec: removed stale %files entries: {removed_lines[:6]}')
        logger.info(f"Removed stale %%files entries for {package.name}: {removed_lines}")
        return True

    except Exception as e:
        logger.error(f"Error in missing_files_section_paths fix for package {package_id}: {e}")
        return False


def _detect_and_fix_invalid_buildrequires(package_id: int, build_log: str) -> bool:
    """
    Detect invalid BuildRequires entries that come from malformed dependency
    normalization, such as extras/self-deps/alias names:
    - python3dist(aiohttp[speedups]) -> python3dist(aiohttp)
    - python3dist(protobuf-devel) -> python3dist(protobuf)
    - python3dist(yaml) while building pyyaml -> remove self-dependency
    - BuildRequires: zope while building zope-interface -> remove self-dependency
    """
    import re
    from backend.apps.packages.models import Package, SpecFileRevision
    from backend.core.error_analyzer import BuildErrorAnalyzer

    try:
        package = Package.objects.get(id=package_id)
        current_spec = SpecFileRevision.objects.filter(package=package).order_by('-created_at').first()
        if not current_spec:
            return False

        analyzer = BuildErrorAnalyzer()
        errors = analyzer.analyze(build_log or '')
        missing_items = []
        for error in errors:
            if error.category in {'Missing Packages', 'Missing Dependencies'}:
                missing_items.extend(error.items or [])
        if not missing_items:
            return False

        content = current_spec.content
        changed = False
        applied = []

        def _replacement_for_item(item: str) -> str | None:
            import re

            bad_aliases = {
                'python3-python3dist',
                'python3dist',
                'python3-venv',
                'python3-python3',
                'python2-python2',
                'python-python',
            }
            if (item or '').strip().lower() in bad_aliases:
                return ''

            # Normalize mixed-case distro python package aliases from logs,
            # e.g. python3-PyJWT -> BuildRequires: python3-pyjwt
            m = re.match(r'^python3?-([A-Za-z0-9._+\-\[\],]+)$', (item or '').strip())
            if m:
                base = re.sub(r'\[[^\]]*\]', '', m.group(1)).replace('_', '-').lower()
                if not base:
                    return None
                if base.endswith('-devel'):
                    base = base[:-6]
                    if not base:
                        return None
                    # Handle invalid distro aliases like python3-3.10-devel.
                    if re.match(r'^\d+(?:\.\d+)+$', base):
                        return 'BuildRequires: python-devel'
                if base == 'pyjwt-crypto':
                    base = 'pyjwt'
                if base == 'openssl':
                    return 'BuildRequires: openssl-devel'
                return f'BuildRequires: python3-{base}'

            normalized = _normalize_dep_names(item)
            if not normalized:
                return None
            if _is_self_dependency_item(package, item):
                return ''
            if item.lower().startswith('python3dist('):
                for cand in normalized:
                    base = cand.lower()
                    if base.startswith('python3-'):
                        base = base[8:]
                    if re.match(r'^[a-z0-9._+-]+$', base):
                        return f'BuildRequires: python3dist({base})'

            # Plain package tokens from PyPI metadata can appear without the
            # python3- prefix (e.g. "pbs-installer") and fail in builddep.
            # Normalize them to python3-* while avoiding known system packages.
            plain_item = (item or '').strip().lower()
            if re.match(r'^[a-z0-9][a-z0-9._+-]*$', plain_item) and not plain_item.startswith(('python3-', 'python-')):
                system_like = {
                    'gcc', 'gcc-c++', 'g++', 'cargo', 'rust', 'rustc', 'rust-toolset',
                    'openssl-devel', 'python-devel', 'pyproject-rpm-macros', 'cmake', 'make',
                    'autoconf', 'automake', 'libtool',
                }
                if plain_item not in system_like:
                    base = normalized[0].lower()
                    if base.startswith('python3-'):
                        base = base[8:]
                    elif base.startswith('python-'):
                        base = base[7:]
                    if re.match(r'^[a-z0-9._+-]+$', base):
                        return f'BuildRequires: python3-{base}'
            return None

        for item in missing_items:
            item = (item or '').strip()
            if not item:
                continue

            replacement = _replacement_for_item(item)
            if replacement is None:
                continue

            line_pattern = re.compile(
                r'^\s*BuildRequires:\s*' + re.escape(item) + r'\s*$\n?',
                flags=re.MULTILINE | re.IGNORECASE,
            )
            if not re.search(line_pattern, content):
                # Also handle plain-name BuildRequires lines like "BuildRequires: zope"
                bare_item = re.sub(r'^python3dist\(([^)]+)\).*$', r'\1', item, flags=re.IGNORECASE)
                line_pattern = re.compile(
                    r'^\s*BuildRequires:\s*' + re.escape(bare_item) + r'\s*$\n?',
                    flags=re.MULTILINE | re.IGNORECASE,
                )
                if not re.search(line_pattern, content):
                    continue

            if replacement == '':
                content = re.sub(line_pattern, '', content)
                applied.append(f'Removed invalid self BuildRequires: {item}')
                changed = True
                continue

            if replacement in content:
                content = re.sub(line_pattern, '', content)
                applied.append(f'Removed duplicate invalid BuildRequires: {item}')
                changed = True
                continue

            content, count = re.subn(line_pattern, replacement + '\n', content, count=1)
            if count:
                applied.append(f'Replaced invalid BuildRequires: {item} -> {replacement}')
                changed = True

        if not changed or content == current_spec.content:
            return False

        SpecFileRevision.objects.create(
            package=package,
            content=content,
            commit_message='Auto-fixed: normalized invalid BuildRequires aliases/self-dependencies',
        )
        log_package(package_id, 'info', f'Auto-fixed spec: {'; '.join(applied)}')
        logger.info(f"Normalized invalid BuildRequires for {package.name}: {applied}")
        return True

    except Exception as e:
        logger.error(f"Error in invalid_buildrequires fix for package {package_id}: {e}")
        return False


def _detect_and_fix_missing_distinfo_glob(package_id: int, build_log: str) -> bool:
    """
    Fix ``%pyproject_install`` failing on a literal ``*.dist-info/INSTALLER``.

    Platform wheels can install pure modules into an otherwise empty
    %{python3_sitelib} while their dist-info lands in %{python3_sitearch}.
    The RHEL macro loops over ``$site_dir/*.dist-info`` without nullglob, so
    the unmatched pattern is processed literally.  Enabling nullglob around
    %pyproject_install skips the dist-info-less site dir.
    """
    import re
    from backend.apps.packages.models import Package, SpecFileRevision

    if '*.dist-info/INSTALLER' not in (build_log or ''):
        return False

    try:
        package = Package.objects.get(id=package_id)
        current_spec = SpecFileRevision.objects.filter(package=package).order_by('-created_at').first()
        if not current_spec:
            return False

        content = current_spec.content
        if re.search(r'^\s*shopt\s+-s\s+nullglob\s*$', content, flags=re.MULTILINE):
            return False

        new_spec, count = re.subn(
            r'^(\s*)%pyproject_install\s*$',
            r'\1shopt -s nullglob\n\1%pyproject_install\n\1shopt -u nullglob',
            content,
            flags=re.MULTILINE,
            count=1,
        )
        if not count or new_spec == content:
            return False

        SpecFileRevision.objects.create(
            package=package,
            content=new_spec,
            commit_message='Auto-fixed: enabled nullglob around %pyproject_install for site dir without dist-info',
        )
        log_package(
            package_id, 'info',
            'Auto-fixed spec: enabled nullglob around %pyproject_install (site dir without dist-info)',
        )
        return True

    except Exception as e:
        logger.error(f"Error in missing_distinfo_glob fix for package {package_id}: {e}")
        return False


_QA_RPATHS_LINE = 'export QA_RPATHS=$(( 0x0001|0x0010 ))'


def _detect_and_fix_standard_rpath(package_id: int, build_log: str) -> bool:
    """
    Allow standard/empty RPATHs (e.g. /usr/lib64 baked into a binary by the
    upstream build system) that make check-rpaths fail %install.  Only applied
    when every reported problem is of the benign 0x0001/0x0010 kinds.
    """
    import re
    from backend.apps.packages.models import Package, SpecFileRevision

    codes = re.findall(r'ERROR\s+(0x)?(\d{4}): file \S+ contains', build_log or '')
    if 'check-rpaths' not in (build_log or '') or not codes:
        return False
    if any(code not in ('0001', '0010') for _, code in codes):
        return False

    try:
        package = Package.objects.get(id=package_id)
        current_spec = SpecFileRevision.objects.filter(package=package).order_by('-created_at').first()
        if not current_spec or _QA_RPATHS_LINE in current_spec.content:
            return False
        lines = current_spec.content.split('\n')
        try:
            install_idx = next(i for i, l in enumerate(lines) if l.strip() == '%install')
        except StopIteration:
            return False
        lines.insert(install_idx + 1, _QA_RPATHS_LINE)
        SpecFileRevision.objects.create(
            package=package,
            content='\n'.join(lines),
            commit_message='Auto-fixed: allowed standard RPATHs reported by check-rpaths',
        )
        log_package(package_id, 'info', 'Auto-fixed spec: allowed standard/empty RPATHs (QA_RPATHS) in %install')
        return True
    except Exception as e:
        logger.error(f'Error in standard_rpath fix for package {package_id}: {e}')
        return False


_POETRY_UNION_MARKER = '# ReqPM: collapse invalid Poetry union constraint for '


def _collapse_version_union(spec: str) -> str | None:
    """Collapse ``>=4.0,<5.0 || >=5.0,<6.0`` into its hull ``>=4.0,<6.0``."""
    import re
    from packaging.version import InvalidVersion, Version

    lowers, uppers = [], []
    for alternative in spec.split('||'):
        lower = upper = None
        for clause in (c.strip() for c in alternative.split(',')):
            if not clause:
                continue
            m = re.match(r'^(>=|<=|==|>|<)\s*([0-9][0-9A-Za-z.!+-]*)$', clause)
            if not m:
                return None
            op, raw = m.groups()
            try:
                version = Version(raw)
            except InvalidVersion:
                return None
            if op in ('>=', '>', '=='):
                lower = (version, '>' if op == '>' else '>=')
            if op in ('<', '<=', '=='):
                upper = (version, '<' if op == '<' else '<=')
        lowers.append(lower)
        uppers.append(upper)
    if not lowers:
        return None
    parts = []
    if all(lowers):
        parts.append('{}{}'.format(min(lowers)[1], min(lowers)[0]))
    if all(uppers):
        parts.append('{}{}'.format(max(uppers)[1], max(uppers)[0]))
    return ','.join(parts) or None


def _detect_and_fix_poetry_union_requirement(package_id: int, build_log: str) -> bool:
    """
    Fix Poetry metadata with ``||`` unions (invalid PEP 508) that make
    %pyproject_buildrequires fail, e.g. django = "^4.0 | ^5.0" becoming
    ``django (>=4.0,<5.0 || >=5.0,<6.0)``.  Rewrites the dependency's union
    constraints in pyproject.toml during %prep to their contiguous hull.
    """
    import re
    from backend.apps.packages.models import Package, SpecFileRevision

    match = re.search(
        r"Requirement '([A-Za-z0-9][A-Za-z0-9._-]*)\s*(?:\[[^\]]*\])?\s*\(([^)]*\|\|[^)]*)\)[^']*' "
        r"from [^\n]*is invalid",
        build_log or '',
    )
    if not match:
        return False
    name, union = match.group(1), match.group(2)
    hull = _collapse_version_union(union)
    if not hull:
        return False

    try:
        package = Package.objects.get(id=package_id)
        current_spec = SpecFileRevision.objects.filter(package=package).order_by('-created_at').first()
        if not current_spec:
            return False
        content = current_spec.content
        marker = f'{_POETRY_UNION_MARKER}{name}'
        if marker in content:
            return False

        lines = content.split('\n')
        try:
            prep_idx = next(i for i, l in enumerate(lines) if l.strip() == '%prep')
        except StopIteration:
            return False
        end_idx = next(
            (i for i in range(prep_idx + 1, len(lines))
             if re.match(r'^%(generate_buildrequires|build|install|check|files|package|description|changelog)\b',
                         lines[i])),
            len(lines),
        )
        while end_idx > prep_idx + 1 and not lines[end_idx - 1].strip():
            end_idx -= 1

        snippet = [
            '',
            marker,
            "%{__python3} - <<'REQPM_POETRY_UNION'",
            'import pathlib, re',
            f'name, spec = {name!r}, {hull!r}',
            "path = pathlib.Path('pyproject.toml')",
            'if path.exists():',
            '    norm = lambda s: re.sub(r"[-_.]+", "-", s.strip().strip(\'"\')).lower()',
            '    out, in_deps, in_dep = [], False, False',
            '    for line in path.read_text().splitlines(keepends=True):',
            r'        header = re.match(r"^\[([^\]]+)\]\s*$", line)',
            '        if header:',
            '            in_deps = header.group(1).strip() == "tool.poetry.dependencies"',
            '            in_dep = False',
            '        elif in_deps:',
            r'            key = re.match(r"^([A-Za-z0-9_.\"-]+)\s*=", line)',
            '            if key:',
            '                in_dep = norm(key.group(1)) == norm(name)',
            '            if in_dep:',
            r'                line = re.sub(r"\"[^\"\n]*\|[^\"\n]*\"", "\"" + spec + "\"", line)',
            '        out.append(line)',
            '    path.write_text("".join(out))',
            'REQPM_POETRY_UNION',
        ]
        lines[end_idx:end_idx] = snippet
        new_spec = '\n'.join(lines)

        SpecFileRevision.objects.create(
            package=package,
            content=new_spec,
            commit_message=f'Auto-fixed: collapsed invalid Poetry union constraint for {name} to {hull}',
        )
        log_package(
            package_id, 'info',
            f'Auto-fixed spec: Poetry metadata had invalid "||" constraint for {name}; using {hull}',
        )
        return True
    except Exception as e:
        logger.error(f'Error in poetry_union_requirement fix for package {package_id}: {e}')
        return False


def _detect_and_fix_pyproject_save_files_invalid_m_option(package_id: int, build_log: str) -> bool:
    """Recover when rpm macros do not support `%pyproject_save_files -M`."""
    import re
    from backend.apps.packages.models import Package, SpecFileRevision

    text = build_log or ''
    if "invalid option -- 'M'" not in text and 'Unknown option M in pyproject_save_files()' not in text:
        return False

    try:
        package = Package.objects.get(id=package_id)
        current_spec = SpecFileRevision.objects.filter(package=package).order_by('-created_at').first()
        if not current_spec:
            return False

        raw_name = (package.python_name or package.name or '').strip()
        forced_module = re.sub(r'[-.]', '_', raw_name).lower()
        forced_module = re.sub(r'^python3?_', '', forced_module)
        forced_module = re.sub(r'^python_', '', forced_module)
        if not re.match(r'^[A-Za-z_][A-Za-z0-9_]*$', forced_module):
            return False

        new_spec, count = re.subn(
            r'^\s*%pyproject_save_files\s+-M\s*$',
            f'%pyproject_save_files {forced_module}',
            current_spec.content,
            flags=re.MULTILINE,
            count=1,
        )
        if not count or new_spec == current_spec.content:
            return False

        SpecFileRevision.objects.create(
            package=package,
            content=new_spec,
            commit_message=f'Auto-fixed: replaced unsupported %pyproject_save_files -M with module glob {forced_module}',
        )
        log_package(package_id, 'info', f'Auto-fixed unsupported -M option by using module glob: {forced_module}')
        return True
    except Exception as e:
        logger.error(f'Error in _detect_and_fix_pyproject_save_files_invalid_m_option for {package_id}: {e}')
        return False


def _lookup_devel_package_via_mock(target: str, item: str) -> str | None:
    """
    Query the mock chroot's dnf to find which RPM package provides a header
    file or pkg-config library.  Uses the shared bootstrap chroot with
    --no-clean so no fresh chroot initialisation is required.

    item may be a bare header filename ('ffi.h') or a pkg-config name ('libffi').
    Returns the provider package name, or None if the lookup fails / times out.
    """
    import shutil as _shutil
    import subprocess as _subprocess

    mock_bin = _shutil.which('mock') or '/usr/bin/mock'
    if not os.path.exists(mock_bin):
        return None

    # Build the dnf whatprovides expression
    if item.endswith('.h'):
        query = f'*/{item}'
    else:
        # pkg-config provides — RPM dependency syntax
        query = f'pkgconfig({item})'

    if os.geteuid() != 0:
        cmd = ['sudo', '-n', mock_bin]
    else:
        cmd = [mock_bin]
    cmd += [
        '-r', target, '--no-clean', '--shell',
        f'dnf repoquery --whatprovides "{query}" --qf "%{{name}}" 2>/dev/null'
        f' | grep -v "^$" | head -1'
    ]

    try:
        env = os.environ.copy()
        env.update({'LANG': 'en_US.UTF-8', 'LC_ALL': 'en_US.UTF-8'})
        result = _subprocess.run(cmd, capture_output=True, text=True, timeout=60, env=env)
        if result.returncode == 0 and result.stdout.strip():
            # Filter out mock INFO/WARNING lines
            lines = [
                l.strip() for l in result.stdout.split('\n')
                if l.strip() and not l.startswith('INFO') and not l.startswith('WARNING')
            ]
            if lines:
                pkg = lines[0]
                # Sanity-check: must look like an RPM package name
                if re.match(r'^[a-zA-Z][a-zA-Z0-9._+-]+$', pkg):
                    return pkg
    except Exception as e:
        logger.debug(f"mock dnf lookup for {item!r} failed: {e}")
    return None


def _detect_and_fix_missing_header_files(package_id: int, build_log: str) -> bool:
    """
    Detect 'Missing Header Files' errors (missing headers or pkg-config libraries)
    and add the corresponding -devel packages as BuildRequires in the spec.

    Uses a static HEADER_TO_DEVEL map for the most common libraries; falls back
    to a dnf repoquery lookup inside the mock chroot for unknown items.

    Returns True when a new spec revision was created (triggers a rebuild).
    """
    from backend.apps.packages.models import Package, SpecFileRevision
    from backend.core.error_analyzer import BuildErrorAnalyzer
    from backend.core.spec_fixer import SpecFixer, HEADER_TO_DEVEL

    try:
        package = Package.objects.get(id=package_id)

        analyzer = BuildErrorAnalyzer()
        errors = analyzer.analyze(build_log)
        header_errors = [e for e in errors if e.category == 'Missing Header Files']
        if not header_errors:
            return False

        all_items = []
        for e in header_errors:
            all_items.extend(e.items)
        if not all_items:
            return False

        # De-duplicate while preserving order
        seen_items: set = set()
        unique_items = [i for i in all_items if not (i in seen_items or seen_items.add(i))]

        packages_to_add = []
        unknown = []
        for item in unique_items:
            pkg = HEADER_TO_DEVEL.get(item)
            if pkg:
                packages_to_add.append(pkg)
            else:
                unknown.append(item)

        # For items not in the static map, try a live mock lookup
        if unknown:
            target = mock_target(package.project.rhel_version, package.project.enable_epel)
            for item in unknown:
                pkg = _lookup_devel_package_via_mock(target, item)
                if pkg:
                    logger.info(f"mock dnf resolved {item!r} \u2192 {pkg!r} for {package.name}")
                    packages_to_add.append(pkg)
                else:
                    logger.debug(f"No devel package found for header/pc: {item!r}")

        if not packages_to_add:
            logger.info(f"No devel packages mapped for {package.name}'s missing headers: {unique_items}")
            return False

        # De-duplicate
        seen_pkgs: set = set()
        packages_to_add = [p for p in packages_to_add if not (p in seen_pkgs or seen_pkgs.add(p))]

        current_spec = SpecFileRevision.objects.filter(
            package=package
        ).order_by('-created_at').first()
        if not current_spec:
            return False

        fixer = SpecFixer()
        new_spec, applied = fixer._add_buildrequires_items(current_spec.content, packages_to_add)
        if not applied:
            logger.info(f"All devel packages already present in spec for {package.name}")
            return False

        SpecFileRevision.objects.create(
            package=package,
            content=new_spec,
            commit_message=f'Auto-fix: add missing devel packages ({"; ".join(applied)})'
        )
        log_package(package_id, 'info', f'Auto-fixed spec: {"; ".join(applied)}')
        logger.info(f"Fixed missing devel packages for {package.name}: {applied}")
        return True

    except Exception as e:
        logger.error(f"Error in _detect_and_fix_missing_header_files for {package_id}: {e}")
        return False


def _detect_and_fix_self_buildrequires(package_id: int, build_log: str, root_log: str = '') -> bool:
    """
    Detect when a package lists itself as a BuildRequires (self-dependency).
    This happens when PyPI metadata incorrectly includes the package as its own
    runtime/build dependency and pyp2spec blindly copies it into the spec.
    Removes the offending BuildRequires line and saves a new spec revision.
    Returns True when a fix was applied.
    """
    import re
    from backend.apps.packages.models import Package, SpecFileRevision

    combined = (build_log or '') + '\n' + (root_log or '')
    matches = re.findall(
        r"No matching package to install: ['\"]?python3?dist\(([^)]+)\)['\"]?",
        combined,
        re.IGNORECASE,
    )
    if not matches:
        return False

    try:
        package = Package.objects.get(id=package_id)

        def _norm(name: str) -> str:
            return re.sub(r'[-.]', '_', name).lower()

        pkg_norm = _norm(package.name)
        # Strip common RPM prefix so python3-awx-foo and awx_foo both match
        pkg_dist = re.sub(r'^python3?_', '', pkg_norm)

        self_refs = [
            m for m in matches
            if _norm(m) in (pkg_dist, pkg_norm)
        ]
        if not self_refs:
            return False

        current_spec = SpecFileRevision.objects.filter(
            package=package
        ).order_by('-created_at').first()
        if not current_spec:
            return False

        new_spec = current_spec.content
        for ref in self_refs:
            new_spec = re.sub(
                rf'^BuildRequires:\s+python3?dist\({re.escape(ref)}\)[^\n]*\n',
                '',
                new_spec,
                flags=re.MULTILINE | re.IGNORECASE,
            )

        if new_spec == current_spec.content:
            logger.info(f'Self-dep BuildRequires not found in spec for {package.name}')
            return False

        SpecFileRevision.objects.create(
            package=package,
            content=new_spec,
            commit_message=f'Auto-fix: removed self-referential BuildRequires ({", ".join(self_refs)})',
        )
        log_package(package_id, 'info',
                    f'Auto-fixed: removed self-referential BuildRequires ({", ".join(self_refs)})')
        logger.info(f'Fixed self-referential BuildRequires for {package.name}: {self_refs}')
        return True

    except Exception as e:
        logger.error(f'Error in _detect_and_fix_self_buildrequires for {package_id}: {e}')
        return False


def _detect_and_fix_bad_setuptools_requires(package_id: int, build_log: str, root_log: str = '') -> bool:
    """
    Fix malformed setuptools-related BuildRequires lines such as:
      - BuildRequires: python3dist(setuptools-devel)
      - BuildRequires: setuptools (when python3dist(setuptools) already exists)
    """
    import re
    from backend.apps.packages.models import Package, SpecFileRevision

    combined = (build_log or '') + '\n' + (root_log or '')
    if not re.search(r"python3dist\(setuptools-devel\)|No matching package to install: ['\"]?setuptools['\"]?", combined, re.I):
        return False

    try:
        package = Package.objects.get(id=package_id)
        current_spec = SpecFileRevision.objects.filter(package=package).order_by('-created_at').first()
        if not current_spec:
            return False

        new_spec = current_spec.content
        fixes = []

        patched = re.sub(
            r'^\s*BuildRequires:\s+python3dist\(setuptools-devel\)[^\n]*\s*$\n?',
            '',
            new_spec,
            flags=re.MULTILINE | re.IGNORECASE,
        )
        if patched != new_spec:
            new_spec = patched
            fixes.append('Removed invalid BuildRequires: python3dist(setuptools-devel)')

        if 'BuildRequires: python3dist(setuptools)' in new_spec:
            patched = re.sub(
                r'^\s*BuildRequires:\s+setuptools\b[^\n]*\s*$\n?',
                '',
                new_spec,
                flags=re.MULTILINE | re.IGNORECASE,
            )
            if patched != new_spec:
                new_spec = patched
                fixes.append('Removed redundant BuildRequires: setuptools')

        if new_spec == current_spec.content or not fixes:
            return False

        SpecFileRevision.objects.create(
            package=package,
            content=new_spec,
            commit_message=f"Auto-fixed setuptools requirements ({'; '.join(fixes)})",
        )
        log_package(package_id, 'info', f"Auto-fixed spec: {'; '.join(fixes)}")
        logger.info(f"Fixed setuptools BuildRequires for {package.name}: {fixes}")
        return True

    except Exception as e:
        logger.error(f"Error in _detect_and_fix_bad_setuptools_requires for {package_id}: {e}")
        return False


def _detect_and_fix_no_pip_in_chroot(package_id: int, build_log: str) -> bool:
    """
    When %pyproject_wheel fails with 'No module named pip' or 'No module named
    wheel', the chroot is missing pip/wheel because %generate_buildrequires was
    not present in the spec.  Fix: add the section so mock installs the tools.
    """
    import re
    from backend.apps.packages.models import Package, SpecFileRevision

    combined = build_log or ''
    if 'No module named pip' not in combined and 'No module named wheel' not in combined:
        return False

    try:
        package = Package.objects.get(id=package_id)
        current_spec = SpecFileRevision.objects.filter(
            package=package
        ).order_by('-created_at').first()
        if not current_spec:
            return False

        content = current_spec.content

        if '%pyproject_buildrequires' in content:
            # Already present — different underlying problem, don't loop.
            return False

        if '%generate_buildrequires' in content:
            new_content = re.sub(
                r'^(%generate_buildrequires\b)',
                r'\1\n%pyproject_buildrequires',
                content,
                flags=re.MULTILINE,
                count=1,
            )
        else:
            new_content = re.sub(
                r'^(%build\b)',
                r'%generate_buildrequires\n%pyproject_buildrequires\n\n\1',
                content,
                flags=re.MULTILINE,
                count=1,
            )

        if new_content == content:
            return False

        SpecFileRevision.objects.create(
            package=package,
            content=new_content,
            commit_message='Auto-fix: add %generate_buildrequires so pip/wheel are installed in chroot',
        )
        log_package(package_id, 'info', 'Auto-fixed: added %generate_buildrequires %pyproject_buildrequires')
        logger.info(f'Fixed missing %generate_buildrequires for {package.name}')
        return True

    except Exception as e:
        logger.error(f'Error in _detect_and_fix_no_pip_in_chroot for {package_id}: {e}')
        return False


def _detect_and_fix_pyproject_buildrequires_no_runtime(package_id: int, build_log: str) -> bool:
    """
        Some backends cannot provide runtime metadata during %generate_buildrequires,
        causing failures like:
      "The build backend cannot provide build metadata ... use -R flag ..."

        We also see failures where hook-generated runtime metadata is treated as
        mandatory during buildrequires generation, e.g.:
            "Handling msal<2,>=1.29 from hook generated metadata: Requires-Dist (...)"
            "Requirement not satisfied: msal<2,>=1.29"

    Fix: ensure %pyproject_buildrequires includes -R.
    """
    import re
    from backend.apps.packages.models import Package, SpecFileRevision

    combined = build_log or ''
    has_backend_metadata_failure = ('build backend cannot provide build metadata' in combined)
    has_hook_runtime_unsatisfied = bool(re.search(
        r'Handling\s+.+\s+from hook generated metadata:\s+Requires-Dist.+\n.*Requirement not satisfied:\s+[^\n]+',
        combined,
        re.IGNORECASE,
    ))

    if not has_backend_metadata_failure and not has_hook_runtime_unsatisfied:
        return False

    if '%generate_buildrequires' not in combined and '%pyproject_buildrequires' not in combined:
        return False

    try:
        package = Package.objects.get(id=package_id)
        current_spec = SpecFileRevision.objects.filter(
            package=package
        ).order_by('-created_at').first()
        if not current_spec:
            return False

        content = current_spec.content
        lines = content.splitlines()
        changed = False

        for i, line in enumerate(lines):
            stripped = line.strip()
            if stripped.startswith('#') or '%pyproject_buildrequires' not in stripped:
                continue
            if re.search(r'(^|\s)(?:-R|--no-runtime)(\s|$)', line):
                continue
            if re.search(r'(^|\s)(?:-x\S*|--extras(?:=\S*)?)(?=\s|$)', line):
                continue
            lines[i] = f"{line.rstrip()} -R"
            changed = True

        new_content = '\n'.join(lines)
        if content.endswith('\n'):
            new_content += '\n'

        if not changed and '%generate_buildrequires' in content and '%pyproject_buildrequires' not in content:
            new_content = re.sub(
                r'^(%generate_buildrequires\b)',
                r'\1\n%pyproject_buildrequires -R',
                content,
                flags=re.MULTILINE,
                count=1,
            )
            changed = (new_content != content)

        if not changed:
            return False

        SpecFileRevision.objects.create(
            package=package,
            content=new_content,
            commit_message='Auto-fix: add -R to %pyproject_buildrequires for pre-build metadata backend failure',
        )
        log_package(package_id, 'info', 'Auto-fixed: added -R to %pyproject_buildrequires')
        logger.info(f'Fixed pyproject buildrequires runtime metadata failure for {package.name}')
        return True

    except Exception as e:
        logger.error(f'Error in _detect_and_fix_pyproject_buildrequires_no_runtime for {package_id}: {e}')
        return False


def _detect_and_fix_pyproject_license_keyerror(package_id: int, build_log: str, root_log: str = '') -> bool:
    """
    Detect setuptools pyproject license parsing crashes like:
      KeyError: 'text'
      ... setuptools/config/_apply_pyprojecttoml.py ... _license

    and route through the existing Invalid Pyproject License fixer.
    """
    from backend.apps.packages.models import Package, SpecFileRevision
    from backend.core.spec_fixer import SpecFixer

    combined = (build_log or '') + '\n' + (root_log or '')
    if "KeyError: 'text'" not in combined:
        return False
    if '_apply_pyprojecttoml.py' not in combined or '_license' not in combined:
        return False

    try:
        package = Package.objects.get(id=package_id)
        current_spec = SpecFileRevision.objects.filter(package=package).order_by('-created_at').first()
        if not current_spec:
            return False

        fixer = SpecFixer()
        new_content, fixes = fixer.apply_fixes(
            current_spec.content,
            [{'category': 'Invalid Pyproject License', 'items': []}],
        )

        if new_content == current_spec.content:
            return False

        SpecFileRevision.objects.create(
            package=package,
            content=new_content,
            commit_message='Auto-fix: normalized pyproject license table format for setuptools parsing',
        )
        fix_msg = '; '.join(fixes) if fixes else 'normalized pyproject license format'
        log_package(package_id, 'info', f'Auto-fixed pyproject license parsing failure: {fix_msg}')
        logger.info(f'Fixed pyproject license KeyError for {package.name}: {fix_msg}')
        return True
    except Exception as e:
        logger.error(f'Error in _detect_and_fix_pyproject_license_keyerror for {package_id}: {e}')
        return False


def _detect_and_fix_extras_in_buildrequires(package_id: int, build_log: str, root_log: str = '') -> bool:
    """
    Fix BuildRequires entries that use PEP 508 extras bracket notation, which
    RPM does not support (e.g. python3-pyjwt[crypto] or python3dist(twisted[tls])).
        Triggers when mock reports a missing package whose name contains brackets,
        including solver messages like:
            "nothing provides requested (python3dist(pyjwt[crypto]) < 3~~ with ...)"
    """
    import re
    from backend.apps.packages.models import Package, SpecFileRevision

    combined = (build_log or '') + '\n' + (root_log or '')
    if not re.search(r'\[[a-zA-Z0-9_,\s]+\]', combined):
        return False
    if not re.search(
        r"(?:No matching package to install|cannot install|Failed to install|nothing provides requested|Problem:\s*nothing provides)[^\\n]*\[[a-zA-Z0-9_,]+\]",
        combined,
        re.IGNORECASE,
    ):
        return False

    try:
        package = Package.objects.get(id=package_id)
        current_spec = SpecFileRevision.objects.filter(
            package=package
        ).order_by('-created_at').first()
        if not current_spec:
            return False

        content = current_spec.content
        # Strip bracket extras from every BuildRequires line:
        #   python3-pyjwt[crypto]          → python3-pyjwt
        #   python3dist(twisted[tls])      → python3dist(twisted)
        new_content, count = re.subn(
            r'^(BuildRequires:[^\[#\n]+?)\[[^\]]+\](\)?)',
            r'\1\2',
            content,
            flags=re.MULTILINE,
        )

        # If the extras requirement is being generated dynamically by
        # %pyproject_buildrequires (not present as a static BuildRequires line),
        # switch to -R so runtime extras are not pulled into builddep solving.
        if (not count or new_content == content) and '%pyproject_buildrequires' in content:
            lines = content.splitlines()
            changed_runtime = False
            for i, line in enumerate(lines):
                stripped = line.strip()
                if stripped.startswith('#') or '%pyproject_buildrequires' not in stripped:
                    continue
                if re.search(r'(^|\s)(?:-R|--no-runtime)(\s|$)', line):
                    continue
                if re.search(r'(^|\s)(?:-x\S*|--extras(?:=\S*)?)(?=\s|$)', line):
                    continue
                lines[i] = f"{line.rstrip()} -R"
                changed_runtime = True

            if changed_runtime:
                new_content = '\n'.join(lines)
                if content.endswith('\n'):
                    new_content += '\n'
                SpecFileRevision.objects.create(
                    package=package,
                    content=new_content,
                    commit_message='Auto-fix: set %pyproject_buildrequires -R for extras-only python3dist solver failure',
                )
                log_package(package_id, 'info', 'Auto-fixed: set %pyproject_buildrequires -R to avoid extras-only solver requirements')
                logger.info(f'Set %pyproject_buildrequires -R for extras solver failure in {package.name}')
                return True

        if not count or new_content == content:
            return False

        SpecFileRevision.objects.create(
            package=package,
            content=new_content,
            commit_message=f'Auto-fix: stripped extras brackets from {count} BuildRequires line(s)',
        )
        log_package(package_id, 'info',
                    f'Auto-fixed: stripped bracket extras from {count} BuildRequires line(s)')
        logger.info(f'Stripped bracket extras from BuildRequires for {package.name} ({count} lines)')
        return True

    except Exception as e:
        logger.error(f'Error in _detect_and_fix_extras_in_buildrequires for {package_id}: {e}')
        return False


def _detect_and_fix_dependency_runtime_requires(package_id: int, build_log: str, root_log: str = '') -> bool:
    """
    Detect solver failures where a dependency RPM exists but its runtime
    Requires are unsatisfiable (often because extras notation leaked into
    generated python3dist() requirements), then patch that dependency package
    spec in %prep to normalize pyproject constraints and queue a rebuild.

    Example root.log lines:
      nothing provides python3.12dist(pbs-installer[download]) >= 2025.6.10
        needed by python3-poetry-2.4.1-1.el10.noarch ...
      nothing provides python3.12dist(poetry-core) = 2.4
        needed by python3-poetry-2.4.1-1.el10.noarch ...
    """
    import re
    from backend.apps.packages.models import Package, SpecFileRevision

    combined = (build_log or '') + '\n' + (root_log or '')
    if 'nothing provides' not in combined or 'needed by python3-' not in combined:
        return False

    try:
        blocked_pkg = Package.objects.get(id=package_id)
    except Exception:
        return False

    # offender_name -> {'extras': set[str], 'exact_pins': set[(name, version)]}
    offenders = {}

    for line in (root_log or '').splitlines():
        if 'nothing provides' not in line or 'needed by python3-' not in line:
            continue

        m_needed = re.search(r'needed by\s+python3-([A-Za-z0-9._+-]+)-', line, re.IGNORECASE)
        m_req = re.search(r'python3(?:\.\d+)?dist\(([^)]+)\)', line, re.IGNORECASE)
        if not m_needed or not m_req:
            continue

        offender_name = m_needed.group(1).strip().lower()
        req_name = m_req.group(1).strip()
        data = offenders.setdefault(offender_name, {'extras': set(), 'exact_pins': set()})

        if '[' in req_name and ']' in req_name:
            data['extras'].add(req_name.split('[', 1)[0].strip().lower())

        m_pin = re.search(
            r'python3(?:\.\d+)?dist\(([^)]+)\)\s*=\s*([0-9]+(?:\.[0-9]+){1,2})',
            line,
            re.IGNORECASE,
        )
        if m_pin:
            pin_name = m_pin.group(1).strip().lower()
            pin_ver = m_pin.group(2).strip()
            data['exact_pins'].add((pin_name, pin_ver))

    if not offenders:
        return False

    fixed_any = False
    for offender_name, data in offenders.items():
        dep_pkg = Package.objects.filter(project=blocked_pkg.project, name__iexact=offender_name).exclude_releases().first()
        if not dep_pkg:
            continue

        current_spec = SpecFileRevision.objects.filter(package=dep_pkg).order_by('-created_at').first()
        if not current_spec:
            continue

        content = current_spec.content
        marker = '# Auto-fix: sanitize dependency constraints for local RPM solver compatibility.'

        sed_lines = []
        for base_name in sorted(data['extras']):
            escaped = re.escape(base_name)
            sed_lines.append(
                f"sed -i -E \"s/{escaped}\\[[^]]+\\]/{base_name}/g\" pyproject.toml"
            )

        for pin_name, pin_ver in sorted(data['exact_pins']):
            parts = pin_ver.split('.')
            if len(parts) == 1:
                lower = f'{pin_ver}.0.0'
            elif len(parts) == 2:
                lower = f'{pin_ver}.0'
            else:
                lower = pin_ver

            try:
                major = int(parts[0])
            except Exception:
                continue
            upper = f'{major + 1}.0'

            escaped_name = re.escape(pin_name)
            escaped_ver = re.escape(pin_ver)
            sed_lines.append(
                f"sed -i -E \"s/{escaped_name}([[:space:]]*)=+([[:space:]]*){escaped_ver}([[:space:]]*)/{pin_name} >= {lower}, < {upper}/g\" pyproject.toml"
            )
            sed_lines.append(
                f"sed -i -E \"s/{escaped_name}([[:space:]]*)\\(([[:space:]]*)=+([[:space:]]*){escaped_ver}(\\.0+)?([[:space:]]*)\\)/{pin_name} (>= {lower}, < {upper})/g\" pyproject.toml"
            )

        if not sed_lines:
            continue

        missing_sed_lines = [line for line in sed_lines if line not in content]
        if not missing_sed_lines:
            continue

        if marker in content:
            marker_line = marker
            marker_with_inserts = marker_line + '\n' + '\n'.join(missing_sed_lines)
            new_content = content.replace(marker_line, marker_with_inserts, 1)
        else:
            setup_match = re.search(r'^(%setup[^\n]*\n)', content, flags=re.MULTILINE)
            if not setup_match:
                continue
            inject = setup_match.group(1) + marker + '\n' + '\n'.join(missing_sed_lines) + '\n'
            new_content = content.replace(setup_match.group(1), inject, 1)

        if new_content == content:
            continue

        new_rev = SpecFileRevision.objects.create(
            package=dep_pkg,
            content=new_content,
            commit_message='Auto-fix: sanitize dependency constraints for local RPM solver compatibility',
        )
        log_package(
            package_id,
            'info',
            f'Auto-fixed dependency package {dep_pkg.name} spec (rev {new_rev.id}) to normalize runtime dependency constraints; queued rebuild.',
        )
        logger.info(
            f'Patched dependency package {dep_pkg.name} (rev {new_rev.id}) for unsatisfiable runtime requires; source package={blocked_pkg.name}'
        )
        Package.objects.filter(pk=dep_pkg.pk, build_status='not_built').update(build_status='pending')
        build_single_package_task.delay(dep_pkg.id)
        fixed_any = True

    return fixed_any


def _detect_and_fix_vcs_version_failure(package_id: int, build_log: str) -> bool:
    """
    Detect failures caused by VCS-based versioning (hatch-vcs, setuptools-scm)
    when git is not available in the mock chroot, and ensure
    SETUPTOOLS_SCM_PRETEND_VERSION is set before both %pyproject_buildrequires
    and %pyproject_wheel so the version is resolved from the spec %{version} tag.
    """
    import re
    from backend.apps.packages.models import Package, SpecFileRevision

    _VCS_MARKERS = [
        'setuptools_scm',
        'setuptools-scm',
        'hatch_vcs',
        'hatch-vcs',
        'LookupError: setuptools-scm was unable to detect version',
        'could not detect version for',
        'version-control system not found',
        'subprocess.CalledProcessError.*git',
    ]
    combined = build_log or ''
    if not any(m.lower() in combined.lower() for m in _VCS_MARKERS):
        return False

    try:
        package = Package.objects.get(id=package_id)
        current_spec = SpecFileRevision.objects.filter(
            package=package
        ).order_by('-created_at').first()
        if not current_spec:
            return False

        content = current_spec.content
        fixes = []

        if '%pyproject_wheel' in content and 'SETUPTOOLS_SCM_PRETEND_VERSION' not in content:
            content = re.sub(
                r'^(%pyproject_wheel\b)',
                r'SETUPTOOLS_SCM_PRETEND_VERSION=%{version} \1',
                content,
                flags=re.MULTILINE,
                count=1,
            )
            fixes.append('set SETUPTOOLS_SCM_PRETEND_VERSION before %pyproject_wheel')

        if '%pyproject_buildrequires' in content and 'SETUPTOOLS_SCM_PRETEND_VERSION' not in content:
            content = re.sub(
                r'^(%pyproject_buildrequires\b)',
                r'SETUPTOOLS_SCM_PRETEND_VERSION=%{version} \1',
                content,
                flags=re.MULTILINE,
                count=1,
            )
            fixes.append('set SETUPTOOLS_SCM_PRETEND_VERSION before %pyproject_buildrequires')

        if not fixes or content == current_spec.content:
            return False

        SpecFileRevision.objects.create(
            package=package,
            content=content,
            commit_message=f'Auto-fix: VCS version workaround ({"; ".join(fixes)})',
        )
        log_package(package_id, 'info', f'Auto-fixed VCS version: {"; ".join(fixes)}')
        logger.info(f'Fixed VCS version failure for {package.name}: {fixes}')
        return True

    except Exception as e:
        logger.error(f'Error in _detect_and_fix_vcs_version_failure for {package_id}: {e}')
        return False


def _detect_and_fix_platformdirs_version_tuple(package_id: int, build_log: str) -> bool:
    """
    Detect platformdirs.version symbol import failures and refresh the shim.

    Recent platformdirs expects __version_tuple__/__version_info__ from
    platformdirs.version. Older reqpm shim revisions only defined __version__,
    so this re-runs SpecFixer with a synthetic Missing Python Modules signal
    to rewrite the shim block idempotently.
    """
    from backend.apps.packages.models import Package, SpecFileRevision
    from backend.core.spec_fixer import SpecFixer

    combined = build_log or ''
    if (
        "cannot import name '__version_tuple__' from 'platformdirs.version'" not in combined
        and "cannot import name '__version_info__' from 'platformdirs.version'" not in combined
    ):
        return False

    try:
        package = Package.objects.get(id=package_id)
        current_spec = SpecFileRevision.objects.filter(
            package=package
        ).order_by('-created_at').first()
        if not current_spec:
            return False

        fixer = SpecFixer()
        new_content, fixes = fixer.apply_fixes(
            current_spec.content,
            [{'category': 'Missing Python Modules', 'items': ['platformdirs.version']}],
        )

        if new_content == current_spec.content:
            return False

        SpecFileRevision.objects.create(
            package=package,
            content=new_content,
            commit_message='Auto-fix: refresh platformdirs.version shim (__version_tuple__/__version_info__)',
        )
        fix_msg = '; '.join(fixes) if fixes else 'refreshed platformdirs.version shim symbols'
        log_package(package_id, 'info', f'Auto-fixed platformdirs.version shim: {fix_msg}')
        logger.info(f'Fixed platformdirs.version symbol import failure for {package.name}: {fix_msg}')
        return True
    except Exception as e:
        logger.error(f'Error in _detect_and_fix_platformdirs_version_tuple for {package_id}: {e}')
        return False


def _detect_and_fix_missing_cc_linker(package_id: int, build_log: str) -> bool:
    """
    Detect Rust failures where linker `cc` is missing and add toolchain deps.

    This usually requires gcc in mock, and cargo/rustc for maturin-backed
    pyproject builds.
    """
    import re
    from backend.apps.packages.models import Package, SpecFileRevision
    from backend.core.spec_fixer import SpecFixer

    combined = build_log or ''
    cc_missing = (
        re.search(r"linker\s+`?cc`?\s+not\s+found", combined, re.IGNORECASE)
        or re.search(r"linker\s+cc\s+not\s+found", combined, re.IGNORECASE)
        or ('linker `cc`' in combined and 'No such file or directory' in combined)
    )
    if not cc_missing:
        return False

    try:
        package = Package.objects.get(id=package_id)
        current_spec = SpecFileRevision.objects.filter(
            package=package
        ).order_by('-created_at').first()
        if not current_spec:
            return False

        fixer = SpecFixer()
        new_content, fixes = fixer._add_buildrequires_items(
            current_spec.content,
            ['gcc', 'rustc', 'cargo'],
        )
        if new_content == current_spec.content:
            return False

        SpecFileRevision.objects.create(
            package=package,
            content=new_content,
            commit_message='Auto-fix: add gcc/rustc/cargo for missing cc linker',
        )
        fix_msg = '; '.join(fixes) if fixes else 'added gcc/rustc/cargo BuildRequires'
        log_package(package_id, 'info', f'Auto-fixed missing linker cc: {fix_msg}')
        logger.info(f'Fixed missing cc linker for {package.name}: {fix_msg}')
        return True
    except Exception as e:
        logger.error(f'Error in _detect_and_fix_missing_cc_linker for {package_id}: {e}')
        return False


def _detect_and_fix_missing_c_compiler(package_id: int, build_log: str, root_log: str = '') -> bool:
    """
    Detect generic C compiler failures in Python/C-extension builds and add
    compiler BuildRequires.

    Covers patterns like:
      - Exception: you need a C compiler to build uWSGI
      - gcc_version split on NoneType in setup probes
      - unable to execute 'gcc'
    """
    import re
    from backend.apps.packages.models import Package, SpecFileRevision
    from backend.core.spec_fixer import SpecFixer

    combined = (build_log or '') + '\n' + (root_log or '')
    compiler_missing = (
        'you need a C compiler to build' in combined
        or "unable to execute 'gcc'" in combined
        or "command 'gcc' failed" in combined
        or (
            "gcc_version.split" in combined
            and "AttributeError: 'NoneType' object has no attribute 'split'" in combined
        )
        or bool(re.search(r'No such file or directory:\s*[\'\"]g\+\+[\'\"]', combined))
    )
    if not compiler_missing:
        return False

    try:
        package = Package.objects.get(id=package_id)
        current_spec = SpecFileRevision.objects.filter(package=package).order_by('-created_at').first()
        if not current_spec:
            return False

        fixer = SpecFixer()
        new_content, fixes = fixer._add_buildrequires_items(
            current_spec.content,
            ['gcc', 'gcc-c++'],
        )
        if new_content == current_spec.content:
            return False

        SpecFileRevision.objects.create(
            package=package,
            content=new_content,
            commit_message='Auto-fix: add gcc/gcc-c++ for missing C compiler failures',
        )
        fix_msg = '; '.join(fixes) if fixes else 'added gcc/gcc-c++ BuildRequires'
        log_package(package_id, 'info', f'Auto-fixed missing C compiler: {fix_msg}')
        logger.info(f'Fixed missing C compiler for {package.name}: {fix_msg}')
        return True
    except Exception as e:
        logger.error(f'Error in _detect_and_fix_missing_c_compiler for {package_id}: {e}')
        return False


def _detect_and_fix_rustc_version_mismatch(package_id: int, build_log: str) -> bool:
    """
    Detect cargo/maturin failures caused by distro rustc being too old, e.g.:
      "error: rustc 1.92.0 is not supported ... requires rustc 1.94.0"

    Fix strategy:
    - Remove distro BuildRequires for rust/cargo/rustc variants from spec.
    - Let the builder's custom rustup-based toolchain provisioning drive
      rust/cargo versions during retry.
    """
    import re
    from backend.apps.packages.models import Package, SpecFileRevision

    text = build_log or ''
    if 'is not supported by the following packages' not in text or 'requires rustc' not in text:
        return False

    try:
        package = Package.objects.get(id=package_id)
        current_spec = SpecFileRevision.objects.filter(
            package=package
        ).order_by('-created_at').first()
        if not current_spec:
            return False

        content = current_spec.content

        # Remove explicit distro rust toolchain dependencies so they don't
        # force-install older RHEL versions when we need a newer custom one.
        patterns = [
            r'^\s*BuildRequires\s*:\s*(?:python3dist\()?(?:rustc|rust|cargo|rust-std-static)(?:\))?[^\n]*\n?',
            r'^\s*BuildRequires\s*:\s*rust-toolset[^\n]*\n?',
        ]

        new_content = content
        removed = 0
        for pat in patterns:
            new_content, n = re.subn(pat, '', new_content, flags=re.MULTILINE | re.IGNORECASE)
            removed += n

        if removed == 0 or new_content == content:
            return False

        SpecFileRevision.objects.create(
            package=package,
            content=new_content,
            commit_message='Auto-fix: remove distro rust/cargo BuildRequires for rustc version mismatch',
        )
        log_package(
            package_id,
            'info',
            f'Auto-fixed rust toolchain mismatch: removed {removed} distro rust/cargo BuildRequires line(s)',
        )
        logger.info(
            f'Fixed rustc version mismatch for {package.name}: removed {removed} distro BuildRequires line(s)'
        )
        return True

    except Exception as e:
        logger.error(f'Error in _detect_and_fix_rustc_version_mismatch for {package_id}: {e}')
        return False


def _detect_and_fix_noarch_sitearch_mismatch(package_id: int, build_log: str) -> bool:
    """
    Fix packages incorrectly marked noarch when install paths resolve to sitearch.

    Symptom in build log:
    - Processing files: ...noarch
    - Directory not found: .../usr/lib/pythonX.Y/site-packages/<module>
    while content is actually in /usr/lib64/pythonX.Y/site-packages.
    """
    import re
    from backend.apps.packages.models import Package, SpecFileRevision

    combined = build_log or ''
    has_noarch_processing = bool(re.search(r'Processing files: .*\.noarch\b', combined))
    has_missing_lib_path = bool(
        re.search(r'Directory not found: .*?/usr/lib/python\d+\.\d+/site-packages/', combined)
    )
    has_sitearch_path = '/usr/lib64/python' in combined
    has_distinfo_installer_glob_error = bool(
        re.search(
            r"sed:\s+can't read .*?/usr/lib/python\d+\.\d+/site-packages/\*\.dist-info/INSTALLER",
            combined,
        )
    )
    has_compiled_extension_signals = bool(
        re.search(r'\b(?:g\+\+|gcc)\b', combined) and re.search(r'\.so\b|site-packages/.+\.so', combined)
    )

    has_noarch_sitearch_mismatch = has_noarch_processing and has_missing_lib_path and has_sitearch_path
    has_noarch_distinfo_glob_mismatch = has_distinfo_installer_glob_error and has_sitearch_path
    has_noarch_binary_extension_mismatch = (
        has_noarch_processing and has_sitearch_path and has_compiled_extension_signals
    )

    if not (
        has_noarch_sitearch_mismatch
        or has_noarch_distinfo_glob_mismatch
        or has_noarch_binary_extension_mismatch
    ):
        return False

    try:
        package = Package.objects.get(id=package_id)
        current_spec = SpecFileRevision.objects.filter(
            package=package
        ).order_by('-created_at').first()
        if not current_spec:
            return False

        new_content, count = re.subn(
            r'^BuildArch:\s*noarch\s*\n',
            '',
            current_spec.content,
            flags=re.MULTILINE,
        )
        if count == 0 or new_content == current_spec.content:
            return False

        SpecFileRevision.objects.create(
            package=package,
            content=new_content,
            commit_message='Auto-fix: remove BuildArch noarch for sitearch Python/Rust package',
        )
        log_package(package_id, 'info', 'Auto-fixed BuildArch: removed noarch for sitearch install paths')
        logger.info(f'Fixed noarch/sitearch mismatch for {package.name}: removed BuildArch noarch')
        return True
    except Exception as e:
        logger.error(f'Error in _detect_and_fix_noarch_sitearch_mismatch for {package_id}: {e}')
        return False


def _detect_and_fix_pyproject_save_files_auto(package_id: int, build_log: str) -> bool:
    """
    Fix pyproject file list generation when module paths differ between sitelib/sitearch.

    Symptom:
    - Directory not found: .../usr/lib/pythonX.Y/site-packages/<module>
    while package files are recorded under /usr/lib64/... during %pyproject_save_files.
    """
    import re
    from backend.apps.packages.models import Package, SpecFileRevision

    combined = build_log or ''
    has_missing_sitelib_module = bool(
        re.search(r'Directory not found: .*?/usr/lib/python\d+\.\d+/site-packages/maturin\b', combined)
    )
    has_sitearch_activity = '/usr/lib64/python' in combined
    if not (has_missing_sitelib_module and has_sitearch_activity):
        return False

    try:
        package = Package.objects.get(id=package_id)
        current_spec = SpecFileRevision.objects.filter(
            package=package
        ).order_by('-created_at').first()
        if not current_spec:
            return False

        if '%pyproject_save_files +auto' in current_spec.content:
            return False

        new_content, count = re.subn(
            r'^%pyproject_save_files\s+[^\n]+$\n?',
            '%pyproject_save_files +auto\n',
            current_spec.content,
            count=1,
            flags=re.MULTILINE,
        )
        if count == 0 or new_content == current_spec.content:
            return False

        SpecFileRevision.objects.create(
            package=package,
            content=new_content,
            commit_message='Auto-fix: switch %pyproject_save_files to +auto for sitearch mismatch',
        )
        log_package(package_id, 'info', 'Auto-fixed %pyproject_save_files: switched to +auto')
        logger.info(f'Fixed pyproject_save_files mismatch for {package.name}: switched to +auto')
        return True
    except Exception as e:
        logger.error(f'Error in _detect_and_fix_pyproject_save_files_auto for {package_id}: {e}')
        return False


def _detect_and_fix_sitearch_files_entry(package_id: int, build_log: str) -> bool:
    """
    Fix explicit %files sitelib entries when package installs into sitearch.

    Also normalize accidental "%pyproject_save_files +auto <module>" back to
    "%pyproject_save_files +auto".
    """
    import re
    from backend.apps.packages.models import Package, SpecFileRevision

    combined = build_log or ''
    if not re.search(r'Directory not found: .*?/usr/lib/python\d+\.\d+/site-packages/maturin\b', combined):
        return False

    try:
        package = Package.objects.get(id=package_id)
        current_spec = SpecFileRevision.objects.filter(
            package=package
        ).order_by('-created_at').first()
        if not current_spec:
            return False

        content = current_spec.content
        changed = False

        normalized, n1 = re.subn(
            r'^(%pyproject_save_files\s+\+auto)\s+[^\n]+$',
            r'\1',
            content,
            flags=re.MULTILINE,
        )
        if n1:
            content = normalized
            changed = True

        updated, n2 = re.subn(
            r'^\s*%\{python3_sitelib\}/maturin/\s*$',
            '%{python3_sitearch}/maturin/',
            content,
            flags=re.MULTILINE,
        )
        if n2:
            content = updated
            changed = True

        if not changed or content == current_spec.content:
            return False

        SpecFileRevision.objects.create(
            package=package,
            content=content,
            commit_message='Auto-fix: use sitearch files entry for maturin and normalize +auto save_files',
        )
        log_package(package_id, 'info', 'Auto-fixed %files path to %{python3_sitearch}/maturin and normalized %pyproject_save_files +auto')
        logger.info(f'Fixed sitearch files entry for {package.name}')
        return True
    except Exception as e:
        logger.error(f'Error in _detect_and_fix_sitearch_files_entry for {package_id}: {e}')
        return False


def _detect_and_fix_duplicate_files_and_empty_debugsource(package_id: int, build_log: str) -> bool:
    """
    Fix packaging-stage failures for duplicated file entries and empty debugsource.

    Typical symptoms:
    - "File listed twice: .../site-packages/maturin/..."
    - "error: Empty %files file .../debugsourcefiles.list"
    """
    import re
    from backend.apps.packages.models import Package, SpecFileRevision

    combined = build_log or ''
    has_dup = 'File listed twice:' in combined
    has_empty_debugsource = 'Empty %files file' in combined and 'debugsourcefiles.list' in combined
    if not (has_dup or has_empty_debugsource):
        return False

    try:
        package = Package.objects.get(id=package_id)
        current_spec = SpecFileRevision.objects.filter(
            package=package
        ).order_by('-created_at').first()
        if not current_spec:
            return False

        content = current_spec.content
        fixes = []

        # When using "%files -f %{pyproject_files}", explicit maturin module dir
        # duplicates entries produced by pyproject_save_files.
        content2, n_rm = re.subn(
            r'^\s*%\{python3_(?:sitelib|sitearch)\}/maturin/\s*\n',
            '',
            content,
            flags=re.MULTILINE,
        )
        if n_rm:
            content = content2
            fixes.append('removed explicit %{python3_site*}/maturin/ files entry')

        # Some runs produce an empty debugsourcefiles.list for this package.
        if has_empty_debugsource and '%global debug_package %{nil}' not in content:
            if re.search(r'^Name:\s+', content, flags=re.MULTILINE):
                content = re.sub(
                    r'^(Name:\s+.*\n)',
                    r'%global debug_package %{nil}\n\1',
                    content,
                    count=1,
                    flags=re.MULTILINE,
                )
            else:
                content = '%global debug_package %{nil}\n' + content
            fixes.append('disabled debug package generation for empty debugsourcefiles.list')

        if content == current_spec.content or not fixes:
            return False

        SpecFileRevision.objects.create(
            package=package,
            content=content,
            commit_message=f'Auto-fix: packaging duplicates/debugsource ({"; ".join(fixes)})',
        )
        log_package(package_id, 'info', f'Auto-fixed packaging issue: {"; ".join(fixes)}')
        logger.info(f'Fixed packaging duplicate/debugsource issue for {package.name}: {fixes}')
        return True
    except Exception as e:
        logger.error(f'Error in _detect_and_fix_duplicate_files_and_empty_debugsource for {package_id}: {e}')
        return False


def _detect_and_fix_ambiguous_python_shebang(package_id: int, build_log: str) -> bool:
    """
    Fix ambiguous shebang errors by targeting the exact offending file path.

    Typical error:
      "*** ERROR: ambiguous python shebang in /usr/lib/.../foo.py: #!/usr/bin/env python"
    """
    import re
    from backend.apps.packages.models import Package, SpecFileRevision

    if 'ambiguous python shebang' not in (build_log or '').lower():
        return False

    try:
        package = Package.objects.get(id=package_id)
        current_spec = SpecFileRevision.objects.filter(package=package).order_by('-created_at').first()
        if not current_spec:
            return False

        m = re.search(r'ambiguous python shebang in\s+([^:]+):', build_log, flags=re.IGNORECASE)
        if not m:
            return False

        raw_path = m.group(1).strip().strip('"\'')
        macro_path = raw_path
        macro_path = re.sub(
            r'^/usr/lib64/python\d+\.\d+/site-packages/',
            '%{python3_sitearch}/',
            macro_path,
        )
        macro_path = re.sub(
            r'^/usr/lib/python\d+\.\d+/site-packages/',
            '%{python3_sitelib}/',
            macro_path,
        )
        macro_path = re.sub(r'^/usr/bin/', '%{_bindir}/', macro_path)

        shebang_line = f'%py3_shebang_fix %{{buildroot}}{macro_path} 2>/dev/null || true'

        content = current_spec.content
        changed = False

        if re.search(r'^\s*%py3_shebang_fix\b', content, flags=re.MULTILINE):
            new_content, n = re.subn(
                r'^\s*%py3_shebang_fix\b.*$',
                shebang_line,
                content,
                count=1,
                flags=re.MULTILINE,
            )
            if n and new_content != content:
                content = new_content
                changed = True
        else:
            new_content, n = re.subn(
                r'^(%install\s*)$',
                r'\1\n' + shebang_line,
                content,
                count=1,
                flags=re.MULTILINE,
            )
            if n and new_content != content:
                content = new_content
                changed = True

        if not changed:
            return False

        SpecFileRevision.objects.create(
            package=package,
            content=content,
            commit_message=f'Auto-fix: target ambiguous shebang file with %py3_shebang_fix ({macro_path})',
        )
        log_package(package_id, 'info', f'Auto-fixed ambiguous shebang path: {macro_path}')
        return True
    except Exception as e:
        logger.error(f'Error in _detect_and_fix_ambiguous_python_shebang for {package_id}: {e}')
        return False


def _detect_and_fix_with_ai(package_id: int, build_log: str, root_log: str = '', ai_attempt: int = 0) -> bool:
    """
    Last-resort fixer: ask the configured LLM (see settings.REQPM['AI_FIXER'])
    to propose structured fix actions for an unrecognized build failure.
    Returns True if a new spec revision was created (caller retries build).
    No-op when AI_FIXER is disabled.
    """
    try:
        from backend.core.ai_fixer import (
            AISlotTimeoutError,
            attempt_ai_fix_detailed,
            get_config,
            get_slot_wait_timeout,
            is_enabled,
            summarize_attempt,
        )
        if not is_enabled():
            return False
        cfg = get_config()
        wait_timeout = get_slot_wait_timeout(cfg)
        log_package(
            package_id,
            'info',
            f'Rule-based fixers exhausted, trying AI fixer (waiting for slot up to {wait_timeout}s)...',
        )
        attempt = attempt_ai_fix_detailed(package_id, build_log, root_log, ai_attempt=ai_attempt)
        result = bool(attempt and attempt.status == 'applied')
        send_package_update(package_id)
        if result:
            log_package(package_id, 'info', f'AI fixer proposed a spec fix, retrying build. {summarize_attempt(attempt)}')
        elif attempt is not None:
            log_package(
                package_id, 'info',
                f'{summarize_attempt(attempt)} (see "AI conversations" on the package page to reply)',
            )
        else:
            log_package(package_id, 'info', 'AI fixer could not propose a fix (skipped or failed before querying the model)')
        return result
    except AISlotTimeoutError as e:
        # Fail fast: skip AI and let the caller finalize the current failed build
        # using already collected/analyzed logs.
        log_package(package_id, 'warning', f'{e}. Failing fast with current analyzed errors.')
        logger.warning(f"AI fixer slot wait timeout for package {package_id}: {e}")
        return False
    except Exception as e:
        logger.warning(f"Error in _detect_and_fix_with_ai for {package_id}: {e}")
        return False


@shared_task(name='packages.ai_fixer_reply', base=AIWorkTask)
def ai_fixer_reply_task(attempt_id: int):
    """Send a user's reply to the AI fixer and optionally rebuild with the result."""
    from django.utils import timezone
    from backend.core.ai_fixer import reply_to_attempt, summarize_attempt
    from .models import AIFixAttempt

    attempt = AIFixAttempt.objects.select_related('package').get(id=attempt_id)
    package_id = attempt.package_id
    log_package(package_id, 'info', 'Sending user reply to AI fixer...')
    try:
        final_attempt = reply_to_attempt(attempt_id)
        applied = final_attempt.status == 'applied'
    except Exception as e:
        logger.exception(f'AI fixer reply failed for attempt {attempt_id}')
        AIFixAttempt.objects.filter(id=attempt_id, status__in=['pending', 'running']).update(
            status='error', error_message=str(e)[:2000], completed_at=timezone.now())
        applied = False
        final_attempt = attempt

    final_attempt.refresh_from_db()
    log_package(package_id, 'info' if applied else 'warning', f'AI reply: {summarize_attempt(final_attempt)}')
    send_package_update(package_id)

    if applied and attempt.rebuild_requested:
        from .artifact_cleanup import reset_package_build_state, wipe_package_build_artifacts_for_rebuild

        package = attempt.package
        package.refresh_from_db()
        if package.build_status in ('building', 'pending', 'fixing'):
            log_package(package_id, 'info', 'AI reply applied; package is already building, not triggering another rebuild')
            return {'applied': applied, 'rebuild': False}
        wipe_package_build_artifacts_for_rebuild(package, reason='ai-reply', keep_builds=True)
        reset_package_build_state(package)
        mark_dependents_waiting_for_rebuild(package.id, reason='dependency rebuild in progress')
        package.build_status = 'pending'
        package.build_error_message = ''
        package.build_log = ''
        package.save()
        send_package_update(package.id)
        log_package(package_id, 'info', 'AI reply produced a new spec revision, rebuilding package')
        build_single_package_task.delay(package.id)
        return {'applied': applied, 'rebuild': True}

    return {'applied': applied, 'rebuild': False}


def _confirm_successful_ai_fixes(package_id: int, revision_ids: list[int]) -> int:
    """Mark unanswered AI fixes from this build run as correct after a successful build."""
    if not revision_ids:
        return 0

    from django.utils import timezone
    from backend.apps.packages.models import SpecFileRevision

    confirmed = SpecFileRevision.objects.filter(
        package_id=package_id,
        id__in=revision_ids,
        commit_message__startswith='AI-fixed:',
        ai_feedback='unknown',
    ).update(
        ai_feedback='correct',
        ai_feedback_at=timezone.now(),
    )
    if confirmed:
        log_package(
            package_id,
            'info',
            f'Automatically confirmed {confirmed} AI-generated fix(es) after a successful build',
        )
        logger.info(
            f"Automatically confirmed {confirmed} AI fix revision(s) for package {package_id}"
        )
    return confirmed


def _has_unavailable_build_dependencies(package, build_log: str, root_log: str) -> bool:
    """Route repository/depsolver failures to dependency handling before fixers.

    Missing imports, compilers and headers can require spec corrections and
    remain eligible for fixers. Self-dependencies also need a spec correction,
    as do PyPI wrappers of distro build tools (see ``_system_tool_for_dep_item``).
    """
    from backend.core.error_analyzer import BuildErrorAnalyzer

    errors = BuildErrorAnalyzer().analyze(f'{build_log}\n{root_log}')
    dependency_errors = [
        error for error in errors
        if error.category in {'Missing Packages', 'Missing Dependencies'}
    ]
    if not dependency_errors:
        return False

    items = [item for error in dependency_errors for item in error.items]
    if items and all(
        _is_self_dependency_item(package, item) or _system_tool_for_dep_item(package, item)
        for item in items
    ):
        return False
    return True


# PyPI distributions that only wrap a build tool the distro already packages.
# scikit-build-core & co. request them only when the system tool is absent, so
# the fix is a distro BuildRequires rather than building the PyPI wrapper.
_SYSTEM_TOOL_DISTS = {'cmake': 'cmake', 'ninja': 'ninja-build'}


def _system_tool_for_dep_item(package, item: str):
    """Return the distro package for a python3dist(<tool>) item the project does not provide."""
    import re

    match = re.fullmatch(
        r'\(?\s*python3dist\(\s*([A-Za-z0-9_.-]+)\s*\)(?:\s*(?:<=|>=|==|!=|<|>|=)\s*\S+)?\s*\)?',
        (item or '').strip(),
    )
    if not match:
        return None
    tool = match.group(1).lower()
    distro_package = _SYSTEM_TOOL_DISTS.get(tool)
    if not distro_package:
        return None
    from backend.apps.packages.models import Package
    if Package.objects.filter(project_id=package.project_id, name__iexact=tool).exclude_releases().exists():
        return None
    return distro_package


def _detect_and_fix_system_build_tools(package_id: int, build_log: str, root_log: str = '') -> bool:
    """Add distro cmake/ninja-build when the build asks for their PyPI wrappers."""
    import re
    from backend.apps.packages.models import Package, SpecFileRevision
    from backend.core.spec_fixer import SpecFixer

    combined = f'{build_log or ""}\n{root_log or ""}'
    tools = {
        m.lower() for m in re.findall(
            r'(?:Requirement not satisfied:\s*|python3dist\()\s*(cmake|ninja)\b', combined, re.IGNORECASE,
        )
    }
    if not tools:
        return False

    try:
        package = Package.objects.get(id=package_id)
        current_spec = SpecFileRevision.objects.filter(package=package).order_by('-created_at').first()
        if not current_spec:
            return False
        wanted = sorted({
            distro for tool in tools
            if (distro := _system_tool_for_dep_item(package, f'python3dist({tool})'))
        })
        if not wanted:
            return False

        new_content, fixes = SpecFixer()._add_buildrequires_items(current_spec.content, wanted)
        if new_content == current_spec.content:
            return False

        SpecFileRevision.objects.create(
            package=package,
            content=new_content,
            commit_message=f'Auto-fix: use system build tools ({", ".join(wanted)}) instead of PyPI wrappers',
        )
        fix_msg = '; '.join(fixes) if fixes else f'added {", ".join(wanted)} BuildRequires'
        log_package(package_id, 'info', f'Auto-fixed missing build tools: {fix_msg}')
        return True
    except Exception as e:
        logger.error(f'Error in _detect_and_fix_system_build_tools for {package_id}: {e}')
        return False


def _has_fixable_build_signals(build_log: str, root_log: str) -> bool:
    """
    Return True only when logs contain recognizable RPM/spec failure signals.

    This prevents running rule/AI fixers against incomplete logs from
    infrastructure-level failures where no package-level fix can be inferred.
    """
    text = f"{build_log or ''}\n{root_log or ''}"
    if not text.strip():
        return False

    lower_text = text.lower()

    markers = [
        'RPM build errors',
        'Bad exit status',
        'Executing(%generate_buildrequires)',
        'Executing(%build)',
        'Executing(%install)',
        'Traceback (most recent call last):',
        'ModuleNotFoundError:',
        'ImportError:',
        'PermissionError:',
        'error:',
        # Dependency failures are routed before fixers; retain these signals for
        # malformed/self-referential requirements that need spec corrections.
        'No matching package to install:',
        'nothing provides requested',
        'Error: Some packages could not be found.',
        'Failed build dependencies',
    ]
    return any(m.lower() in lower_text for m in markers)


def _update_project_local_repo(project_id: int, rpm_paths: list, rhel_version: int = None) -> str:
    from backend.apps.packages.version_invalidation import lock_project_builds

    with lock_project_builds(project_id):
        return _update_project_local_repo_locked(project_id, rpm_paths, rhel_version)


def _update_project_local_repo_locked(project_id: int, rpm_paths: list, rhel_version: int = None) -> str:
    """
    Copy newly built RPMs into a per-project, per-RHEL-version local DNF repo
    and run createrepo_c so subsequent builds within the same project can depend
    on them.

    RPMs are stored under build_artifacts/projects/<id>/el<N>/  (e.g. el10).
    This avoids mixing el9 and el10 packages which would cause ABI conflicts
    when mock tries to satisfy BuildRequires inside the target chroot.

    If rhel_version is given explicitly, all RPMs go into that folder and the
    function returns its path.  If not given, each RPM is auto-routed to the
    folder matching its own .elN. suffix and the function returns the 'common'
    fallback directory (callers that need a specific path should pass rhel_version).

    Returns the absolute path to the versioned repo directory for rhel_version
    (or 'common' when rhel_version is None).
    """
    import re
    import shutil
    import hashlib
    from pathlib import Path
    from django.conf import settings
    from backend.apps.packages.models import Package

    from backend.apps.packages.artifact_paths import project_repository_root
    from backend.apps.packages.project_repository import refresh_project_repository
    base = project_repository_root(project_id)

    def _repo_dir_for_version(ver):
        label = f'el{ver}' if ver else 'common'
        d = base / label
        d.mkdir(parents=True, exist_ok=True)
        return d

    dirs_to_update = set()

    def _sha256(path: Path) -> str:
        h = hashlib.sha256()
        with path.open('rb') as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b''):
                h.update(chunk)
        return h.hexdigest()

    # Always include all completed project package RPMs so dependency resolution
    # is stable across restarts/cleanups and not tied only to the latest build.
    hydrated_rpm_paths = []
    completed_qs = Package.objects.filter(project_id=project_id, build_status='completed').exclude_releases().exclude(rpm_path__isnull=True).exclude(rpm_path='')
    for pkg in completed_qs.only('rpm_path'):
        if pkg.rpm_path and Path(pkg.rpm_path).exists():
            if rhel_version is None or re.search(rf'\.el{int(rhel_version)}[._]', Path(pkg.rpm_path).name):
                hydrated_rpm_paths.append(pkg.rpm_path)
                # Also include all sibling RPMs in the same build output directory
                # (e.g. the main package + debuginfo + debugsource all live together).
                # This ensures the main package is not missed when rpm_path accidentally
                # points to a debug sub-package.
                sibling_dir = Path(pkg.rpm_path).parent
                for sib in sibling_dir.glob('*.rpm'):
                    sib_str = str(sib)
                    if sib_str not in hydrated_rpm_paths:
                        if rhel_version is None or re.search(rf'\.el{int(rhel_version)}[._]', sib.name):
                            hydrated_rpm_paths.append(sib_str)

    all_rpm_paths = list(rpm_paths or []) + hydrated_rpm_paths

    for rpm_path in all_rpm_paths:
        if not rpm_path or not Path(rpm_path).exists():
            continue

        # Determine which folder this RPM belongs in.
        if rhel_version is not None:
            target_ver = rhel_version
        else:
            m = re.search(r'\.el(\d+)\.', Path(rpm_path).name)
            target_ver = int(m.group(1)) if m else None

        repo_dir = _repo_dir_for_version(target_ver)
        dest = repo_dir / Path(rpm_path).name
        if not dest.exists():
            shutil.copy2(rpm_path, dest)
            label = f'el{target_ver}' if target_ver else 'common'
            logger.info(f"Copied {Path(rpm_path).name} into project {project_id}/{label} local repo")
        else:
            # Same NEVR can be rebuilt with different content; replace stale repo
            # artifact when checksums differ so downstream builds use the latest RPM.
            try:
                src_hash = _sha256(Path(rpm_path))
                dst_hash = _sha256(dest)
            except Exception as e:
                logger.warning(f"Checksum compare failed for {Path(rpm_path).name}: {e}; forcing overwrite")
                src_hash = None
                dst_hash = None

            if src_hash != dst_hash:
                shutil.copy2(rpm_path, dest)
                label = f'el{target_ver}' if target_ver else 'common'
                logger.info(f"Replaced stale {Path(rpm_path).name} in project {project_id}/{label} local repo")
        dirs_to_update.add(repo_dir)

    # Ensure the target version directory always exists (even when no RPMs given)
    primary_dir = _repo_dir_for_version(rhel_version)
    dirs_to_update.add(primary_dir)

    # Rebuild repo metadata for every affected directory
    for repo_dir in dirs_to_update:
        refresh_project_repository(repo_dir)

    return str(primary_dir)


def _is_valid_python_dep_candidate(name: str) -> bool:
    """
    Return True only for plausible Python dependency package names.
    Filters out version-only/system noise tokens extracted from build logs.
    """
    import re

    n = (name or '').strip().lower()
    if not n:
        return False
    # Must contain at least one ASCII letter to avoid numeric/version tokens.
    if not re.search(r'[a-z]', n):
        return False
    # Reject version-like tokens (e.g. 3, 3.10, 3.10-devel, 3_10_dev).
    if re.match(r'^\d+(?:[._-]\d+)*(?:[._-][a-z0-9_-]+)?$', n):
        return False
    # Reject obvious distro python-devel alias noise.
    if re.match(r'^python3?-\d+(?:\.\d+)+-devel$', n):
        return False
    # Reject interpreter alias pseudo-packages that are not real PyPI projects.
    if n in {
        'python', 'python2', 'python3',
        'python-python', 'python2-python2', 'python3-python3',
    }:
        return False
    return True


def _normalize_dep_names(item: str):
    """
    Normalize a single rpm dep string to a list of candidate package names.
    E.g. 'python3dist(requests) >= 2.0' -> ['python3-requests', 'requests']
    E.g. '(python3dist(flit-core) < 4~~ with ...)' -> ['python3-flit-core', 'flit-core']
    """
    import re

    def _strip_extras(name: str) -> str:
        # Convert dist names like "pyjwt[crypto]" to "pyjwt".
        return re.sub(r'\[[^\]]*\]', '', (name or '')).strip()

    # Common python3dist() names that do not match the PyPI project name directly.
    alias_map = {
        'yaml': 'pyyaml',
        'setuptools-rust': 'setuptools_rust',
        '_cffi_backend': 'cffi',
        'versioneer': 'versioneer',
        'pathfix': 'pathfix-python',
        'coherent-licensed': 'coherent.licensed',
        'coherent_licensed': 'coherent.licensed',
    }

    # Strip whitespace and unwrap only true outer grouping parentheses.
    # Do not strip all ')' blindly, or python3dist(foo) becomes malformed.
    item = (item or '').strip()
    if not item:
        return []

    # Some analyzers/AI actions can collapse several dependency atoms into one
    # item string, e.g. "python3dist(yarl) python3dist(frozenlist)".
    # Split these cases early and normalize each atom independently.
    dep_atoms = re.findall(
        r"python(?:3(?:\.\d+)?)?dist\([^)]+\)(?:\s*(?:<=|>=|==|!=|<|>|~=|=)\s*[A-Za-z0-9_.+-]+)?"
        r"|python3?-[A-Za-z0-9._+\-]+(?:\s*(?:<=|>=|==|!=|<|>|~=|=)\s*[A-Za-z0-9_.+-]+)?",
        item,
        flags=re.IGNORECASE,
    )
    if len(dep_atoms) >= 2:
        out = []
        seen = set()
        for atom in dep_atoms:
            for cand in _normalize_dep_names(atom):
                if cand not in seen:
                    seen.add(cand)
                    out.append(cand)
        return out

    if ' ' in item:
        tokens = item.split()
        comparators = {'<', '>', '<=', '>=', '==', '!=', '~=', '='}
        if (
            len(tokens) > 1
            and not any(t in comparators for t in tokens)
            and all(re.match(r'^[A-Za-z0-9._+\-\[\]()]+$', t) for t in tokens)
        ):
            out = []
            seen = set()
            for tok in tokens:
                for cand in _normalize_dep_names(tok):
                    if cand not in seen:
                        seen.add(cand)
                        out.append(cand)
            if len(out) >= 2:
                return out

    # Ignore malformed/noise tokens captured from logs.
    if item.lower() in {'python3dist', 'python3?dist', 'dist'}:
        return []

    # Ignore interpreter pseudo-dependency aliases.
    if item.lower() in {
        'python', 'python2', 'python3',
        'python-python', 'python2-python2', 'python3-python3',
    }:
        return []

    # Ignore distro-version aliases that are not real project dependencies.
    if re.match(r'^python3?-\d+(?:\.\d+)+-devel$', item.lower()):
        return []

    # Handle file-path style dependency hints from RPM output.
    if item.startswith('/usr/bin/pathfix'):
        return ['pathfix', 'pathfix-python']

    if item.startswith('(') and item.endswith(')'):
        item = item[1:-1].strip()
    # Strip version constraints (handle 'with' keyword for complex constraints)
    item = re.split(r'\s+(with|[><=!])', item)[0].strip()

    # Known extras that should resolve to a concrete base package.
    # Example: versioneer[toml] -> versioneer
    extras_alias_map = {
        'versioneer[toml]': 'versioneer',
        'aiohttp[speedups]': 'aiohttp',
        'pyjwt[crypto]': 'pyjwt',
    }

    # Direct dependency aliases observed in build logs where the provides name
    # differs from the project package name.
    direct_dep_aliases = {
        'protobuf-devel': 'protobuf',
        'zope': 'zope-interface',
        'rds-py': 'rpds-py',
        'rds_py': 'rpds_py',
        'coherent-licensed': 'coherent.licensed',
        'coherent_licensed': 'coherent.licensed',
    }
    # python3dist(foo-bar) or python3dist(foo_bar)
    m = re.match(r'python(?:3(?:\.\d+)?)?dist\(([^)]+)\)', item, re.IGNORECASE)
    if m:
        raw = m.group(1).strip().lower()
        raw = direct_dep_aliases.get(raw, raw)
        base = extras_alias_map.get(raw, _strip_extras(raw))
        pkg_name = base.replace('_', '-').lower()
        aliases = [pkg_name]
        if pkg_name in alias_map:
            aliases.append(alias_map[pkg_name])
        out = []
        seen = set()
        for name in aliases:
            for cand in (f'python3-{name}', name):
                if cand not in seen:
                    seen.add(cand)
                    out.append(cand)
        return out
    # python3(foo)
    m = re.match(r'python3?\(([^)]+)\)', item, re.IGNORECASE)
    if m:
        raw = m.group(1).strip().lower()
        raw = direct_dep_aliases.get(raw, raw)
        base = extras_alias_map.get(raw, _strip_extras(raw))
        pkg_name = base.replace('_', '-').lower()
        aliases = [pkg_name]
        if pkg_name in alias_map:
            aliases.append(alias_map[pkg_name])
        out = []
        seen = set()
        for name in aliases:
            for cand in (f'python3-{name}', name):
                if cand not in seen:
                    seen.add(cand)
                    out.append(cand)
        return out
    # Already a plain name
    plain_raw = item.strip().lower()
    plain_raw = direct_dep_aliases.get(plain_raw, plain_raw)
    plain = extras_alias_map.get(plain_raw, _strip_extras(plain_raw))
    # Treat distro-style python package names as aliases for the base project
    # name so mixed-case tokens like python3-PyJWT map to pyjwt.
    rpm_prefixed = plain.startswith('python3-')
    if rpm_prefixed:
        plain = plain[8:]
    elif plain.startswith('python-'):
        plain = plain[7:]
    plain_dash = plain.replace('_', '-').lower()
    aliases = [plain_dash]
    # A distribution named python-foo is built as python3-foo, but its
    # project identity remains python-foo. Do not strip another prefix from
    # the legacy python3-python-foo spelling.
    if rpm_prefixed and not plain_dash.startswith(('python-', 'python3-')):
        aliases.append(f'python-{plain_dash}')
    if plain_dash in alias_map:
        aliases.append(alias_map[plain_dash])
    out = []
    seen = set()
    for name in aliases:
        for cand in (name, name.replace('-', '_')):
            if cand and cand not in seen:
                seen.add(cand)
                out.append(cand)
    # For dotted module paths (e.g. 'platformdirs.version'), also add the
    # top-level module name as a candidate package name so that completing
    # 'python3-platformdirs' resolves a blocker of 'platformdirs.version'.
    if '.' in plain_dash and re.match(r'^[a-z_][a-z0-9_]*(\.[a-z_][a-z0-9_]*)+$', plain_dash):
        root = plain_dash.split('.')[0]
        for cand in (root, f'python3-{root}'):
            if cand and cand not in seen:
                seen.add(cand)
                out.append(cand)
    return [cand for cand in out if _is_valid_python_dep_candidate(cand)]


def _is_self_dependency_item(package, item: str) -> bool:
    """
    Return True if a missing-dependency item refers to the package itself
    (e.g. python3dist(coherent.licensed) while building coherent.licensed).
    """
    import re

    def _norm(s: str) -> str:
        return re.sub(r'[-.]', '_', (s or '').strip().lower())

    package_aliases = set()
    for raw in (getattr(package, 'name', ''), getattr(package, 'python_name', '')):
        n = _norm(raw)
        if not n:
            continue
        package_aliases.add(n)
        package_aliases.add(re.sub(r'^python3?_', '', n))

    for cand in _normalize_dep_names(item):
        c = _norm(cand)
        if c in package_aliases or re.sub(r'^python3?_', '', c) in package_aliases:
            return True
    return False


def _find_project_packages_for_items(project, missing_items):
    """
    Given a list of missing dep item strings, return Package objects in the
    same project whose names match (case-insensitive).
    """
    from backend.apps.packages.models import Package
    from django.db.models import Q

    candidate_names = set()
    for item in missing_items:
        for name in _normalize_dep_names(item):
            candidate_names.add(name.lower())

    if not candidate_names:
        return []

    q = Q()
    for name in candidate_names:
        q |= Q(name__iexact=name)
    return list(Package.objects.filter(project=project).exclude_releases().filter(q))


def _defer_known_dependency_blockers(package) -> bool:
    """Keep unchanged failed specs blocked until their known build deps resolve."""
    latest_spec = package.spec_revisions.order_by('-created_at').first()
    if (
        not package.build_started_at
        or not latest_spec
        or latest_spec.created_at > package.build_started_at
    ):
        return False

    items = [
        item
        for error in (package.analyzed_errors or [])
        if error.get('category') in {'Missing Packages', 'Missing Dependencies'}
        for item in error.get('items', [])
        if not _is_self_dependency_item(package, item)
        and not _system_tool_for_dep_item(package, item)
        and _normalize_dep_names(item)
    ]
    if not items:
        return False
    resolution = _analyze_missing_item_resolution(package, package.project, items)
    unresolved = (
        resolution['unresolved_with_project_match']
        + resolution['unresolved_without_project_match']
    )
    if not unresolved:
        return False

    package.build_status = _resolve_missing_dep_status(package, package.project)
    package.save(update_fields=['build_status'])
    log_package(
        package.id, 'info',
        f'Build deferred: unresolved build dependencies: {", ".join(unresolved)}',
    )
    auto_add_missing_dependencies(package.id)
    send_package_update(package.id)
    return True


def _satisfies_dep_version_constraint(item: str, package_version: str) -> bool:
    """
    Return True if package_version satisfies version constraints embedded in a
    missing dependency item string (if any).
    """
    import re

    # RPM expresses "!= version" as "(name < version or name > version)".
    exclusion = re.compile(
        r'\(\s*(?P<name>[A-Za-z0-9_.+-]+(?:\([^()]+\))?)\s*<\s*'
        r'(?P<version>[A-Za-z0-9][A-Za-z0-9_.+-]*)\s+or\s+'
        r'(?P=name)\s*>\s*(?P=version)\s*\)',
        re.IGNORECASE,
    )
    item = exclusion.sub(lambda match: f"{match.group('name')} != {match.group('version')}", item or '')
    if re.search(r'\bor\b', item, re.IGNORECASE):
        return False

    # No explicit comparator means no version constraint.
    spec_parts = re.findall(r'(<=|>=|==|!=|=|<|>)\s*([A-Za-z0-9][A-Za-z0-9_.+-]*)', item or '')
    if not spec_parts:
        return True

    spec = ','.join(f'{"==" if op == "=" else op}{ver}' for op, ver in spec_parts)
    try:
        from packaging.specifiers import SpecifierSet
        from packaging.version import Version, InvalidVersion

        return Version(str(package_version)) in SpecifierSet(spec)
    except Exception:
        # Be conservative: if we cannot evaluate the constraint, do not mark it resolved.
        return False


def _dependency_relation_blocker(relation, project):
    """Return why a recorded dependency is not ready, or None when satisfied."""
    from packaging.requirements import InvalidRequirement, Requirement
    from packaging.version import InvalidVersion, Version
    from backend.apps.packages.distribution_conversion import dependency_satisfied
    from backend.core.requirement_markers import requirement_applies_to_project

    dep = relation.depends_on
    raw = (relation.version_constraint or '').strip()
    requirement = None
    if raw:
        if raw[0] in '<>=!~(':
            raw = f'{dep.python_name or dep.name}{raw}'
        try:
            requirement = Requirement(raw)
        except InvalidRequirement:
            logger.warning("Cannot evaluate dependency requirement %r for package %s", raw, relation.package_id)
            return 'Dependency requirement cannot be evaluated'
        if not requirement_applies_to_project(requirement, project):
            return None

    if not dependency_satisfied(dep):
        return 'Distribution provider requires review' if dep.distribution_selection else 'Dependency is not built'
    if not _built_for_rhel(dep, project.rhel_version):
        return 'Built for a different RHEL version'
    if requirement:
        forced_override = (
            dep.distribution_selection.get('forced')
            and str(relation.package_id) in dep.distribution_selection.get('overrides', {})
        )
        if requirement.specifier and not forced_override:
            version = dep.distribution_selection.get('provider', {}).get('version') or dep.git_python_version or dep.version
            try:
                if Version(version) not in requirement.specifier:
                    return 'Version conflict'
            except (InvalidVersion, TypeError):
                return 'Dependency version cannot be evaluated'
        if not _has_required_extras_enabled(dep, {extra.lower() for extra in requirement.extras}):
            return 'Required RPM extras are missing or not enabled'
    return None


def _extract_required_extras(item: str) -> set[str]:
    """
    Extract required extras from a missing dependency token.

    Examples:
      python3dist(pyjwt[crypto]) -> {'crypto'}
      python3-PyJWT[crypto,speedups] -> {'crypto', 'speedups'}
    """
    import re

    text = (item or '').strip()
    if not text:
        return set()

    m = re.search(r'python(?:3(?:\.\d+)?)?dist\(([^)]+)\)', text, re.IGNORECASE)
    if m:
        text = m.group(1)
    else:
        m = re.search(r'python3?\(([^)]+)\)', text, re.IGNORECASE)
        if m:
            text = m.group(1)

    m = re.search(r'\[([^\]]+)\]', text)
    if not m:
        return set()

    return {
        e.strip().lower()
        for e in m.group(1).split(',')
        if e and e.strip()
    }


def _has_required_extras_enabled(pkg, required_extras: set[str], cache: dict[int, set[str]] | None = None) -> bool:
    """Return True when pkg has all required extras enabled."""
    if not required_extras:
        return True
    if pkg.distribution_selection:
        from packaging.utils import canonicalize_name
        provided = pkg.distribution_selection['provider'].get('extras', [])
        return {canonicalize_name(value) for value in required_extras}.issubset(provided)

    enabled = None
    if cache is not None:
        enabled = cache.get(pkg.id)

    if enabled is None:
        enabled = {
            name.strip().lower()
            for name in pkg.extras.filter(enabled=True).values_list('name', flat=True)
            if name
        }
        if cache is not None:
            cache[pkg.id] = enabled

    if not required_extras.issubset(enabled):
        return False
    from backend.core.spec_generator import ensure_enabled_extras
    revision = pkg.spec_revisions.order_by('-created_at').first()
    return bool(revision and ensure_enabled_extras(
        revision.content, sorted(required_extras),
    ) == revision.content)


def _enable_required_dependency_extras_and_rebuild(blocked_package, unresolved_items, matched_packages) -> int:
    """
    For unresolved missing items that map to known project packages and require
    extras, enable those extras on dependency packages and queue rebuilds.

    Returns the number of dependency packages queued for rebuild.
    """
    from backend.apps.packages.artifact_cleanup import (
        wipe_package_artifacts_for_rebuild,
        reset_package_build_state,
    )
    from backend.apps.packages.models import PackageDependency

    dep_runtime_reqs = {
        d.depends_on_id: (d.version_constraint or '')
        for d in PackageDependency.objects.filter(package=blocked_package).exclude(depends_on_id__isnull=True)
    }

    pypi_req_cache = {}

    def _infer_required_extras(dep_pkg, item: str) -> set[str]:
        import re

        required = _extract_required_extras(item)
        if required:
            return required

        # Preferred source: stored runtime requirement from dependency resolver
        # (includes extras markers such as pyjwt[crypto]).
        rel_req = dep_runtime_reqs.get(dep_pkg.id, '')
        required = _extract_required_extras(rel_req)
        if required:
            return required

        # Fallback: inspect current package runtime deps from PyPI metadata.
        try:
            reqs = pypi_req_cache.get('runtime_reqs')
            if reqs is None:
                pkg_info = PyPIClient().get_package_info(
                    blocked_package.python_name or blocked_package.name,
                    blocked_package.version or None,
                )
                reqs = list(pkg_info.runtime_dependencies) if pkg_info else []
                pypi_req_cache['runtime_reqs'] = reqs

            for req in reqs:
                req_extras = _extract_required_extras(req)
                if not req_extras:
                    continue
                # Requirement strings may attach version constraints without
                # whitespace (e.g. PyJWT[crypto]<3,>=1.0.0). Extract only the
                # leading dependency token before normalization.
                req_name_token = (req or '').split(';', 1)[0].strip()
                m = re.match(r'^([A-Za-z0-9_.+-]+(?:\[[^\]]+\])?)', req_name_token)
                if m:
                    req_name_token = m.group(1)

                if dep_pkg.name.lower() in {n.lower() for n in _normalize_dep_names(req_name_token)}:
                    return req_extras
        except Exception as e:
            logger.debug(f"Could not infer required extras for {blocked_package.name}->{dep_pkg.name}: {e}")

        return set()

    dep_required: dict[int, set[str]] = {}
    dep_by_id = {p.id: p for p in matched_packages if p.id != blocked_package.id}

    for item in unresolved_items:
        candidates = {n.lower() for n in _normalize_dep_names(item)}
        for dep in dep_by_id.values():
            if dep.name.lower() in candidates:
                required_extras = _infer_required_extras(dep, item)
                if not required_extras:
                    continue
                dep_required.setdefault(dep.id, set()).update(required_extras)

    queued = 0
    for dep_id, req_extras in dep_required.items():
        dep = dep_by_id.get(dep_id)
        if not dep:
            continue

        enabled = {
            name.strip().lower()
            for name in dep.extras.filter(enabled=True).values_list('name', flat=True)
            if name
        }
        missing = sorted(req_extras - enabled)
        from backend.core.spec_generator import ensure_enabled_extras
        revision = dep.spec_revisions.order_by('-created_at').first()
        missing_declaration = bool(revision and ensure_enabled_extras(
            revision.content, sorted(req_extras),
        ) != revision.content)
        if not missing and not missing_declaration:
            continue

        toggled = []
        unresolved_extra_defs = []
        for ex in missing:
            extra_obj = dep.extras.filter(name__iexact=ex).first()
            if not extra_obj:
                unresolved_extra_defs.append(ex)
                continue
            if not extra_obj.enabled:
                extra_obj.enabled = True
                extra_obj.save(update_fields=['enabled'])
                toggled.append(extra_obj.name)

        if unresolved_extra_defs:
            # Refresh extras metadata and try again on next monitor cycle.
            sync_package_extras_task.delay(dep.id)
            log_package(
                blocked_package.id,
                'info',
                f"Dependency {dep.name} is missing extras metadata for: {', '.join(unresolved_extra_defs)}; queued extras sync",
            )

        if toggled or missing_declaration:
            cleanup = wipe_package_artifacts_for_rebuild(dep, reason='auto-enable-required-extras')
            reset_package_build_state(dep)
            if missing_declaration:
                from backend.apps.packages.models import SpecFileRevision
                SpecFileRevision.objects.create(
                    package=dep,
                    content=ensure_enabled_extras(revision.content, sorted(enabled | set(toggled))),
                    commit_message='Add RPM subpackages for enabled Python extras',
                )
            send_package_update(dep.id)
            if missing_declaration:
                dep.build_status = 'pending'
                dep.save(update_fields=['build_status'])
                build_single_package_task.delay(dep.id)
            else:
                generate_spec_file_task.delay(dep.id, force=True, auto_build=True)
            queued += 1

            log_package(
                blocked_package.id,
                'info',
                f"Ensured RPM extras on dependency {dep.name}: {', '.join(sorted(req_extras))}; queued rebuild",
            )
            log_package(
                dep.id,
                'info',
                f"Ensured RPM extras for dependent {blocked_package.name}: {', '.join(sorted(req_extras))}; cleanup={cleanup}",
            )

    return queued


def _analyze_missing_item_resolution(package, project, missing_items):
    """
    Analyze missing dependency items and classify unresolved items into:
    - unresolved_with_project_match: item maps to project packages, but none satisfy
      completion/RHEL/version constraints yet.
    - unresolved_without_project_match: item does not map to any project package.
    """
    matched = _find_project_packages_for_items(project, missing_items)

    unresolved_with_project_match = []
    unresolved_without_project_match = []
    enabled_extras_cache: dict[int, set[str]] = {}
    from backend.apps.packages.distribution_conversion import dependency_satisfied

    for item in missing_items:
        candidates = {n.lower() for n in _normalize_dep_names(item)}
        item_matches = [
            p for p in matched
            if p.id != package.id and p.name.lower() in candidates
        ]

        if not item_matches:
            unresolved_without_project_match.append(item)
            continue

        satisfied = any(
            dependency_satisfied(p)
            and _built_for_rhel(p, project.rhel_version)
            and (
                _satisfies_dep_version_constraint(
                    item, p.distribution_selection.get('provider', {}).get('version')
                    or p.git_python_version or p.version,
                )
                or (
                    p.distribution_selection.get('forced')
                    and str(package.pk) in p.distribution_selection.get('overrides', {})
                )
            )
            and _has_required_extras_enabled(p, _extract_required_extras(item), enabled_extras_cache)
            for p in item_matches
        )
        if not satisfied:
            unresolved_with_project_match.append(item)

    return {
        'matched': matched,
        'unresolved_with_project_match': unresolved_with_project_match,
        'unresolved_without_project_match': unresolved_without_project_match,
    }


def _built_for_rhel(pkg, rhel_version) -> bool:
    """
    Check whether a 'completed' package was actually built for the given RHEL
    version. When a project's rhel_version changes (e.g. 9 -> 10), previously
    built packages keep build_status='completed' but their RPMs only exist in
    the old el<N> repo, so dependent builds fail with missing packages.
    Detected via the dist tag in the RPM filename (e.g. '.el9.noarch.rpm').
    """
    import re
    if not rhel_version:
        return True
    rpm_name = os.path.basename(pkg.rpm_path or '')
    if not rpm_name:
        return True  # Can't verify — assume OK
    m = re.search(r'\.el(\d+)[._]', rpm_name)
    if not m:
        return True
    return int(m.group(1)) == int(rhel_version)


def _reconcile_dependency_versions(blocked_package, unresolved_items, matched_packages):
    """Select a shared transitive version against all recorded project constraints."""
    from django.core.cache import cache
    from backend.core.pypi_client import PyPIClient
    from packaging.requirements import Requirement, InvalidRequirement
    from packaging.version import Version, InvalidVersion
    from backend.apps.packages.models import Package
    from backend.apps.packages.artifact_cleanup import (
        wipe_package_artifacts_for_rebuild, reset_package_build_state,
    )

    for dep in matched_packages:
        relevant = [
            item for item in unresolved_items
            if dep.name.lower() in {n.lower() for n in _normalize_dep_names(item)}
            and not _satisfies_dep_version_constraint(item, dep.git_python_version or dep.version)
        ]
        if not relevant or dep.pk == blocked_package.pk:
            continue
        if dep.is_direct_dependency or dep.git_requirement or dep.build_status in ('building', 'fixing', 'pending'):
            continue
        key = f'dependency-version-reconciliation:{dep.pk}'
        if not cache.add(key, True, timeout=300):
            continue
        try:
            constraints = list(relevant)
            for consumer in Package.objects.filter(project=dep.project):
                for error in consumer.analyzed_errors or []:
                    if error.get('category') not in ('Missing Packages', 'Missing Dependencies'):
                        continue
                    for item in error.get('items') or []:
                        names = {n.lower() for n in _normalize_dep_names(item)}
                        if dep.name.lower() in names:
                            constraints.append(item)
            pep_constraints = []
            for relation in dep.dependents.select_related('package'):
                text = relation.version_constraint
                if not text:
                    continue
                try:
                    req = Requirement(text)
                except InvalidRequirement:
                    constraints.append(text)
                else:
                    # Including conditional requirements is conservative: never
                    # choose a shared version that violates a recorded consumer.
                    pep_constraints.append(req.specifier)
            versions = []
            for text in PyPIClient().get_all_versions(dep.python_name or dep.name):
                try:
                    version = Version(text)
                except InvalidVersion:
                    continue
                if version.is_prerelease or version.is_devrelease:
                    continue
                if (
                    all(_satisfies_dep_version_constraint(item, text) for item in constraints)
                    and all(version in spec for spec in pep_constraints)
                ):
                    versions.append((version, text))
            if not versions:
                log_package(
                    blocked_package.pk, 'warning',
                    f'No compatible release of {dep.name} satisfies all recorded project constraints: '
                    + '; '.join(dict.fromkeys(constraints)),
                )
                continue
            selected = max(versions)[1]
            old_version = dep.version
            wipe_package_artifacts_for_rebuild(dep, reason='dependency-version-resolution')
            dep.version = selected
            dep.status = 'pending'
            dep.save(update_fields=['version', 'status'])
            reset_package_build_state(dep)
            dep.build_status = 'pending'
            dep.save(update_fields=['build_status'])
            mark_dependents_waiting_for_rebuild(dep.pk, reason='dependency version resolution')
            log_package(
                dep.pk, 'info',
                f'Dependency resolver selected {selected} (was {old_version}) to satisfy '
                + '; '.join(dict.fromkeys(constraints)),
            )
            generate_spec_file_task.delay(dep.pk, force=True, auto_build=True)
            send_package_update(dep.pk)
        finally:
            cache.delete(key)


def _resolve_missing_dep_status(package, project):
    """
    Decide between 'dep_build_pending' and 'missing_packages' based on whether
    the missing deps are already known packages in the project (just not yet built).
    Returns the appropriate build_status string.
    """
    missing_cats = {
        'Missing Packages', 'Missing Dependencies', 'Missing Python Modules',
        'Missing Header Files', 'Missing Rust/Cargo', 'Missing Python Wheel', 'Missing GCC'
    }
    missing_items = []
    for e in (package.analyzed_errors or []):
        if e.get('category') in missing_cats:
            missing_items.extend(e.get('items', []))

    # Ignore self-referential dependency items (python3dist(this-package)).
    non_self_items = [i for i in missing_items if not _is_self_dependency_item(package, i)]
    if len(non_self_items) != len(missing_items):
        logger.info(
            f"Ignoring {len(missing_items) - len(non_self_items)} self-dependency item(s) "
            f"for {package.name}"
        )

    # Ignore non-actionable malformed tokens that do not normalize to any
    # plausible dependency candidate (e.g. python3-python3).
    filtered_items = [i for i in non_self_items if _normalize_dep_names(i)]
    dropped_noise = len(non_self_items) - len(filtered_items)
    if dropped_noise:
        logger.info(
            f"Ignoring {dropped_noise} malformed/noise missing dependency item(s) for {package.name}"
        )

    if not filtered_items:
        log_package(package.id, 'info',
            'Only self-referential or malformed missing dependencies were detected; not treating as missing packages')
        return 'failed'

    resolution = _analyze_missing_item_resolution(package, project, filtered_items)
    matched = resolution['matched']
    _reconcile_dependency_versions(
        package, resolution['unresolved_with_project_match'], matched,
    )
    # If any of the missing deps exist in the project as unbuilt packages → dep_build_pending
    from backend.apps.packages.distribution_conversion import dependency_satisfied
    unbuilt_matches = [p for p in matched if not dependency_satisfied(p) and p.id != package.id]

    # Packages marked 'completed' but built for a different RHEL version are
    # stale (e.g. project switched from RHEL 9 to 10) — requeue them.
    stale_matches = [
        p for p in matched
        if p.build_status == 'completed' and p.id != package.id
        and not _built_for_rhel(p, project.rhel_version)
    ]
    for p in stale_matches:
        log_package(p.id, 'info',
            f"Rebuild queued: previously built for a different RHEL version, "
            f"project now targets RHEL {project.rhel_version}")
        p.build_status = 'pending'
        p.save(update_fields=['build_status'])
        build_single_package_task.delay(p.id)

    unresolved_with_project = resolution['unresolved_with_project_match']
    unresolved_without_project = resolution['unresolved_without_project_match']

    # If blockers map to project packages but required extras are not enabled,
    # auto-enable extras on those dependency packages and queue rebuilds.
    if unresolved_with_project and not unresolved_without_project:
        extras_queued = _enable_required_dependency_extras_and_rebuild(
            package,
            unresolved_with_project,
            matched,
        )
        if extras_queued:
            log_package(
                package.id,
                'info',
                f'Queued {extras_queued} dependency package(s) for rebuild with required extras enabled',
            )

    # If every unresolved item maps to project packages, keep package in
    # dep_build_pending. If any unresolved item has no project match, treat as
    # missing_packages to avoid endless auto-retry loops.
    if unresolved_with_project and not unresolved_without_project:
        if unbuilt_matches or stale_matches:
            names = ', '.join(p.name for p in unbuilt_matches + stale_matches)
            log_package(package.id, 'info',
                f"Missing deps found as unbuilt project packages: {names} — waiting for them")
        else:
            names = ', '.join(sorted({p.name for p in matched if p.id != package.id}))
            log_package(package.id, 'info',
                f"Missing deps map to existing project packages: {names} — marked as dependency-pending")
        return 'dep_build_pending'

    if not unresolved_with_project and not unresolved_without_project:
        log_package(package.id, 'info',
            'Missing dependency analyzer items are already satisfied; leaving status as failed')
        return 'failed'

    return 'missing_packages'


def _link_and_queue_missing_dependency(package, dependency, requirement=''):
    from backend.apps.packages.models import Package, PackageDependency
    from backend.apps.packages.version_invalidation import lock_project_builds

    if dependency.pk == package.pk:
        return
    with lock_project_builds(package.project_id):
        dependency.refresh_from_db()
        _, created = PackageDependency.objects.get_or_create(
            package=package,
            depends_on=dependency,
            defaults={'dependency_type': PackageDependency.DependencyType.BUILD, 'version_constraint': requirement},
        )
        if dependency.distribution_auto_select_pending or dependency.distribution_selection:
            return
        queueable = ['not_built']
        if created:
            queueable.append('failed')
        queued = Package.objects.filter(pk=dependency.pk, build_status__in=queueable).update(build_status='pending')
    if queued:
        send_package_update(dependency.pk)
        build_single_package_task.delay(dependency.pk)
        log_package(package.pk, 'info', f"Queued existing dependency for build: {dependency.name}")


def _discovered_python_requirement(name, missing_items, python_version):
    import re
    from packaging.requirements import InvalidRequirement, Requirement
    from packaging.utils import canonicalize_name

    constraints = []
    extras = set()
    found = False
    for item in missing_items:
        if canonicalize_name(name) not in {canonicalize_name(value) for value in _normalize_dep_names(item)}:
            continue
        match = re.fullmatch(
            r'\s*python(3(?:\.\d+)?)dist\(([A-Za-z0-9._-]+(?:\[[A-Za-z0-9._,-]+\])?)\)'
            r'\s*(?:(==|=|!=|<=|>=|<|>|~=)\s*([^\s,]+))?\s*',
            item, flags=re.IGNORECASE,
        )
        if not match:
            return ''
        python, base, operator, version = match.groups()
        if python != '3' and python != python_version:
            return ''
        if canonicalize_name(base.split('[', 1)[0]) != canonicalize_name(name):
            return ''
        if '[' in base:
            extras.update(canonicalize_name(extra) for extra in base.split('[', 1)[1][:-1].split(','))
        found = True
        if operator:
            constraints.append(('==' if operator == '=' else operator) + version)
    if not found:
        return ''
    raw = name + (f'[{",".join(sorted(extras))}]' if extras else '') + ','.join(constraints)
    try:
        return str(Requirement(raw))
    except InvalidRequirement:
        return ''


@shared_task
def prepare_discovered_dependency_task(package_id, auto_build=True):
    from backend.apps.packages.distribution import DistributionQueryError
    from backend.apps.packages.models import Package
    from backend.apps.projects.tasks import refresh_distribution_availability_task

    package = Package.objects.select_related('project').get(pk=package_id)
    try:
        refresh_distribution_availability_task.run(package.project_id)
    except (DistributionQueryError, OSError) as exc:
        log_package(package_id, 'warning', f'Distribution check failed; proceeding with a local build: {exc}')
        Package.objects.filter(pk=package_id).update(distribution_auto_select_pending=False)
    package.refresh_from_db()
    if not package.distribution_selection:
        generate_spec_file_task.delay(package_id, force=False, auto_build=auto_build)


def auto_add_missing_dependencies(package_id: int):
    """
    Automatically add missing dependencies to the project's transitive dependency list.
    
    When a build fails due to missing packages/dependencies, this function:
    1. Extracts missing package names from analyzed_errors
    2. Normalizes them to Python package names
    3. Checks if they already exist in the project (direct or transitive)
    4. For new packages, fetches info from PyPI and adds them as transitive dependencies
    5. Records dependency relationship (which package depends on which)
    
    Args:
        package_id: ID of the package that failed with missing dependencies
    """
    import re
    from backend.apps.packages.models import Package, PackageDependency
    from backend.core.pypi_client import PyPIClient
    from backend.apps.projects.tasks import log_project
    
    try:
        package = Package.objects.select_related('project').get(id=package_id)
        project = package.project
        
        # Categories that indicate missing packages/dependencies
        missing_cats = {
            'Missing Packages', 'Missing Dependencies', 'Missing Python Modules',
            'Missing Header Files', 'Missing Rust/Cargo', 'Missing Python Wheel', 'Missing GCC'
        }
        
        # Extract all missing items from analyzed errors
        missing_items = []
        for error in (package.analyzed_errors or []):
            if error.get('category') in missing_cats:
                items = error.get('items', [])
                missing_items.extend(items)
        
        if not missing_items:
            logger.debug(f"No missing dependencies found for package {package.name}")
            return

        # Drop self-referential items so we never auto-add the package itself.
        missing_items = [i for i in missing_items if not _is_self_dependency_item(package, i)]
        if not missing_items:
            logger.info(f"Only self-referential missing deps for {package.name}; nothing to auto-add")
            return
        
        logger.info(f"Found {len(missing_items)} missing items for {package.name}: {missing_items}")
        log_package(package_id, 'info', f"Analyzing {len(missing_items)} missing dependencies...")
        
        # Normalize dependency names to Python package names
        candidate_packages = set()
        for item in missing_items:
            if re.fullmatch(r'(?:autoconf|automake|libtool)(?:\s*[<>=!~].*)?', (item or '').strip(), re.IGNORECASE):
                continue
            normalized_names = _normalize_dep_names(item)
            for name in normalized_names:
                # The python3- candidates are RPM aliases for the adjacent
                # distribution names, which may themselves start with python3-.
                clean_name = name.lower()
                if f'python3-{clean_name}' in normalized_names:
                    continue
                if clean_name.startswith('python3-') and clean_name[8:] in normalized_names:
                    clean_name = clean_name[8:]
                
                # Skip system packages that aren't Python packages
                skip_packages = {
                    'gcc', 'gcc-c++', 'g++', 'cargo', 'rust', 'wheel',
                    'setuptools', 'pip', 'mock', 'rpm-build',
                    'python-devel', 'openssl-devel', 'cmake', 'make',
                    'pyproject-rpm-macros', 'python3-rpm-macros',
                    'python', 'python2', 'python3',
                }
                if (
                    clean_name not in skip_packages
                    and _is_valid_python_dep_candidate(clean_name)
                ):
                    candidate_packages.add(clean_name)
        
        if not candidate_packages:
            logger.debug(f"No Python packages to add (only system packages)")
            return
        
        # Check which packages already exist in the project
        existing_packages = Package.objects.filter(
            project=project,
            name__in=[name.replace('_', '-') for name in candidate_packages] + list(candidate_packages)
        ).values_list('name', flat=True)
        existing_names_lower = {name.lower().replace('-', '_') for name in existing_packages}
        
        # Add missing packages that don't exist
        pypi_client = PyPIClient()
        added_count = 0
        failed_count = 0
        
        for pkg_name in candidate_packages:
            # Normalize package name for comparison (use underscore as canonical)
            normalized = pkg_name.replace('-', '_')
            
            if normalized in existing_names_lower:
                # Package exists - still create dependency relationship
                existing_pkg = Package.objects.filter(
                    project=project,
                    name__iexact=normalized.replace('_', '-')
                ).first()
                if not existing_pkg:
                    existing_pkg = Package.objects.filter(
                        project=project,
                        name__iexact=normalized
                    ).first()
                
                if existing_pkg:
                    _link_and_queue_missing_dependency(
                        package, existing_pkg, _discovered_python_requirement(
                            existing_pkg.name, missing_items, project.python_version,
                        ),
                    )
                    logger.debug(f"Package {pkg_name} already exists, created dependency relationship")
                continue
            
            # Try to fetch package info from PyPI
            try:
                # PyPI typically uses hyphens in package names
                pypi_name = pkg_name.replace('_', '-')
                pkg_info = pypi_client.get_package_info(pypi_name)
                
                if not pkg_info:
                    # Try with underscores if hyphens failed
                    if '_' not in pkg_name and '-' in pkg_name:
                        pypi_name = pkg_name.replace('-', '_')
                        pkg_info = pypi_client.get_package_info(pypi_name)
                
                if pkg_info:
                    # Normalize package name to prevent duplicates (case-insensitive)
                    normalized_name = pkg_info.name.lower()

                    # Defensive guard: never create transitive dependencies from
                    # version-like or malformed names, even if lookup returned
                    # metadata due redirects/normalization quirks.
                    if not _is_valid_python_dep_candidate(normalized_name):
                        failed_count += 1
                        logger.warning(
                            f"Rejected non-package dependency candidate from PyPI lookup: {pkg_name} -> {normalized_name}"
                        )
                        continue
                    
                    from backend.apps.packages.version_invalidation import lock_project_builds
                    with lock_project_builds(project.id):
                        existing = Package.objects.filter(project=project, name=normalized_name).first()
                        if not existing:
                            new_package = Package.objects.create(
                                project=project,
                                name=normalized_name,
                                python_name=pkg_info.name,
                                version=pkg_info.version,
                                package_type='dependency',
                                is_direct_dependency=False,
                                distribution_auto_select_pending=True,
                                summary=pkg_info.summary[:500] if pkg_info.summary else '',
                                description=pkg_info.description[:1000] if pkg_info.description else '',
                                homepage=pkg_info.home_page[:500] if pkg_info.home_page else '',
                                license=pkg_info.license[:100] if pkg_info.license else '',
                            )
                            PackageDependency.objects.create(
                                package=package,
                                depends_on=new_package,
                                dependency_type=PackageDependency.DependencyType.BUILD,
                                version_constraint=_discovered_python_requirement(
                                    new_package.name, missing_items, project.python_version,
                                ),
                            )
                    if existing:
                        _link_and_queue_missing_dependency(
                            package, existing, _discovered_python_requirement(
                                existing.name, missing_items, project.python_version,
                            ),
                        )
                        logger.debug(f"Package {normalized_name} already exists, created dependency relationship")
                        continue
                    
                    added_count += 1
                    logger.info(f"Auto-added transitive dependency: {normalized_name} v{pkg_info.version} for {package.name}")
                    log_package(package_id, 'info', f"Auto-added missing dependency: {normalized_name}")
                    
                    prepare_discovered_dependency_task.delay(new_package.id)
                else:
                    failed_count += 1
                    logger.warning(f"Could not find package {pkg_name} on PyPI")
                    
            except Exception as e:
                failed_count += 1
                logger.warning(f"Error adding package {pkg_name}: {e}")
        
        if added_count > 0:
            log_project(project.id, 'info', 
                f"Auto-added {added_count} missing dependencies as transitive deps for {package.name}")
            logger.info(f"Auto-added {added_count} packages, {failed_count} failed for package {package.name}")
            # New packages were added to project scope. Re-check packages stuck
            # in missing_packages so they can move to dep_build_pending/pending.
            refresh_missing_packages_state_task.delay(project.id)
        elif failed_count > 0:
            log_package(package_id, 'warning', 
                f"Could not auto-add {failed_count} missing dependencies (not found on PyPI or system packages)")
    
    except Package.DoesNotExist:
        logger.error(f"Package {package_id} not found in auto_add_missing_dependencies")
    except Exception as e:
        logger.exception(f"Error in auto_add_missing_dependencies for package {package_id}: {e}")


def trigger_waiting_builds(completed_package_id: int):
    """Reconsider project packages waiting for dependencies after a provider becomes available."""
    from django.db import transaction
    from backend.apps.packages.models import Package
    from backend.apps.packages.version_invalidation import lock_project_builds

    try:
        completed_pkg = Package.objects.get(id=completed_package_id)
        missing_cats = {
            'Missing Packages', 'Missing Dependencies', 'Missing Python Modules',
            'Missing Header Files', 'Missing Rust/Cargo', 'Missing Python Wheel', 'Missing GCC',
        }

        def dispatch(package_id):
            send_package_update(package_id)
            log_package(package_id, 'info', 'All dependency blockers resolved; build queued.')
            build_single_package_task.delay(package_id)

        with lock_project_builds(completed_pkg.project_id):
            waiting_pkgs = Package.objects.filter(
                project_id=completed_pkg.project_id,
                build_status__in=['waiting_for_deps', 'dep_build_pending', 'missing_packages'],
            ).exclude(pk=completed_pkg.pk).select_related('project').select_for_update()

            for pkg in waiting_pkgs:
                relations = list(pkg.dependencies.select_related('depends_on__project'))
                if any(_dependency_relation_blocker(link, pkg.project) for link in relations):
                    continue

                latest_spec = pkg.spec_revisions.order_by('-created_at', '-id').first()
                spec_changed = bool(
                    pkg.build_started_at and latest_spec and latest_spec.created_at > pkg.build_started_at
                )
                missing_items = [] if spec_changed else [
                    item
                    for error in (pkg.analyzed_errors or [])
                    if error.get('category') in missing_cats
                    for item in (error.get('items') or [])
                    if not _is_self_dependency_item(pkg, item) and _normalize_dep_names(item)
                ]
                if missing_items:
                    resolution = _analyze_missing_item_resolution(pkg, pkg.project, missing_items)
                    if resolution['unresolved_with_project_match'] or resolution['unresolved_without_project_match']:
                        continue
                elif pkg.build_status != 'waiting_for_deps' and not relations and not spec_changed:
                    continue

                pkg.build_status = 'pending'
                pkg.save(update_fields=['build_status'])
                logger.info("All dependency blockers resolved for %s; queuing build", pkg.name)
                transaction.on_commit(lambda package_id=pkg.pk: dispatch(package_id))
    except Package.DoesNotExist:
        logger.error(f"Package {completed_package_id} not found in trigger_waiting_builds")
    except Exception as e:
        logger.exception(f"Error in trigger_waiting_builds for {completed_package_id}: {e}")


def mark_dependents_waiting_for_rebuild(package_id: int, reason: str = '') -> int:
    """
    Mark dependent packages as waiting_for_deps when a dependency is rebuilding.

    This prevents queued dependents from starting while a dependency artifact is
    being replaced.
    """
    from backend.apps.packages.models import Package

    try:
        dep_pkg = Package.objects.get(id=package_id)
    except Package.DoesNotExist:
        return 0

    moved = 0
    for rel in dep_pkg.dependents.select_related('package').all():
        pkg = rel.package
        if not pkg or pkg.id == dep_pkg.id:
            continue

        # Keep active builds and finished packages unchanged.
        if pkg.build_status in {'building', 'completed', 'not_required'}:
            continue

        if pkg.build_status != 'waiting_for_deps':
            pkg.build_status = 'waiting_for_deps'
            pkg.build_error_message = ''
            pkg.save(update_fields=['build_status', 'build_error_message'])
            send_package_update(pkg.id)
            log_package(
                pkg.id,
                'info',
                f"Waiting for dependency rebuild: {dep_pkg.name}{' (' + reason + ')' if reason else ''}",
            )
            moved += 1

    return moved


@shared_task
def discover_blocked_project_dependencies_task():
    """Retry discovery for blocked projects even when no package was added."""
    from backend.apps.packages.models import Package

    project_ids = list(Package.objects.filter(
        build_status__in=['missing_packages', 'dep_build_pending'],
    ).order_by().values_list('project_id', flat=True).distinct())
    for project_id in project_ids:
        refresh_missing_packages_state_task.delay(project_id)
    return len(project_ids)


@shared_task
def refresh_missing_packages_state_task(project_id: int):
    """
    Re-evaluate packages currently in missing_packages when project packages change.

    Invoked when packages change and periodically, so discovery does not depend
    on a successful build or on another package being added first.
    """
    from backend.apps.projects.models import Project
    from backend.apps.projects.tasks import log_project
    from backend.apps.packages.models import Package

    try:
        project = Project.objects.get(id=project_id)

        # Cleanup safety net: remove invalid auto-generated transitive packages
        # (e.g. numeric/version tokens) so they do not pollute dependency
        # resolution or trigger bogus follow-up builds.
        invalid_generated = Package.objects.filter(
            project=project,
            is_direct_dependency=False,
        ).exclude_releases()
        removed_invalid = 0
        for bad_pkg in invalid_generated:
            if _is_valid_python_dep_candidate(bad_pkg.name):
                continue
            log_project(
                project.id,
                'warning',
                f"Removing invalid auto-generated dependency package: {bad_pkg.name}",
            )
            bad_pkg.delete()
            removed_invalid += 1

        blocked_qs = Package.objects.filter(
            project=project,
            build_status__in=['missing_packages', 'dep_build_pending', 'failed'],
        )

        moved_to_dep_pending = 0
        moved_to_pending = 0

        for pkg in blocked_qs:
            missing_cats = {
                'Missing Packages', 'Missing Dependencies', 'Missing Python Modules',
                'Missing Header Files', 'Missing Rust/Cargo', 'Missing Python Wheel', 'Missing GCC'
            }
            missing_items = []
            for e in (pkg.analyzed_errors or []):
                if e.get('category') in missing_cats:
                    missing_items.extend(e.get('items', []))

            missing_items = [
                i for i in missing_items
                if not _is_self_dependency_item(pkg, i) and _normalize_dep_names(i)
            ]
            if not missing_items:
                if pkg.build_status == 'missing_packages':
                    pkg.build_status = 'failed'
                    pkg.save(update_fields=['build_status'])
                    send_package_update(pkg.id)
                    log_package(
                        pkg.id,
                        'info',
                        'Cleared stale missing_packages state during refresh: no actionable missing dependency items remain',
                    )
                continue

            # Stale missing/failed entries may never re-enter build_single_package_task,
            # so they can miss the normal auto_add_missing_dependencies() path.
            # Re-run auto-add here to keep dependency discovery progressing.
            try:
                auto_add_missing_dependencies(pkg.id)
            except Exception as auto_add_err:
                logger.warning(
                    f"refresh_missing_packages_state_task: auto_add_missing_dependencies failed for {pkg.id}: {auto_add_err}"
                )

            # Re-evaluate using the same resolver that classifies missing deps.
            target_status = _resolve_missing_dep_status(pkg, project)

            if target_status == 'dep_build_pending' and pkg.build_status != 'dep_build_pending':
                pkg.build_status = 'dep_build_pending'
                pkg.save(update_fields=['build_status'])
                send_package_update(pkg.id)
                moved_to_dep_pending += 1
                log_package(pkg.id, 'info',
                    'Re-evaluated failed missing-deps state after package updates; marked dependency-pending')
                continue

            if target_status == 'missing_packages' and pkg.build_status != 'missing_packages':
                pkg.build_status = 'missing_packages'
                pkg.save(update_fields=['build_status'])
                send_package_update(pkg.id)
                log_package(pkg.id, 'info',
                    'Re-evaluated failed state and marked as missing packages')
                continue

            resolution = _analyze_missing_item_resolution(pkg, project, missing_items)
            unresolved_with_project = resolution['unresolved_with_project_match']
            unresolved_without_project = resolution['unresolved_without_project_match']

            if unresolved_with_project and not unresolved_without_project:
                if pkg.build_status != 'dep_build_pending':
                    pkg.build_status = 'dep_build_pending'
                    pkg.save(update_fields=['build_status'])
                    send_package_update(pkg.id)
                    moved_to_dep_pending += 1
                    log_package(pkg.id, 'info',
                        'Discovered project-matching missing deps after package add; marked dependency-pending')
                continue

            if not unresolved_with_project and not unresolved_without_project:
                pkg.build_status = 'pending'
                pkg.save(update_fields=['build_status'])
                send_package_update(pkg.id)
                build_single_package_task.delay(pkg.id)
                moved_to_pending += 1
                log_package(pkg.id, 'info',
                    'Previously missing deps are now available after package add; queued build')

        if moved_to_dep_pending or moved_to_pending:
            logger.info(
                f"refresh_missing_packages_state_task({project_id}): "
                f"dep_build_pending={moved_to_dep_pending}, pending={moved_to_pending}, removed_invalid={removed_invalid}"
            )
        return {
            'project_id': project_id,
            'dep_build_pending': moved_to_dep_pending,
            'pending': moved_to_pending,
            'removed_invalid': removed_invalid,
        }

    except Project.DoesNotExist:
        logger.error(f"Project {project_id} not found in refresh_missing_packages_state_task")
    except Exception as e:
        logger.exception(f"Error in refresh_missing_packages_state_task for {project_id}: {e}")


@shared_task(bind=True, max_retries=3)
def fix_and_rebuild_task(self, package_id: int):
    """
    Apply automated spec fixes for known error categories, then trigger a build.
    If no auto-fixable errors are found the build is triggered anyway (re-try).
    """
    from django.utils import timezone
    from backend.apps.packages.models import Package, SpecFileRevision
    from backend.apps.packages.artifact_cleanup import (
        wipe_package_build_artifacts_for_rebuild,
        reset_package_build_state,
    )
    from backend.apps.packages.version_invalidation import lock_project_builds
    from backend.core.spec_fixer import SpecFixer, has_auto_fix

    package = None
    try:
        package = Package.objects.select_related('project').get(id=package_id)

        with lock_project_builds(package.project_id):
            package.refresh_from_db()
            from backend.apps.projects.cleanup_review import package_cleanup_pending
            if package_cleanup_pending(package):
                logger.info('Skipping fix pending package removal: %s', package_id)
                return
            if package.distribution_selection or package.build_status != 'pending':
                logger.info('Skipping cancelled or superseded fix for package %s', package_id)
                return
            spec_revision = SpecFileRevision.objects.filter(
                package=package,
            ).order_by('-created_at', '-id').first()
            if not spec_revision:
                package.build_status = 'failed'
                package.build_error_message = 'No spec file found; cannot apply fixes'
                package.save(update_fields=['build_status', 'build_error_message'])
                log_package(package_id, 'error', package.build_error_message)
                send_package_update(package_id)
                return
            errors = package.analyzed_errors or []
            cleanup = wipe_package_build_artifacts_for_rebuild(
                package, reason='fix-and-rebuild-task', keep_builds=True)
            reset_package_build_state(package)
            moved_waiting = mark_dependents_waiting_for_rebuild(package.id, reason='dependency rebuild in progress')
            package.build_status = 'fixing'
            package.save(update_fields=['build_status'])
        log_package(
            package_id,
            'info',
            f"Prepared rebuild: removed existing build artifacts ({cleanup}), dependents waiting={moved_waiting}",
        )

        send_package_update(package_id)
        new_content = None
        fixes_applied = []

        if has_auto_fix(errors):
            fixer = SpecFixer()
            new_content, fixes_applied = fixer.apply_fixes(spec_revision.content, errors)

            if not fixes_applied:
                log_package(package_id, 'info',
                    'Auto-fix ran but made no changes — triggering rebuild anyway')
        else:
            log_package(package_id, 'info',
                'No auto-fixable errors found — triggering rebuild')

        with lock_project_builds(package.project_id):
            package.refresh_from_db()
            if package.distribution_selection or package.build_status != 'fixing':
                logger.info('Ignoring cancelled or superseded fix for package %s', package_id)
                return
            latest = package.spec_revisions.order_by('-created_at', '-id').first()
            if not latest or latest.pk != spec_revision.pk:
                package.build_status = 'failed'
                package.build_error_message = 'Spec changed while applying fixes; retry against the latest revision.'
                package.save(update_fields=['build_status', 'build_error_message'])
                log_package(package_id, 'warning', package.build_error_message)
                send_package_update(package_id)
                return
            if fixes_applied:
                SpecFileRevision.objects.create(package=package, content=new_content)
            package.build_status = 'pending'
            package.save(update_fields=['build_status'])
        for fix in fixes_applied:
            log_package(package_id, 'info', f'Auto-fix applied: {fix}')
        if fixes_applied:
            log_package(package_id, 'info', f'{len(fixes_applied)} fix(es) applied — triggering rebuild')
        build_single_package_task.delay(package_id)

    except Package.DoesNotExist:
        logger.error(f'Package {package_id} not found in fix_and_rebuild_task')
    except Exception as e:
        logger.exception(f'Error in fix_and_rebuild_task for {package_id}: {e}')
        if package is None:
            raise
        with lock_project_builds(package.project_id):
            pkg = Package.objects.get(id=package_id)
            if not pkg.distribution_selection and pkg.build_status in ('pending', 'fixing'):
                pkg.build_status = 'failed'
                pkg.build_completed_at = timezone.now()
                pkg.build_error_message = f'Fix & rebuild error: {e}'
                pkg.save(update_fields=['build_status', 'build_completed_at', 'build_error_message'])
            else:
                raise
        if pkg.build_status == 'failed':
            send_package_update(package_id)
