"""
Release tasks: prepare sources from git, build via the package pipeline and
assemble a DNF repository with the release RPMs plus all project packages.
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
from datetime import datetime
from pathlib import Path

from celery import shared_task
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from backend.apps.releases import resource_templates, spec_structure, spec_templates
from backend.core.git_auth import git_auth_env
from .vm_tests import start_release_test, stop_release_test  # noqa: F401

logger = logging.getLogger(__name__)

GIT_TIMEOUT = 900
PREPARE_FILE = '.reqpm-prepare.json'
_SPEC_TAG_RE = r'^({tag}:\s*)(.*)$'
_DEBUG_RPM_RE = re.compile(r'-(debuginfo|debugsource)-')


class ReleaseError(Exception):
    """Raised when a release cannot be prepared."""


def _release_root(release) -> Path:
    return Path(settings.REQPM['BUILD_DIR']) / 'releases' / str(release.id)


def _git(args: list[str], cwd: Path | None = None, timeout: int = GIT_TIMEOUT,
         auth: dict | None = None) -> str:
    env = {**os.environ, 'GIT_TERMINAL_PROMPT': '0', **(auth or {})}
    prefix = []
    if cwd and (Path(cwd) / 'HEAD').is_file() and not (Path(cwd) / '.git').exists():
        # Bare mirror: be explicit so safe.bareRepository=explicit setups still work.
        prefix = ['--git-dir', str(cwd)]
    result = subprocess.run(
        ['git', *prefix, *args], cwd=str(cwd) if cwd else None, env=env,
        capture_output=True, text=True, timeout=timeout,
    )
    if result.returncode != 0:
        raise ReleaseError(f"git {' '.join(args[:2])} failed: {(result.stderr or result.stdout).strip()[-2000:]}")
    return result.stdout


def _log(release, level: str, message: str) -> None:
    from backend.apps.packages.tasks import log_package
    logger.log(getattr(logging, level.upper(), logging.INFO), f"[release {release.name}] {message}")
    if release.package_id:
        try:
            log_package(release.package_id, level, message)
        except Exception:
            logger.debug("Could not write release log to package", exc_info=True)


def _notify(release) -> None:
    if release.package_id:
        try:
            from backend.apps.packages.tasks import send_package_update
            send_package_update(release.package_id)
        except Exception:
            logger.debug("Could not send package update", exc_info=True)


# ---------------------------------------------------------------------------
# Backing package
# ---------------------------------------------------------------------------

def ensure_release_package(release):
    """Create (or update) the Package that carries the release spec, logs and fixes."""
    from backend.apps.packages.models import Package

    pkg = release.package
    if pkg is None:
        pkg = Package.objects.create(
            project=release.project,
            name=release.name,
            version=release.version,
            package_type=Package.PackageType.RELEASE,
            summary=(release.description or '').splitlines()[0][:500] if release.description else '',
            description=release.description,
            homepage=release.git_url if release.git_url.startswith(('http://', 'https://')) else '',
            is_direct_dependency=False,
            status=Package.Status.PENDING,
        )
        release.package = pkg
        release.save(update_fields=['package', 'updated_at'])
        return pkg

    changed = []
    fields = [('name', release.name), ('project_id', release.project_id)]
    if is_version_like(release.version):
        # Branch refs get their snapshot version when sources are prepared.
        fields.append(('version', release.version))
    for field, value in fields:
        if getattr(pkg, field) != value:
            setattr(pkg, field, value)
            changed.append(field)
    if pkg.package_type != Package.PackageType.RELEASE:
        pkg.package_type = Package.PackageType.RELEASE
        changed.append('package_type')
    if changed:
        pkg.save(update_fields=changed + ['updated_at'])
    return pkg


# ---------------------------------------------------------------------------
# Spec handling
# ---------------------------------------------------------------------------

def _escape_spec_text(text: str) -> str:
    return (text or '').replace('%', '%%')


def is_version_like(value: str) -> bool:
    """True when ``value`` looks like a real version (``24.6.1``), not a branch name (``devel``)."""
    return bool(re.match(r'^\d', value or ''))


def python_version_for(rpm_version: str) -> str:
    """PEP 440 version to feed setuptools_scm & co. for an RPM ``Version``."""
    try:
        from packaging.version import InvalidVersion, Version
        try:
            return str(Version(rpm_version))
        except InvalidVersion:
            pass
    except ImportError:
        pass
    m = re.match(r'^(\d+(?:\.\d+)*)', rpm_version or '')
    return m.group(1) if m else '0'


def resolve_build_versions(release, mirror: Path, commit: str) -> tuple[str, str]:
    """
    Return ``(rpm_version, python_version)`` for building ``commit``.

    Tags/versions are used as-is. Branch refs (e.g. ``devel``) become a snapshot
    of the closest tag: ``24.6.1^20261120gitf323b9a`` / ``24.6.1.post992``.
    """
    from backend.apps.releases.models import rpm_version_from_ref

    if is_version_like(release.version):
        return release.version, python_version_for(release.version)

    base, count = '0', None
    try:
        tag = _git(['describe', '--tags', '--abbrev=0', commit], cwd=mirror).strip()
        candidate = rpm_version_from_ref(tag)
        if is_version_like(candidate):
            base = candidate
            count = int(_git(['rev-list', '--count', f'{tag}..{commit}'], cwd=mirror).strip() or 0)
    except (ReleaseError, ValueError):
        pass
    if count is None:
        try:
            count = int(_git(['rev-list', '--count', commit], cwd=mirror).strip() or 0)
        except (ReleaseError, ValueError):
            count = 0
    try:
        date = _git(['show', '-s', '--format=%cd', '--date=format:%Y%m%d', commit], cwd=mirror).strip()
    except ReleaseError:
        date = datetime.now().strftime('%Y%m%d')
    rpm_version = f"{base}^{date}git{commit[:7]}"
    py_base = python_version_for(base)
    return rpm_version, (f"{py_base}.post{count}" if count else py_base)


def generate_release_spec(release, license_str: str = 'Unknown', version: str | None = None,
                          python_version: str | None = None) -> str:
    """Generate a pyproject-based spec with an application and a python3 subpackage."""
    name = release.name
    version = version or release.version
    python_version = python_version or python_version_for(version)
    summary = _escape_spec_text((release.description or '').strip().splitlines()[0] if release.description else '')
    summary = summary[:200] or f"{name} application"
    description = _escape_spec_text((release.description or '').strip()) or f"{name} application built by ReqPM."
    url = release.git_url if release.git_url.startswith(('http://', 'https://')) else ''
    date = datetime.now().strftime('%a %b %d %Y')
    url_line = f"URL:            {url}\n" if url else ''
    return f"""# PEP 440 version handed to setuptools_scm (the tarball has no .git)
