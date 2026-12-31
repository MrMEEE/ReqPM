"""Read Python RPM capabilities from an isolated Mock repository query."""

import fcntl
import hashlib
import json
import logging
import re
import subprocess
import tempfile
from pathlib import Path

from django.conf import settings
from django.core.cache import cache
from packaging.requirements import InvalidRequirement, Requirement
from packaging.specifiers import SpecifierSet
from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version

from backend.plugins.builders.mock import MockBuilder, mock_target
from backend.plugins.builders.repositories import (
    external_repository_config, parse_external_repositories, write_mock_wrapper,
)

class DistributionQueryError(Exception):
    pass


logger = logging.getLogger(__name__)


_OUTPUT_LINE = re.compile(r'^DEBUG util\.py:\d+:\s{2}(.*)$')
_CAPABILITY = re.compile(
    r'^python(?P<python>3(?:\.\d+)?)dist\((?P<name>[A-Za-z0-9._-]+)'
    r'(?:\[(?P<extras>[A-Za-z0-9._,-]+)\])?\)\s*=\s*(?P<version>\S+)$',
    re.IGNORECASE,
)
_RPM_REQUIREMENT_NAME = re.compile(r'python\d+(?:\.\d+)?dist\(([^)]+)\)')


def rpm_requirement_names(requirements):
    return {
        canonicalize_name(match.split('[', 1)[0])
        for requirement in requirements
        for match in _RPM_REQUIREMENT_NAME.findall(requirement)
    }


def distribution_consumer_inputs(project_id, *, include_logs=False):
    """Fetch the latest local consumer evidence once per project."""
    from django.db.models import OuterRef, Subquery
    from django.db.models.functions import MD5
    from backend.apps.packages.models import Package, SpecFileRevision

    latest = SpecFileRevision.objects.filter(package_id=OuterRef('pk')).order_by('-created_at', '-id')
    fields = ['id', 'name', 'analyzed_errors', 'latest_spec', 'build_log_hash']
    if include_logs:
        fields.append('build_log')
    consumers = {}
    for row in Package.objects.filter(project_id=project_id).annotate(
        latest_spec=Subquery(latest.values('content')[:1]), build_log_hash=MD5('build_log'),
    ).values(*fields):
        if include_logs:
            requirements = {}
            for line in (row.pop('build_log') or '').splitlines():
                match = re.search(r'\bHandling\s+(.+?)\s+from build-system\.requires\s*$', line)
                if not match:
                    continue
                raw = match.group(1).strip()
                try:
                    name = Requirement(raw).name
                except InvalidRequirement:
                    name = re.split(r'[\s\[<>=!~;(@]', raw, 1)[0]
                requirements.setdefault(canonicalize_name(name), set()).add(raw)
            row['build_requirements'] = requirements
        consumers[row['id']] = row
    return consumers


def local_consumer_evidence(package, links, selections, inputs):
    from backend.apps.packages.version_relax import (
        add_ignore_version_requirement, ignored_version_requirements,
    )

    name = canonicalize_name(package.python_name or package.name)
    linked = {pk for pk, _ in links if pk not in selections}
    specs = []
    errors = []
    build_requirements = []
    for pk, consumer in inputs.items():
        if pk == package.pk or pk in selections:
            continue
        spec = consumer['latest_spec'] or ''
        if pk in linked:
            specs.append((pk, consumer['name'], spec, consumer['build_log_hash']))
        relevant = [
            item for error in consumer['analyzed_errors'] or []
            if error.get('category') in ('Missing Dependencies', 'Missing Packages')
            for item in error.get('items') or []
            if name in rpm_requirement_names([item])
        ]
        recorded = consumer.get('build_requirements', {}).get(name, set()) if pk in linked else set()
        if not relevant and not recorded:
            continue
        try:
            ignored = name in {
                canonicalize_name(item) for item in ignored_version_requirements(spec)
            } and not add_ignore_version_requirement(spec, name)[1]
        except ValueError:
            ignored = False
        if not ignored:
            if relevant:
                errors.append({
                    'id': pk, 'name': consumer['name'], 'evr': '', 'requires': sorted(set(relevant)),
                })
            if recorded:
                build_requirements.append((pk, consumer['name'], sorted(set(recorded))))
    return sorted(specs), sorted(errors, key=lambda consumer: consumer['id']), sorted(build_requirements)


