from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase, override_settings
from rest_framework.test import APIClient

from backend.apps.core.management.commands.reconcile_ai_worker import reconcile
from backend.reqpm.celery import track_ai_completion, track_ai_revocation


class AIWorkerReconcileTests(SimpleTestCase):
    @patch('backend.apps.core.management.commands.reconcile_ai_worker.has_ai_work')
    @patch('backend.apps.core.management.commands.reconcile_ai_worker.SystemSettings.load')
    def test_scale_follows_settings_and_outstanding_work(self, load, has_work):
        api = Mock()
        api.read_namespaced_deployment_scale.return_value.spec.replicas = 0
        load.return_value.ai_fixer_enabled = False
        has_work.return_value = True
        self.assertEqual(reconcile(api, 'example'), 1)
        api.patch_namespaced_deployment_scale.assert_called_once_with(
            'reqpm-ai', 'example', {'spec': {'replicas': 1}},
        )
        api.reset_mock()
        api.read_namespaced_deployment_scale.return_value.spec.replicas = 1
        has_work.return_value = False
        self.assertEqual(reconcile(api, 'example'), 0)
        api.patch_namespaced_deployment_scale.assert_called_once_with(
            'reqpm-ai', 'example', {'spec': {'replicas': 0}},
        )
        api.reset_mock()
        load.return_value.ai_fixer_enabled = True
        self.assertEqual(reconcile(api, 'example'), 1)
        api.patch_namespaced_deployment_scale.assert_not_called()

    @override_settings(REQPM={**settings.REQPM, 'AI_KUBERNETES_MANAGED': True})
    @patch('backend.apps.core.ai_worker.finish_ai_work')
    def test_ai_tasks_are_tracked_until_completion(self, finish):
        name = 'backend.apps.packages.tasks.ai_fix_package_task'
        track_ai_completion(task_id='task-1', task=SimpleNamespace(name=name), state='RETRY')
        finish.assert_not_called()
        track_ai_completion(task_id='task-1', task=SimpleNamespace(name=name))
        track_ai_completion(task_id='task-2', task=SimpleNamespace(name='other'))
        finish.assert_called_once_with('task-1')
        track_ai_revocation(sender=SimpleNamespace(name=name), request=SimpleNamespace(id='task-3'))
        self.assertEqual(finish.call_args.args, ('task-3',))

    @override_settings(REQPM={**settings.REQPM, 'AI_KUBERNETES_MANAGED': True})
    @patch('celery.Task.apply_async')
    @patch('backend.apps.core.ai_worker.register_ai_work')
    def test_ai_tasks_reserve_before_publishing(self, register, publish):
        from backend.apps.core.tasks import test_ai_backend_task
        from backend.apps.packages.tasks import ai_fix_package_task, ai_fixer_reply_task

        for task in (test_ai_backend_task, ai_fix_package_task, ai_fixer_reply_task):
            with self.subTest(task=task.name):
                task.apply_async(task_id='task-1')
                self.assertEqual(register.call_args.args, ('task-1',))
                self.assertEqual(publish.call_args.kwargs['task_id'], 'task-1')

        register.side_effect = RuntimeError('reservation failed')
        publish.reset_mock()
        with self.assertRaisesRegex(RuntimeError, 'reservation failed'):
            test_ai_backend_task.delay()
        publish.assert_not_called()

    @override_settings(REQPM={**settings.REQPM, 'AI_KUBERNETES_MANAGED': False})
    @patch('celery.Task.apply_async')
    @patch('backend.apps.core.ai_worker.register_ai_work')
    def test_unmanaged_ai_does_not_reserve_work(self, register, publish):
        from backend.apps.core.tasks import test_ai_backend_task

        test_ai_backend_task.apply_async(task_id='task-1')
        register.assert_not_called()
        self.assertEqual(publish.call_args.kwargs['task_id'], 'task-1')


@override_settings(REQPM={**settings.REQPM, 'AI_KUBERNETES_MANAGED': True})
class AIWorkerOnDemandTests(TestCase):
    def setUp(self):
        user = get_user_model().objects.create_user(
            username='ai-admin', email='ai-admin@example.com', is_staff=True,
        )
        self.client = APIClient()
        self.client.force_authenticate(user)

    @patch('backend.apps.core.tasks.test_ai_backend_task.apply_async')
    def test_test_request_starts_worker_on_demand(self, dispatch):
        dispatch.return_value.get.return_value = {'ok': True, 'detail': 'ok'}
        response = self.client.post('/api/settings/ai_test/')
        self.assertEqual(response.data, {'ok': True, 'detail': 'ok'})
        dispatch.assert_called_once_with()
        dispatch.return_value.get.assert_called_once_with(timeout=135)

    @patch('backend.apps.core.tasks.test_ai_backend_task.apply_async', side_effect=RuntimeError('dispatch failed'))
    def test_failed_dispatch_reports_error(self, dispatch):
        response = self.client.post('/api/settings/ai_test/')
        self.assertFalse(response.data['ok'])
        self.assertIn('dispatch failed', response.data['detail'])
