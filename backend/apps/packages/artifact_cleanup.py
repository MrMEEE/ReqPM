"""Helpers for cleaning package build artifacts when package metadata changes."""

from __future__ import annotations

import shutil
from pathlib import Path
import logging
import os
import re

from django.conf import settings

from backend.apps.packages.artifact_paths import project_repository_root
from backend.apps.packages.build_retention import adopt_existing_build, retained_files
from backend.apps.packages.models import PackageBuild
from backend.apps.packages.project_repository import refresh_project_repository

logger = logging.getLogger(__name__)


def _repository_files_to_remove(package, artifact_basenames: set, keep_builds: bool) -> set:
    """
    Which of the package's RPMs leave the project repository.

    The builds kept for the package stay when it is only rebuilt; otherwise
    they are no longer valid and go as well.
    """
    kept = retained_files(package)
    if keep_builds:
        return artifact_basenames - kept
    if package.retained_builds:
        package.retained_builds = []
        package.save(update_fields=['retained_builds'])
    return artifact_basenames | kept


def wipe_package_artifacts_for_rebuild(package, reason: str = "") -> dict:
    """
    Remove cached sources and built artifacts for a package.

    This is used when metadata changes (version/extras) invalidate previous
    build outputs, including the earlier builds kept in the repository.
    """
    from backend.apps.packages.version_invalidation import lock_project_builds

    with lock_project_builds(package.project_id):
        return _wipe_package_artifacts_for_rebuild_locked(package, reason)


def _wipe_package_artifacts_for_rebuild_locked(package, reason: str) -> dict:
    adopt_existing_build(package)
    deleted_files = 0
    deleted_dirs = 0
    removed_repo_files = 0
    touched_repo_dirs = set()

    build_root = Path(settings.REQPM["BUILD_DIR"])
    artifact_basenames = set()

    direct_paths = [package.srpm_path or "", package.rpm_path or ""]
    for p in direct_paths:
        if not p:
            continue
        artifact_basenames.add(Path(p).name)
        try:
            fp = Path(p)
            if fp.exists():
                fp.unlink()
                deleted_files += 1
        except Exception as e:
            logger.warning("Could not delete artifact file %s: %s", p, e)

    builds = list(PackageBuild.objects.filter(package=package))
    for b in builds:
        if b.srpm_path:
            artifact_basenames.add(Path(b.srpm_path).name)
            try:
                fp = Path(b.srpm_path)
                if fp.exists():
                    fp.unlink()
                    deleted_files += 1
            except Exception as e:
                logger.warning("Could not delete build SRPM %s: %s", b.srpm_path, e)

        for rpm in (b.rpm_paths or []):
            if not rpm:
                continue
            artifact_basenames.add(Path(rpm).name)
            try:
                fp = Path(rpm)
                if fp.exists():
                    fp.unlink()
                    deleted_files += 1
            except Exception as e:
                logger.warning("Could not delete build RPM %s: %s", rpm, e)

    source_dir = package.source_directory
    if source_dir.exists():
        try:
            shutil.rmtree(source_dir)
            deleted_dirs += 1
        except Exception as e:
            logger.warning("Could not remove source dir %s: %s", source_dir, e)

    # Clear the DB-backed sources_fetched_at timestamp so source_fetched returns False
    try:
        package.sources_fetched_at = None
        package.save(update_fields=['sources_fetched_at'])
    except Exception as e:
        logger.warning("Could not clear sources_fetched_at for package %s: %s", package.id, e)

    package_build_dirs = [build_root / "package_builds" / str(package.id)]
    retained = settings.REQPM.get("RETAINED_ARTIFACTS_DIR")
    if retained:
        retained_dir = Path(retained) / "package_builds" / str(package.id)
        if retained_dir.resolve() != package_build_dirs[0].resolve():
            package_build_dirs.append(retained_dir)
    for pkg_build_dir in package_build_dirs:
        if not pkg_build_dir.exists():
            continue
        try:
            for _, _, filenames in os.walk(pkg_build_dir):
                artifact_basenames.update(name for name in filenames if name.endswith('.rpm'))
            shutil.rmtree(pkg_build_dir)
            deleted_dirs += 1
        except Exception as e:
            logger.warning("Could not remove package build dir %s: %s", pkg_build_dir, e)

    artifact_basenames = _repository_files_to_remove(package, artifact_basenames, keep_builds=False)
    project_repo_root = project_repository_root(package.project_id)
    if project_repo_root.exists() and artifact_basenames:
        for repo_file in project_repo_root.rglob("*"):
            if not repo_file.is_file():
                continue
            if repo_file.name not in artifact_basenames:
                continue
            try:
                repo_file.unlink()
                removed_repo_files += 1
                touched_repo_dirs.add(repo_file.parent)
            except Exception as e:
                logger.warning("Could not remove local-repo artifact %s: %s", repo_file, e)

        for repo_dir in touched_repo_dirs:
            refresh_project_repository(repo_dir)

    PackageBuild.objects.filter(package=package).delete()

    cleanup = {
        "deleted_files": deleted_files,
        "deleted_dirs": deleted_dirs,
        "removed_repo_files": removed_repo_files,
        "deleted_build_rows": len(builds),
    }
    if reason:
        logger.info("Artifact cleanup for %s (%s): %s", package.name, reason, cleanup)
    return cleanup