%global pyversion {python_version}

Name:           {name}
Version:        {version}
Release:        1%{{?dist}}
Summary:        {summary}

License:        {license_str}
{url_line}Source0:        %{{name}}-%{{version}}.tar.gz

BuildArch:      noarch
BuildRequires:  python3-devel
BuildRequires:  pyproject-rpm-macros
BuildRequires:  python3-pip
BuildRequires:  python3-setuptools
BuildRequires:  python3-wheel
Requires:       python3-{name} = %{{version}}-%{{release}}

%description
{description}

%package -n python3-{name}
Summary:        Python modules for {name}

%description -n python3-{name}
Python modules for {name}.

%prep
%autosetup -n %{{name}}-%{{version}}

%generate_buildrequires
export SETUPTOOLS_SCM_PRETEND_VERSION=%{{pyversion}}
%pyproject_buildrequires

%build
export SETUPTOOLS_SCM_PRETEND_VERSION=%{{pyversion}}
%pyproject_wheel

%install
%pyproject_install
%pyproject_save_files '*'
( cd %{{buildroot}} && find .%{{_bindir}} -mindepth 1 2>/dev/null | sed 's|^\\.||' ) > %{{name}}-bin.files || :

%files -f %{{name}}-bin.files

%files -n python3-{name} -f %{{pyproject_files}}

