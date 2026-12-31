"""Push every committed package state change to connected clients.

Messages sent from here carry stored fields only, so they stay cheap enough to send
for every write. Clients refetch computed values (blockers, status text) themselves.
"""

import logging

from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from django.db import transaction
from django.db.models.signals import post_save, pre_delete
from django.dispatch import receiver

from backend.apps.packages.list_cache import invalidate_project_package_lists
from backend.apps.packages.models import (
    Package, PackageBuild, PackageDependency, PackageExtra, SpecFileRevision,
)

logger = logging.getLogger(__name__)

LOG_FIELDS = (
    'build_log', 'build_root_log', 'build_state_log',
    'last_build_log', 'last_build_root_log', 'last_build_state_log',
)
NON_STATE_FIELDS = frozenset(LOG_FIELDS) | {'updated_at'}
# Above this many packages, one project-wide message replaces per-package ones.
BULK_LIMIT = 25


def is_state_change(fields):
    return fields is None or not NON_STATE_FIELDS.issuperset(fields)


def on_commit_once(key, func, *, using='default'):
    """Run func after commit, only once per key and transaction."""
    pending = transaction.get_connection(using).run_on_commit
    if any(getattr(entry[1], 'realtime_key', None) == key for entry in pending):
        return

    def callback():
        try:
            func()
        except Exception as exc:
            logger.warning('Failed to send realtime update %s: %s', key, exc)

    callback.realtime_key = key
    transaction.on_commit(callback, using=using)


def _send_package_state(package_id, using):
    package = Package.objects.using(using).defer(*LOG_FIELDS).filter(pk=package_id).first()
    layer = get_channel_layer()
    # Release packages are not part of the project package lists.
    if package is None or package.is_release or not layer:
        return
    data = {
        field: getattr(package, field)
        for field in (
            'id', 'name', 'version', 'release', 'status', 'status_message', 'package_type',
            'build_order', 'build_status', 'build_error_message', 'distribution_selection',
            'distribution_providers', 'distribution_error', 'distribution_update_available',
            'analyzed_errors', 'srpm_path', 'rpm_path',
        )
    }
    for field in ('build_started_at', 'build_completed_at', 'distribution_checked_at'):
        value = getattr(package, field)
        data[field] = value.isoformat() if value else None
    async_to_sync(layer.group_send)(
        f'project_{package.project_id}', {'type': 'package_update', 'package': data},
    )


def notify_package(package_id, *, using='default'):
    on_commit_once(
        ('state', package_id), lambda: _send_package_state(package_id, using), using=using,
    )


def notify_project(project_id, *, using='default'):
    def send():
        from backend.apps.projects.tasks import send_project_update
        send_project_update(project_id)

    on_commit_once(('project', project_id), send, using=using)


def packages_changed(rows, *, using='default'):
    """Handle writes that bypass model signals; rows are (package_id, project_id)."""
    projects = {}
    for package_id, project_id in rows:
        projects.setdefault(project_id, []).append(package_id)
    for project_id, package_ids in projects.items():
        invalidate_project_package_lists(project_id, using=using)
        if len(package_ids) > BULK_LIMIT:
            notify_project(project_id, using=using)
            continue
        for package_id in package_ids:
            notify_package(package_id, using=using)


@receiver(post_save, sender=Package)
def package_saved(sender, instance, using, update_fields=None, **kwargs):
    if is_state_change(update_fields):
        notify_package(instance.pk, using=using)


@receiver(pre_delete, sender=Package)
def package_deleted(sender, instance, using, **kwargs):
    notify_project(instance.project_id, using=using)


@receiver(post_save, sender=PackageDependency)
@receiver(post_save, sender=PackageExtra)
@receiver(post_save, sender=PackageBuild)
@receiver(post_save, sender=SpecFileRevision)
@receiver(pre_delete, sender=PackageDependency)
@receiver(pre_delete, sender=PackageExtra)
@receiver(pre_delete, sender=PackageBuild)
@receiver(pre_delete, sender=SpecFileRevision)
def package_relation_changed(sender, instance, using, **kwargs):
    notify_package(instance.package_id, using=using)
