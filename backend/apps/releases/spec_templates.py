"""
ReqPM-managed parts of release specs.

These are refreshed every time release sources are prepared, so the rest of the
spec (including manual and AI fixes) is preserved:

* ``# ReqPM:project-requires-begin`` / ``-end``: ``Requires`` on every package
  of the dependency project, built or provided by the distribution.
* ``# ReqPM:project-buildrequires-begin`` / ``-end``: the same as
  ``BuildRequires``.
* ``%global with_ui 0|1``: follows the release's network setting.
* ``%global <name>``: updated from the template's prepare step (``reqpm-macros``).
"""
from __future__ import annotations

import re

_BLOCK_RE = r'(^# ReqPM:{kind}-begin[^\n]*\n)(.*?)(^# ReqPM:{kind}-end[^\n]*$)'
_WITH_UI_RE = re.compile(r'^(%global\s+with_ui\s+)\S+', re.MULTILINE)


def python_dist_name(name: str) -> str:
    """Normalized name as used in ``python3dist(...)`` provides."""
    return re.sub(r'[-_.]+', '-', name or '').lower()


def project_python_names(release, *statuses: str) -> set[str]:
    """Normalized names of the dependency project's packages with one of ``statuses``."""
    from backend.apps.packages.models import Package

    rows = (Package.objects.filter(project_id=release.project_id, build_status__in=statuses)
            .exclude(package_type=Package.PackageType.RELEASE)
            .values_list('python_name', 'name'))
    names = {python_dist_name(python_name or name) for python_name, name in rows}
    names.discard('')
    return names


def project_python_requires(release) -> list[str]:
    """``python3dist(...)`` names of the dependency project's usable packages."""
    # not_required: a distribution RPM provides the package instead of a build.
    return sorted(project_python_names(release, 'completed', 'not_required'))


def _render_block(tag: str, names: list[str]) -> str:
    return ''.join(f"{tag + ':':<16}python3dist({n})\n" for n in names)


def apply_managed_blocks(spec: str, release) -> str:
    """Refresh the ReqPM-managed parts of ``spec`` for ``release``."""
    names = None
    for kind, tag in (('project-requires', 'Requires'), ('project-buildrequires', 'BuildRequires')):
        pattern = re.compile(_BLOCK_RE.format(kind=kind), re.MULTILINE | re.DOTALL)
        if not pattern.search(spec):
            continue
        if names is None:
            names = project_python_requires(release)
        body = _render_block(tag, names)
        spec = pattern.sub(lambda m: m.group(1) + body + m.group(3), spec)
    return _WITH_UI_RE.sub(lambda m: m.group(1) + ('1' if release.enable_network else '0'), spec, count=1)


def apply_macros(spec: str, macros: dict[str, str]) -> str:
    """Set existing ``%global`` definitions to new values."""
    for name, value in macros.items():
        spec, count = re.subn(rf'(?m)^(%global[ \t]+{re.escape(name)}[ \t]+)\S[^\n]*$',
                              lambda match: match.group(1) + value, spec)
        if count != 1:
            raise ValueError(f'The spec needs exactly one "%global {name}" line (found {count}).')
    return spec
