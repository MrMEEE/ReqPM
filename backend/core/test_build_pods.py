"""Running Mock builds in their own Kubernetes pods."""
import json
import os
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from django.test import SimpleTestCase

from backend.plugins.builders import pod
from backend.plugins.builders.base import BuildResult
from backend.plugins.builders.mock import MockBuilder


def _worker():
    def volume(name, claim=None):
        source = SimpleNamespace(claim_name=claim) if claim else None
        return SimpleNamespace(name=name, persistent_volume_claim=source)

    return SimpleNamespace(
        metadata=SimpleNamespace(name='reqpm-builds-abc', uid='uid-1'),
        spec=SimpleNamespace(
            containers=[SimpleNamespace(
                name='builds', image='registry/reqpm-server:latest',
                volume_mounts=[
                    SimpleNamespace(name='work', mount_path='/work'),
                    SimpleNamespace(name='cache', mount_path='/work/cache'),
                    SimpleNamespace(name='token', mount_path='/var/run/secrets'),
                ],
            )],
            volumes=[volume('work', 'reqpm-work'), volume('cache'), volume('token')],
        ),
        status=SimpleNamespace(container_statuses=[SimpleNamespace(
            name='builds', image_id='registry/reqpm-server@sha256:1234',
        )]),
    )


class BuildPodTests(SimpleTestCase):
    def test_build_pod_access_verifies_list_and_delete_permissions(self):
        core = mock.Mock()
        auth = mock.Mock()
        auth.create_self_subject_access_review.return_value.status.allowed = True
        with mock.patch.object(pod, '_clients', return_value=('reqpm', core)), \
                mock.patch('kubernetes.client.AuthorizationV1Api', return_value=auth):
            pod.verify_build_pod_access()
        core.list_namespaced_pod.assert_called_once_with(
            'reqpm', label_selector='app=reqpm-build,reqpm/package-id', limit=1,
        )
        review = auth.create_self_subject_access_review.call_args.args[0]
        self.assertEqual(review.spec.resource_attributes.namespace, 'reqpm')
        self.assertEqual(review.spec.resource_attributes.resource, 'pods')
        self.assertEqual(review.spec.resource_attributes.verb, 'delete')

    def test_build_pod_access_rejects_denied_delete(self):
        core = mock.Mock()
        auth = mock.Mock()
        auth.create_self_subject_access_review.return_value.status.allowed = False
        with mock.patch.object(pod, '_clients', return_value=('reqpm', core)), \
                mock.patch('kubernetes.client.AuthorizationV1Api', return_value=auth):
            with self.assertRaisesRegex(PermissionError, 'cannot delete build pods'):
                pod.verify_build_pod_access()

    def test_cancellation_waits_for_pods_to_disappear(self):
        core = mock.Mock()
        build = SimpleNamespace(metadata=SimpleNamespace(name='build-7'))
        core.list_namespaced_pod.side_effect = [
            SimpleNamespace(items=[build]), SimpleNamespace(items=[build]), SimpleNamespace(items=[]),
        ]
        with mock.patch.object(pod, '_clients', return_value=('reqpm', core)), \
                mock.patch.object(pod.time, 'sleep') as sleep:
            pod.delete_build_pods(7, wait=True)
        core.delete_namespaced_pod.assert_called_once_with('build-7', 'reqpm', grace_period_seconds=5)
        sleep.assert_called_once_with(1)

    def test_cancellation_surfaces_pod_deletion_failure(self):
        from kubernetes.client.exceptions import ApiException

        core = mock.Mock()
        core.list_namespaced_pod.return_value.items = [SimpleNamespace(metadata=SimpleNamespace(name='build-7'))]
        core.delete_namespaced_pod.side_effect = ApiException(status=403)
        with mock.patch.object(pod, '_clients', return_value=('reqpm', core)):
            with self.assertRaises(ApiException):
                pod.delete_build_pods(7, wait=True)

    def test_cancellation_times_out_if_a_pod_does_not_stop(self):
        core = mock.Mock()
        core.list_namespaced_pod.return_value.items = [SimpleNamespace(metadata=SimpleNamespace(name='build-7'))]
        with mock.patch.object(pod, '_clients', return_value=('reqpm', core)), \
                mock.patch.object(pod.time, 'monotonic', side_effect=[0, 21]):
            with self.assertRaisesRegex(TimeoutError, 'have not stopped'):
                pod.delete_build_pods(7, wait=True)

    def test_active_build_discovery_includes_draining_workers_but_not_own_or_finished_pods(self):
        def build(pk, phase='Running', owner='old-worker', deleting=None):
            return SimpleNamespace(
                metadata=SimpleNamespace(
                    labels={pod.PACKAGE_LABEL: str(pk)}, deletion_timestamp=deleting,
                    owner_references=[SimpleNamespace(name=owner)],
                ),
                status=SimpleNamespace(phase=phase),
            )
        core = mock.Mock()
        core.list_namespaced_pod.return_value.items = [
            build(1), build(2, 'Pending'), build(3, 'Succeeded'),
            build(4, owner='new-worker'), build(5, deleting='now'),
        ]
        with mock.patch.object(pod, '_clients', return_value=('reqpm', core)):
            self.assertEqual(pod.active_build_package_ids(exclude_worker='new-worker'), {1, 2})
            self.assertEqual(pod.active_build_package_ids(), {1, 2, 4})

    def test_pod_name_contains_the_package_and_is_a_valid_name(self):
        name = pod.pod_name('/x/python3-Azure_Key.Vault-4.10.0-1.el10.src.rpm')

        self.assertRegex(name, r'^reqpm-build-python3-azure-key-vault-[0-9a-f]{6}$')
        self.assertLessEqual(len(pod.pod_name(f'/x/{"a-" * 60}-1-1.src.rpm')), 63)

    def test_manifest_shares_only_persistent_volumes_and_no_credentials(self):
        spec = pod.pod_manifest('p', _worker(), '/work/r.json', 7, '2G', '4Gi')['spec']
        container = spec['containers'][0]

        self.assertEqual(container['image'], 'registry/reqpm-server@sha256:1234')
        self.assertEqual(container['volumeMounts'], [{'name': 'work', 'mountPath': '/work'}])
        self.assertFalse(spec['automountServiceAccountToken'])
        self.assertNotIn('envFrom', container)
        # The request may never exceed the configured limit.
        self.assertEqual(container['resources']['limits']['memory'], '2Gi')
        self.assertEqual(container['resources']['requests']['memory'], '2Gi')
        self.assertEqual(container['resources']['limits']['cpu'], '1')
        self.assertEqual(spec['topologySpreadConstraints'][0]['whenUnsatisfiable'], 'DoNotSchedule')

        small = pod.pod_manifest('p', _worker(), '/work/r.json', 7, '2G', '1Gi', '250m')
        resources = small['spec']['containers'][0]['resources']
        self.assertEqual(resources['requests']['cpu'], '250m')
        self.assertEqual(container['resources']['requests']['cpu'], '1')
        self.assertEqual(container['resources']['limits']['ephemeral-storage'], '20Gi')

    def test_compiler_jobs_follow_the_cpu_limit(self):
        requests = []

        def wait(_core, _namespace, name):
            requests.append(json.loads((self.root / f'{name}.request.json').read_text()))

        core = mock.MagicMock()
        core.read_namespaced_pod.return_value = _worker()
        with mock.patch.object(pod, '_clients', return_value=('reqpm', core)), \
                mock.patch.object(pod, '_wait_for_pod', side_effect=wait), \
                mock.patch.dict('os.environ', {'POD_NAME': 'reqpm-builds-abc'}):
            pod.build_rpm_in_pod(
                {'srpm_path': 'demo-1-1.src.rpm', 'output_dir': str(self.root / 'RPMS')},
                memory_limit='8G', memory_request='1Gi', cpu_limit='1500m',
            )

        self.assertEqual(requests[0]['jobs'], 2)

    def test_pod_evicted_for_disk_use_is_reported_as_out_of_disk(self):
        finished = SimpleNamespace(status=SimpleNamespace(
            container_statuses=[], reason='Evicted',
            message='Pod ephemeral local storage usage exceeds the total limit of containers 20Gi.',
        ))

        outcome = self._run(finished)

        self.assertEqual(outcome.resource_failure, 'disk')

    def _run(self, finished_pod, result=None):
        core = mock.MagicMock()
        core.read_namespaced_pod_log.return_value = 'last output'
        core.read_namespaced_pod.return_value = _worker()

        def wait(_core, _namespace, name):
            if result:
                (self.root / f'{name}.result.json').write_text(json.dumps(result))
            return finished_pod

        with mock.patch.object(pod, '_clients', return_value=('reqpm', core)), \
                mock.patch.object(pod, '_wait_for_pod', side_effect=wait), \
                mock.patch.dict('os.environ', {'POD_NAME': 'reqpm-builds-abc'}):
            outcome = pod.build_rpm_in_pod(
                {'srpm_path': 'demo-1-1.src.rpm', 'output_dir': str(self.root / 'RPMS')},
                memory_limit='8G', memory_request='1Gi',
            )
        core.create_namespaced_pod.assert_called_once()
        core.delete_namespaced_pod.assert_called_once()
        self.assertEqual(list(self.root.glob('*.json')), [])
        return outcome

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def test_returns_the_result_written_by_the_pod_and_removes_it(self):
        outcome = self._run(None, {'success': True, 'rpm_paths': ['a.rpm']})

        self.assertTrue(outcome.success)
        self.assertEqual(outcome.rpm_paths, ['a.rpm'])

    def test_out_of_memory_pod_is_reported_with_its_log(self):
        terminated = SimpleNamespace(reason='OOMKilled')
        finished = SimpleNamespace(status=SimpleNamespace(container_statuses=[
            SimpleNamespace(state=SimpleNamespace(terminated=terminated)),
        ]))

        outcome = self._run(finished)

        self.assertFalse(outcome.success)
        self.assertEqual(outcome.error_message, 'Build pod ran out of memory (limit 8Gi)')
        self.assertEqual(outcome.resource_failure, 'oom')
        self.assertIn('last output', outcome.log_output)

    def test_pod_past_its_deadline_is_reported_as_a_timeout(self):
        finished = SimpleNamespace(status=SimpleNamespace(
            container_statuses=[], reason='DeadlineExceeded', message='',
        ))

        outcome = self._run(finished)

        self.assertEqual(outcome.error_message, 'Build timed out after 240 minutes')
        self.assertEqual(outcome.resource_failure, 'timeout')

    def test_kubernetes_executor_dispatches_without_running_mock_locally(self):
        builder = MockBuilder(SimpleNamespace(REQPM={'BUILD_EXECUTOR': 'kubernetes'}))
        with mock.patch.object(pod, 'build_rpm_in_pod', return_value=BuildResult(success=True)) as run, \
                mock.patch.object(builder, '_run_mock_command') as local:
            builder.build_rpm('a.src.rpm', 'target', 'x86_64', '/out', package_id=3, unique_ext='u')

        local.assert_not_called()
        self.assertEqual(run.call_args.kwargs['package_id'], 3)
        self.assertNotIn('package_id', run.call_args.args[0])

    def test_pod_entrypoint_writes_the_build_result(self):
        request = self.root / 'r.json'
        request.write_text(json.dumps({
            'result_path': str(self.root / 'r.result.json'),
            'output_dir': str(self.root), 'srpm_path': 'a.src.rpm',
        }))
        failed = BuildResult(success=False, error_message='nope')
        self.addCleanup(os.umask, os.umask(0o022))

        def build(**_kwargs):
            (self.root / 'RPMS').mkdir()
            return failed

        with mock.patch.object(MockBuilder, 'build_rpm', side_effect=build):
            self.assertEqual(pod.main(str(request)), 1)

        # Other pods can only remove build files that are group-writable.
        self.assertTrue((self.root / 'RPMS').stat().st_mode & 0o020)
        written = json.loads((self.root / 'r.result.json').read_text())
        self.assertEqual(written['error_message'], 'nope')

    def test_prepare_output_is_written_by_the_builder_rather_than_mock(self):
        builder = MockBuilder(SimpleNamespace(REQPM={}))
        output = self.root / 'sources' / '.reqpm-output'
        output.parent.mkdir()
        self.addCleanup(os.umask, os.umask(0o002))

        def run(args, timeout=None):
            if '--copyout' in args:
                target = Path(args[-1])
                # Mock's group cannot write next to the sources on the shared volume.
                self.assertNotEqual(target.parent, output.parent)
                target.mkdir(mode=0o755)
                (target / 'vendor.tar.gz').write_text('data')
                (target / 'vendor.tar.gz').chmod(0o644)
            return 0, '', ''

        with mock.patch.object(builder, '_run_mock_command', side_effect=run), \
                mock.patch.object(builder, '_ensure_gpg_keys_updated'):
            success, _log = builder.run_prepare(
                script='true', target='target', packages=[], environment={},
                resources_archive=None, output_dir=str(output),
            )

        self.assertTrue(success)
        self.assertEqual((output / 'vendor.tar.gz').read_text(), 'data')
        # Other pods can only remove prepare output that is group-writable.
        self.assertTrue(output.stat().st_mode & 0o020)
        self.assertTrue((output / 'vendor.tar.gz').stat().st_mode & 0o020)
