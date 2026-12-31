"""
Dispatch RPM builds to remote builder machines.

The build worker queues a ``RemoteBuild`` and waits for it. A builder machine
claims it through the agent API, runs the same ``backend.plugins.builders.pod``
entrypoint as an OpenShift build pod, and uploads logs and RPMs into the build's
output directory. ``build_remotely`` returns None whenever no builder takes the
build, so the caller runs it in a pod instead.
"""
import logging
import os
import time
from datetime import timedelta
from pathlib import Path

from celery.exceptions import SoftTimeLimitExceeded
from django.conf import settings
from django.db.models import Sum
from django.utils import timezone

from backend.plugins.builders.base import BuildResult

logger = logging.getLogger(__name__)

# A builder polls every few seconds; a worker touches its build every POLL_SECONDS.
BUILDER_ONLINE = timedelta(seconds=60)
BUILDER_LOST = timedelta(seconds=180)
WORKER_LOST = timedelta(seconds=90)
CLAIM_TIMEOUT = 30
POLL_SECONDS = 2
LOG_NAMES = ('root.log', 'build.log', 'state.log', 'hw_info.log')


def online_builders():
    from .models import RemoteBuilder

    return RemoteBuilder.objects.filter(
        enabled=True, last_seen_at__gte=timezone.now() - BUILDER_ONLINE,
    )


def online_slots():
    """Extra build capacity provided by the connected builders."""
    if not settings.REQPM.get('BUILDER_REGISTRY'):
        return 0
    return online_builders().aggregate(total=Sum('slots'))['total'] or 0


def live_builds():
    """Builds a worker is still waiting for."""
    from .models import RemoteBuild

    return RemoteBuild.objects.filter(worker_seen_at__gte=timezone.now() - WORKER_LOST)


def free_slots():
    from .models import RemoteBuild

    busy = live_builds().filter(
        status__in=[RemoteBuild.Status.QUEUED, RemoteBuild.Status.RUNNING],
    ).count()
    return max(online_slots() - busy, 0)


def active_package_ids(exclude_worker=None):
    builds = live_builds()
    if exclude_worker:
        builds = builds.exclude(worker=exclude_worker)
    return set(builds.values_list('package_id', flat=True))


def cancel_package_builds(package_id):
    """Builders stop a cancelled build at their next poll."""
    from .models import RemoteBuild

    RemoteBuild.objects.filter(package_id=package_id).update(status=RemoteBuild.Status.CANCELLED)


def builder_image():
    """This worker's image by digest, addressed through the external registry."""
    from backend.plugins.builders.pod import worker_image

    image = worker_image()
    if '@sha256:' not in image:
        return ''
    return f"{settings.REQPM['BUILDER_REGISTRY']}/{image.split('/', 1)[1]}"


def _log(package_id, level, message):
    from backend.apps.packages.tasks import log_package

    log_package(package_id, level, message)


def _failed(message, start, resource_failure=''):
    return BuildResult(
        success=False, error_message=message, log_output=message,
        build_duration=int(time.time() - start), resource_failure=resource_failure,
    )


def build_remotely(build_args, *, package_id, memory_limit, timeout):
    """Run a ``MockBuilder.build_rpm`` call on a builder, or return None to build locally."""
    from .models import RemoteBuild

    if package_id is None or not settings.REQPM.get('BUILDER_REGISTRY'):
        return None
    build = None
    start = time.time()
    try:
        if not free_slots():
            return None
        image = builder_image()
        if not image:
            return None
        output_dir = Path(build_args['output_dir'])
        output_dir.mkdir(parents=True, exist_ok=True)
        # Logs of an earlier build must not be shown as this one's.
        _remove_logs(output_dir)
        RemoteBuild.objects.filter(package_id=package_id).delete()
        build = RemoteBuild.objects.create(
            package_id=package_id, request=build_args, image=image,
            memory_limit=str(memory_limit or ''), timeout=timeout,
            worker=os.getenv('POD_NAME', ''), worker_seen_at=timezone.now(),
        )
        return _wait(build, start)
    except SoftTimeLimitExceeded:
        return _failed(f'Build timed out after {int(time.time() - start) // 60} minutes',
                       start, 'timeout')
    except Exception:
        logger.exception('Remote build of package %s failed; building locally', package_id)
        return None
    finally:
        if build is not None:
            # A builder still working on it is told to stop.
            RemoteBuild.objects.filter(pk=build.pk).delete()
            # As after any Mock build; the logs are stored with the result.
            _remove_logs(Path(build.request['output_dir']))


def _remove_logs(output_dir):
    for name in LOG_NAMES:
        (output_dir / name).unlink(missing_ok=True)


def _wait(build, start):
    from .models import RemoteBuild

    announced = False
    while True:
        time.sleep(POLL_SECONDS)
        RemoteBuild.objects.filter(pk=build.pk).update(worker_seen_at=timezone.now())
        current = RemoteBuild.objects.select_related('builder').filter(pk=build.pk).first()
        if current is None or current.status == RemoteBuild.Status.CANCELLED:
            return _failed('Build cancelled', start)

        if current.status == RemoteBuild.Status.QUEUED:
            # A compare-and-delete: a builder may be claiming it right now.
            if time.time() - start >= CLAIM_TIMEOUT and RemoteBuild.objects.filter(
                pk=build.pk, status=RemoteBuild.Status.QUEUED,
            ).delete()[0]:
                return None
            continue

        name = current.builder.name if current.builder else 'removed builder'
        if not announced:
            announced = True
            _log(build.package_id, 'info', f'Building on remote builder {name}')
        if current.status == RemoteBuild.Status.FINISHED:
            return BuildResult(**current.result)
        if current.status == RemoteBuild.Status.ABANDONED:
            _log(build.package_id, 'warning', f'Builder {name} gave the build back')
            return None
        if current.builder is None or current.builder_seen_at < timezone.now() - BUILDER_LOST:
            _log(build.package_id, 'warning', f'Lost contact with builder {name}')
            return None
        # The builder enforces the timeout; this covers one that does not.
        if time.time() - start > build.timeout + CLAIM_TIMEOUT + 600:
            return _failed(f'Build timed out after {build.timeout // 60} minutes', start, 'timeout')