%changelog
* {date} ReqPM <reqpm@localhost> - {version}-1
- Release {version} built by ReqPM
"""


def spec_tag(spec: str, tag: str) -> str | None:
    m = re.search(_SPEC_TAG_RE.format(tag=tag), spec, re.MULTILINE | re.IGNORECASE)
    return m.group(2).strip() if m else None


def set_spec_version(spec: str, version: str, changelog_note: str | None = None,
                     python_version: str | None = None) -> str:
    """Set Version (resetting Release to 1) and optionally prepend a changelog entry."""
    if python_version:
        spec = re.sub(r'^(%global\s+pyversion\s+)\S+', lambda m: m.group(1) + python_version,
                      spec, count=1, flags=re.MULTILINE)
    current = spec_tag(spec, 'Version')
    if current == version:
        return spec
    spec = re.sub(_SPEC_TAG_RE.format(tag='Version'), lambda m: f"{m.group(1)}{version}",
                  spec, count=1, flags=re.MULTILINE | re.IGNORECASE)
    if current is not None:
        spec = re.sub(_SPEC_TAG_RE.format(tag='Release'), lambda m: f"{m.group(1)}1%{{?dist}}",
                      spec, count=1, flags=re.MULTILINE | re.IGNORECASE)
    else:
        spec = f"Version:        {version}\n" + spec
    if changelog_note and re.search(r'^%changelog\s*$', spec, re.MULTILINE):
        date = datetime.now().strftime('%a %b %d %Y')
        entry = f"* {date} ReqPM <reqpm@localhost> - {version}-1\n- {changelog_note}\n\n"
        spec = re.sub(r'^(%changelog\s*\n)', lambda m: m.group(1) + entry, spec, count=1, flags=re.MULTILINE)
    return spec


def _detect_license(checkout: Path) -> str:
    """Best-effort license detection from pyproject.toml / setup.cfg."""
    for candidate in ('pyproject.toml', 'setup.cfg'):
        path = checkout / candidate
        if not path.is_file():
            continue
        text = path.read_text(errors='ignore')
        m = re.search(r'^\s*license\s*=\s*["\']?([A-Za-z0-9.+\- ]{2,60})["\']?\s*$', text, re.MULTILINE)
        if m and m.group(1).strip().lower() not in ('file', '{'):
            return m.group(1).strip()
        m = re.search(r'license\s*=\s*\{\s*text\s*=\s*["\']([^"\']+)["\']', text)
        if m:
            return m.group(1).strip()
    return 'Unknown'


# ---------------------------------------------------------------------------
# Source preparation
# ---------------------------------------------------------------------------

def _update_mirror(url: str, mirror: Path, credential=None) -> None:
    with git_auth_env(credential, url) as auth:
        if (mirror / 'HEAD').exists():
            _git(['remote', 'set-url', 'origin', url], cwd=mirror)
            _git(['remote', 'update', '--prune'], cwd=mirror, auth=auth)
        else:
            mirror.parent.mkdir(parents=True, exist_ok=True)
            if mirror.exists():
                shutil.rmtree(mirror)
            _git(['clone', '--mirror', url, str(mirror)], auth=auth)


def _clone_resources(release, dest: Path) -> None:
    ref = release.spec_repo_ref
    with git_auth_env(release.spec_repo_credential, release.spec_repo_url) as auth:
        try:
            args = ['clone', '--depth', '1']
            if ref:
                args += ['--branch', ref]
            _git(args + ['--', release.spec_repo_url, str(dest)], auth=auth)
        except ReleaseError:
            if not ref:
                raise
            # ref may be a commit sha, which --branch does not accept
            shutil.rmtree(dest, ignore_errors=True)
            _git(['clone', '--', release.spec_repo_url, str(dest)], auth=auth)
            _git(['checkout', ref], cwd=dest)


def list_resource_templates(release) -> list[dict]:
    """Templates offered by the release resources repository of ``release`` (may be unsaved)."""
    with tempfile.TemporaryDirectory(prefix='reqpm-templates-') as tmp:
        checkout = Path(tmp) / 'resources'
        _clone_resources(release, checkout)
        return list(resource_templates.load_templates(checkout).values())


def _find_spec(release, dest: Path, template_spec: str = '') -> Path:
    """Spec file path of a resources checkout."""
    spec_path = release.spec_path or template_spec
    if spec_path:
        spec = (dest / spec_path).resolve()
        if dest.resolve() not in spec.parents or not spec.is_file():
            raise ReleaseError(f"Spec file '{spec_path}' not found in release resources")
        return spec
    named = list(dest.rglob(f'{release.name}.spec'))
    specs = named or sorted(p for p in dest.rglob('*.spec') if '.git' not in p.parts)
    if not specs:
        raise ReleaseError("No .spec file found in release resources")
    if dest.resolve() not in specs[0].resolve().parents:
        raise ReleaseError('The release resources spec must stay inside its repository.')
    return specs[0]



def _archive_release_resources(checkout: Path, destination: Path) -> None:
    """Snapshot resources for specs that need nested assets or build helpers."""
    entries = sorted(path for path in checkout.rglob('*')
                     if '.git' not in path.relative_to(checkout).parts)
    for path in entries:
        if path.is_symlink() or not (path.is_file() or path.is_dir()):
            raise ReleaseError(f'Unsupported release resource: {path.relative_to(checkout)}')
    def owned_by_root(member):
        # Builds unpack this as root, also on machines where this process's user does not exist.
        member.uid = member.gid = 0
        member.uname = member.gname = ''
        return member

    with tarfile.open(destination, 'w:gz') as archive:
        for path in entries:
            archive.add(path, arcname=str(Path('release-resources') / path.relative_to(checkout)),
                        recursive=False, filter=owned_by_root)


def prepare_release_sources(release, reseed: bool = False, changelog_note: str | None = None, build=None,
                            update_dependencies: bool = False):
    """
    Produce the source tarball (and spec-repo extras) and make sure the latest
    spec revision targets ``release.version``.

    The latest spec revision is kept between builds so manual and AI fixes
    survive; it is only replaced by a fresh spec when ``reseed`` is set or no
    revision exists yet. ``update_dependencies`` gives it just the dependency
    headers of the fresh spec.

    Returns ``(spec_revision, git_commit)``.
    """
    from backend.apps.packages.models import SpecFileRevision

    package = ensure_release_package(release)
    root = _release_root(release)
    mirror = root / 'source.git'
    ref = release.effective_git_ref

    _log(release, 'info', f"Fetching {release.git_url} ({ref})...")
    _update_mirror(release.git_url, mirror, release.git_credential)
    try:
        commit = _git(['rev-parse', '--verify', f'{ref}^{{commit}}'], cwd=mirror).strip()
    except ReleaseError as exc:
        raise ReleaseError(f"Git ref '{ref}' not found in {release.git_url}") from exc
    version, py_version = resolve_build_versions(release, mirror, commit)

    latest = SpecFileRevision.objects.filter(package=package).order_by('-created_at').first()
    extra_files: list[Path] = []
    snapshot = None
    with tempfile.TemporaryDirectory(prefix='reqpm-release-') as tmp:
        tmp_path = Path(tmp)
        if release.spec_repo_url:
            resources_dir = tmp_path / 'resources'
            _clone_resources(release, resources_dir)
            templates = resource_templates.load_templates(resources_dir)
            key = '' if release.spec_template == release.TEMPLATE_PYTHON else release.spec_template
            template = resource_templates.select_template(templates, key)
            if template:
                snapshot = resource_templates.snapshot(resources_dir, template, release.template_parameters)
                resource_templates.render_resources(resources_dir, template, {
                    'REQPM_VERSION': version,
                    'REQPM_PYTHON_VERSION': py_version,
                    'REQPM_NAME': release.name,
                    'REQPM_GIT_URL': release.git_url,
                    'REQPM_WITH_UI': '1' if release.enable_network else '0',
                    'REQPM_CHANGELOG_DATE': datetime.now().strftime('%a %b %d %Y'),
                    **{f'REQPM_VALUE_{name.upper()}': str(value)
                       for name, value in template['values'].items()},
                    **{f'REQPM_PARAM_{name.upper()}': value
                       for name, value in snapshot['parameters'].items()},
                })
            spec_file = _find_spec(release, resources_dir, template['spec'] if template else '')
            resources_archive = tmp_path / 'release-resources.tar.gz'
            _archive_release_resources(resources_dir, resources_archive)
            extra_files = [p for p in spec_file.parent.iterdir()
                           if p.is_file() and p.suffix not in ('.spec', '.in') and not p.name.startswith('.')]
            if any(path.name == resources_archive.name for path in extra_files):
                raise ReleaseError('release-resources.tar.gz is reserved for the resource repository snapshot.')
            extra_files.append(resources_archive)
            seed_spec = spec_file.read_text()
            resource_commit = _git(['rev-parse', 'HEAD'], cwd=resources_dir).strip()
            seed_message = f"Release resources from {release.spec_repo_url} ({resource_commit})"
            _log(release, 'info', seed_message + (f", template {template['label']}" if template else ''))
        else:
            checkout = tmp_path / 'checkout'
            checkout.mkdir()
            # Only the metadata files are needed to fill in the generated spec.
            for meta in ('pyproject.toml', 'setup.cfg'):
                try:
                    content = _git(['show', f'{commit}:{meta}'], cwd=mirror)
                    (checkout / meta).write_text(content)
                except ReleaseError:
                    pass
            seed_spec = generate_release_spec(release, _detect_license(checkout), version, py_version)
            seed_message = 'Generated release spec'
        if build is not None:
            build.template = snapshot
            build.save(update_fields=['template'])

        if latest is None or reseed:
            content = set_spec_version(seed_spec, version, python_version=py_version)
            content = spec_templates.apply_managed_blocks(content, release)
            if latest is None or latest.content != content:
                latest = SpecFileRevision.objects.create(
                    package=package, content=content, commit_message=seed_message,
                )
        else:
            content, message = latest.content, changelog_note or f"Set version to {version}"
            if update_dependencies:
                content = spec_structure.update_dependency_headers(content, seed_spec)
                if content != latest.content:
                    message = f"Update dependencies: {seed_message}"
                    _log(release, 'info', 'Updated the dependency headers from the fresh spec')
                else:
                    _log(release, 'info', 'The dependency headers already match the fresh spec')
            content = set_spec_version(content, version, changelog_note, python_version=py_version)
            content = spec_templates.apply_managed_blocks(content, release)
            if content != latest.content:
                latest = SpecFileRevision.objects.create(
                    package=package, content=content, commit_message=message,
                )

        spec_name = spec_tag(latest.content, 'Name') or release.name
        if '%' in spec_name:
            spec_name = release.name

        sources_dir = Path(settings.REQPM['BUILD_DIR']) / 'sources' / package.name
        if sources_dir.exists():
            shutil.rmtree(sources_dir)
        sources_dir.mkdir(parents=True)
        prefix = f"{spec_name}-{version}"
        tarball = sources_dir / f"{prefix}.tar.gz"
        _git(['archive', '--format=tar.gz', f'--prefix={prefix}/', '-o', str(tarball), commit], cwd=mirror)
        for extra in extra_files:
            shutil.copy2(extra, sources_dir / extra.name)
        if snapshot and snapshot['prepare']:
            # Run by the build task, which has Mock.
            (sources_dir / PREPARE_FILE).write_text(json.dumps({
                **snapshot['prepare'],
                'environment': {
                    'REQPM_VERSION': version,
                    **{f'REQPM_PARAM_{name.upper()}': value
                       for name, value in snapshot['parameters'].items()},
                },
            }))

    package.version = version
    package.status = package.Status.READY
    package.sources_fetched_at = timezone.now()
    package.save(update_fields=['version', 'status', 'sources_fetched_at', 'updated_at'])
    _log(release, 'info', f"Prepared {tarball.name} from commit {commit[:12]}"
         + (f" with {len(extra_files)} extra source file(s)" if extra_files else ''))
    return latest, commit


def run_release_prepare(package, spec_revision, sources_dir: Path, builder, target: str):
    """
    Run the template's prepare script, if one is pending for these sources.

    Returns the spec revision to build, updated with the script's macros.
    """
    from backend.apps.packages.models import SpecFileRevision
    from backend.apps.packages.tasks import log_package

    prepare_file = sources_dir / PREPARE_FILE
    if not prepare_file.is_file():
        return spec_revision
    prepare = json.loads(prepare_file.read_text())
    output = sources_dir / '.reqpm-output'
    shutil.rmtree(output, ignore_errors=True)
    log_package(package.id, 'info', 'Running the release template prepare script (with network access)')
    archive = sources_dir / 'release-resources.tar.gz'
    success, log = builder.prepare(
        script=prepare['script'], target=target, packages=prepare['packages'],
        environment=prepare['environment'],
        resources_archive=str(archive) if archive.is_file() else None,
        output_dir=str(output), package_id=package.id,
    )
    if log:
        log_package(package.id, 'info' if success else 'error', log[-20000:])
    if not success:
        shutil.rmtree(output, ignore_errors=True)
        raise ReleaseError(f"Prepare script failed: {(log.splitlines() or ['no output'])[-1][-500:]}")

    macros, details = {}, {}
    for path in sorted(output.iterdir()):
        if path.is_symlink() or not path.is_file() or path.name.startswith('.'):
            raise ReleaseError(f'Prepare output "{path.name}" must be a regular, visible file.')
        if path.name == 'reqpm-macros':
            for line in path.read_text().splitlines():
                if line.strip():
                    name, _, value = line.strip().partition(' ')
                    if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', name) or not value.strip():
                        raise ReleaseError(f'Invalid reqpm-macros line: {line}')
                    macros[name] = value.strip()
        elif path.name == 'reqpm-info':
            for line in path.read_text().splitlines():
                label, separator, value = line.partition(':')
                if separator and label.strip():
                    details[label.strip()] = value.strip()
        elif path.suffix == '.spec' or (sources_dir / path.name).exists():
            raise ReleaseError(f'Prepare output "{path.name}" would overwrite an existing source.')
        else:
            path.replace(sources_dir / path.name)
    shutil.rmtree(output)

    if macros:
        try:
            content = spec_templates.apply_macros(spec_revision.content, macros)
        except ValueError as exc:
            raise ReleaseError(str(exc)) from exc
        if content != spec_revision.content:
            spec_revision = SpecFileRevision.objects.create(
                package=package, content=content,
                commit_message='Update macros from the template prepare script',
            )
    release = getattr(package, 'owning_release', None)
    build = release.latest_build if release else None
    if build:
        build.details = details
        build.spec_revision = spec_revision
        build.save(update_fields=['details', 'spec_revision'])
    prepare_file.unlink()
    return spec_revision


# ---------------------------------------------------------------------------
# Status bookkeeping
# ---------------------------------------------------------------------------

def _set_release_status(release, status: str, message: str = '') -> None:
    release.status = status
    release.status_message = message
    release.save(update_fields=['status', 'status_message', 'updated_at'])


def sync_release_status(release) -> None:
    """Mirror the backing package's build outcome onto the release (failure path)."""
    from backend.apps.releases.models import Release, ReleaseBuild

    build = release.latest_build
    pkg = release.package
    if not build or not pkg or build.status not in (ReleaseBuild.Status.BUILDING,):
        return
    if pkg.build_status in ('failed', 'missing_packages', 'dep_build_pending'):
        message = pkg.build_error_message or f"Build {pkg.build_status.replace('_', ' ')}"
        build.status = ReleaseBuild.Status.FAILED
        build.status_message = message
        build.finished_at = pkg.build_completed_at or timezone.now()
        build.save(update_fields=['status', 'status_message', 'finished_at'])
        _set_release_status(release, Release.Status.FAILED, message)
    elif pkg.build_status in ('pending', 'building', 'fixing', 'waiting_for_deps') and release.status != Release.Status.BUILDING:
        # An AI/rule fix restarted the build after a failure.
        if build.status != ReleaseBuild.Status.BUILDING:
            build.status = ReleaseBuild.Status.BUILDING
            build.save(update_fields=['status'])
        _set_release_status(release, Release.Status.BUILDING, '')


