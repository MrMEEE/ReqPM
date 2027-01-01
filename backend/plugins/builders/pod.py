"""
Run each Mock RPM build in its own Kubernetes pod.

The build worker creates the pod and waits for it. The pod runs
``python -m backend.plugins.builders.pod <request.json>``, which performs the
normal Mock build on the shared volumes and writes a result file next to the
request. The pod needs no database, Valkey or Kubernetes credentials.
"""
import json
import logging
import math
import os
import re
import secrets
import sys
import threading
import time
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace

from celery.exceptions import SoftTimeLimitExceeded
from urllib3.exceptions import HTTPError

from .base import BuildResult

logger = logging.getLogger(__name__)

PACKAGE_LABEL = 'reqpm/package-id'
POLL_SECONDS = 5
PENDING_TIMEOUT = 1800
API_OUTAGE_TIMEOUT = 600
DEFAULT_TIMEOUT = 14400


def _clients():
    from kubernetes import client, config

    config.load_incluster_config()
    namespace = os.environ.get('POD_NAMESPACE') or Path(
        '/var/run/secrets/kubernetes.io/serviceaccount/namespace',
    ).read_text().strip()
    return namespace, client.CoreV1Api()


def active_build_package_ids(exclude_worker=None):
    """Include builds whose draining worker no longer answers Celery inspect."""
    namespace, core = _clients()
    packages = set()
    for build in core.list_namespaced_pod(
        namespace, label_selector=f'app=reqpm-build,{PACKAGE_LABEL}',
    ).items:
        if build.metadata.deletion_timestamp or build.status.phase not in ('Pending', 'Running'):
            continue
        if exclude_worker and any(
            owner.name == exclude_worker for owner in build.metadata.owner_references or []
        ):
            continue
        packages.add(int(build.metadata.labels[PACKAGE_LABEL]))
    return packages


def pod_name(srpm_path):
    """reqpm-build-<rpm name>-<random>, valid as a Kubernetes pod name."""
    name = Path(srpm_path).name.removesuffix('.src.rpm').rsplit('-', 2)[0]
    name = re.sub(r'[^a-z0-9]+', '-', name.lower()).strip('-')
    # 63 characters minus the 'reqpm-build-' prefix and '-xxxxxx' suffix.
    name = name[:44].rstrip('-') or 'package'
    return f'reqpm-build-{name}-{secrets.token_hex(3)}'


def memory_quantity(value):
    """Convert a Mock-style size (8G, 4096M) to a Kubernetes quantity, or None."""
    match = re.fullmatch(r'\s*(\d+)\s*([KMGT])i?B?\s*', str(value or ''), re.IGNORECASE)
    if not match or not int(match[1]):
        return None
    return f'{match[1]}{match[2].upper()}i'


def _bytes(quantity):
    return int(quantity[:-2]) * 1024 ** ('KMGT'.index(quantity[-2]) + 1)


def worker_image(worker=None):
    """The image of this worker pod, pinned by digest once it is running."""
    if worker is None:
        namespace, core = _clients()
        worker = core.read_namespaced_pod(os.environ['POD_NAME'], namespace)
    container = worker.spec.containers[0]
    for status in worker.status.container_statuses or []:
        # The digest guarantees builds run the same code as the worker.
        if status.name == container.name and '@sha256:' in (status.image_id or ''):
            return status.image_id.split('://')[-1]
    return container.image