def apply_local_consumer_evidence(providers, package, specs, errors, build_requirements):
    from backend.apps.packages.version_relax import distribution_spec_version_mismatches

    name = package.python_name or package.name
    if errors and providers:
        from backend.apps.packages.rpm_dependency_metadata import inspect_rpm_candidates
        try:
            inspected = inspect_rpm_candidates([dict(provider) for provider in providers], errors, name)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            raise DistributionQueryError(f'Cannot evaluate recorded build requirements: {exc}') from exc
        results = {
            (item['name'], item['arch'], item['evr'], item['repository'], item['version']): item
            for item in inspected
        }
        for provider in providers:
            result = results[(
                provider['name'], provider['arch'], provider['evr'],
                provider['repository'], provider['version'],
            )]
            if result['rpm_compatible'] is not True:
                provider['compatible'] = (
                    False if result['rpm_compatible'] is False else
                    (None if provider['compatible'] is True else provider['compatible'])
                )
                provider['can_force_version'] = False
                provider['compatibility_reasons'].extend(result['rpm_compatibility_reasons'])
    for provider in providers:
        force_allowed = provider['compatible'] is True or provider['can_force_version']
        for _pk, consumer_name, requirements in build_requirements:
            for raw in requirements:
                try:
                    requirement = Requirement(raw)
                    if requirement.url or requirement.marker:
                        raise ValueError('URL or environment marker')
                    satisfied = (
                        Version(provider['version']) in requirement.specifier
                        and {canonicalize_name(extra) for extra in requirement.extras}.issubset(
                            {canonicalize_name(extra) for extra in provider['extras']}
                        )
                    )
                except (InvalidRequirement, ValueError):
                    if provider['compatible'] is True:
                        provider['compatible'] = None
                    provider['compatibility_reasons'].append(
                        f'Cannot verify {consumer_name} build-system requirement: {raw}.'
                    )
                else:
                    if satisfied:
                        continue
                    provider['compatible'] = False
                    provider['compatibility_reasons'].append(
                        f"{consumer_name} build-system requires {raw}; candidate version is {provider['version']}."
                    )
                provider['can_force_version'] = False
                force_allowed = False
        for _pk, consumer_name, spec, _log_hash in specs:
            try:
                mismatch = distribution_spec_version_mismatches(spec, name, provider['version'])
            except ValueError as exc:
                if provider['compatible'] is True:
                    provider['compatible'] = None
                provider['can_force_version'] = False
                force_allowed = False
                provider['compatibility_reasons'].append(f'Cannot verify {consumer_name} spec: {exc}')
            else:
                if mismatch:
                    provider['compatible'] = False
                    provider['compatibility_reasons'].append(
                        f"{consumer_name} spec has a version requirement incompatible with {provider['version']}."
                    )
                    # Preserve any existing prohibition on force, but allow a
                    # compatible candidate to be explicitly overridden.
                    if provider.get('rpm_compatible', True) is True:
                        provider['can_force_version'] = force_allowed
    priority = {True: 2, None: 1, False: 0}
    providers.sort(key=lambda result: (priority[result['compatible']], Version(result['version'])), reverse=True)
    return providers


def effective_incoming(package, incoming, selections):
    """Replace selected consumers' source edges with their RPM requirements."""
    links = [(pk, raw) for pk, raw in incoming if pk not in selections
             or 'requires' not in selections[pk].get('provider', {})]
    name = canonicalize_name(package.python_name or package.name)
    for pk, selection in selections.items():
        if pk == package.pk:
            continue
        requirements = selection.get('provider', {}).get('requires', [])
        relevant = [raw for raw in requirements if name in rpm_requirement_names([raw])]
        if relevant:
            links.append((pk, '\n'.join(relevant)))
    return links