# ---------------------------------------------------------------------------
# Tasks
# ---------------------------------------------------------------------------

@shared_task
def start_release_build_task(release_id: int, reseed: bool = False, changelog_note: str = '',
                             build_target: str = 'auto'):
    """Prepare sources for the release and hand the backing package to the build pipeline."""
    from backend.apps.releases.models import Release, ReleaseBuild
    from backend.apps.packages.tasks import build_single_package_task

    release = Release.objects.select_related('project', 'package').get(id=release_id)
    # Only one build of a release runs at a time; close out any unfinished earlier attempts.
    ReleaseBuild.objects.filter(
        release=release, status__in=(ReleaseBuild.Status.PREPARING, ReleaseBuild.Status.BUILDING),
    ).update(status=ReleaseBuild.Status.CANCELLED, status_message='Superseded by a newer build',
             finished_at=timezone.now())
    build = ReleaseBuild.objects.create(
        release=release, version=release.version, git_ref=release.effective_git_ref,
        rhel_version=str(release.project.rhel_version), status=ReleaseBuild.Status.PREPARING,
        started_at=timezone.now(),
    )
    _set_release_status(release, Release.Status.PREPARING, '')
    try:
        revision, commit = prepare_release_sources(release, reseed=reseed, changelog_note=changelog_note or None,
                                                   build=build)
    except Exception as exc:
        message = str(exc)
        logger.exception(f"Preparing release {release.name} failed")
        build.status = ReleaseBuild.Status.FAILED
        build.status_message = message
        build.finished_at = timezone.now()
        build.save()
        _set_release_status(release, Release.Status.FAILED, message)
        _log(release, 'error', f"Source preparation failed: {message}")
        _notify(release)
        return None

    build.git_commit = commit
    build.version = release.package.version
    build.spec_revision = revision
    build.status = ReleaseBuild.Status.BUILDING
    build.save(update_fields=['git_commit', 'version', 'spec_revision', 'status'])
    _set_release_status(release, Release.Status.BUILDING, '')

    pkg = release.package
    # Drop outputs of earlier attempts so stale RPMs (e.g. from another spec
    # template) are not picked up into the new release repository.
    from backend.apps.packages.artifact_cleanup import wipe_package_build_artifacts_for_rebuild
    try:
        wipe_package_build_artifacts_for_rebuild(pkg, reason='release-build', keep_builds=True)
    except Exception:
        logger.warning(f"Could not clean previous build artifacts of release {release.name}", exc_info=True)
    pkg.build_status = 'pending'
    pkg.build_target = build_target
    pkg.save(update_fields=['build_status', 'build_target', 'updated_at'])
    _notify(release)
    build_single_package_task.delay(pkg.id)
    return build.id