def pod_manifest(name, worker, request_path, package_id, memory_limit, memory_request,
                 cpu_limit='1', timeout=DEFAULT_TIMEOUT, disk_limit='20Gi'):
    """Build pod spec reusing the worker's image and persistent volumes."""
    container = worker.spec.containers[0]
    image = worker_image(worker)

    claims = {
        volume.name: volume.persistent_volume_claim.claim_name
        for volume in worker.spec.volumes if volume.persistent_volume_claim
    }
    mounts = [mount for mount in container.volume_mounts if mount.name in claims]

    limit = memory_quantity(memory_limit) or '8Gi'
    request = memory_quantity(memory_request) or '1Gi'
    if _bytes(request) > _bytes(limit):
        request = limit
    # The Mock chroot lives on the node's disk, shared with the whole cluster.
    disk = memory_quantity(disk_limit) or '20Gi'
    disk_request = '2Gi' if _bytes(disk) > _bytes('2Gi') else disk

    labels = {'app': 'reqpm-build', 'app.kubernetes.io/managed-by': 'reqpm'}
    if package_id is not None:
        labels[PACKAGE_LABEL] = str(package_id)

    return {
        'metadata': {
            'name': name,
            'labels': labels,
            # Restarting the worker garbage-collects builds nobody is waiting for.
            'ownerReferences': [{
                'apiVersion': 'v1', 'kind': 'Pod',
                'name': worker.metadata.name, 'uid': worker.metadata.uid,
            }],
        },
        'spec': {
            'serviceAccountName': 'reqpm-build',
            'automountServiceAccountToken': False,
            'enableServiceLinks': False,
            'restartPolicy': 'Never',
            # Balance concurrent builds: node build counts differ by at most one.
            # Honor leaves cordoned and failed (tainted) nodes out of the count.
            'topologySpreadConstraints': [{
                'maxSkew': 1,
                'topologyKey': 'kubernetes.io/hostname',
                'whenUnsatisfiable': 'DoNotSchedule',
                'nodeTaintsPolicy': 'Honor',
                'labelSelector': {'matchLabels': {'app': 'reqpm-build'}},
            }],
            'activeDeadlineSeconds': timeout,
            'containers': [{
                'name': 'mock',
                'image': image,
                'workingDir': '/opt/app-root/src',
                'command': [
                    '/usr/libexec/catatonit/catatonit', '--',
                    'python', '-m', 'backend.plugins.builders.pod', str(request_path),
                ],
                'env': [{'name': 'PYTHONUNBUFFERED', 'value': '1'}],
                'securityContext': {'privileged': True, 'runAsUser': 0},
                'resources': {
                    # A compiler uses all the CPU it gets, so reserve all of it
                    # to avoid crowding out the node's other workloads.
                    'requests': {'cpu': cpu_limit, 'memory': request,
                                 'ephemeral-storage': disk_request},
                    'limits': {'cpu': cpu_limit, 'memory': limit, 'ephemeral-storage': disk},
                },
                'volumeMounts': [
                    {'name': mount.name, 'mountPath': mount.mount_path} for mount in mounts
                ],
            }],
            'volumes': [
                {'name': mount.name, 'persistentVolumeClaim': {'claimName': claims[mount.name]}}
                for mount in mounts
            ],
        },
    }


def _wait_for_pod(core, namespace, name):
    """Return the finished pod, or None if it was deleted."""
    from kubernetes.client.exceptions import ApiException

    pending_since = time.monotonic()
    outage_since = None
    while True:
        try:
            pod = core.read_namespaced_pod(name, namespace)
            outage_since = None
        except (ApiException, HTTPError, OSError) as exc:
            if getattr(exc, 'status', None) == 404:
                return None
            outage_since = outage_since or time.monotonic()
            if time.monotonic() - outage_since > API_OUTAGE_TIMEOUT:
                raise
            logger.warning('Could not read build pod %s, retrying: %s', name, exc)
        else:
            if pod.status.phase in ('Succeeded', 'Failed'):
                return pod
            if pod.status.phase == 'Pending' and time.monotonic() - pending_since > PENDING_TIMEOUT:
                reasons = [c.message for c in pod.status.conditions or [] if c.message]
                raise RuntimeError(
                    f'Build pod did not start within {PENDING_TIMEOUT // 60} minutes. '
                    + ' '.join(reasons)
                )
        time.sleep(POLL_SECONDS)


def timeout_reason(timeout):
    return f'Build timed out after {timeout // 60} minutes'


def _failure_reason(pod, memory_limit, timeout):
    """Return why the pod wrote no result, and the resource limit it hit if any."""
    if pod is None:
        return 'Build pod was deleted before it finished', ''
    for status in pod.status.container_statuses or []:
        terminated = status.state.terminated
        # The kernel kills the whole container cgroup, so a compiler running
        # out of memory is reported here too.
        if terminated and terminated.reason == 'OOMKilled':
            return f'Build pod ran out of memory (limit {memory_limit})', 'oom'
    if pod.status.reason == 'DeadlineExceeded':
        return timeout_reason(timeout), 'timeout'
    if pod.status.reason == 'Evicted' and 'memory' in (pod.status.message or ''):
        return f'Build pod ran out of memory on its node: {pod.status.message}', 'oom'
    if pod.status.reason == 'Evicted' and 'ephemeral' in (pod.status.message or ''):
        return f'Build pod ran out of disk space: {pod.status.message}', 'disk'
    reason = pod.status.reason or pod.status.message or 'no result written'
    return f'Build pod failed: {reason}', ''


