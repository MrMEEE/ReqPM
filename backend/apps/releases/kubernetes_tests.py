"""Temporary OpenShift test pods for completed release repositories."""

import base64
import re
import secrets
import shlex
import time
from pathlib import Path

from django.conf import settings
from kubernetes import client, config
from kubernetes.client.exceptions import ApiException
from kubernetes.stream import stream

from backend.apps.packages.artifact_paths import release_repository_root
from .models import ReleaseTest
from . import vm_tests


def _clients():
    namespace = settings.REQPM['RELEASE_TEST_NAMESPACE']
    if not namespace:
        raise vm_tests.VMTestError('RELEASE_TEST_NAMESPACE must be configured.')
    config.load_incluster_config()
    return namespace, client.CoreV1Api(), client.CustomObjectsApi()


def _labels(test):
    return {'app.kubernetes.io/managed-by': 'reqpm', 'reqpm-test-token': str(test.token)}


def _exec(test, core, namespace, command, timeout=300, stdin=None):
    vm_tests.check_cancelled(test)
    ws = stream(
        core.connect_get_namespaced_pod_exec, test.resource_name, namespace,
        command=command, container='test', stderr=True, stdin=stdin is not None,
        stdout=True, tty=False, _preload_content=False,
    )
    deadline = time.monotonic() + timeout
    try:
        if stdin is not None:
            ws.write_stdin(stdin)
        while ws.is_open():
            vm_tests.check_cancelled(test)
            if time.monotonic() > deadline:
                raise vm_tests.VMTestError(f'Test container command timed out after {timeout}s')
            ws.update(timeout=1)
            if ws.peek_stdout():
                vm_tests.append_log(test, ws.read_stdout())
            if ws.peek_stderr():
                vm_tests.append_log(test, ws.read_stderr())
        if ws.returncode != 0:
            raise vm_tests.VMTestError(f'Test container command failed (exit {ws.returncode})')
    finally:
        ws.close()


def _wait_pod(test, core, namespace):
    deadline = time.monotonic() + 300
    while time.monotonic() < deadline:
        vm_tests.check_cancelled(test)
        pod = core.read_namespaced_pod(test.resource_name, namespace)
        if pod.status.phase == 'Running' and all(
            status.ready for status in pod.status.container_statuses or []
        ) and pod.status.container_statuses:
            return
        if pod.status.phase in ('Failed', 'Succeeded'):
            raise vm_tests.VMTestError(f'Test pod stopped: {pod.status.reason or pod.status.phase}')
        time.sleep(3)
    raise vm_tests.VMTestError('Test pod did not become ready within 5 minutes.')