def effective_direct_requirements(package):
    """A selected distribution RPM overrides source pins, not extras or identity."""
    requirements = list(package.direct_requirements or [])
    if not package.distribution_selection:
        return requirements
    effective = []
    for raw in requirements:
        try:
            requirement = Requirement(raw)
        except InvalidRequirement:
            effective.append(raw)
            continue
        requirement.specifier = SpecifierSet()
        effective.append(str(requirement))
    return effective


def effective_distribution_requirements(package, links, selections, consumers):
    """Apply validated, consumer-specific distribution overrides to source edges."""
    from backend.apps.packages.version_relax import validate_distribution_version_override

    selection = package.distribution_selection
    overrides = selection.get('overrides', {}) if selection.get('forced') else {}
    name = package.python_name or package.name
    requirements = []
    for dependent_id, raw in links:
        if dependent_id in selections:
            continue
        # An existing dependency edge with no version constraint is unversioned.
        if not (raw or '').strip():
            raw = name
        record = overrides.get(str(dependent_id))
        consumer = consumers.get(dependent_id)
        if record and consumer:
            latest = consumer.spec_revisions.order_by('-created_at', '-id').first()
            try:
                if not latest or record.get('provider_id') != package.pk:
                    raise ValueError('Override or dependent spec is missing')
                validate_distribution_version_override(latest.content, name, record)
                text = (raw or '').strip()
                if text and text[0] in '<>=!~(':
                    text = f'{name}{text}'
                requirement = Requirement(text)
                if canonicalize_name(requirement.name) != canonicalize_name(name):
                    raise ValueError('Override requirement refers to a different package')
                requirement.specifier = SpecifierSet()
                raw = str(requirement)
            except (InvalidRequirement, KeyError, TypeError, ValueError) as exc:
                logger.warning(
                    'Cannot apply distribution override for package %s and dependent %s: %s',
                    package.pk, dependent_id, exc,
                )
        requirements.append(raw)
    return requirements


def parse_mock_repoquery(log):
    """Return providers keyed by normalized Python distribution name."""
    records = {}
    current = None
    current_entries = []
    reading_requires = False
    header_count = 0
    for line in log.splitlines():
        match = _OUTPUT_LINE.match(line)
        if not match:
            current = None
            continue
        value = match.group(1).strip()
        if value.startswith('REQPM|'):
            parts = value.split('|', 5)
            if len(parts) != 6 or not all(parts[1:5]):
                raise DistributionQueryError('Malformed package record in Mock output')
            header_count += 1
            current = {
                'name': parts[1], 'arch': parts[2], 'evr': parts[3],
                'repository': parts[4],
            }
            current_entries = []
            reading_requires = False
            value = parts[5]
        elif value.startswith('REQPM-REQUIRES|') and current:
            reading_requires = True
            current['requires'] = []
            # Capabilities already recorded share these metadata lists.
            for entry in current_entries:
                entry['requires'] = current['requires']
            value = value.partition('|')[2]
        elif value == 'REQPM-END':
            current = None
            reading_requires = False
            continue
        if current and reading_requires:
            if value and value != '(none)':
                current['requires'].append(value)
            continue
        if current:
            current.setdefault('provides', []).append(value)
        capability = _CAPABILITY.fullmatch(value) if current else None
        if not capability:
            continue
        try:
            Version(capability['version'])
        except InvalidVersion:
            continue
        name = canonicalize_name(capability['name'])
        provider = {
            **current,
            'python': capability['python'],
            'version': capability['version'],
            'extras': sorted(canonicalize_name(extra) for extra in (
                capability['extras'].split(',') if capability['extras'] else []
            )),
        }
        if provider not in records.setdefault(name, []):
            records[name].append(provider)
            current_entries.append(provider)
    if not header_count or not records:
        raise DistributionQueryError('Mock returned no recognizable Python RPM capabilities')
    return records


