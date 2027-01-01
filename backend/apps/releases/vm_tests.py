"""Isolated, persistent libvirt guests for release installation tests."""

import fcntl
import hashlib
import ipaddress
import json
import logging
import os
import selectors
import shlex
import shutil
import socket
import subprocess
import time
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from celery import shared_task
from django.conf import settings
from django.utils import timezone as django_timezone

from .models import ReleaseTest
from .resource_templates import test_config

logger = logging.getLogger(__name__)
LOG_LIMIT = 512 * 1024


class VMTestError(Exception):
    pass


class TestCancelled(VMTestError):
    pass


def test_root(test):
    return Path(settings.REQPM['RELEASE_TEST_VM_DIR']).resolve() / str(test.token)


def redact(test, message):
    password = test_root(test) / 'private' / 'admin-password'
    if password.is_file():
        secret = password.read_text().strip()
        if secret:
            message = message.replace(secret, '[redacted]')
    return message


def append_log(test, message):
    message = redact(test, message)
    stamp = datetime.now(timezone.utc).strftime('%H:%M:%S')
    test.refresh_from_db(fields=['log'])
    text = test.log + f'[{stamp}] {message.rstrip()}\n'
    if len(text) > LOG_LIMIT:
        text = '[Earlier output truncated]\n' + text[-LOG_LIMIT:]
    ReleaseTest.objects.filter(pk=test.pk).update(log=text, updated_at=django_timezone.now())


def check_cancelled(test):
    test.refresh_from_db(fields=['status', 'active'])
    if not test.active or test.status == ReleaseTest.Status.STOPPING:
        raise TestCancelled('Stop requested')


def set_stage(test, status, message):
    check_cancelled(test)
    updated = ReleaseTest.objects.filter(pk=test.pk, active=True).exclude(
        status=ReleaseTest.Status.STOPPING,
    ).update(status=status, status_message=message)
    if not updated:
        raise TestCancelled('Stop requested')
    append_log(test, message)


@contextmanager
def test_lock(test):
    root = test_root(test)
    root.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    if root.parent.stat().st_uid != os.getuid() or root.parent.stat().st_mode & 0o022:
        raise VMTestError('Test VM directory must be owned by the worker and not writable by other users.')
    if root.is_symlink():
        raise VMTestError('Refusing to use a symbolic link as a test directory.')
    root.mkdir(mode=0o755, exist_ok=True)
    if root.stat().st_uid != os.getuid() or root.stat().st_mode & 0o022:
        raise VMTestError('Unsafe test directory ownership or permissions.')
    root.chmod(0o755)
    with (root / 'lock').open('a') as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield root


def run(test, args, timeout=300, cancellable=True, log_output=True):
    """Drain command output while checking cancellation and bounding execution."""
    if cancellable:
        check_cancelled(test)
    output = bytearray()
    pending = bytearray()
    deadline = time.monotonic() + timeout
    # Host utilities must not use the Celery worker's virtualenv Python.
    environment = dict(os.environ)
    environment['PATH'] = os.defpath + os.pathsep + environment.get('PATH', '')
    for name in ('VIRTUAL_ENV', 'PYTHONHOME', 'PYTHONPATH'):
        environment.pop(name, None)
    try:
        with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              start_new_session=True, env=environment) as process:
            try:
                if process.stdout is None:
                    raise VMTestError('Command output pipe was not created.')
                with selectors.DefaultSelector() as selector:
                    selector.register(process.stdout.fileno(), selectors.EVENT_READ)
                    while selector.get_map():
                        if cancellable:
                            check_cancelled(test)
                        if time.monotonic() > deadline:
                            raise VMTestError(f'{args[0]} timed out after {timeout}s')
                        for key, _ in selector.select(timeout=1):
                            chunk = os.read(key.fd, 16384)
                            if not chunk:
                                selector.unregister(key.fileobj)
                                continue
                            output.extend(chunk)
                            if len(output) > LOG_LIMIT:
                                del output[:-LOG_LIMIT]
                            pending.extend(chunk)
                        if pending and log_output:
                            append_log(test, pending.decode(errors='replace'))
                            pending.clear()
                code = process.wait(timeout=5)
            except BaseException:
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()
                raise
    except OSError as exc:
        raise VMTestError(f'Cannot run {args[0]}: {exc}') from exc
    text = output.decode(errors='replace')
    if code:
        raise VMTestError(f'{args[0]} failed ({code}): {text[-2000:]}')
    return text