def wipe_package_build_artifacts_for_rebuild(package, reason: str = "", *, strict: bool = False,
                                            keep_builds: bool = False) -> dict:
    """
    Remove built artifacts for a package while preserving fetched sources.

    Use this for explicit rebuild operations where stale RPM/SRPM outputs must
    be removed immediately, but source archives should stay intact.
    ``keep_builds`` leaves the builds kept for the package in the repository:
    set it when the package is rebuilt as it is, not when its builds became invalid.
    """
    from backend.apps.packages.version_invalidation import lock_project_builds

    with lock_project_builds(package.project_id):
        return _wipe_package_build_artifacts_for_rebuild_locked(
            package, reason, strict=strict, keep_builds=keep_builds)


def _wipe_package_build_artifacts_for_rebuild_locked(package, reason: str, *, strict: bool,
                                                    keep_builds: bool = False) -> dict:
    adopt_existing_build(package)
    deleted_files = 0
    deleted_dirs = 0
    removed_repo_files = 0
    touched_repo_dirs = set()

    build_root = Path(settings.REQPM["BUILD_DIR"])
    artifact_basenames = set()

    direct_paths = [package.srpm_path or "", package.rpm_path or ""]
    builds = list(PackageBuild.objects.filter(package=package))
    if strict:
        paths = direct_paths + [
            path for build in builds for path in [build.srpm_path, *(build.rpm_paths or [])]
        ]
        root = build_root.resolve()
        package_root = (root / "package_builds" / str(package.id)).resolve()
        project_base = Path(settings.REQPM.get("PROJECT_REPOSITORY_DIR") or root / "projects").resolve()
        project_root = project_repository_root(package.project_id).resolve()
        retained = settings.REQPM.get("RETAINED_ARTIFACTS_DIR")
        retained_root = Path(retained).resolve() if retained else root
        retained_package_root = (retained_root / "package_builds" / str(package.id)).resolve()
        if (not package_root.is_relative_to(root) or not project_root.is_relative_to(project_base)
                or not retained_package_root.is_relative_to(retained_root)):
            raise ValueError("Package build or project repository directory is outside the local build directory")
        for path in filter(None, paths):
            resolved = Path(path).resolve()
            legacy_build = False
            for candidate in (root, retained_root):
                relative = resolved.relative_to(candidate) if resolved.is_relative_to(candidate) else None
                if (relative is not None and len(relative.parts) >= 3
                        and relative.parts[0].isdigit() and relative.parts[1] == package.name):
                    from backend.apps.builds.models import BuildJob
                    legacy_build = BuildJob.objects.filter(
                        pk=int(relative.parts[0]), project_id=package.project_id,
                    ).exists()
                    if legacy_build:
                        break
            if not (resolved.is_relative_to(package_root) or resolved.is_relative_to(retained_package_root)
                    or resolved.is_relative_to(project_root) or legacy_build):
                raise ValueError(f"Build artifact is outside this package's local build directories: {path}")

    for p in direct_paths:
        if not p:
            continue
        artifact_basenames.add(Path(p).name)
        try:
            fp = Path(p)
            if fp.exists():
                fp.unlink()
                deleted_files += 1
        except Exception as e:
            if strict:
                raise
            logger.warning("Could not delete artifact file %s: %s", p, e)

    for b in builds:
        if b.srpm_path:
            artifact_basenames.add(Path(b.srpm_path).name)
            try:
                fp = Path(b.srpm_path)
                if fp.exists():
                    fp.unlink()
                    deleted_files += 1
            except Exception as e:
                if strict:
                    raise
                logger.warning("Could not delete build SRPM %s: %s", b.srpm_path, e)

        for rpm in (b.rpm_paths or []):
            if not rpm:
                continue
            artifact_basenames.add(Path(rpm).name)
            try:
                fp = Path(rpm)
                if fp.exists():
                    fp.unlink()
                    deleted_files += 1
            except Exception as e:
                if strict:
                    raise
                logger.warning("Could not delete build RPM %s: %s", rpm, e)

    package_build_dirs = [build_root / "package_builds" / str(package.id)]
    retained = settings.REQPM.get("RETAINED_ARTIFACTS_DIR")
    if retained:
        retained_dir = Path(retained) / "package_builds" / str(package.id)
        if retained_dir.resolve() != package_build_dirs[0].resolve():
            package_build_dirs.append(retained_dir)
    for pkg_build_dir in package_build_dirs:
        if not pkg_build_dir.exists():
            continue
        try:
            if strict:
                for _, _, filenames in os.walk(pkg_build_dir):
                    artifact_basenames.update(name for name in filenames if name.endswith('.rpm'))
            shutil.rmtree(pkg_build_dir)
            deleted_dirs += 1
        except Exception as e:
            if strict:
                raise
            logger.warning("Could not remove package build dir %s: %s", pkg_build_dir, e)

    artifact_basenames = _repository_files_to_remove(package, artifact_basenames, keep_builds)
    project_repo_root = project_repository_root(package.project_id)
    if project_repo_root.exists() and artifact_basenames:
        if strict:
            touched_repo_dirs.update(
                directory for directory in project_repo_root.iterdir()
                if directory.is_dir() and (
                    directory.name == "common" or re.fullmatch(r"el\d+", directory.name)
                )
            )
        repo_files = (
            (Path(directory) / name for directory, _, filenames in os.walk(project_repo_root)
             for name in filenames if name in artifact_basenames)
            if strict else project_repo_root.rglob("*")
        )
        for repo_file in repo_files:
            if not repo_file.is_file():
                continue
            if repo_file.name not in artifact_basenames:
                continue
            try:
                repo_file.unlink()
                removed_repo_files += 1
                touched_repo_dirs.add(repo_file.parent)
            except Exception as e:
                if strict:
                    raise
                logger.warning("Could not remove local-repo artifact %s: %s", repo_file, e)

        for repo_dir in touched_repo_dirs:
            refresh_project_repository(repo_dir)

    PackageBuild.objects.filter(package=package).delete()

    cleanup = {
        "deleted_files": deleted_files,
        "deleted_dirs": deleted_dirs,
        "removed_repo_files": removed_repo_files,
        "deleted_build_rows": len(builds),
        "sources_preserved": True,
    }
    if reason:
        logger.info("Build-artifact cleanup for %s (%s): %s", package.name, reason, cleanup)
    return cleanup


def reset_package_build_state(package) -> None:
    """Reset package build-related fields after cleanup."""
    package.archive_build_logs()
    package.build_status = "not_built"
    package.autofix_context = {}
    package.build_started_at = None
    package.build_completed_at = None
    package.build_error_message = ""
    package.analyzed_errors = []
    package.srpm_path = ""
    package.rpm_path = ""
    package.rpm_metadata = []
    package.rpm_metadata_error = ""
    package.last_built_at = None
    package.save(
        update_fields=[
            "build_status",
            "autofix_context",
            "build_started_at",
            "build_completed_at",
            "build_log",
            "build_root_log",
            "build_state_log",
            "last_build_log",
            "last_build_root_log",
            "last_build_state_log",
            "build_error_message",
            "analyzed_errors",
            "srpm_path",
            "rpm_path",
            "rpm_metadata",
            "rpm_metadata_error",
            "last_built_at",
        ]
    )
