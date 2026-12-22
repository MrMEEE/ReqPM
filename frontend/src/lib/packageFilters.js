export function hasVersionConflict(pkg) {
  return pkg.dependency_blockers?.some(
    (blocker) => blocker.candidates?.some((candidate) => candidate.reason === 'Version conflict'),
  ) ?? false;
}

export function matchesPackageFilters(pkg, filters, statusFilterMap) {
  if (!filters.length) return true;
  return filters.some((key) => (
    key === 'version_conflict'
      ? hasVersionConflict(pkg)
      : (statusFilterMap[key] || []).includes(pkg.build_status)
  ));
}