@shared_task
def prepare_release_sources_task(release_id: int | None = None, package_id: int | None = None,
                                 auto_build: bool = False):
    """Source fetch entry point (also used when the package pipeline asks to fetch)."""
    from backend.apps.releases.models import Release

    qs = Release.objects.select_related('project', 'package')
    release = qs.filter(id=release_id).first() if release_id else qs.filter(package_id=package_id).first()
    if release is None:
        logger.warning(f"No release found for release_id={release_id} package_id={package_id}")
        return
    if auto_build:
        return start_release_build_task(release.id)
    try:
        prepare_release_sources(release)
    except Exception as exc:
        _log(release, 'error', f"Source preparation failed: {exc}")
        _set_release_status(release, Release.Status.FAILED, str(exc))


@shared_task
def update_release_spec_task(release_id: int, fresh: bool = False, status: str = '', status_message: str = ''):
    """
    Load a fresh spec, or only its dependency headers, without building.

    ``status`` and ``status_message`` are the release's state to return to.
    """
    from backend.apps.releases.models import Release

    release = Release.objects.select_related('project', 'package').get(id=release_id)
    try:
        prepare_release_sources(release, reseed=fresh, update_dependencies=not fresh)
    except Exception as exc:
        logger.exception(f"Updating the spec of release {release.name} failed")
        status_message = f"Spec update failed: {exc}"
        _log(release, 'error', status_message)
    _set_release_status(release, status or Release.Status.DRAFT, status_message)
    _notify(release)


