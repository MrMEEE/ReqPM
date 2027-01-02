import tempfile
import time
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone

from backend.apps.builds import agent_api, remote
from backend.apps.builds.agent_api import token_hash
from backend.apps.builds.models import RemoteBuild, RemoteBuilder

BASE = '/api/builder-agent/'


@override_settings(REQPM={**settings.REQPM, 'BUILDER_REGISTRY': 'registry.example'})
class RemoteBuilderTests(TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.output = self.root / 'output'
        self.output.mkdir()
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        (self.root / 'secret').write_text('secret')
        self.builder = RemoteBuilder.objects.create(name='one', token_hash=token_hash('one'))
        self.other = RemoteBuilder.objects.create(name='two', token_hash=token_hash('two'))

    def queue(self, **fields):
        return RemoteBuild.objects.create(**{
            'package_id': 7, 'image': 'registry.example/reqpm/server@sha256:abc', 'timeout': 60,
            'worker_seen_at': timezone.now(),
            'request': {'output_dir': str(self.output), 'local_repo_dir': str(self.repo),
                        'srpm_path': str(self.root / 'a.src.rpm')},
            **fields,
        })

    def call(self, method, path, token='one', **kwargs):
        return getattr(self.client, method)(
            BASE + path, HTTP_AUTHORIZATION=f'Builder {token}', **kwargs,
        )

    def poll(self, token='one', **data):
        response = self.call('post', 'poll/', token, content_type='application/json', data={
            'protocol': 1, 'slots': 1, 'running': [], 'accept': True, **data,
        })
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def put(self, path, content, token='one'):
        return self.call('put', path, token, data=content,
                         content_type='application/octet-stream')

    def result(self, build, **body):
        return self.call('post', f'builds/{build.pk}/result/', data=body,
                         content_type='application/json')

    def test_claim_is_exclusive_and_needs_a_free_enabled_slot(self):
        build = self.queue()
        self.assertEqual(self.call('post', 'poll/', 'wrong').status_code, 401)
        self.assertIsNone(self.poll(slots=0)['build'])
        RemoteBuilder.objects.filter(pk=self.builder.pk).update(enabled=False)
        self.assertIsNone(self.poll()['build'])
        RemoteBuilder.objects.filter(pk=self.builder.pk).update(enabled=True)

        self.assertEqual(self.poll()['build']['id'], build.pk)
        self.assertIsNone(self.poll('two')['build'])
        self.assertEqual(self.put(f'builds/{build.pk}/logs/root.log/', b'x', 'two').status_code, 410)

    def test_only_selected_builder_can_claim_a_targeted_build(self):
        build = self.queue(requested_builder_id=self.builder.pk)
        self.assertIsNone(self.poll('two')['build'])
        self.assertEqual(self.poll()['build']['id'], build.pk)

    def test_targeted_build_never_falls_back_when_builder_does_not_claim(self):
        self.poll(accept=False)
        with patch.object(remote, 'builder_image', return_value='image@sha256:abc'), \
                patch.object(remote, 'POLL_SECONDS', 0), patch.object(remote, 'CLAIM_TIMEOUT', 0):
            result = remote.build_remotely(
                {'output_dir': str(self.output)}, package_id=7, memory_limit='8G', timeout=0,
                requested_builder_id=self.builder.pk,
            )
        self.assertFalse(result.success)
        self.assertIn('selected remote builder', result.error_message)
        self.assertEqual(result.resource_failure, 'builder')
        self.assertFalse(RemoteBuild.objects.exists())

    def test_targeted_build_waits_for_busy_builder_past_auto_claim_timeout(self):
        self.poll(accept=False)
        build = self.queue(requested_builder_id=self.builder.pk)
        calls = 0

        def claim_after_wait(_seconds):
            nonlocal calls
            calls += 1
            if calls == 2:
                RemoteBuild.objects.filter(pk=build.pk).update(
                    status=RemoteBuild.Status.FINISHED, builder=self.builder,
                    builder_seen_at=timezone.now(), result={'success': True},
                )

        with patch.object(remote.time, 'sleep', side_effect=claim_after_wait), \
                patch.object(remote, '_log'):
            result = remote._wait(build, time.time() - 31)
        self.assertTrue(result.success)
        self.assertEqual(calls, 2)

    def test_explicit_destination_routes_to_pod_or_selected_builder(self):
        from backend.plugins.builders.base import BuildResult
        from backend.plugins.builders.mock import MockBuilder

        builder = MockBuilder(settings)
        builder.executor = 'kubernetes'
        result = BuildResult(success=True)
        args = {'srpm_path': 'a.src.rpm', 'target': 'el9', 'arch': 'x86_64',
                'output_dir': str(self.output), 'package_id': 7}
        with patch('backend.apps.builds.remote.build_remotely', return_value=result) as dispatch, \
             patch('backend.plugins.builders.pod.build_rpm_in_pod', return_value=result) as pod:
            builder.build_rpm(**args, build_target='reqpm')
            dispatch.assert_not_called()
            pod.assert_called_once()
            pod.reset_mock()
            builder.build_rpm(**args, build_target=f'builder:{self.builder.pk}')
            self.assertEqual(dispatch.call_args.kwargs['requested_builder_id'], self.builder.pk)
            pod.assert_not_called()

    @override_settings(REQPM={**settings.REQPM, 'BUILD_EXECUTOR': 'kubernetes',
                              'BUILDER_REGISTRY': 'registry.example'})
    def test_package_build_selection_survives_queue_and_invalid_choice_is_rejected(self):
        from backend.apps.packages.models import Package, SpecFileRevision
        from backend.apps.projects.models import Project

        user = get_user_model().objects.create_user('owner', 'owner@example.invalid')
        project = Project.objects.create(name='project', owner=user, status='ready')
        package = Package.objects.create(project=project, name='demo', version='1')
        SpecFileRevision.objects.create(package=package, content='Name: demo', commit_message='Initial')
        self.poll(accept=False)
        self.client.force_login(user)
        config = {**settings.REQPM, 'BUILD_DIR': str(self.root)}
        with override_settings(REQPM=config):
            source = package.source_directory / 'demo-1.tar.gz'
            source.parent.mkdir(parents=True)
            source.write_bytes(b'archive')
            with patch('backend.apps.packages.tasks.build_single_package_task.delay') as enqueue, \
                    patch('backend.apps.packages.tasks.send_package_update'):
                response = self.client.post(f'/api/packages/{package.pk}/build_package/', {
                    'build_target': f'builder:{self.other.pk}',
                })
                self.assertEqual(response.status_code, 400)
                package.refresh_from_db()
                self.assertEqual(package.build_status, 'not_built')
                response = self.client.post(f'/api/packages/{package.pk}/build_package/', {
                    'build_target': f'builder:{self.builder.pk}',
                })
                self.assertEqual(response.status_code, 200)
                enqueue.assert_called_once_with(package.pk)
        package.refresh_from_db()
        self.assertEqual(package.build_target, f'builder:{self.builder.pk}')
        self.assertEqual(package.build_status, 'pending')

    @override_settings(REQPM={**settings.REQPM, 'BUILD_EXECUTOR': 'kubernetes',
                              'BUILDER_REGISTRY': 'registry.example'})
    def test_connected_builder_list_is_available_to_non_admins(self):
        user = get_user_model().objects.create_user('ordinary', 'ordinary@example.invalid')
        self.poll(accept=False)
        self.client.force_login(user)
        response = self.client.get('/api/builders/connected/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), [{'id': self.builder.pk, 'name': 'one'}])
        self.assertEqual(self.client.get('/api/builders/').status_code, 403)
        self.assertEqual(remote.validate_build_target(f'builder:{self.builder.pk}'), f'builder:{self.builder.pk}')
        with self.assertRaisesRegex(ValueError, 'disconnected'):
            remote.validate_build_target(f'builder:{self.other.pk}')
        with self.assertRaisesRegex(ValueError, 'Invalid'):
            remote.validate_build_target('builder:' + '9' * 40)

    def test_cancelled_build_is_stopped_and_refuses_uploads(self):
        build = self.queue()
        self.poll()
        remote.cancel_package_builds(7)

        self.assertEqual(self.poll(running=[build.pk], accept=False)['cancel'], [build.pk])
        self.assertEqual(self.put(f'builds/{build.pk}/output/a.rpm/', b'x').status_code, 410)

    def test_uploads_stay_inside_the_build_directories(self):
        build = self.queue()
        self.poll()
        base = f'builds/{build.pk}/'

        self.assertEqual(self.put(base + 'logs/root.log/?offset=0', b'hello').status_code, 204)
        self.put(base + 'logs/root.log/?offset=2', b'y')
        self.assertEqual((self.output / 'root.log').read_bytes(), b'hey')
        self.assertEqual(self.put(base + 'logs/other.log/', b'x').status_code, 404)
        self.assertEqual(self.put(base + 'output/script.sh/', b'x').status_code, 400)
        self.assertEqual(self.call('get', base + 'repo/?path=../secret').status_code, 404)

        missing = self.result(build, result={'success': True, 'rpm_paths': ['/x/a.rpm']})
        self.assertEqual(missing.status_code, 400)
        self.put(base + 'output/a.rpm/', b'rpm')
        accepted = self.result(build, result={'success': True, 'rpm_paths': ['/x/a.rpm']})
        self.assertEqual(accepted.status_code, 204)
        build.refresh_from_db()
        self.assertEqual(build.status, RemoteBuild.Status.FINISHED)
        self.assertEqual(build.result['rpm_paths'], [str(self.output / 'a.rpm')])

    def test_build_files_written_by_other_pods_are_looked_up_again(self):
        (self.root / 'a.src.rpm').write_bytes(b'srpm')
        build = self.queue()
        self.poll()
        base = f'builds/{build.pk}/'

        with patch.object(agent_api, '_look_again', wraps=agent_api._look_again) as look:
            self.assertEqual(self.call('get', base + 'srpm/').status_code, 200)
            self.call('get', base + 'files/')
            self.put(base + 'logs/root.log/?offset=0', b'log')
            self.put(base + 'output/a.rpm/', b'rpm')
        self.assertEqual(
            [call.args[0] for call in look.call_args_list],
            [self.root, self.repo / 'repodata', self.output, self.output],
        )

    def test_online_builders_add_capacity(self):
        from backend.apps.builds.concurrency import limiter

        base = limiter.max_concurrent
        self.poll(slots=3, accept=False)
        self.assertEqual(limiter.max_concurrent, base + 3)
        self.queue()
        self.assertEqual(remote.free_slots(), 2)
        RemoteBuilder.objects.update(last_seen_at=timezone.now() - timedelta(minutes=5))
        self.assertEqual(limiter.max_concurrent, base)

    def build_remotely(self):
        with patch.object(remote, 'builder_image', return_value='image@sha256:abc'), \
                patch.object(remote, 'POLL_SECONDS', 0), patch.object(remote, 'CLAIM_TIMEOUT', 0):
            return remote.build_remotely(
                {'output_dir': str(self.output)}, package_id=7, memory_limit='8G', timeout=60,
            )

    def test_build_falls_back_to_a_pod_when_no_builder_takes_it(self):
        self.assertIsNone(self.build_remotely())  # nothing connected
        self.poll(accept=False)
        self.assertIsNone(self.build_remotely())  # connected, but never claims
        self.assertFalse(RemoteBuild.objects.exists())

    def test_only_administrators_manage_builders_and_the_token_is_shown_once(self):
        user = get_user_model().objects.create_user('u', 'u@example.invalid', 'password')
        self.client.force_login(user)
        self.assertEqual(self.client.get('/api/builders/').status_code, 403)
        user.is_staff = True
        user.save()

        token = self.client.post('/api/builders/', {'name': 'three'}).json()['token']
        self.assertEqual(self.poll(token, accept=False)['cancel'], [])
        self.assertNotIn('token', str(self.client.get('/api/builders/').content))
