"""The RPM repositories ReqPM maintains, read from where they are stored."""

import re
from datetime import datetime, timezone
from pathlib import Path

from django.db.models import Q

from backend.apps.packages.artifact_paths import project_repository_root, release_repository_root
from backend.apps.projects.models import Project
from backend.plugins.builders.mock import mock_target
from backend.plugins.builders.repositories import parse_external_repositories


def _repository(directory: Path) -> dict | None:
    """Contents of a repository directory; ``None`` without RPMs."""
    rpms = [entry for entry in directory.iterdir()
            if entry.name.endswith('.rpm') and not entry.name.endswith('.src.rpm')]
    if not rpms:
        return None
    metadata = directory.parent / 'repodata' / 'repomd.xml' if directory.name == 'Packages' \
        else directory / 'repodata' / 'repomd.xml'
    updated = metadata if metadata.is_file() else directory
    return {
        'rpm_count': len(rpms),
        # <name>-<version>-<release>.<arch>.rpm
        'package_count': len({entry.name.rsplit('-', 2)[0] for entry in rpms}),
        'size': sum(entry.stat().st_size for entry in rpms),
        'updated_at': datetime.fromtimestamp(updated.stat().st_mtime, timezone.utc).isoformat(),
        'has_metadata': metadata.is_file(),
    }


def _package_repositories(project) -> list[dict]:
    root = project_repository_root(project.id)
    found = []
    for directory in sorted(root.iterdir()) if root.is_dir() else ():
        if directory.is_dir() and (directory.name == 'common' or re.fullmatch(r'el\d+', directory.name)):
            repository = _repository(directory)
            if repository:
                found.append({'target': directory.name, 'path': str(directory), **repository})
    return found


def _release_repositories(release, request) -> list[dict]:
    root = release_repository_root(release.id)
    if not root.is_dir():
        return []
    latest = (root / 'latest').resolve().name if (root / 'latest').exists() else ''
    found = []
    for version in sorted(root.iterdir(), key=lambda path: path.stat().st_mtime, reverse=True):
        if version.is_symlink() or not version.is_dir():
            continue
        for target in sorted(version.iterdir()):
            if target.name.startswith('.') or not (target / 'Packages').is_dir():
                continue
            repository = _repository(target / 'Packages')
            if repository:
                found.append({
                    'version': version.name, 'target': target.name, 'latest': version.name == latest,
                    'path': str(target),
                    'url': request.build_absolute_uri(
                        f'/api/releases/{release.id}/repo/{version.name}/{target.name}/'),
                    **repository,
                })
    return found


def _build_repositories(project) -> dict:
    try:
        external = parse_external_repositories(project.build_repositories)
    except ValueError:
        external = []
    return {
        'target': mock_target(project.rhel_version, project.enable_epel),
        'epel': project.enable_epel,
        'external': [{'name': name, 'url': baseurl} for name, baseurl, _key in external],
    }


def repository_overview(request) -> list[dict]:
    """Per project: its package repository, release repositories and what it builds against."""
    user = request.user
    projects = Project.objects.all() if user.is_staff else Project.objects.filter(
        Q(owner=user) | Q(collaborators__user=user)).distinct()
    overview = []
    for project in projects.order_by('name').prefetch_related('releases'):
        releases = []
        for release in project.releases.all():
            repositories = _release_repositories(release, request)
            latest = next((item for item in repositories if item['latest']), None)
            releases.append({
                'id': release.id, 'name': release.name, 'status': release.status,
                'public': release.public_repo,
                # Follows the newest version, which is what the release's .repo file uses.
                'latest_url': request.build_absolute_uri(
                    f"/api/releases/{release.id}/repo/latest/{latest['target']}/") if latest else '',
                'repositories': repositories,
            })
        overview.append({
            'id': project.id, 'name': project.name, 'rhel_version': project.rhel_version,
            'package_repositories': _package_repositories(project),
            'releases': releases,
            'builds_against': _build_repositories(project),
        })
    return overview
