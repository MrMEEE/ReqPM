"""Short-lived package lists, invalidated after related database changes commit."""

from hashlib import sha256
from uuid import uuid4

from django.core.cache import cache
from django.db import transaction
from django.db.models import BooleanField, Case, Count, Prefetch, Value, When
from django.db.models.signals import post_save, pre_delete
from django.dispatch import receiver

from backend.apps.packages.models import (
    Package, PackageBuild, PackageDependency, PackageExtra, SpecFileRevision,
)
from backend.apps.projects.models import Project


LIST_CACHE_SECONDS = 30


def package_list_cache_key(project_id=None, scope=''):
    generation_key = f'package-list:v1:generation:{project_id or "all"}'
    generation = cache.get_or_set(generation_key, uuid4().hex, timeout=None)
    digest = sha256(scope.encode()).hexdigest()
    return f'package-list:v1:{project_id or "all"}:{generation}:{digest}'


def invalidate_project_package_lists(project_id, *, using='default'):
    def invalidate():
        # Rotate keys so an in-flight old response cannot repopulate the current cache.
        for scope in (project_id, 'all'):
            cache.set(f'package-list:v1:generation:{scope}', uuid4().hex, timeout=None)

    transaction.on_commit(invalidate, using=using)


def package_list_queryset(queryset):
    return queryset.select_related('project').defer('build_log').annotate(
        dependency_count=Count('dependencies', distinct=True),
        spec_files_count=Count('spec_revisions', distinct=True),
        _has_build_log=Case(
            When(build_log='', then=Value(False)),
            When(build_log__isnull=True, then=Value(False)),
            default=Value(True),
            output_field=BooleanField(),
        ),
    ).prefetch_related(
        Prefetch('dependencies', queryset=PackageDependency.objects.select_related(
            'depends_on__project',
        ).defer('depends_on__build_log')),
        Prefetch('dependents', queryset=PackageDependency.objects.select_related('package').only(
            'id', 'package_id', 'depends_on_id', 'version_constraint', 'package__name',
            'package__distribution_selection',
        )),
        Prefetch('extras', queryset=PackageExtra.objects.only('id', 'package_id', 'name', 'enabled')),
    )


@receiver(post_save, sender=Package)
@receiver(post_save, sender=Project)
@receiver(post_save, sender=PackageDependency)
@receiver(post_save, sender=PackageExtra)
@receiver(post_save, sender=PackageBuild)
@receiver(post_save, sender=SpecFileRevision)
@receiver(pre_delete, sender=Package)
@receiver(pre_delete, sender=Project)
@receiver(pre_delete, sender=PackageDependency)
@receiver(pre_delete, sender=PackageExtra)
@receiver(pre_delete, sender=PackageBuild)
@receiver(pre_delete, sender=SpecFileRevision)
def invalidate_package_lists(sender, instance, using, **kwargs):
    if sender is Project:
        project_id = instance.pk
    elif sender is Package:
        project_id = instance.project_id
    else:
        project_id = Package.objects.using(using).values_list(
            'project_id', flat=True,
        ).get(pk=instance.package_id)

    invalidate_project_package_lists(project_id, using=using)