def on_release_package_built(package_id: int, rpm_paths: list[str], srpm_path: str | None, rhel_version) -> None:
    """Called by the build pipeline after the backing package built successfully."""
    from backend.apps.releases.models import Release, ReleaseBuild
    from backend.apps.packages.models import SpecFileRevision

    release = Release.objects.select_related('project', 'package').filter(package_id=package_id).first()
    if release is None:
        return
    build = release.latest_build
    if build is None or build.status in (ReleaseBuild.Status.COMPLETED, ReleaseBuild.Status.CANCELLED):
        build = ReleaseBuild.objects.create(
            release=release, version=release.package.version or release.version,
            git_ref=release.effective_git_ref,
            rhel_version=str(rhel_version), started_at=release.package.build_started_at,
        )
    build.rhel_version = str(rhel_version)
    build.spec_revision = SpecFileRevision.objects.filter(package_id=package_id).order_by('-created_at').first()
    build.rpm_files = [str(p) for p in rpm_paths]
    build.srpm_file = srpm_path or ''
    build.save()

    try:
        assemble_release_repo(release, build)
    except Exception as exc:
        build.status = ReleaseBuild.Status.FAILED
        build.status_message = f"Repository assembly failed: {exc}"
        build.finished_at = timezone.now()
        build.save()
        _set_release_status(release, Release.Status.FAILED, build.status_message)
        raise

    build.status = ReleaseBuild.Status.COMPLETED
    build.status_message = ''
    build.finished_at = timezone.now()
    build.save()
    message = repository_status_message(build)
    _set_release_status(release, Release.Status.COMPLETED, message)
    _log(release, 'info', message)