def virsh(test, *args, **kwargs):
    return run(test, ['virsh', '-c', settings.REQPM['RELEASE_TEST_LIBVIRT_URI'], *args], **kwargs)


def ssh_args(test):
    private = test_root(test) / 'private'
    return [
        'ssh', '-i', str(private / 'key'), '-o', 'BatchMode=yes',
        '-o', 'StrictHostKeyChecking=accept-new',
        '-o', f'UserKnownHostsFile={private / "known_hosts"}',
        '-o', 'ConnectTimeout=10', '-o', 'ServerAliveInterval=15',
        '-o', 'ServerAliveCountMax=3',
    ]


def guest(test, command, **kwargs):
    return run(test, [*ssh_args(test), f'root@{test.guest_ip}', command], **kwargs)


def copy_to_guest(test, source, destination, recursive=False):
    args = ssh_args(test)
    args[0] = 'scp'
    if recursive:
        args.append('-r')
    return run(test, [*args, str(source), f'root@{test.guest_ip}:{destination}'], timeout=600)


def ensure_image(test):
    cache = test_root(test).parent / 'images'
    cache.mkdir(mode=0o755, parents=True, exist_ok=True)
    if cache.is_symlink() or cache.stat().st_uid != os.getuid() or cache.stat().st_mode & 0o022:
        raise VMTestError('Unsafe image cache ownership or permissions.')
    vm = (test_config(test.build) or {}).get('vm') or {}
    url = vm.get('image_url') or settings.REQPM['RELEASE_TEST_IMAGE_URL']
    digest = vm.get('image_sha256') or settings.REQPM['RELEASE_TEST_IMAGE_SHA256']
    if len(digest) != 64 or any(c not in '0123456789abcdef' for c in digest):
        raise VMTestError('Configure a valid SHA256 for the test cloud image.')
    image = cache / f'{digest}.qcow2'
    if not image.exists():
        partial = cache / f'{digest}.partial'
        run(test, ['curl', '--fail', '--silent', '--show-error', '--location', '--max-time', '600', '--output', str(partial),
                   url], timeout=630)
        with partial.open('rb') as handle:
            actual = hashlib.file_digest(handle, 'sha256').hexdigest()
        if actual != digest:
            partial.unlink()
            raise VMTestError('Cloud image checksum mismatch; refusing to start it.')
        partial.rename(image)
        image.chmod(0o644)
    else:
        with image.open('rb') as handle:
            if hashlib.file_digest(handle, 'sha256').hexdigest() != digest:
                raise VMTestError('Cached cloud image checksum mismatch.')
    append_log(test, 'Cloud image SHA256 verified')
    return image


def choose_subnet(test):
    routes = json.loads(run(test, ['ip', '-j', '-4', 'route'], log_output=False))
    used = [ipaddress.ip_network(r['dst'], strict=False) for r in routes
            if r.get('dst') and r['dst'] != 'default']
    names = virsh(test, 'net-list', '--all', '--name', log_output=False).split()
    for name in names:
        xml = ET.fromstring(virsh(test, 'net-dumpxml', name, log_output=False))
        for ip in xml.findall('ip'):
            if ip.get('family', 'ipv4') == 'ipv4' and ip.get('address'):
                mask = ip.get('netmask') or ip.get('prefix') or '24'
                used.append(ipaddress.ip_network(f'{ip.get("address")}/{mask}', strict=False))
    for third in range(200, 251):
        subnet = ipaddress.ip_network(f'172.30.{third}.0/24')
        if not any(subnet.overlaps(other) for other in used):
            return subnet
    raise VMTestError('No free test subnet found.')


def required_config(test):
    config = test_config(test.build)
    if not config:
        raise VMTestError('The release template defines no test for this EL version.')
    return config


def passed_message(test, config):
    label = test.build.template['label']
    if config['web']:
        return f'{label} services and HTTPS health check passed. Ready for manual testing.'
    if config['script']:
        return f'{label} test script passed. Ready for manual testing.'
    return f'{label} installation test passed.'