def evaluate_providers(providers, *, package_name, python_version, requirements, extras=(), git=False,
                       missing_direct=False, rpm_consumers=(), selected=None):
    """Assess explicit requirements conservatively against versioned RPM provides."""
    constraints = []
    wanted_extras = {canonicalize_name(extra) for extra in extras}
    unknown_reasons = []
    force_blocked = git
    if git:
        unknown_reasons.append('The package uses a Git source, so its identity cannot be verified.')
    if not requirements and not missing_direct and not rpm_consumers:
        unknown_reasons.append('No requirements are recorded for this package.')
    direct_reason = 'The direct project requirement is not recorded; its version and extras are unknown.'
    expected_name = canonicalize_name(package_name)
    for raw in requirements:
        raw = (raw or '').strip()
        if raw and raw[0] in '<>=!~(':
            raw = f'{package_name}{raw}'
        try:
            requirement = Requirement(raw)
        except InvalidRequirement:
            unknown_reasons.append(f'Cannot interpret recorded requirement: {raw or "(empty)"}.')
            force_blocked = True
            continue
        if canonicalize_name(requirement.name) != expected_name:
            unknown_reasons.append(f'Recorded requirement refers to a different package: {raw}.')
            force_blocked = True
            continue
        if requirement.url or requirement.marker:
            unknown_reasons.append(f'Cannot verify URL or environment marker in requirement: {raw}.')
            force_blocked |= bool(requirement.url)
            continue
        wanted_extras.update(canonicalize_name(extra) for extra in requirement.extras)
        constraints.append((raw, requirement.specifier))
    python = '3' if not python_version or python_version == 'default' else python_version
    grouped = {}
    for provider in providers:
        if provider['python'] != python or provider['arch'] not in ('x86_64', 'noarch'):
            continue
        key = (provider['name'], provider['arch'], provider['evr'], provider['repository'], provider['version'])
        group = grouped.setdefault(key, {'base': False, 'extras': set(), 'metadata': provider})
        group['base'] |= not provider['extras']
        group['extras'].update(provider['extras'])
    results = []
    for (name, arch, evr, repository, version), group in grouped.items():
        if not group['base']:
            continue
        available_extras = group['extras']
        mismatches = [raw for raw, constraint in constraints if Version(version) not in constraint]
        version_matches = not mismatches
        extras_match = wanted_extras.issubset(available_extras)
        reasons = [f'Version {version} does not satisfy {raw}.' for raw in mismatches]
        missing_extras = sorted(wanted_extras - available_extras)
        if missing_extras:
            reasons.append(f'Missing RPM extras: {", ".join(missing_extras)}.')
        reasons.extend(unknown_reasons)
        if missing_direct:
            reasons.append(direct_reason)
        compatible = version_matches
        if not extras_match:
            compatible = False
        elif compatible and (unknown_reasons or missing_direct):
            compatible = None
        results.append({
            'name': name, 'arch': arch, 'evr': evr, 'repository': repository,
            'version': version, 'python': python, 'extras': sorted(available_extras),
            'compatible': compatible,
            # Keep the existing API field for workers already handling builds.
            'can_force_version': not force_blocked and compatible is not True,
            'compatibility_reasons': reasons,
            'missing_direct_requirement': missing_direct,
            **{key: group['metadata'][key] for key in ('requires', 'provides')
               if key in group['metadata']},
        })
    if results and (rpm_consumers or selected):
        from backend.apps.packages.rpm_dependency_metadata import inspect_rpm_candidates
        try:
            results = inspect_rpm_candidates(results, list(rpm_consumers), package_name, selected)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            raise DistributionQueryError(f'Cannot evaluate RPM dependencies: {exc}') from exc
        for result in results:
            if result['rpm_compatible'] is not True:
                result['compatible'] = False if result['rpm_compatible'] is False else None
                result['can_force_version'] = False
                result['compatibility_reasons'].extend(result['rpm_compatibility_reasons'])
    priority = {True: 2, None: 1, False: 0}
    results.sort(key=lambda result: (priority[result['compatible']], Version(result['version'])), reverse=True)
    return results


