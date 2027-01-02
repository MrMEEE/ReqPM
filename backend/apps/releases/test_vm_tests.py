import hashlib
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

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
            template={'label': 'Demo', 'test': {
                'rhel_version': '10', 'script': 'echo setup\n',
                'web': {'port': 8443, 'health_path': '/ping', 'username': 'admin'},
                'vm': {'cpus': 2, 'memory_gb': 4, 'disk_gb': 30, 'image_url': '', 'image_sha256': ''},
                'container': {'image': '', 'memory_gb': 8},
            }},
        )
        self.client = APIClient()
        self.client.force_authenticate(self.user)

    def test_host_commands_do_not_inherit_worker_python(self):
        test = ReleaseTest.objects.create(release=self.release, build=self.build)
        command = ['/usr/bin/env', 'python3', '-c', 'import sys; print(sys.prefix)']
        expected = subprocess.check_output(['/usr/bin/python3', *command[2:]], text=True)
        with patch.dict(os.environ, {'PATH': f'{Path(sys.executable).parent}:{os.defpath}'}):
            self.assertEqual(vm_tests.run(test, command, log_output=False), expected)

    def test_install_runs_template_test_with_requested_credentials(self):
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
        self.assertEqual((root / 'private' / 'test.sh').read_text(), 'echo setup\n')
        self.assertTrue(any('bash /root/reqpm-test.sh' in call.args[1]
                            for call in guest.call_args_list))

    @patch('backend.apps.releases.views.celery_app.send_task')
    def test_release_without_a_test_definition_cannot_be_tested(self, start):
        self.build.template = {'label': 'Demo', 'test': None}
        self.build.save(update_fields=['template'])
        response = self.client.post(f'/api/releases/{self.release.pk}/test/', {}, format='json')
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn('defines no test', response.data['detail'])
        start.assert_not_called()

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
                                    rhel_version='10', repo_path='/tmp/repo', rpm_files=['/tmp/rpm'],
                                    template=self.build.template)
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