def provision(test, root):
    config = required_config(test)
    release, hardware = config['rhel_version'], config['vm']
    image = ensure_image(test)
    private = root / 'private'
    private.mkdir(mode=0o700, exist_ok=True)
    run(test, ['ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-f', str(private / 'key')])
    public_key = (private / 'key.pub').read_text().strip()
    (private / 'user-data').write_text('#cloud-config\n' + json.dumps({
        'disable_root': False, 'ssh_pwauth': False,
        'users': [{'name': 'root', 'ssh_authorized_keys': [public_key]}],
        'runcmd': ['touch /etc/cloud/cloud-init.disabled'],
    }))
    (private / 'meta-data').write_text(
        f'instance-id: {test.token}\nlocal-hostname: {test.resource_name}\n',
    )
    run(test, ['genisoimage', '-quiet', '-output', str(root / 'seed.iso'),
               '-volid', 'cidata', '-joliet', '-rock',
               str(private / 'user-data'), str(private / 'meta-data')])
    run(test, ['qemu-img', 'create', '-f', 'qcow2', '-F', 'qcow2', '-b', str(image),
               str(root / 'guest.qcow2'), f"{hardware['disk_gb']}G"])
    subnet = choose_subnet(test)
    gateway, address = str(subnet[1]), str(subnet[100])
    mac = '52:54:' + ':'.join(test.token.hex[i:i + 2] for i in (0, 2, 4, 6))
    network = ET.Element('network')
    ET.SubElement(network, 'name').text = test.resource_name
    ET.SubElement(network, 'uuid').text = str(test.token)
    ET.SubElement(network, 'forward', mode='nat')
    ET.SubElement(network, 'bridge', name=f'vbrqp{test.pk:x}', stp='on', delay='0')
    ip = ET.SubElement(network, 'ip', address=gateway, netmask='255.255.255.0')
    dhcp = ET.SubElement(ip, 'dhcp')
    ET.SubElement(dhcp, 'range', start=address, end=address)
    ET.SubElement(dhcp, 'host', mac=mac, name=test.resource_name, ip=address)
    network_file = root / 'network.xml'
    ET.ElementTree(network).write(network_file, encoding='unicode')
    virsh(test, 'net-define', str(network_file))
    virsh(test, 'net-start', test.resource_name)
    ReleaseTest.objects.filter(pk=test.pk).update(guest_ip=address)
    test.guest_ip = address
    run(test, [
        'virt-install', '--connect', settings.REQPM['RELEASE_TEST_LIBVIRT_URI'],
        '--name', test.resource_name, '--uuid', str(test.token),
        '--memory', str(hardware['memory_gb'] * 1024), '--vcpus', str(hardware['cpus']), '--cpu', 'host-model',
        '--import', '--osinfo', 'detect=on,require=off',
        '--disk', f'path={root / "guest.qcow2"},format=qcow2',
        '--disk', f'path={root / "seed.iso"},device=cdrom',
        '--network', f'network={test.resource_name},model=virtio,mac={mac}',
        '--graphics', 'none', '--noautoconsole',
    ], timeout=180)
    append_log(test, 'Waiting for guest SSH (up to 5 minutes)')
    deadline = time.monotonic() + 300
    while time.monotonic() < deadline:
        check_cancelled(test)
        try:
            guest(test, f'. /etc/os-release && test "${{VERSION_ID%%.*}}" = {shlex.quote(release)}',
                  timeout=15, log_output=False)
            append_log(test, f'EL{release} guest ready at {address}')
            return
        except TestCancelled:
            raise
        except VMTestError:
            time.sleep(5)
    raise VMTestError('Guest SSH did not become ready within 5 minutes.')


