import hashlib
import os
import socket
import subprocess
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.test import override_settings
from rest_framework.exceptions import ValidationError
from rest_framework.test import APIClient

from backend.apps.releases.models import ReleaseBuild, ReleaseTest
from backend.apps.releases.serializers import ReleaseTestSerializer
from backend.apps.releases.test_releases import ReleaseTestBase
from backend.apps.releases import vm_tests


class ReleaseVMTests(ReleaseTestBase):
    def setUp(self):
        super().setUp()
        override = override_settings(REQPM={
            **settings.REQPM, 'RELEASE_TEST_VM_DIR': str(self.tmp / 'vms'),
        })
        override.enable()
        self.addCleanup(override.disable)
        self.release = self.make_release()
        self.build = ReleaseBuild.objects.create(
            release=self.release, version=self.release.version, status='completed',
            rhel_version='10', repo_path=str(self.tmp / 'repo'), rpm_files=['/tmp/demo.rpm'],
        )
        self.client = APIClient()
        self.client.force_authenticate(self.user)

    def test_host_commands_do_not_inherit_worker_python(self):
        test = ReleaseTest.objects.create(release=self.release, build=self.build)
        command = ['/usr/bin/env', 'python3', '-c', 'import sys; print(sys.prefix)']
        expected = subprocess.check_output(['/usr/bin/python3', *command[2:]], text=True)
        with patch.dict(os.environ, {'PATH': f'{Path(sys.executable).parent}:{os.defpath}'}):
            self.assertEqual(vm_tests.run(test, command, log_output=False), expected)

    def test_awx_install_uses_requested_test_credentials(self):
        self.release.spec_template = 'awx'
        self.release.save()
        repo = self.tmp / 'release' / 'repo' / 'version'
        (repo / 'repodata').mkdir(parents=True)
        (repo / 'repodata' / 'repomd.xml').write_text('<repomd/>')
        self.build.repo_path = str(repo)
        self.build.save()
        test = ReleaseTest.objects.create(release=self.release, build=self.build)
        root = vm_tests.test_root(test)
        (root / 'private').mkdir(parents=True)
        with patch('backend.apps.packages.artifact_paths.release_repository_root', return_value=self.tmp / 'release' / 'repo'), \
                patch.object(vm_tests, 'run', return_value='awx-rpm\n'), \
                patch.object(vm_tests, 'guest') as guest, \
                patch.object(vm_tests, 'copy_to_guest') as copy, \
                patch.object(vm_tests, 'start_tunnel'):
            vm_tests.install_and_check(test, root)
        password = root / 'private' / 'admin-password'
        self.assertEqual(password.read_text(), 'admin')
        self.assertEqual(password.stat().st_mode & 0o777, 0o600)
        copy.assert_any_call(test, password, '/root/reqpm-admin-password')
        self.assertTrue(any('bash /root/reqpm-awx-setup.sh' in call.args[1]
                            for call in guest.call_args_list))

    def test_awx_health_check_rejects_broken_ui_assets(self):
        script = Path(vm_tests.__file__).with_name('awx_test_setup.sh').read_text()
        code = script.split("python3 - \"$password_file\" <<'PY'\n", 1)[1].split('\nPY\n', 1)[0]
        for missing, logo in ((True, False), (False, False), (True, True), (False, True)):
            path = '/assets/awx-logo.svg' if logo else '/static/awx/main.js'
            asset_url = 'https://127.0.0.1:8043' + path
            with self.subTest(missing=missing, logo=logo):
                def response(body, content_type='text/html'):
                    result = MagicMock()
                    result.__enter__.return_value = result
                    result.status = 200
                    result.headers = {'Content-Type': content_type}
                    result.read.return_value = body
                    return result

                opener = MagicMock()
                opener.open.side_effect = [
                    response(b'{"ha": false}', 'application/json'),
                    response(b'<html><script src="/static/awx/main.js"></script></html>'),
                    *([response(b'console.log("app");', 'application/javascript')] if logo else []),
                    HTTPError(asset_url, 403, 'Forbidden', None, None) if missing
                    else response(b'<html>Error instead of requested asset</html>'),
                ]
                with patch('urllib.request.build_opener', return_value=opener):
                    with self.assertRaises(HTTPError if missing else AssertionError):
                        exec(compile(code, '<AWX runtime checks>', 'exec'), {})
                self.assertEqual(opener.open.call_args.args[0], asset_url)

    def test_awx_dependency_check_accepts_renamed_application_rpms(self):
        script = Path(vm_tests.__file__).with_name('awx_test_setup.sh').read_text()
        check = script.split('step "Checking packaged dependencies"\n', 1)[1].split(
            'python3 -c', 1)[0]
        mock_commands = '''
awx-manage() { :; }
rpm() {
    case "$*" in
        "-q receptor postgresql-server valkey nginx") return 0 ;;
        "-qf awx-manage /var/lib/awx/public") printf 'taap-core\\ntaap-ui\\n' ;;
        *) echo "Unexpected RPM name check: $*" >&2; return 1 ;;
    esac
}
systemctl() { printf '%s\\n' "$TEST_ACCOUNT"; }
id() { [[ "$*" == "-gn $TEST_ACCOUNT" ]] && printf '%s\\n' "$TEST_ACCOUNT"; }
'''
        for account, expected in (('awx', 0), ('taap', 0), ('root', 1)):
            result = subprocess.run(['bash', '-eu', '-c',
                                     mock_commands + check + '\nprintf "prefix=%s\\n" "$service_prefix"\n'],
                                    env={**os.environ, 'TEST_ACCOUNT': account}, capture_output=True, text=True)
            self.assertEqual(result.returncode, expected, result.stderr)
            if expected == 0:
                self.assertIn(f'prefix={account}', result.stdout)

    def test_awx_test_database_uses_service_account_for_peer_authentication(self):
        script = Path(vm_tests.__file__).with_name('awx_test_setup.sh').read_text()
        setup = script.split('step "Configuring PostgreSQL"\n', 1)[1].split(
            '\nstep "Configuring container networking"', 1)[0]
        setup = setup.replace('/var/lib/pgsql/data/PG_VERSION', '"$PG_VERSION"').replace(
            '/etc/tower/settings.py', '"$TEST_CONFIG"')
        version = self.tmp / 'PG_VERSION'
        version.write_text('17')
        mocks = '''
systemctl() { :; }
runuser() { printf '%s\\n' "$*" >> "$CALLS"; }
'''
        for account in ('awx', 'taap'):
            config, calls = self.tmp / f'{account}.py', self.tmp / f'{account}.calls'
            config.touch()
            env = {**os.environ, 'service_user': account, 'PG_VERSION': str(version),
                   'TEST_CONFIG': str(config), 'CALLS': str(calls)}
            result = subprocess.run(['bash', '-eu', '-c', mocks + setup], env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            namespace = {'DATABASES': {'default': {}}}
            exec(compile(config.read_text(), '<AWX database settings>', 'exec'), namespace)
            self.assertEqual(namespace['DATABASES']['default']['USER'], account)
            self.assertIn(f'createuser {account}', calls.read_text())
            self.assertIn(f'createdb -O {account} awx', calls.read_text())

    def test_awx_provisioning_registers_and_checks_controlplane(self):
        script = Path(vm_tests.__file__).with_name('awx_test_setup.sh').read_text()
        provision = script.split('step "Migrating AWX and provisioning instance"\n', 1)[1].split(
            'cat "$password_file"', 1)[0]
        mock_commands = '''
hostname() { printf 'test-node'; }
chown() { :; }
runuser() {
    if [[ "$*" == *"DEFAULT_CONTROL_PLANE_QUEUE_NAME"* && "${FAIL_CHECK:-0}" == 1 ]]; then return 1; fi
    printf '%s\\n' "$*"
}
'''
        for account in ('awx', 'taap'):
            env = {**os.environ, 'service_user': account, 'service_group': account}
            result = subprocess.run(['bash', '-eu', '-c', mock_commands + provision],
                                    env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn(f'-u {account} -- awx-manage register_queue --queuename default --hostnames test-node', result.stdout)
            self.assertIn(f'-u {account} -- awx-manage register_queue --queuename controlplane --hostnames test-node', result.stdout)
            self.assertIn('awx-manage register_default_execution_environments', result.stdout)
        self.assertIn('DEFAULT_CONTROL_PLANE_QUEUE_NAME', provision)
        self.assertIn('get_control_plane_execution_environment()', provision)
        self.assertIn("settings.DEFAULT_CONTAINER_RUN_OPTIONS = ['--network', 'pasta']", provision)
        failed = subprocess.run(['bash', '-eu', '-c', mock_commands + provision],
                                env={**os.environ, 'service_user': 'taap', 'service_group': 'taap',
                                     'FAIL_CHECK': '1'}, capture_output=True, text=True)
        self.assertNotEqual(failed.returncode, 0)

    def test_awx_test_container_network_install_is_idempotent(self):
        script = Path(vm_tests.__file__).with_name('awx_test_setup.sh').read_text()
        network = script.split('step "Configuring container networking"\n', 1)[1].split(
            '\nstep "Configuring AWX user session"', 1)[0]
        flag, installs = self.tmp / 'pasta', self.tmp / 'installs'
        mocks = '''
command() { [[ "$*" == '-v pasta' && -f "$PASTA_FLAG" ]]; }
dnf() { [[ "$*" == '-y install passt' ]] || return 1; touch "$PASTA_FLAG"; echo install >> "$INSTALLS"; }
'''
        env = {**os.environ, 'PASTA_FLAG': str(flag), 'INSTALLS': str(installs)}
        for _ in range(2):
            result = subprocess.run(['bash', '-eu', '-c', mocks + network], env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(installs.read_text().splitlines(), ['install'])

    def test_awx_user_session_is_enabled_before_services(self):
        script = Path(vm_tests.__file__).with_name('awx_test_setup.sh').read_text()
        session = script.split('step "Configuring AWX user session"\n', 1)[1].split(
            '\nstep "Configuring container user namespaces"', 1)[0]
        session = session.replace('/run/user/', '"$TEST_RUNTIME"/').replace(
            '/etc/systemd/system/', '"$TEST_SYSTEMD"/')
        runtime = self.tmp / 'run'
        (runtime / '991').mkdir(parents=True)
        bus = socket.socket(socket.AF_UNIX)
        self.addCleanup(bus.close)
        bus.bind(str(runtime / '991' / 'bus'))
        calls = self.tmp / 'calls'
        mocks = '''
id() { [[ "$*" == "-u $service_user" ]] || return 1; echo 991; }
loginctl() { printf 'loginctl %s\\n' "$*" >> "$CALLS"; }
systemctl() { printf 'systemctl %s\\n' "$*" >> "$CALLS"; }
'''
        for account in ('awx', 'taap'):
            calls.unlink(missing_ok=True)
            env = {**os.environ, 'TEST_RUNTIME': str(runtime), 'TEST_SYSTEMD': str(self.tmp / 'systemd'),
                   'CALLS': str(calls), 'service_user': account, 'service_prefix': account}
            result = subprocess.run(['bash', '-eu', '-c', mocks + session], env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(calls.read_text().splitlines(),
                             [f'loginctl enable-linger {account}', 'systemctl start user@991.service'])
            for service in (f'{account}-dispatcher', f'{account}-receptor'):
                dropin = self.tmp / 'systemd' / f'{service}.service.d' / 'reqpm-user-manager.conf'
                self.assertEqual(dropin.read_text(), '[Unit]\nRequires=user@991.service\nAfter=user@991.service\n')

    def test_awx_subordinate_ranges_avoid_existing_allocations(self):
        script = Path(vm_tests.__file__).with_name('awx_test_setup.sh').read_text()
        code = script.split('step "Configuring container user namespaces"\npython3 - "$service_user" <<\'PY\'\n', 1)[1].split(
            '\nPY\n', 1)[0]
        contents = {'/etc/subuid': 'other:100000:65536\n',
                    '/etc/subgid': 'other:100000:131072\n'}
        def read_text(path):
            return contents[str(path)]

        with patch('pathlib.Path.read_text', read_text), \
                patch('pwd.getpwnam', return_value=SimpleNamespace(pw_uid=991)), \
                patch.object(sys, 'argv', ['setup', 'taap']), \
                patch('subprocess.run') as run:
            exec(compile(code, '<AWX subordinate IDs>', 'exec'), {})
            self.assertEqual(run.call_args_list[0].args[0],
                             ['usermod', '--add-subuids', '165536-231071',
                              '--add-subgids', '231072-296607', 'taap'])
            self.assertIn('podman system migrate', run.call_args_list[1].args[0][-1])
            contents['/etc/subuid'] += 'taap:165536:65536\n'
            contents['/etc/subgid'] += '991:231072:65536\n'
            run.reset_mock()
            exec(compile(code, '<AWX subordinate IDs>', 'exec'), {})
            run.assert_not_called()
            contents['/etc/subuid'] = 'taap:100000:100\n'
            with self.assertRaisesRegex(RuntimeError, 'no sufficiently large'):
                exec(compile(code, '<AWX subordinate IDs>', 'exec'), {})

    def test_awx_user_session_requires_systemd_cgroup_manager(self):
        script = Path(vm_tests.__file__).with_name('awx_test_setup.sh').read_text()
        section = script.split('step "Configuring container user namespaces"\n', 1)[1]
        check = section.split('\nPY\n', 1)[1].split('\nstep "Configuring Valkey Unix socket"', 1)[0]
        mock = 'runuser() { printf "%s\\n" "$TEST_MANAGER"; }\n'
        for manager, expected in (('systemd', 0), ('cgroupfs', 1)):
            result = subprocess.run(['bash', '-eu', '-c', mock + check],
                                    env={**os.environ, 'TEST_MANAGER': manager, 'service_user': 'taap'},
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, expected, result.stderr)

    def test_awx_test_organization_default_is_idempotent_and_preserves_conflicts(self):
        script = Path(vm_tests.__file__).with_name('awx_test_setup.sh').read_text()
        code = script.split('runuser -u "$service_user" -- awx-manage shell <<\'PY\'\n', 1)[1].split('\nPY\n', 1)[0]
        org = SimpleNamespace(pk=10, default_environment_id=None, default_environment=None, save=MagicMock())
        ee = SimpleNamespace(pk=42, organization_id=10, image='quay.io/ansible/awx-ee:latest', pull='always')
        models = ModuleType('awx.main.models')
        models.Organization = SimpleNamespace(objects=MagicMock())
        models.ExecutionEnvironment = SimpleNamespace(objects=MagicMock())
        models.Organization.objects.get_or_create.return_value = (org, True)
        models.ExecutionEnvironment.objects.get_or_create.return_value = (ee, True)
        models.ExecutionEnvironment.objects.filter.return_value.first.return_value = None
        models.ExecutionEnvironment.objects.filter.return_value.exists.return_value = False
        modules = {'awx': ModuleType('awx'), 'awx.main': ModuleType('awx.main'),
                   'awx.main.models': models}
        with patch.dict(sys.modules, modules), patch('django.db.transaction.atomic'):
            exec(compile(code, '<AWX test defaults>', 'exec'), {})
            models.ExecutionEnvironment.objects.get_or_create.assert_called_with(
                name='AWX-EE',
                defaults={'organization': org, 'image': 'quay.io/ansible/awx-ee:latest', 'pull': 'always'},
            )
            self.assertIs(org.default_environment, ee)
            org.default_environment_id = ee.pk
            exec(compile(code, '<AWX test defaults>', 'exec'), {})
            org.save.assert_called_once_with(update_fields=['default_environment'])
            models.ExecutionEnvironment.objects.filter.return_value.first.return_value = SimpleNamespace(organization_id=11)
            exec(compile(code, '<AWX test defaults>', 'exec'), {})
            self.assertEqual(models.ExecutionEnvironment.objects.get_or_create.call_args.kwargs['name'], 'Test AWX-EE')
            org.default_environment_id = 99
            with self.assertRaisesRegex(RuntimeError, 'different default'):
                exec(compile(code, '<AWX test defaults>', 'exec'), {})
            org.default_environment_id = ee.pk
            ee.pull = 'never'
            with self.assertRaisesRegex(RuntimeError, 'different settings'):
                exec(compile(code, '<AWX test defaults>', 'exec'), {})

    @patch('backend.apps.releases.views.celery_app.send_task')
    def test_start_and_stop_preserve_logs_and_prevent_duplicate_vms(self, start):
        url = f'/api/releases/{self.release.pk}/test/'
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(url, {}, format='json')
        self.assertEqual(response.status_code, 202, response.data)
        start.assert_called_once_with('releases.start_test', args=[response.data['id']])
        test = ReleaseTest.objects.get(pk=response.data['id'])
        self.assertEqual(test.build_id, self.build.pk)
        self.assertEqual(self.client.post(url, {}, format='json').status_code, 409)
        other = self.make_release(name='other-release')
        ReleaseBuild.objects.create(release=other, version='1', status='completed',
                                    rhel_version='10', repo_path='/tmp/repo', rpm_files=['/tmp/rpm'])
        self.assertEqual(self.client.post(f'/api/releases/{other.pk}/test/', {}, format='json').status_code, 409)
        test.log = 'Installation output'
        test.save()
        with patch('backend.apps.releases.views.celery_app.send_task') as stop:
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(f'/api/releases/{self.release.pk}/stop_test/', {}, format='json')
            self.assertEqual(response.status_code, 202)
            stop.assert_called_once_with('releases.stop_test', args=[test.pk])
        test.refresh_from_db()
        self.assertEqual(test.status, 'stopping')
        self.assertEqual(test.log, 'Installation output')

    def test_test_requires_completed_el10_and_project_access(self):
        self.build.rhel_version = '9'
        self.build.save()
        url = f'/api/releases/{self.release.pk}/test/'
        self.assertEqual(self.client.post(url, {}, format='json').status_code, 400)
        other = get_user_model().objects.create_user(username='no-access', email='no-access@example.com')
        self.client.force_authenticate(other)
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.client.post(url, {}, format='json').status_code, 404)
        self.assertEqual(self.client.post(f'/api/releases/{self.release.pk}/stop_test/', {},
                                          format='json').status_code, 404)

    def test_broker_failure_is_visible_and_remains_stoppable(self):
        from kombu.exceptions import OperationalError

        with patch('backend.apps.releases.views.celery_app.send_task',
                   side_effect=OperationalError('unavailable')):
            with self.assertRaisesMessage(ValidationError, 'Unable to queue VM task'):
                with self.captureOnCommitCallbacks(execute=True):
                    self.client.post(f'/api/releases/{self.release.pk}/test/', {}, format='json')
        test = ReleaseTest.objects.get(release=self.release)
        self.assertEqual(test.status, 'failed')
        self.assertTrue(test.active)
        self.assertIn('Unable to queue VM task', test.log)
        with patch('backend.apps.releases.views.celery_app.send_task') as dispatch:
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(f'/api/releases/{self.release.pk}/stop_test/', {}, format='json')
        self.assertEqual(response.status_code, 202)
        dispatch.assert_called_once_with('releases.stop_test', args=[test.pk])

    def test_active_test_blocks_build_and_delete(self):
        ReleaseTest.objects.create(release=self.release, build=self.build)
        self.assertEqual(self.client.post(f'/api/releases/{self.release.pk}/build/', {}).status_code, 409)
        self.assertEqual(self.client.delete(f'/api/releases/{self.release.pk}/').status_code, 400)

    def test_database_enforces_one_active_test_and_reuses_slot(self):
        test = ReleaseTest.objects.create(release=self.release, build=self.build)
        with self.assertRaises(IntegrityError), transaction.atomic():
            ReleaseTest.objects.create(release=self.release, build=self.build)
        with self.assertRaises(IntegrityError), transaction.atomic():
            ReleaseTest.objects.filter(pk=test.pk).update(active=False)
        ReleaseTest.objects.filter(pk=test.pk).update(active=False, slot=None)
        ReleaseTest.objects.create(release=self.release, build=self.build)

    @patch('backend.apps.releases.vm_tests.provision', side_effect=vm_tests.VMTestError('Boot failed'))
    def test_worker_failure_is_visible_and_stoppable(self, provision):
        test = ReleaseTest.objects.create(release=self.release, build=self.build)
        vm_tests.start_release_test.run(test.pk)
        test.refresh_from_db()
        self.assertTrue(test.active)
        self.assertEqual(test.status, 'failed')
        self.assertIn('Boot failed', test.log)
        self.assertIn('Boot failed', test.status_message)

    def test_guest_password_is_redacted_from_failures(self):
        test = ReleaseTest.objects.create(release=self.release, build=self.build)
        root = vm_tests.test_root(test)
        root.parent.mkdir(mode=0o755)
        root.mkdir(mode=0o755)
        private = root / 'private'
        private.mkdir(mode=0o700)
        secret = 'generated-test-password'
        (private / 'admin-password').write_text(secret)
        with patch.object(vm_tests, 'provision', side_effect=vm_tests.VMTestError(secret)):
            with self.assertLogs(vm_tests.logger, level='ERROR') as logs:
                vm_tests.start_release_test.run(test.pk)
        test.refresh_from_db()
        self.assertNotIn(secret, test.log + test.status_message + ''.join(logs.output))
        self.assertIn('[redacted]', test.status_message)

    @patch('backend.apps.releases.vm_tests.cleanup')
    @patch('backend.apps.releases.vm_tests.provision')
    def test_stop_before_provisioning_never_creates_vm(self, provision, cleanup):
        test = ReleaseTest.objects.create(release=self.release, build=self.build, status='stopping')
        vm_tests.start_release_test.run(test.pk)
        provision.assert_not_called()
        cleanup.assert_called_once()

    @patch('backend.apps.releases.vm_tests.run')
    @patch('backend.apps.releases.vm_tests.virsh')
    def test_cleanup_removes_only_owned_resources_and_preserves_logs(self, virsh, run):
        test = ReleaseTest.objects.create(release=self.release, build=self.build, status='stopping')
        root = vm_tests.test_root(test)
        root.mkdir(parents=True)
        (root / 'guest.qcow2').write_bytes(b'disk')
        private = root / 'private'
        private.mkdir()
        (private / 'key').write_text('test-key')
        sibling = root.parent / 'unrelated'
        sibling.mkdir()
        (sibling / 'keep').write_text('keep')
        xml = f'<domain><uuid>{test.token}</uuid></domain>'
        def result(_test, *args, **kwargs):
            if args[0] in ('dumpxml', 'net-dumpxml'):
                return xml
            if args[0] in ('list', 'net-list'):
                return test.resource_name + '\n'
            return ''
        virsh.side_effect = result
        run.return_value = ''
        vm_tests.cleanup(test)
        test.refresh_from_db()
        self.assertEqual(test.status, 'stopped')
        self.assertFalse(test.active)
        self.assertFalse((root / 'guest.qcow2').exists())
        self.assertFalse(private.exists())
        self.assertTrue((sibling / 'keep').exists())
        self.assertIn('Stop complete', test.log)
        self.assertTrue(any(call.args[1:3] == ('destroy', test.resource_name) for call in virsh.call_args_list))

    @patch('backend.apps.releases.vm_tests.run', return_value='')
    @patch('backend.apps.releases.vm_tests.virsh')
    def test_cleanup_refuses_other_owners_and_can_be_retried(self, virsh, run):
        test = ReleaseTest.objects.create(release=self.release, build=self.build, status='stopping')
        virsh.side_effect = [test.resource_name, '<domain><uuid>different-owner</uuid></domain>']
        vm_tests.stop_release_test.run(test.pk)
        test.refresh_from_db()
        self.assertTrue(test.active)
        self.assertEqual(test.status, 'failed')
        self.assertIn('ownership UUID', test.status_message)

    @patch('backend.apps.releases.vm_tests.run')
    def test_bad_image_checksum_is_rejected(self, run):
        test = ReleaseTest.objects.create(release=self.release, build=self.build)
        digest = hashlib.sha256(b'expected').hexdigest()
        def download(_test, args, **kwargs):
            Path(args[args.index('--output') + 1]).write_bytes(b'wrong')
            return ''
        run.side_effect = download
        with override_settings(REQPM={**settings.REQPM, 'RELEASE_TEST_IMAGE_SHA256': digest}):
            with self.assertRaisesRegex(vm_tests.VMTestError, 'checksum mismatch'):
                vm_tests.ensure_image(test)

    def test_command_failure_and_cancellation_are_explicit(self):
        test = ReleaseTest.objects.create(release=self.release, build=self.build)
        with self.assertRaisesRegex(vm_tests.VMTestError, 'failed'):
            vm_tests.run(test, [sys.executable, '-c', 'print("failure evidence"); raise SystemExit(2)'])
        test.refresh_from_db()
        self.assertIn('failure evidence', test.log)
        test.status = 'stopping'
        test.save()
        with self.assertRaises(vm_tests.TestCancelled):
            vm_tests.run(test, [sys.executable, '-c', 'print("should not run")'])

    def test_test_link_and_credentials_only_exposed_when_ready(self):
        test = ReleaseTest.objects.create(release=self.release, build=self.build, web_port=18043)
        context = {'request': self.client.get(f'/api/releases/{self.release.pk}/test/').wsgi_request}
        self.assertIsNone(ReleaseTestSerializer(test, context=context).data['web_url'])
        test.status = 'ready'
        password = vm_tests.test_root(test) / 'private' / 'admin-password'
        password.parent.mkdir(parents=True)
        password.write_text('test-only')
        data = ReleaseTestSerializer(test, context=context).data
        self.assertEqual(data['web_url'], 'https://testserver:18043/')
        self.assertEqual(data['login_username'], 'admin')
        self.assertEqual(data['login_password'], 'test-only')