def _delete_pod(core, namespace, name, *, strict=False):
    from kubernetes.client.exceptions import ApiException

    try:
        core.delete_namespaced_pod(name, namespace, grace_period_seconds=5)
    except (ApiException, HTTPError, OSError) as exc:
        if getattr(exc, 'status', None) != 404:
            logger.warning('Could not delete build pod %s: %s', name, exc)
            if strict:
                raise


def verify_build_pod_access():
    from kubernetes import client

    namespace, core = _clients()
    core.list_namespaced_pod(namespace, label_selector=f'app=reqpm-build,{PACKAGE_LABEL}', limit=1)
    review = client.V1SelfSubjectAccessReview(
        spec=client.V1SelfSubjectAccessReviewSpec(
            resource_attributes=client.V1ResourceAttributes(
                namespace=namespace, verb='delete', resource='pods',
            ),
        ),
    )
    result = client.AuthorizationV1Api().create_self_subject_access_review(review)
    if not result.status or not result.status.allowed:
        raise PermissionError('Kubernetes credentials cannot delete build pods in this namespace.')


def delete_build_pods(package_id, *, wait=False):
    namespace, core = _clients()
    selector = f'{PACKAGE_LABEL}={int(package_id)}'
    for pod in core.list_namespaced_pod(namespace, label_selector=selector).items:
        _delete_pod(core, namespace, pod.metadata.name, strict=wait)
    if wait:
        deadline = time.monotonic() + 20
        while core.list_namespaced_pod(namespace, label_selector=selector).items:
            if time.monotonic() >= deadline:
                raise TimeoutError(f'Build pods for package {package_id} have not stopped yet; retry the conversion.')
            time.sleep(1)


def build_rpm_in_pod(build_args, memory_limit, memory_request, package_id=None, cpu_limit='1',
                     timeout=DEFAULT_TIMEOUT, disk_limit='20Gi'):
    """Run one ``MockBuilder.build_rpm`` call in a dedicated pod."""
    start = time.time()
    name = pod_name(build_args['srpm_path'])
    # Outside the result directory, which the build cleans of non-RPM files.
    request_path = Path(build_args['output_dir']).parent / f'{name}.request.json'
    result_path = request_path.with_name(f'{name}.result.json')
    core = None
    try:
        namespace, core = _clients()
        if package_id is not None:
            delete_build_pods(package_id)
        request_path.parent.mkdir(parents=True, exist_ok=True)
        millicpu = (float(cpu_limit[:-1]) if cpu_limit.endswith('m')
                    else float(cpu_limit) * 1000)
        request_path.write_text(json.dumps({
            **build_args, 'jobs': math.ceil(millicpu / 1000), 'result_path': str(result_path),
        }))
        worker = core.read_namespaced_pod(os.environ['POD_NAME'], namespace)
        manifest = pod_manifest(name, worker, request_path, package_id, memory_limit, memory_request,
                                cpu_limit, timeout, disk_limit)
        core.create_namespaced_pod(namespace, manifest)
        logger.info('Started build pod %s', name)

        pod = _wait_for_pod(core, namespace, name)
        if result_path.exists():
            return BuildResult(**json.loads(result_path.read_text()))

        limit = manifest['spec']['containers'][0]['resources']['limits']['memory']
        reason, resource_failure = _failure_reason(pod, limit, timeout)
        output = ''
        if pod is not None:
            try:
                output = core.read_namespaced_pod_log(name, namespace, tail_lines=2000)
            except Exception as exc:
                logger.warning('Could not read log of build pod %s: %s', name, exc)
        return BuildResult(
            success=False, error_message=reason,
            log_output=f'{output}\n{reason}'.strip(),
            build_duration=int(time.time() - start), resource_failure=resource_failure,
        )
    except SoftTimeLimitExceeded:
        message = timeout_reason(int(time.time() - start))
        return BuildResult(
            success=False, error_message=message, log_output=message,
            build_duration=int(time.time() - start), resource_failure='timeout',
        )
    except Exception as exc:
        logger.exception('Build pod %s failed', name)
        message = f'Build pod error: {exc}'
        return BuildResult(
            success=False, error_message=message, log_output=message,
            build_duration=int(time.time() - start),
        )
    finally:
        if core is not None:
            _delete_pod(core, namespace, name)
        request_path.unlink(missing_ok=True)
        result_path.unlink(missing_ok=True)