def install_and_check(test, root):
    from backend.apps.packages.artifact_paths import release_repository_root

    config = required_config(test)
    repo = Path(test.build.repo_path).resolve()
    expected = release_repository_root(test.release_id).resolve()
    if expected not in repo.parents or not (repo / 'repodata' / 'repomd.xml').is_file():
        raise VMTestError('The completed build repository is missing or outside the release directory.')
    set_stage(test, ReleaseTest.Status.INSTALLING, f'Installing repository from build {test.build_id}')
    snapshot = root / 'repository'
    shutil.copytree(repo, snapshot)
    check_cancelled(test)
    copy_to_guest(test, snapshot, '/opt/reqpm-release-repo', recursive=True)
    repo_file = root / 'test.repo'
    repo_file.write_text('[reqpm-test]\nname=ReqPM release test\n'
                         'baseurl=file:///opt/reqpm-release-repo\nenabled=1\ngpgcheck=0\npriority=1\n')
    copy_to_guest(test, repo_file, '/etc/yum.repos.d/reqpm-test.repo')
    names = run(test, ['rpm', '-qp', '--qf', '%{NAME}\\n', *test.build.rpm_files],
                log_output=False).splitlines()
    packages = sorted({name for name in names if not name.endswith(('-debuginfo', '-debugsource'))})
    if not packages or any(not name or any(c not in 'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._+-'
                                          for c in name) for name in packages):
        raise VMTestError('Invalid or empty release RPM package list.')
    guest(test, 'dnf -y install ' + ' '.join(packages), timeout=1200)
    guest(test, 'dnf check', timeout=120)
    set_stage(test, ReleaseTest.Status.CHECKING, 'Installation passed; checking application services')
    password = test_root(test) / 'private' / 'admin-password'
    password.write_text('admin')
    password.chmod(0o600)
    copy_to_guest(test, password, '/root/reqpm-admin-password')
    guest(test, 'chmod 600 /root/reqpm-admin-password')
    if config['script']:
        script = test_root(test) / 'private' / 'test.sh'
        script.write_text(config['script'])
        copy_to_guest(test, script, '/root/reqpm-test.sh')
        guest(test, 'bash /root/reqpm-test.sh', timeout=1800)
    web = config['web']
    if web:
        url = f"https://127.0.0.1:{web['port']}{web['health_path']}"
        guest(test, f'curl --fail --silent --show-error --insecure {shlex.quote(url)}', timeout=30)
        start_tunnel(test, web['port'], web['health_path'])
    check_cancelled(test)
    ReleaseTest.objects.filter(pk=test.pk).exclude(status='stopping').update(
        status=ReleaseTest.Status.READY, status_message=passed_message(test, config),
    )
    append_log(test, 'Test passed; VM stays running until Stop Test')


def start_tunnel(test, app_port, health_path):
    port = settings.REQPM['RELEASE_TEST_WEB_PORT']
    bind = settings.REQPM['RELEASE_TEST_WEB_BIND']
    with socket.socket() as sock:
        try:
            sock.bind((bind, port))
        except OSError as exc:
            raise VMTestError(f'Test web port {port} is unavailable: {exc}') from exc
    run(test, [
        'systemd-run', '--user', f'--unit={test.resource_name}-web', '--collect',
        '--property=Restart=on-failure', '--', *ssh_args(test),
        '-o', 'ExitOnForwardFailure=yes', '-N', '-L', f'{bind}:{port}:127.0.0.1:{app_port}',
        f'root@{test.guest_ip}',
    ])
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        check_cancelled(test)
        try:
            run(test, ['curl', '--fail', '--silent', '--show-error', '--insecure',
                       '--max-time', '5', f'https://127.0.0.1:{port}{health_path}'],
                timeout=10, log_output=False)
            ReleaseTest.objects.filter(pk=test.pk).update(web_port=port)
            append_log(test, f'Host HTTPS forwarding ready on port {port}')
            return
        except TestCancelled:
            raise
        except VMTestError:
            time.sleep(2)
    raise VMTestError('VM web forwarding did not become healthy.')