def refresh_release_repositories(package) -> None:
    """Add a newly built project package to the release repositories that lack it."""
    from backend.apps.releases.models import Release, ReleaseBuild

    name = spec_templates.python_dist_name(package.python_name or package.name)
    releases = Release.objects.select_related('project', 'package').filter(project_id=package.project_id)
    for release in releases:
        build = release.latest_build
        if build is None or build.status != ReleaseBuild.Status.COMPLETED:
            continue
        unmet = {spec_templates.python_dist_name(match.group(1))
                 for req in build.unmet_requires if (match := _PYDIST_RE.match(req))}
        if name not in unmet:
            continue
        assemble_release_repo(release, build)
        _log(release, 'info', f"Added {package.name} to the release repository: "
                              f"{repository_status_message(build)}")
        _notify(release)


# ---------------------------------------------------------------------------
# Repository assembly
# ---------------------------------------------------------------------------

def repository_status_message(build) -> str:
    message = f"Repository ready with {build.repo_package_count} package(s)"
    if build.unmet_requires:
        message += f"; {len(build.unmet_requires)} unmet Python requirement(s)"
    return message

def _link_or_copy(src: Path, dest: Path) -> None:
    if dest.exists():
        dest.unlink()
    try:
        os.link(src, dest)
    except OSError:
        shutil.copy2(src, dest)


def collect_project_rpms(project_id: int, rhel_version) -> list[Path]:
    """Binary RPMs (no debug, no source) of every completed package in the project.

    The project local repo (``projects/<id>/el<N>``) is the canonical location —
    it is what release builds resolve against — while ``Package.rpm_path`` often
    points at per-build scratch dirs that get cleaned up.
    """
    from backend.apps.packages.models import Package

    el_re = re.compile(rf'\.el{int(rhel_version)}[._]') if rhel_version else None
    found: dict[str, Path] = {}

    def _add_from(directory: Path) -> None:
        for rpm in directory.glob('*.rpm'):
            if rpm.name.endswith('.src.rpm') or _DEBUG_RPM_RE.search(rpm.name):
                continue
            if el_re and not el_re.search(rpm.name):
                continue
            found.setdefault(rpm.name, rpm)

    from backend.apps.packages.artifact_paths import project_repository_root
    project_root = project_repository_root(project_id)
    local_repo = project_root / (f'el{int(rhel_version)}' if rhel_version else 'common')
    if local_repo.is_dir():
        _add_from(local_repo)

    qs = (Package.objects.filter(project_id=project_id, build_status='completed')
          .exclude_releases().exclude(rpm_path__isnull=True).exclude(rpm_path=''))
    for pkg in qs.only('rpm_path'):
        main = Path(pkg.rpm_path)
        if main.exists():
            _add_from(main.parent)
    return sorted(found.values(), key=lambda p: p.name)


def _rpm_query(paths: list[Path], query: str) -> set[str]:
    out: set[str] = set()
    for i in range(0, len(paths), 200):
        chunk = [str(p) for p in paths[i:i + 200]]
        result = subprocess.run(['rpm', '-qp', '--nosignature', '--nodigest', query, *chunk],
                                capture_output=True, text=True, timeout=300)
        out.update(line.strip() for line in result.stdout.splitlines() if line.strip())
    return out


_PYDIST_RE = re.compile(r'^python3(?:\.\d+)?dist\(([^)]+)\)')