def availability_input_hash(package, incoming, selections=None, *, legacy=False, include_consumer_inputs=True):
    """Detect changes to every recorded input used by compatibility checks."""
    project = package.project
    if selections is None:
        selections = getattr(package, '_distribution_selections', None)
    if selections is None:
        selections = dict(package.project.packages.exclude(distribution_selection={}).values_list(
            'pk', 'distribution_selection',
        ))
    incoming = effective_incoming(package, incoming, selections)
    data = {
        'name': package.name, 'python_name': package.python_name,
        'version': package.version, 'git_requirement': package.git_requirement,
        'git_commit': package.git_commit, 'direct': package.is_direct_dependency,
        'direct_requirements': sorted(
            (package.direct_requirements or []) if legacy else effective_direct_requirements(package),
        ),
        'incoming': sorted(incoming),
        'requested_extras': sorted(package.requested_extras or []),
        'enabled_extras': sorted(extra.name for extra in package.extras.all() if extra.enabled),
        'rpm_metadata_schema': 2,
        'selected_consumers': {
            str(pk): selections[pk].get('provider') for pk, _ in incoming if pk in selections
        },
        'rhel_version': project.rhel_version, 'python_version': project.python_version,
        'build_repositories': project.build_repositories, 'enable_epel': project.enable_epel,
    }
    if not legacy:
        data['direct_requirement_policy'] = 1
        if include_consumer_inputs:
            inputs = getattr(package, '_distribution_consumer_inputs', None)
            if inputs is None:
                inputs = distribution_consumer_inputs(package.project_id)
            specs, errors, _build_requirements = local_consumer_evidence(package, incoming, selections, inputs)
            data['local_consumer_evidence'] = (specs, errors)
    return hashlib.sha256(json.dumps(data, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def query_distribution(rhel_version, *, enable_epel=False, repositories='', force=False):
    """Query the target Mock repositories; failures are never treated as no match."""
    if str(rhel_version) not in {'8', '9', '10'}:
        raise DistributionQueryError(f'Unsupported RHEL target: {rhel_version}')
    target = mock_target(rhel_version, enable_epel)
    try:
        repo_config = external_repository_config(parse_external_repositories(repositories))
    except ValueError as exc:
        raise DistributionQueryError(f'Invalid external repository configuration: {exc}') from exc
    builder = MockBuilder(settings)
    if not builder.validate_target(target):
        raise DistributionQueryError(f'Mock target is unavailable: {target}')
    # Mock's full scrub removes shared caches; reuse one locked root per target instead.
    lock_dir = Path(settings.REQPM['BUILD_DIR']) / 'provider-query-locks'
    lock_dir.mkdir(parents=True, exist_ok=True)
    config_hash = hashlib.sha256(repo_config.encode()).hexdigest()[:16] if repo_config else ''
    suffix = f'reqpm-providers-{config_hash}' if config_hash else 'reqpm-providers'
    with (lock_dir / f'{target}-{suffix}.lock').open('a') as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        cache_key = f'reqpm:distribution-providers:v2:{target}:{config_hash}'
        if not force:
            cached = cache.get(cache_key)
            if cached is not None:
                return cached
        with tempfile.TemporaryDirectory(prefix='reqpm-providers-') as resultdir:
            config = target
            if repo_config:
                config = str(Path(resultdir) / 'reqpm-mock.cfg')
                write_mock_wrapper(Path(config), target, repo_config)
            code, stdout, stderr = builder._run_mock_command([
                '-r', config, '--uniqueext', suffix, '--no-clean', '--enable-network',
                '--resultdir', resultdir, '--dnf-cmd', 'repoquery', '--available', '--whatprovides',
                'python*dist(*)', '--qf',
                'REQPM|%{name}|%{arch}|%{evr}|%{repoid}|%{provides}\n'
                'REQPM-REQUIRES|%{requires}\nREQPM-END',
            ], timeout=900)
            if code:
                raise DistributionQueryError(
                    f'Mock repository query failed ({code}): {(stderr or stdout)[-2000:]}'
                )
            log_path = Path(resultdir) / 'root.log'
            try:
                providers = parse_mock_repoquery(log_path.read_text(encoding='utf-8', errors='replace'))
            except OSError as exc:
                raise DistributionQueryError(f'Cannot read Mock repository query output: {exc}') from exc
            cache.set(cache_key, providers, timeout=6 * 60 * 60)
            return providers
