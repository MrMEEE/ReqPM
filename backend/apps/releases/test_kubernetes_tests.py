from unittest.mock import MagicMock, patch

from django.conf import settings
from django.test import override_settings

from backend.apps.releases import kubernetes_tests, vm_tests
from backend.apps.releases.models import ReleaseBuild, ReleaseTest
from backend.apps.releases.test_releases import ReleaseTestBase
from backend.apps.releases.serializers import ReleaseTestSerializer


class KubernetesReleaseTests(ReleaseTestBase):
    def setUp(self):
        super().setUp()
        self.release = self.make_release()
        repo = self.tmp / 'results' / 'releases' / str(self.release.pk) / 'repo' / '1' / 'el10'
        (repo / 'repodata').mkdir(parents=True)
        (repo / 'repodata' / 'repomd.xml').write_text('<repomd/>')
        self.build = ReleaseBuild.objects.create(
            release=self.release, version='1', status='completed',
            rhel_version='10', repo_path=str(repo), rpm_files=['/tmp/release.rpm'],
            template={'label': 'Demo', 'test': {
                'rhel_version': '10', 'script': 'echo setup',
                'web': {'port': 8443, 'health_path': '/ping', 'username': 'root'},
                'vm': {}, 'container': {'image': '', 'memory_gb': 6},
            }},
        )
        self.test = ReleaseTest.objects.create(release=self.release, build=self.build)
        override = override_settings(REQPM={
            **settings.REQPM, 'RELEASE_TEST_BACKEND': 'kubernetes',
            'RELEASE_TEST_VM_DIR': str(self.tmp / 'tests'),
            'RELEASE_REPOSITORY_DIR': str(self.tmp / 'results' / 'releases'),
            'RELEASE_TEST_RESULTS_PATH': str(self.tmp / 'results'),
            'RELEASE_TEST_NAMESPACE': 'reqpm',
            'RELEASE_TEST_ROUTE_DOMAIN': 'apps.example.test',
        })
        override.enable()
        self.addCleanup(override.disable)

    def test_test_container_installs_rpms_and_runs_template_test(self):
        core, routes = MagicMock(), MagicMock()
        root = vm_tests.test_root(self.test)
        root.mkdir(parents=True)
        with patch.object(kubernetes_tests, '_clients', return_value=('reqpm', core, routes)), \
                patch.object(kubernetes_tests, '_wait_pod'), \
                patch.object(kubernetes_tests, '_exec') as execute, \
                patch.object(vm_tests, 'run', return_value='taap\n'):
            kubernetes_tests.provision_and_test(self.test, root)
        self.test.refresh_from_db()
        self.assertEqual(self.test.status, 'ready')
        pod = core.create_namespaced_pod.call_args.args[1]
        self.assertFalse(pod['spec']['automountServiceAccountToken'])
        self.assertTrue(pod['spec']['containers'][0]['securityContext']['privileged'])
        commands = [call.args[3] for call in execute.call_args_list]
        install = commands.index(['dnf', '-y', 'install', 'taap'])
        self.assertTrue(any('rm -f /etc/rpm/macros.image-language-conf' in str(command)
                            for command in commands[:install]))
        route = routes.create_namespaced_custom_object.call_args.args[4]
        self.assertEqual(route['spec']['tls']['termination'], 'passthrough')
        data = ReleaseTestSerializer(self.test).data
        self.assertNotIn('host', route['spec'])
        self.assertEqual(data['web_url'], f'https://{self.test.resource_name}-reqpm.apps.example.test/')
        self.assertEqual(data['login_username'], 'root')
        self.assertEqual(pod['spec']['containers'][0]['ports'][0]['containerPort'], 8443)
        self.assertEqual(pod['spec']['containers'][0]['resources']['limits']['memory'], '6Gi')
        self.assertTrue(any('https://127.0.0.1:8443/ping' in str(call.args) for call in execute.call_args_list))
        self.assertNotEqual(data['login_password'], 'admin')
        self.assertTrue(any(call.kwargs.get('stdin') == data['login_password'] + '\n'
                            for call in execute.call_args_list))
        self.assertFalse(any(data['login_password'] in str(call.args) for call in execute.call_args_list))

    def test_cleanup_rejects_resource_with_wrong_owner(self):
        core, routes = MagicMock(), MagicMock()
        routes.get_namespaced_custom_object.return_value = {
            'metadata': {'uid': 'other', 'labels': {'reqpm-test-token': 'other'}},
        }
        with patch.object(kubernetes_tests, '_clients', return_value=('reqpm', core, routes)):
            with self.assertRaisesRegex(vm_tests.VMTestError, 'ownership UUID'):
                kubernetes_tests.cleanup(self.test)
        routes.delete_namespaced_custom_object.assert_not_called()
        core.delete_namespaced_pod.assert_not_called()

    def test_test_container_rejects_versions_the_template_does_not_test(self):
        self.build.rhel_version = '9'
        self.build.save(update_fields=['rhel_version'])
        with patch.object(kubernetes_tests, '_clients') as clients:
            with self.assertRaisesRegex(vm_tests.VMTestError, 'no test for this EL version'):
                kubernetes_tests.provision_and_test(self.test, vm_tests.test_root(self.test))
        clients.assert_not_called()

    def test_worker_selects_kubernetes_without_changing_libvirt(self):
        with patch.object(kubernetes_tests, 'provision_and_test') as provision, \
                patch.object(vm_tests, 'provision') as libvirt:
            vm_tests.start_release_test.run(self.test.pk)
        provision.assert_called_once()
        libvirt.assert_not_called()
