export function hasVersionConflict(pkg) {
  return pkg.dependency_blockers?.some(
    (blocker) => blocker.candidates?.some((candidate) => candidate.reason === 'Version conflict'),
  ) ?? false;
}

export function hasCompatibleDistributionCandidate(pkg) {
  return !pkg.distribution_selection?.provider
    && !pkg.distribution_stale
    && (pkg.distribution_providers?.some((provider) => provider.compatible === true) ?? false);
}

export function hasIncompatibleDistributionCandidate(pkg) {
  return !pkg.distribution_selection?.provider
    && !pkg.distribution_stale
    && (pkg.distribution_providers?.length > 0)
    && pkg.distribution_providers.every(provider => provider.compatible === false);
}

export function hasDistributionUpdate(pkg) {
  return Boolean(pkg.distribution_selection?.provider && pkg.distribution_update_available);
}

export function hasNewerDistribution(pkg) {
  return pkg.distribution_newer === true;
}

export function matchesPackageFilters(pkg, filters, statusFilterMap) {
  if (!filters.length) return true;
  return filters.some((key) => (
    key === 'version_conflict'
      ? hasVersionConflict(pkg)
      : key === 'distribution_candidate'
        ? hasCompatibleDistributionCandidate(pkg)
        : key === 'distribution_incompatible'
          ? hasIncompatibleDistributionCandidate(pkg)
        : key === 'distribution_updated'
          ? hasDistributionUpdate(pkg)
        : key === 'distribution_newer'
          ? hasNewerDistribution(pkg)
        : (statusFilterMap[key] || []).includes(pkg.build_status)
  ));
}
