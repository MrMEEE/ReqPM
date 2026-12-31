export const packageListQueryOptions = {
  staleTime: 30_000,
  gcTime: 30 * 60_000,
  refetchOnMount: 'always',
  refetchOnWindowFocus: true,
  refetchInterval: 30_000,
};

export function updatePackageList(data, updated) {
  if (!data) return data;
  const resolved = updated.build_status === 'completed'
    || (updated.build_status === 'not_required' && updated.distribution_usable === true);
  const updatePackage = (pkg) => {
    if (pkg.id === updated.id) return { ...pkg, ...updated };
    if (!pkg.dependency_blockers?.some(b => b.candidates?.some(c => c.id === updated.id))) return pkg;
    const dependency_blockers = pkg.dependency_blockers.map(b => {
      const candidates = b.candidates
        .map(c => c.id === updated.id ? { ...c, build_status: updated.build_status } : c)
        .filter(c => !(c.id === updated.id && resolved && c.reason === 'Dependency is not built'));
      return candidates.length || !b.candidates.length ? { ...b, candidates } : null;
    }).filter(Boolean);
    return { ...pkg, dependency_blockers };
  };
  const result = { ...data };
  for (const key of ['results', 'packages', 'direct_dependencies', 'transitive_dependencies']) {
    if (Array.isArray(data[key])) result[key] = data[key].map(updatePackage);
  }
  return result;
}

export function updatePackageLists(queryClient, updated) {
  const filteredKeys = queryClient.getQueriesData({ queryKey: ['packages'] })
    .filter(([key, data]) => {
      if (key[3] !== true || updated.distribution_update_available == null) return false;
      const current = data?.results?.find(pkg => pkg.id === updated.id);
      return current
        ? Boolean(current.distribution_update_available) !== updated.distribution_update_available
        : updated.distribution_update_available;
    })
    .map(([key]) => key);
  queryClient.setQueriesData({ queryKey: ['packages'] }, old => updatePackageList(old, updated));
  filteredKeys.forEach(queryKey => queryClient.invalidateQueries({ queryKey, exact: true }));
}
