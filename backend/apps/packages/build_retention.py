"""Build numbers, and the earlier builds whose RPMs stay in the repositories."""

import re
from pathlib import Path

KEPT_BUILDS = 3
_RELEASE_TAG = re.compile(r'^(Release:[ \t]*)\S.*$', re.MULTILINE | re.IGNORECASE)


def stamp_build_number(spec: str, number: int) -> str:
    """Make ``number`` the release of the RPMs built from ``spec``."""
    return _RELEASE_TAG.sub(lambda match: f'{match.group(1)}{number}%{{?dist}}', spec, count=1)


def release_number(rpm_name: str) -> int:
    """The number leading the release in an RPM file name, or 0."""
    parts = rpm_name.rsplit('.', 2)[0].rsplit('-', 2)
    match = re.match(r'\d+', parts[2]) if len(parts) == 3 else None
    return int(match.group()) if match else 0


def retained_files(package) -> set[str]:
    return {name for build in package.retained_builds or [] for name in build.get('files', [])}


def adopt_existing_build(package) -> None:
    """Start the history of a package that was built before builds were numbered."""
    if package.retained_builds or not package.rpm_path:
        return
    main = Path(package.rpm_path)
    package.build_number = max(package.build_number, release_number(main.name), 1)
    files = sorted(path.name for path in main.parent.glob('*.rpm') if not path.name.endswith('.src.rpm'))
    if files:
        package.retained_builds = [
            {'number': package.build_number, 'version': package.version, 'files': files},
        ]
    package.save(update_fields=['build_number', 'retained_builds'])


def record_build(package, number: int, rpm_paths) -> set[str]:
    """
    Make ``number`` the latest successful build of ``package`` (not saved).

    Returns the files of the builds that are no longer kept: all but the
    newest ``KEPT_BUILDS`` and those of other versions.
    """
    files = sorted(Path(path).name for path in rpm_paths if not str(path).endswith('.src.rpm'))
    builds = [{'number': number, 'version': package.version, 'files': files}] + [
        build for build in package.retained_builds or []
        if build.get('version') == package.version and build.get('number') != number
    ]
    known = retained_files(package)
    package.build_number = number
    package.release = str(number)
    package.retained_builds = builds[:KEPT_BUILDS]
    return known - retained_files(package)


def remove_other_results(package, paths) -> None:
    """Delete the RPMs an earlier build left next to ``paths`` in the package's result directories."""
    current = {Path(path).resolve() for path in paths if path}
    for directory in {path.parent for path in current}:
        if ('package_builds', str(package.pk)) != directory.parts[-3:-1]:
            continue
        for other in directory.glob('*.rpm'):
            if other.resolve() not in current:
                other.unlink(missing_ok=True)


def remove_from_project_repository(project_id: int, names) -> int:
    """Delete RPMs from the project's repositories and refresh their metadata."""
    from backend.apps.packages.artifact_paths import project_repository_root
    from backend.apps.packages.project_repository import refresh_project_repository
    from backend.apps.packages.version_invalidation import lock_project_builds

    names = set(names)
    root = project_repository_root(project_id)
    if not names or not root.is_dir():
        return 0
    with lock_project_builds(project_id):
        removed = [path for path in root.glob('*/*.rpm') if path.name in names]
        for path in removed:
            path.unlink(missing_ok=True)
        for directory in {path.parent for path in removed}:
            refresh_project_repository(directory)
    return len(removed)
