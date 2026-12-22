"""Identify potential orphans using recorded project dependency links."""

from backend.apps.packages.models import Package, PackageDependency


def unused_dependency_ids(project):
    packages = list(Package.objects.filter(project=project).values(
        'id', 'package_type', 'is_direct_dependency', 'cleanup_keep',
    ))
    roots = {
        package['id'] for package in packages
        if package['is_direct_dependency'] or package['cleanup_keep']
        or package['package_type'] != Package.PackageType.DEPENDENCY
    }
    if not roots:
        return set()
    graph = {}
    links = PackageDependency.objects.filter(
        package__project=project, depends_on__project=project,
    ).values_list('package_id', 'depends_on_id')
    for package_id, dependency_id in links:
        graph.setdefault(package_id, set()).add(dependency_id)
    reachable = set(roots)
    pending = list(roots)
    while pending:
        for dependency_id in graph.get(pending.pop(), ()):
            if dependency_id not in reachable:
                reachable.add(dependency_id)
                pending.append(dependency_id)
    return {
        package['id'] for package in packages
        if package['package_type'] == Package.PackageType.DEPENDENCY
        and package['id'] not in reachable
    }