def run_prepare_in_pod(prepare_args, memory_limit, memory_request, package_id=None, cpu_limit='1',
                       timeout=3600, disk_limit='20Gi'):
    """Run one ``MockBuilder.run_prepare`` call in a dedicated pod; returns ``(success, log)``."""
    name = f'reqpm-build-prepare-{package_id or 0}-{secrets.token_hex(3)}'
    request_path = Path(prepare_args['output_dir']).parent / f'.{name}.request.json'
    result_path = request_path.with_name(f'.{name}.result.json')
    core = None
    try:
        namespace, core = _clients()
        if package_id is not None:
            delete_build_pods(package_id)
        request_path.write_text(json.dumps(
            {**prepare_args, 'action': 'prepare', 'result_path': str(result_path)},
        ))
        worker = core.read_namespaced_pod(os.environ['POD_NAME'], namespace)
        manifest = pod_manifest(name, worker, request_path, package_id, memory_limit, memory_request,
                                cpu_limit, timeout, disk_limit)
        core.create_namespaced_pod(namespace, manifest)
        logger.info('Started prepare pod %s', name)

        pod = _wait_for_pod(core, namespace, name)
        if result_path.exists():
            result = json.loads(result_path.read_text())
            return result['success'], result['log']
        reason, _ = _failure_reason(pod, manifest['spec']['containers'][0]['resources']['limits']['memory'],
                                    timeout)
        output = ''
        if pod is not None:
            try:
                output = core.read_namespaced_pod_log(name, namespace, tail_lines=2000)
            except Exception as exc:
                logger.warning('Could not read log of prepare pod %s: %s', name, exc)
        return False, f'{output}\n{reason}'.strip()
    except Exception as exc:
        logger.exception('Prepare pod %s failed', name)
        return False, f'Prepare pod error: {exc}'
    finally:
        if core is not None:
            _delete_pod(core, namespace, name)
        request_path.unlink(missing_ok=True)
        result_path.unlink(missing_ok=True)


def _follow_logs(output_dir, stop):
    """Copy Mock's logs to stdout so ``oc logs -f`` shows the build."""
    offsets = {}
    while True:
        finished = stop.wait(1)
        for log_name in ('root.log', 'build.log'):
            try:
                with open(Path(output_dir) / log_name, 'rb') as handle:
                    offset = offsets.get(log_name, 0)
                    if os.fstat(handle.fileno()).st_size < offset:
                        offset = 0
                    handle.seek(offset)
                    chunk = handle.read()
                    offsets[log_name] = handle.tell()
            except OSError:
                continue
            sys.stdout.buffer.write(chunk)
        sys.stdout.flush()
        if finished:
            return


def main(request_path):
    from .mock import MockBuilder

    # The web and worker pods delete these files as members of the group. The
    # pod skips the image's run script, which sets this for the other pods.
    os.umask(0o002)
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    build_args = json.loads(Path(request_path).read_text())
    result_path = Path(build_args.pop('result_path'))
    builder = MockBuilder(SimpleNamespace(REQPM={'AUTO_UPDATE_GPG_KEYS': False}))
    if build_args.pop('action', None) == 'prepare':
        success, log = builder.run_prepare(**build_args)
        partial = result_path.with_suffix('.tmp')
        partial.write_text(json.dumps({'success': success, 'log': log}))
        partial.replace(result_path)
        print(log)
        return 0 if success else 1

    # Logs from a previous build of this package must not be replayed.
    for log_name in ('root.log', 'build.log'):
        (Path(build_args['output_dir']) / log_name).unlink(missing_ok=True)

    # The pod's activeDeadlineSeconds enforces the configured build timeout.
    builder.build_timeout = None
    stop = threading.Event()
    follower = threading.Thread(target=_follow_logs, args=(build_args['output_dir'], stop))
    follower.start()
    try:
        result = builder.build_rpm(**build_args)
    finally:
        stop.set()
        follower.join()

    partial = result_path.with_suffix('.tmp')
    partial.write_text(json.dumps(asdict(result)))
    partial.replace(result_path)
    print(f'Build {"succeeded" if result.success else "failed"}: {result.error_message or "OK"}')
    return 0 if result.success else 1


if __name__ == '__main__':
    sys.exit(main(sys.argv[1]))
