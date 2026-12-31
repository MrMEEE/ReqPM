export const packageListQueryOptions = {
  staleTime: 30_000,
  gcTime: 30 * 60_000,
  refetchOnMount: 'always',
  refetchOnWindowFocus: true,
  refetchInterval: 30_000,
};

const PACKAGE_STATE_QUERIES = new Set([
  'packages', 'project-packages', 'project', 'package', 'package-dependencies',
  'package-specs', 'package-logs', 'package-extras', 'package-builds',
]);

// Refetch values that socket messages do not carry, at most once per delay during bursts.
export function createPackageRefresher(queryClient, delay = 2000) {
  const filters = { predicate: query => PACKAGE_STATE_QUERIES.has(query.queryKey[0]) };
  let timer = null;
  const flush = () => {
    // Restarting a slow fetch on every burst would keep it from ever finishing.
    if (queryClient.isFetching(filters)) {
      timer = setTimeout(flush, delay);
      return;
    }
    timer = null;
    queryClient.invalidateQueries(filters);
  };
  return {
    schedule() {
      timer ??= setTimeout(flush, delay);
    },
    cancel() {
      clearTimeout(timer);
      timer = null;
    },
  };
}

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