def cleanup(test):
    """Remove only libvirt resources with this test's exact ownership UUID."""
    append_log(test, 'Removing web forwarding, VM, network and test disk')
    units = run(test, ['systemctl', '--user', 'list-units', '--all', '--plain', '--no-legend',
                       f'{test.resource_name}-web.service'], cancellable=False, log_output=False)
    if f'{test.resource_name}-web.service' in units:
        run(test, ['systemctl', '--user', 'stop', f'{test.resource_name}-web.service'], cancellable=False)
    domains = virsh(test, 'list', '--all', '--name', cancellable=False, log_output=False).split()
    if test.resource_name in domains:
        xml = ET.fromstring(virsh(test, 'dumpxml', test.resource_name,
                                 cancellable=False, log_output=False))
        if xml.findtext('uuid') != str(test.token):
            raise VMTestError('Refusing to remove a VM with a different ownership UUID.')
        running = virsh(test, 'list', '--name', cancellable=False, log_output=False).split()
        if test.resource_name in running:
            virsh(test, 'destroy', test.resource_name, cancellable=False)
        virsh(test, 'undefine', test.resource_name, '--nvram', cancellable=False)
    networks = virsh(test, 'net-list', '--all', '--name', cancellable=False, log_output=False).split()
    if test.resource_name in networks:
        xml = ET.fromstring(virsh(test, 'net-dumpxml', test.resource_name,
                                 cancellable=False, log_output=False))
        if xml.findtext('uuid') != str(test.token):
            raise VMTestError('Refusing to remove a network with a different ownership UUID.')
        running = virsh(test, 'net-list', '--name', cancellable=False, log_output=False).split()
        if test.resource_name in running:
            virsh(test, 'net-destroy', test.resource_name, cancellable=False)
        virsh(test, 'net-undefine', test.resource_name, cancellable=False)
    root = test_root(test)
    for name in ('guest.qcow2', 'seed.iso', 'private', 'repository', 'network.xml', 'test.repo'):
        path = root / name
        if path.is_symlink():
            path.unlink()
        elif path.is_dir():
            shutil.rmtree(path)
        elif path.exists():
            path.unlink()
    ReleaseTest.objects.filter(pk=test.pk).update(
        active=False, slot=None, status=ReleaseTest.Status.STOPPED, status_message='Test VM removed.',
        guest_ip=None, web_port=None,
    )
    append_log(test, 'Stop complete; test logs retained')


@shared_task(name='releases.start_test')
def start_release_test(test_id):
    test = ReleaseTest.objects.select_related('release', 'build').get(pk=test_id)
    try:
        with test_lock(test) as root:
            test.refresh_from_db()
            if not test.active or test.status not in ('queued', 'stopping'):
                return
            try:
                backend = settings.REQPM.get('RELEASE_TEST_BACKEND', 'libvirt')
                if backend == 'kubernetes':
                    from . import kubernetes_tests
                    set_stage(test, ReleaseTest.Status.PROVISIONING, 'Starting isolated test container')
                    kubernetes_tests.provision_and_test(test, root)
                    return
                if backend != 'libvirt':
                    raise VMTestError(f'Unsupported release test backend: {backend}')
                set_stage(test, ReleaseTest.Status.PROVISIONING, 'Starting isolated CentOS Stream 10 VM')
                provision(test, root)
                install_and_check(test, root)
            except TestCancelled:
                if settings.REQPM.get('RELEASE_TEST_BACKEND', 'libvirt') == 'kubernetes':
                    from . import kubernetes_tests
                    kubernetes_tests.cleanup(test)
                else:
                    cleanup(test)
    except Exception as exc:
        message = redact(test, str(exc))
        logger.error('Release VM test %s failed (%s): %s', test_id, type(exc).__name__, message)
        append_log(test, f'Test failed: {message}')
        ReleaseTest.objects.filter(pk=test.pk, active=True).update(
            status=ReleaseTest.Status.FAILED, status_message=message[-2000:],
        )


@shared_task(name='releases.stop_test')
def stop_release_test(test_id):
    test = ReleaseTest.objects.get(pk=test_id)
    try:
        with test_lock(test):
            test.refresh_from_db()
            if not test.active:
                return
            backend = settings.REQPM.get('RELEASE_TEST_BACKEND', 'libvirt')
            if backend == 'kubernetes':
                from . import kubernetes_tests
                kubernetes_tests.cleanup(test)
            elif backend == 'libvirt':
                cleanup(test)
            else:
                raise VMTestError(f'Unsupported release test backend: {backend}')
    except Exception as exc:
        message = redact(test, str(exc))
        logger.error('Removing release VM test %s failed (%s): %s', test_id, type(exc).__name__, message)
        append_log(test, f'Cleanup failed: {message}')
        ReleaseTest.objects.filter(pk=test.pk, active=True).update(
            status=ReleaseTest.Status.FAILED, status_message=f'Cleanup failed: {message}'[-2000:],
        )