def find_unmet_python_requires(release_rpms: list[Path], all_rpms: list[Path],
                               distribution: frozenset[str] = frozenset()) -> list[str]:
    """
    Python requirements of the release RPMs that no RPM in the repository provides.

    ``distribution`` names the packages that distribution RPMs provide instead.
    """
    if not release_rpms:
        return []
    try:
        requires = _rpm_query(release_rpms, '--requires')
        provides = _rpm_query(all_rpms, '--provides')
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning(f"Could not check release requirements: {exc}")
        return []
    provided = {m.group(1).lower() for p in provides if (m := _PYDIST_RE.match(p))} | distribution
    unmet = set()
    for req in requires:
        m = _PYDIST_RE.match(req)
        if m and m.group(1).lower() not in provided:
            unmet.add(req.split()[0])
    return sorted(unmet)


def release_repo_dir(release, version: str, rhel_version) -> Path:
    from backend.apps.packages.artifact_paths import release_repository_root
    return release_repository_root(release.id) / version / f'el{rhel_version}'


def assemble_release_repo(release, build) -> Path:
    """Create <BUILD_DIR>/releases/<id>/repo/<version>/el<N>/ with createrepo_c metadata."""
    from backend.apps.repositories.models import Repository

    repo_dir = release_repo_dir(release, build.version, build.rhel_version)
    # Assembled beside the repository and then swapped in: a repository in use
    # stays complete, and a failed assembly leaves the previous one in place.
    staging = repo_dir.with_name(f'.{repo_dir.name}.new')
    previous = repo_dir.with_name(f'.{repo_dir.name}.old')
    shutil.rmtree(staging, ignore_errors=True)
    (staging / 'Packages').mkdir(parents=True)

    release_rpms: list[Path] = []
    for path in build.rpm_files:
        src = Path(path)
        if src.exists():
            dest = staging / 'Packages' / src.name
            _link_or_copy(src, dest)
            release_rpms.append(dest)
    if not release_rpms:
        raise ReleaseError("The release build produced no RPMs")
    if build.srpm_file and Path(build.srpm_file).exists():
        (staging / 'SRPMS').mkdir(exist_ok=True)
        _link_or_copy(Path(build.srpm_file), staging / 'SRPMS' / Path(build.srpm_file).name)

    # The earlier builds kept for this version only exist in the repository itself.
    from backend.apps.packages.build_retention import retained_files
    earlier_rpms = []
    for name in sorted(retained_files(release.package) if release.package else ()):
        src, dest = repo_dir / 'Packages' / name, staging / 'Packages' / name
        if src.is_file() and not dest.exists():
            _link_or_copy(src, dest)
            earlier_rpms.append(dest)

    dep_rpms = []
    for src in collect_project_rpms(release.project_id, build.rhel_version):
        dest = staging / 'Packages' / src.name
        if not dest.exists():
            _link_or_copy(src, dest)
            dep_rpms.append(dest)

    result = subprocess.run(['createrepo_c', str(staging)], capture_output=True, text=True, timeout=600)
    if result.returncode != 0:
        raise ReleaseError(f"createrepo_c failed: {result.stderr.strip()[-1000:]}")
    unmet = find_unmet_python_requires(
        release_rpms, release_rpms + earlier_rpms + dep_rpms,
        frozenset(spec_templates.project_python_names(release, 'not_required')),
    )

    shutil.rmtree(previous, ignore_errors=True)
    if repo_dir.exists():
        repo_dir.rename(previous)
    staging.rename(repo_dir)
    shutil.rmtree(previous, ignore_errors=True)

    build.repo_path = str(repo_dir)
    build.repo_package_count = len(release_rpms) + len(earlier_rpms) + len(dep_rpms)
    build.unmet_requires = unmet
    build.save(update_fields=['repo_path', 'repo_package_count', 'unmet_requires'])

    from backend.apps.packages.artifact_paths import release_repository_root
    latest_link = release_repository_root(release.id) / 'latest'
    try:
        if latest_link.is_symlink() or latest_link.exists():
            latest_link.unlink()
        latest_link.symlink_to(build.version, target_is_directory=True)
    except OSError:
        logger.debug("Could not update latest symlink", exc_info=True)

    with transaction.atomic():
        repo, _ = Repository.objects.update_or_create(
            project=release.project,
            name=f"release-{release.name}",
            rhel_version=str(build.rhel_version),
            architecture='x86_64',
            defaults={
                'description': f"{release.name} {build.version} release repository",
                'repo_path': str(repo_dir),
                'baseurl': f"file://{repo_dir}",
                'gpgcheck': False,
                'status': Repository.Status.ACTIVE,
                'status_message': '',
                'package_count': build.repo_package_count,
                'last_updated': timezone.now(),
            },
        )
    from backend.apps.releases.models import Release, ReleaseBuild
    latest = release.latest_build
    if build.status == ReleaseBuild.Status.COMPLETED and latest and latest.pk == build.pk:
        _set_release_status(release, Release.Status.COMPLETED, repository_status_message(build))
    logger.info(f"Assembled release repo {repo_dir} ({build.repo_package_count} RPMs, repository {repo.id})")
    return repo_dir
