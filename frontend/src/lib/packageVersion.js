export function getPackageDisplayVersion(pkg) {
  if (pkg.distribution_selection?.provider) {
    return pkg.distribution_selection.provider.version || null;
  }
  return (pkg.git_requirement && pkg.git_python_version) || (pkg.version ?? null);
}

export function sortPackages(list, { key, dir }) {
  if (!key) return list;
  return [...list].sort((a, b) => {
    let av = key === 'version' ? getPackageDisplayVersion(a) : a[key];
    let bv = key === 'version' ? getPackageDisplayVersion(b) : b[key];
    if (av == null && bv == null) return 0;
    if (av == null) return 1;
    if (bv == null) return -1;
    if (Array.isArray(av)) av = av.length;
    if (Array.isArray(bv)) bv = bv.length;
    if (typeof av === 'boolean') { av = av ? 1 : 0; bv = typeof bv === 'boolean' ? (bv ? 1 : 0) : 0; }
    if (typeof av === 'number' && typeof bv === 'number') return dir === 'asc' ? av - bv : bv - av;
    const cmp = String(av).toLowerCase().localeCompare(String(bv).toLowerCase());
    return dir === 'asc' ? cmp : -cmp;
  });
}