def provision_and_test(test, root):
    test_env = vm_tests.required_config(test)
    # The default image is ReqPM's; a template's own image brings its repositories.
    image = test_env['container']['image']
    web = test_env['web']
    namespace, core, routes = _clients()
    repo = Path(test.build.repo_path).resolve()
    expected = release_repository_root(test.release_id).resolve()
    if expected not in repo.parents or not (repo / 'repodata' / 'repomd.xml').is_file():
        raise vm_tests.VMTestError('The completed build repository is missing or outside the release directory.')
    results = Path(settings.REQPM['RELEASE_TEST_RESULTS_PATH']).resolve()
    if not repo.is_relative_to(results):
        raise vm_tests.VMTestError('The release repository is outside the results volume.')
    names = vm_tests.run(
        test, ['rpm', '-qp', '--qf', '%{NAME}\\n', *test.build.rpm_files], log_output=False,
    ).splitlines()
    packages = sorted({name for name in names if not name.endswith(('-debuginfo', '-debugsource'))})
    if not packages or any(not re.fullmatch(r'[A-Za-z0-9._+-]+', name) for name in packages):
        raise vm_tests.VMTestError('Invalid or empty release RPM package list.')

    password = secrets.token_urlsafe(24)
    private = root / 'private'
    private.mkdir(mode=0o700, exist_ok=True)
    password_file = private / 'admin-password'
    password_file.write_text(password)
    password_file.chmod(0o600)
    labels = _labels(test)
    core.create_namespaced_secret(namespace, {
        'metadata': {'name': test.resource_name, 'labels': labels},
        'type': 'Opaque',
        'stringData': {'admin-password': password},
    })
    core.create_namespaced_pod(namespace, {
        'metadata': {'name': test.resource_name, 'labels': labels},
        'spec': {
            'serviceAccountName': 'reqpm-release-test',
            'automountServiceAccountToken': False,
            'restartPolicy': 'Never',
            'containers': [{
                'name': 'test', 'image': image or settings.REQPM['RELEASE_TEST_CONTAINER_IMAGE'],
                'command': ['/sbin/init'],
                'securityContext': {'privileged': True, 'runAsUser': 0},
                'env': [{'name': 'REQPM_ADMIN_PASSWORD', 'valueFrom': {
                    'secretKeyRef': {'name': test.resource_name, 'key': 'admin-password'},
                }}],
                'ports': [{'containerPort': web['port'], 'name': 'https'}] if web else [],
                'resources': {'requests': {'cpu': '500m', 'memory': '1Gi'},
                              'limits': {'memory': f"{test_env['container']['memory_gb']}Gi"}},
                'volumeMounts': [
                    {'name': 'results', 'mountPath': str(results), 'readOnly': True},
                    {'name': 'admin-password', 'mountPath': '/root/reqpm-admin-password',
                     'subPath': 'admin-password', 'readOnly': True},
                ],
            }],
            'volumes': [
                {'name': 'results', 'persistentVolumeClaim': {'claimName': 'reqpm-results'}},
                {'name': 'admin-password', 'secret': {'secretName': test.resource_name, 'defaultMode': 0o400}},
            ],
        },
    })
    _wait_pod(test, core, namespace)
    vm_tests.set_stage(test, ReleaseTest.Status.INSTALLING, 'Installing release RPMs in test container')
    repo_config = Path(__file__).resolve().parents[3] / 'deploy' / 'openshift' / 'runtime' / 'repos.repo'
    contents = (b'' if image else repo_config.read_bytes()) + (
        f'\n[reqpm-test]\nname=ReqPM release test\nbaseurl=file://{repo}\n'
        'enabled=1\ngpgcheck=0\npriority=1\n'.encode()
    )
    encoded = base64.b64encode(contents).decode('ascii')
    _exec(test, core, namespace, [
        '/bin/bash', '-ec',
        # Container images install packages without their translations; a host would not.
        'rm -f /etc/rpm/macros.image-language-conf; '
        f"printf %s '{encoded}' | base64 -d > /etc/yum.repos.d/reqpm-test.repo",
    ])
    _exec(test, core, namespace, ['dnf', '-y', 'install', *packages], timeout=1800)
    _exec(test, core, namespace, ['dnf', 'check'], timeout=180)
    vm_tests.set_stage(test, ReleaseTest.Status.CHECKING, 'Installation passed; checking application services')
    commands = ['systemctl unmask systemd-logind; systemctl start systemd-logind']
    if test_env['script']:
        encoded_setup = base64.b64encode(test_env['script'].encode()).decode('ascii')
        commands.append(
            f"printf %s '{encoded_setup}' | base64 -d > /root/reqpm-test.sh; "
            'REQPM_CONTAINER_TEST=1 bash /root/reqpm-test.sh'
        )
    if web:
        url = f"https://127.0.0.1:{web['port']}{web['health_path']}"
        commands.append(f'curl --fail --silent --show-error --insecure {shlex.quote(url)}')
    _exec(test, core, namespace, ['/bin/bash', '-ec', '; '.join(commands)], timeout=2400)
    if not web:
        vm_tests.check_cancelled(test)
        ReleaseTest.objects.filter(pk=test.pk, active=True).exclude(status='stopping').update(
            status=ReleaseTest.Status.READY, status_message=vm_tests.passed_message(test, test_env),
        )
        vm_tests.append_log(test, 'Test passed; container stays running until Stop Test')
        return

    port = web['port']
    if not test.route_host:
        raise vm_tests.VMTestError('RELEASE_TEST_ROUTE_DOMAIN must be configured.')
    vm_tests.check_cancelled(test)
    core.create_namespaced_service(namespace, {
        'metadata': {'name': test.resource_name, 'labels': labels},
        'spec': {'selector': labels, 'ports': [{'name': 'https', 'port': port, 'targetPort': port}]},
    })
    routes.create_namespaced_custom_object('route.openshift.io', 'v1', namespace, 'routes', {
        'apiVersion': 'route.openshift.io/v1', 'kind': 'Route',
        'metadata': {'name': test.resource_name, 'labels': labels},
        # No host: choosing one needs a permission of its own, so OpenShift assigns route_host.
        'spec': {'to': {'kind': 'Service', 'name': test.resource_name},
                 'port': {'targetPort': 'https'},
                 'tls': {'termination': 'passthrough', 'insecureEdgeTerminationPolicy': 'Redirect'}},
    })
    vm_tests.check_cancelled(test)
    ReleaseTest.objects.filter(pk=test.pk, active=True).exclude(status='stopping').update(
        status=ReleaseTest.Status.READY, web_port=443,
        status_message=vm_tests.passed_message(test, test_env),
    )
    vm_tests.append_log(test, 'Test passed; container stays running until Stop Test')


def cleanup(test):
    namespace, core, routes = _clients()
    name = test.resource_name
    expected = str(test.token)

    def remove(read, delete):
        try:
            resource = read()
        except ApiException as exc:
            if exc.status == 404:
                return
            raise
        metadata = resource['metadata'] if isinstance(resource, dict) else resource.metadata
        labels = metadata.get('labels', {}) if isinstance(metadata, dict) else metadata.labels or {}
        uid = metadata['uid'] if isinstance(metadata, dict) else metadata.uid
        if labels.get('reqpm-test-token') != expected:
            raise vm_tests.VMTestError('Refusing to remove a test resource with a different ownership UUID.')
        delete(uid)

    remove(
        lambda: routes.get_namespaced_custom_object('route.openshift.io', 'v1', namespace, 'routes', name),
        lambda uid: routes.delete_namespaced_custom_object(
            'route.openshift.io', 'v1', namespace, 'routes', name,
            body={'preconditions': {'uid': uid}},
        ),
    )
    for read, delete in (
        (core.read_namespaced_service, core.delete_namespaced_service),
        (core.read_namespaced_pod, core.delete_namespaced_pod),
        (core.read_namespaced_secret, core.delete_namespaced_secret),
    ):
        remove(lambda read=read: read(name, namespace),
               lambda uid, delete=delete: delete(name, namespace, body={'preconditions': {'uid': uid}}))
    private = vm_tests.test_root(test) / 'private'
    if private.is_dir() and not private.is_symlink():
        import shutil
        shutil.rmtree(private)
    ReleaseTest.objects.filter(pk=test.pk).update(
        active=False, slot=None, status=ReleaseTest.Status.STOPPED, status_message='Test container removed.',
        guest_ip=None, web_port=None,
    )
    vm_tests.append_log(test, 'Stop complete; test logs retained')
