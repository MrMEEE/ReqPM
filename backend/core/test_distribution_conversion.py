import tempfile
import subprocess
from contextlib import nullcontext
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch, PropertyMock

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient, APIRequestFactory, force_authenticate

from backend.apps.packages.distribution_conversion import dependency_satisfied
from backend.apps.packages.distribution import DistributionQueryError
from backend.apps.packages.models import Package, PackageBuild, PackageDependency, SpecFileRevision
from backend.apps.packages.tasks import (
    prepare_discovered_dependency_task, _discovered_python_requirement, fix_and_rebuild_task,
    generate_spec_file_task, trigger_waiting_builds,
)
from backend.apps.packages.views import PackageViewSet
from backend.apps.builds.models import BuildJob, BuildQueue
from backend.apps.projects.models import Project
from backend.apps.projects.tasks import refresh_distribution_availability_task
from backend.apps.projects.views import ProjectViewSet


PROVIDER = {
    'name': 'python3-requests', 'arch': 'noarch', 'evr': '2.32.4-1.el10',
    'repository': 'baseos', 'python': '3', 'version': '2.32.4', 'extras': [],
}
SPEC = 'Name: consumer\nBuildRequires: python3dist(requests) >= 2\n%description\nDemo\n%prep\n%autosetup\n%build\n'


class DistributionConversionTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username='conversion', email='conversion@example.com')
        self.project = Project.objects.create(name='conversion', owner=self.user, status='ready', rhel_version='10')
        self.package = Package.objects.create(
            project=self.project, name='requests', version='3', is_direct_dependency=True,
            direct_requirements=['requests>=2'],
        )
        self.consumer = Package.objects.create(
            project=self.project, name='consumer', version='1', build_status='completed',
        )
        self.relation = PackageDependency.objects.create(
            package=self.consumer, depends_on=self.package, version_constraint='requests>=2',
        )
        SpecFileRevision.objects.create(package=self.consumer, content=SPEC, commit_message='original')
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        override = self.settings(REQPM={**settings.REQPM, 'BUILD_DIR': str(self.root)})
        override.enable()
        self.addCleanup(override.disable)
        for package in (self.package, self.consumer):
            output = self.root / 'package_builds' / str(package.pk)
            output.mkdir(parents=True)
            rpm = output / f'{package.name}-1.noarch.rpm'
            rpm.write_bytes(b'rpm')
            package.rpm_path = str(rpm)
            package.save(update_fields=['rpm_path'])
            source = self.root / 'sources' / package.name / 'source.tar.gz'
            source.parent.mkdir(parents=True)
            source.write_bytes(b'source')
        for target in (
            'backend.apps.projects.tasks.send_project_update',
            'backend.apps.packages.tasks.send_package_update',
            'backend.apps.packages.tasks.log_package',
            'backend.apps.packages.tasks.trigger_waiting_builds',
            'backend.apps.packages.views.generate_spec_file_task.delay',
        ):
            mocker = patch(target)
            mocker.start()
            self.addCleanup(mocker.stop)
        self.factory = APIRequestFactory()

    def scan(self):
        with patch('backend.apps.packages.distribution.query_distribution', return_value={'requests': [PROVIDER]}):
            refresh_distribution_availability_task.run(self.project.pk)
        self.package.refresh_from_db()
        return self.package.distribution_providers[0]

    def convert(self, provider=None, force=False, mode='distribution', confirm=True, upgrade=False,
                cancel_build_ids=()):
        request = self.factory.post(
            '/api/packages/1/convert-distribution/',
            {'mode': mode, 'provider': provider, 'force': force, 'confirm': confirm, 'upgrade': upgrade,
             'cancel_build_ids': list(cancel_build_ids)}, format='json',
        )
        force_authenticate(request, self.user)
        return PackageViewSet.as_view({'post': 'convert_distribution'})(request, pk=self.package.pk)

    def bulk_convert(self, package_ids, confirm=True, cancel_build_ids=()):
        request = self.factory.post(
            '/api/projects/1/use-distribution-packages/',
            {'package_ids': package_ids, 'confirm': confirm, 'cancel_build_ids': list(cancel_build_ids)}, format='json',
        )
        force_authenticate(request, self.user)
        return ProjectViewSet.as_view({'post': 'use_distribution_packages'})(request, pk=self.project.pk)

    def test_compatible_conversion_invalidates_builds_and_detects_stale_constraints(self):
        provider = self.scan()
        response = self.convert(provider)
        self.assertEqual(response.status_code, 200, response.data)
        self.package.refresh_from_db()
        self.consumer.refresh_from_db()
        self.assertEqual(self.package.build_status, 'not_required')
        self.assertEqual(self.consumer.build_status, 'not_built')
        self.assertTrue(dependency_satisfied(self.package))
        self.assertFalse((self.root / 'package_builds' / str(self.package.pk)).exists())
        self.assertTrue((self.root / 'sources' / self.package.name / 'source.tar.gz').exists())
        self.relation.version_constraint = 'requests>=3'
        self.relation.save(update_fields=['version_constraint'])
        self.package.refresh_from_db()
        self.assertFalse(dependency_satisfied(self.package))

    def test_conversion_accepts_blank_and_whitespace_dependency_constraints(self):
        self.relation.version_constraint = ''
        self.relation.save(update_fields=['version_constraint'])
        other = Package.objects.create(project=self.project, name='other-consumer')
        whitespace_relation = PackageDependency.objects.create(
            package=other, depends_on=self.package, version_constraint='  ',
        )
        response = self.convert(self.scan())
        self.assertEqual(response.status_code, 200, response.data)
        self.package.refresh_from_db()
        self.assertEqual(self.package.build_status, 'not_required')
        self.assertEqual(self.package.distribution_selection['provider']['version'], PROVIDER['version'])
        self.assertTrue(dependency_satisfied(self.package))
        self.relation.refresh_from_db()
        whitespace_relation.refresh_from_db()
        self.assertEqual(self.relation.version_constraint, '')
        self.assertEqual(whitespace_relation.version_constraint, '  ')

    def test_blank_dependency_constraint_does_not_bypass_spec_version_constraint(self):
        self.relation.version_constraint = ''
        self.relation.save(update_fields=['version_constraint'])
        SpecFileRevision.objects.create(
            package=self.consumer, content=SPEC.replace('>= 2', '>= 3'), commit_message='incompatible pin',
        )
        response = self.convert(self.scan())
        self.assertEqual(response.status_code, 409, response.data)
        self.assertIn('cannot safely satisfy', response.data['detail'])
        self.package.refresh_from_db()
        self.assertEqual(self.package.distribution_selection, {})
        self.assertTrue((self.root / 'package_builds' / str(self.package.pk)).exists())

    def test_release_update_requires_confirmation_and_rebuilds_transitive_local_packages(self):
        self.assertEqual(self.convert(self.scan()).status_code, 200)
        transitive = Package.objects.create(project=self.project, name='application', build_status='completed')
        SpecFileRevision.objects.create(package=transitive, content='Name: application', commit_message='initial')
        PackageDependency.objects.create(package=transitive, depends_on=self.consumer)
        external_provider = {
            **PROVIDER, 'name': 'python3-external', 'evr': '1-1',
            'requires': ['python3dist(requests) >= 2'], 'provides': ['python3dist(external) = 1'],
        }
        external = Package.objects.create(
            project=self.project, name='external', build_status='not_required',
            distribution_selection={'provider': external_provider},
        )
        rpm_transitive = Package.objects.create(project=self.project, name='rpm-transitive', build_status='completed')
        SpecFileRevision.objects.create(package=rpm_transitive, content='Name: rpm-transitive', commit_message='initial')
        PackageDependency.objects.create(package=rpm_transitive, depends_on=external)
        self.consumer.build_status = 'completed'
        self.consumer.save(update_fields=['build_status'])
        newer = {**PROVIDER, 'evr': '2.32.4-2.el10'}
        with patch('backend.apps.packages.distribution.query_distribution', return_value={
            'requests': [{**item, 'provides': ['python3dist(requests) = 2.32.4']} for item in (PROVIDER, newer)],
            'external': [external_provider],
        }):
            refresh_distribution_availability_task.run(self.project.pk)
        self.package.refresh_from_db()
        self.assertTrue(self.package.distribution_update_available)
        update = next(p for p in self.package.distribution_providers if p['newer_than_selected'])
        self.assertEqual(self.convert(update, upgrade=True, confirm=False).status_code, 400)
        self.assertEqual(self.package.distribution_selection['provider']['evr'], PROVIDER['evr'])
        self.assertEqual(self.convert({**update, 'update_from_evr': 'obsolete'}, upgrade=True).status_code, 409)
        self.consumer.build_status = 'building'
        self.consumer.save(update_fields=['build_status'])
        self.assertEqual(self.convert(update, upgrade=True).status_code, 409)
        self.consumer.build_status = 'completed'
        self.consumer.save(update_fields=['build_status'])
        with patch.object(Package, 'source_fetched', new_callable=PropertyMock, return_value=True), \
                patch('backend.apps.packages.tasks.build_single_package_task.delay') as dispatch, \
                self.captureOnCommitCallbacks(execute=True):
            response = self.convert(update, upgrade=True)
        self.assertEqual(response.status_code, 200, response.data)
        affected = {self.consumer.pk, transitive.pk, rpm_transitive.pk}
        self.assertEqual(set(response.data['rebuild_queued']), affected)
        self.assertEqual(
            {call.args[0] for call in dispatch.call_args_list},
            {self.consumer.pk, rpm_transitive.pk},
        )
        self.package.refresh_from_db()
        self.assertEqual(self.package.distribution_selection['provider']['evr'], newer['evr'])
        self.assertFalse(self.package.distribution_update_available)
        self.consumer.refresh_from_db()
        transitive.refresh_from_db()
        rpm_transitive.refresh_from_db()
        external.refresh_from_db()
        self.assertEqual(self.consumer.build_status, 'pending')
        self.assertEqual(transitive.build_status, 'waiting_for_deps')
        self.assertEqual(rpm_transitive.build_status, 'pending')
        self.assertEqual(external.build_status, 'not_required')
        self.assertEqual(self.convert(update, upgrade=True).status_code, 409)

    def test_distribution_selection_update_and_reversal_invalidate_cached_lists(self):
        client = APIClient()
        client.force_authenticate(self.user)
        project_url = f'/api/projects/{self.project.pk}/packages/'
        global_url = '/api/packages/'
        provider = self.scan()

        def versions():
            return [
                next(row for row in client.get(url).data[key] if row['id'] == self.package.pk)
                for url, key in ((project_url, 'packages'), (global_url, 'results'))
            ]

        self.assertTrue(all(not row['distribution_selection'] for row in versions()))
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.convert(provider).status_code, 200)
        self.assertTrue(all(row['distribution_selection']['provider']['evr'] == provider['evr'] for row in versions()))
        newer = {**PROVIDER, 'evr': '2.32.4-2.el10'}
        with patch('backend.apps.packages.distribution.query_distribution', return_value={'requests': [PROVIDER, newer]}):
            with self.captureOnCommitCallbacks(execute=True):
                refresh_distribution_availability_task.run(self.project.pk)
        self.package.refresh_from_db()
        update = next(p for p in self.package.distribution_providers if p['newer_than_selected'])
        self.assertTrue(all(row['distribution_update_available'] for row in versions()))
        with self.captureOnCommitCallbacks(execute=True):
            with patch('backend.apps.packages.tasks.build_single_package_task.delay'), \
                    patch('backend.apps.packages.tasks.fetch_package_source_task.delay'):
                self.assertEqual(self.convert(update, upgrade=True).status_code, 200)
        self.assertTrue(all(row['distribution_selection']['provider']['evr'] == newer['evr'] for row in versions()))
        self.assertTrue(all(not row['distribution_update_available'] for row in versions()))
        self.consumer.build_status = 'failed'
        self.consumer.save(update_fields=['build_status'])
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.convert(mode='local').status_code, 200)
        self.assertTrue(all(not row['distribution_selection'] and row['version'] == '3' for row in versions()))

    def test_update_dispatches_missing_spec_and_source_preparation(self):
        self.assertEqual(self.convert(self.scan()).status_code, 200)
        no_spec = Package.objects.create(project=self.project, name='no-spec')
        PackageDependency.objects.create(package=no_spec, depends_on=self.package, version_constraint='requests>=2')
        with patch('backend.apps.packages.distribution.query_distribution', return_value={
            'requests': [{**PROVIDER, 'evr': '2.32.4-2.el10'}],
        }):
            refresh_distribution_availability_task.run(self.project.pk)
        self.package.refresh_from_db()
        with patch.object(Package, 'source_fetched', new_callable=PropertyMock, return_value=False), \
                patch('backend.apps.packages.tasks.fetch_package_source_task.delay') as fetch, \
                patch('backend.apps.packages.views.generate_spec_file_task.delay') as spec, \
                self.captureOnCommitCallbacks(execute=True):
            response = self.convert(self.package.distribution_providers[0], upgrade=True)
        self.assertEqual(response.status_code, 200, response.data)
        fetch.assert_called_once_with(self.consumer.pk, auto_build=True)
        spec.assert_called_once_with(no_spec.pk, auto_build=True)

    def test_confirmed_distribution_update_checks_permissions_stops_and_reschedules_build(self):
        self.assertEqual(self.convert(self.scan()).status_code, 200)
        newer = {**PROVIDER, 'evr': '2.32.4-2.el10'}
        with patch('backend.apps.packages.distribution.query_distribution', return_value={
            'requests': [PROVIDER, newer],
        }):
            refresh_distribution_availability_task.run(self.project.pk)
        self.package.refresh_from_db()
        update = next(p for p in self.package.distribution_providers if p['newer_than_selected'])
        self.consumer.build_status = 'building'
        self.consumer.save(update_fields=['build_status'])
        task = {'id': 'running-build', 'name': 'backend.apps.packages.tasks.build_single_package_task',
                'args': [self.consumer.pk], 'kwargs': {}}
        with self.settings(REQPM={**settings.REQPM, 'BUILD_EXECUTOR': 'kubernetes'}), \
                patch('celery.current_app') as app, \
                patch('backend.plugins.builders.pod.verify_build_pod_access') as verify, \
                patch('backend.plugins.builders.pod.delete_build_pods') as delete_pods, \
                patch.object(Package, 'source_fetched', new_callable=PropertyMock, return_value=True), \
                patch('backend.apps.packages.tasks.build_single_package_task.delay') as dispatch, \
                self.captureOnCommitCallbacks(execute=True):
            inspector = app.control.inspect.return_value
            inspector.active.side_effect = [{'worker': [task]}, {'worker': []}]
            inspector.reserved.return_value = inspector.scheduled.return_value = {'worker': []}
            verify.side_effect = lambda: app.control.revoke.assert_not_called()
            response = self.convert(update, upgrade=True, cancel_build_ids=[self.consumer.pk])
        self.assertEqual(response.status_code, 200, response.data)
        verify.assert_called_once_with()
        app.control.revoke.assert_called_once_with('running-build', terminate=True, signal='SIGKILL')
        delete_pods.assert_called_once_with(self.consumer.pk, wait=True)
        dispatch.assert_called_once_with(self.consumer.pk)
        self.package.refresh_from_db()
        self.assertEqual(self.package.distribution_selection['provider']['evr'], newer['evr'])
        self.consumer.refresh_from_db()
        self.assertEqual(self.consumer.build_status, 'pending')

    def test_busy_conversion_requests_confirmation_without_cancelling_builds(self):
        provider = self.scan()
        self.consumer.build_status = 'pending'
        self.consumer.save(update_fields=['build_status'])
        with patch('celery.current_app') as app:
            response = self.convert(provider)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.data['code'], 'affected_builds_active')
        self.assertEqual(response.data['affected_builds'], [{
            'id': self.consumer.pk, 'name': self.consumer.name, 'build_status': 'pending',
        }])
        app.control.revoke.assert_not_called()
        self.assertTrue((self.root / 'package_builds' / str(self.consumer.pk)).exists())
        self.consumer.refresh_from_db()
        self.assertEqual(self.consumer.build_status, 'pending')

    def test_confirmed_conversion_cancels_only_affected_tasks_then_reschedules(self):
        provider = self.scan()
        self.consumer.build_status = 'pending'
        self.consumer.save(update_fields=['build_status'])
        task = {'id': 'old-build', 'name': 'backend.apps.packages.tasks.build_single_package_task',
                'args': [self.consumer.pk], 'kwargs': {}}
        other = {**task, 'id': 'unrelated-build', 'args': [999]}
        with patch('celery.current_app') as app, \
                patch.object(Package, 'source_fetched', new_callable=PropertyMock, return_value=True), \
                patch('backend.apps.packages.tasks.build_single_package_task.delay') as dispatch, \
                self.captureOnCommitCallbacks(execute=True):
            inspector = app.control.inspect.return_value
            inspector.active.return_value = {'worker': [other]}
            inspector.reserved.return_value = {'worker': [task]}
            inspector.scheduled.return_value = {'worker': []}
            response = self.convert(provider, cancel_build_ids=[self.consumer.pk])
        self.assertEqual(response.status_code, 200, response.data)
        app.control.revoke.assert_called_once_with('old-build', terminate=False, signal='SIGKILL')
        dispatch.assert_called_once_with(self.consumer.pk)
        self.assertEqual(response.data['rebuild_queued'], [self.consumer.pk])
        self.consumer.refresh_from_db()
        self.assertEqual(self.consumer.build_status, 'pending')
        self.assertFalse((self.root / 'package_builds' / str(self.consumer.pk)).exists())

    def test_running_build_must_stop_before_artifacts_are_removed(self):
        provider = self.scan()
        self.consumer.build_status = 'building'
        self.consumer.save(update_fields=['build_status'])
        task = {'id': 'running-build', 'name': 'backend.apps.packages.tasks.build_single_package_task',
                'args': [self.consumer.pk], 'kwargs': {}}
        with self.settings(REQPM={**settings.REQPM, 'BUILD_EXECUTOR': 'kubernetes'}), \
                patch('celery.current_app') as app, \
                patch('backend.plugins.builders.pod.verify_build_pod_access'), \
                patch('backend.plugins.builders.pod.delete_build_pods',
                      side_effect=OSError('pods still running')) as delete_pods, \
                patch('backend.apps.packages.tasks.build_single_package_task.delay') as dispatch:
            inspector = app.control.inspect.return_value
            inspector.active.side_effect = [{'worker': [task]}, {'worker': []}]
            inspector.reserved.return_value = {'worker': []}
            inspector.scheduled.return_value = {'worker': []}
            response = self.convert(provider, cancel_build_ids=[self.consumer.pk])
        self.assertEqual(response.status_code, 409, response.data)
        self.assertIn('pods still running', response.data['detail'])
        app.control.revoke.assert_called_once_with('running-build', terminate=True, signal='SIGKILL')
        delete_pods.assert_called_once_with(self.consumer.pk, wait=True)
        dispatch.assert_not_called()
        self.assertTrue((self.root / 'package_builds' / str(self.consumer.pk)).exists())
        self.package.refresh_from_db()
        self.assertFalse(self.package.distribution_selection)

    def test_missing_kubernetes_credentials_do_not_cancel_builds(self):
        from kubernetes.config.config_exception import ConfigException

        provider = self.scan()
        self.consumer.build_status = 'building'
        self.consumer.save(update_fields=['build_status'])
        task = {'id': 'running-build', 'name': 'backend.apps.packages.tasks.build_single_package_task',
                'args': [self.consumer.pk], 'kwargs': {}}
        with self.settings(REQPM={**settings.REQPM, 'BUILD_EXECUTOR': 'kubernetes'}), \
                patch('celery.current_app') as app, \
                patch('backend.plugins.builders.pod._clients',
                      side_effect=ConfigException('Service token file does not exist.')), \
                patch('backend.apps.packages.tasks.build_single_package_task.delay') as dispatch:
            inspector = app.control.inspect.return_value
            inspector.active.side_effect = [{'worker': [task]}, {'worker': []}]
            inspector.reserved.return_value = inspector.scheduled.return_value = {'worker': []}
            response = self.convert(provider, cancel_build_ids=[self.consumer.pk])
        self.assertEqual(response.status_code, 409, response.data)
        self.assertIn('Service token file does not exist', response.data['detail'])
        app.control.revoke.assert_not_called()
        dispatch.assert_not_called()
        self.assertTrue((self.root / 'package_builds' / str(self.consumer.pk)).exists())
        self.consumer.refresh_from_db()
        self.assertEqual(self.consumer.build_status, 'building')
        self.package.refresh_from_db()
        self.assertFalse(self.package.distribution_selection)

    def test_running_build_is_stopped_before_successful_conversion_and_reschedule(self):
        provider = self.scan()
        self.consumer.build_status = 'building'
        self.consumer.save(update_fields=['build_status'])
        task = {'id': 'running-build', 'name': 'backend.apps.packages.tasks.build_single_package_task',
                'args': [self.consumer.pk], 'kwargs': {}}
        with self.settings(REQPM={**settings.REQPM, 'BUILD_EXECUTOR': 'kubernetes'}), \
                patch('celery.current_app') as app, \
                patch('backend.plugins.builders.pod.verify_build_pod_access'), \
                patch('backend.plugins.builders.pod.delete_build_pods') as delete_pods, \
                patch.object(Package, 'source_fetched', new_callable=PropertyMock, return_value=True), \
                patch('backend.apps.packages.tasks.build_single_package_task.delay') as dispatch, \
                self.captureOnCommitCallbacks(execute=True):
            inspector = app.control.inspect.return_value
            inspector.active.side_effect = [{'worker': [task]}, {'worker': []}]
            inspector.reserved.return_value = inspector.scheduled.return_value = {'worker': []}
            delete_pods.side_effect = lambda *args, **kwargs: self.assertTrue(
                (self.root / 'package_builds' / str(self.consumer.pk)).exists(),
            )
            response = self.convert(provider, cancel_build_ids=[self.consumer.pk])
        self.assertEqual(response.status_code, 200, response.data)
        delete_pods.assert_called_once_with(self.consumer.pk, wait=True)
        dispatch.assert_called_once_with(self.consumer.pk)
        self.assertFalse((self.root / 'package_builds' / str(self.consumer.pk)).exists())

    def test_new_busy_build_requires_confirmation_before_any_cancellation(self):
        provider = self.scan()
        self.package.build_status = self.consumer.build_status = 'pending'
        self.package.save(update_fields=['build_status'])
        self.consumer.save(update_fields=['build_status'])
        with patch('celery.current_app') as app:
            response = self.convert(provider, cancel_build_ids=[self.consumer.pk])
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.data['code'], 'affected_builds_active')
        self.assertEqual({item['id'] for item in response.data['affected_builds']},
                         {self.package.pk, self.consumer.pk})
        app.control.revoke.assert_not_called()

    def test_invalid_provider_does_not_cancel_approved_builds(self):
        provider = self.scan()
        self.consumer.build_status = 'pending'
        self.consumer.save(update_fields=['build_status'])
        with patch('celery.current_app') as app:
            response = self.convert({**provider, 'evr': 'missing'}, cancel_build_ids=[self.consumer.pk])
        self.assertEqual(response.status_code, 409)
        self.assertIn('no longer available', response.data['detail'])
        app.control.revoke.assert_not_called()

    def test_unresponsive_workers_do_not_allow_cleanup_or_rescheduling(self):
        provider = self.scan()
        self.consumer.build_status = 'pending'
        self.consumer.save(update_fields=['build_status'])
        with patch('celery.current_app') as app:
            app.control.inspect.return_value.active.return_value = None
            response = self.convert(provider, cancel_build_ids=[self.consumer.pk])
        self.assertEqual(response.status_code, 409)
        self.assertIn('Unable to verify worker activity', response.data['detail'])
        app.control.revoke.assert_not_called()
        self.assertTrue((self.root / 'package_builds' / str(self.consumer.pk)).exists())

    def test_conversion_does_not_cancel_unrelated_packages(self):
        provider = self.scan()
        other = Package.objects.create(project=self.project, name='unrelated', build_status='pending')
        with patch('celery.current_app') as app:
            response = self.convert(provider, cancel_build_ids=[other.pk])
        self.assertEqual(response.status_code, 409)
        self.assertIn('Only builds affected', response.data['detail'])
        app.control.revoke.assert_not_called()
        other.refresh_from_db()
        self.assertEqual(other.build_status, 'pending')

    def test_cancellation_timeout_does_not_remove_artifacts(self):
        provider = self.scan()
        self.consumer.build_status = 'building'
        self.consumer.save(update_fields=['build_status'])
        task = {'id': 'stuck-build', 'name': 'backend.apps.packages.tasks.build_single_package_task',
                'args': [self.consumer.pk], 'kwargs': {}}
        with self.settings(REQPM={**settings.REQPM, 'BUILD_EXECUTOR': 'kubernetes'}), \
                patch('celery.current_app') as app, \
                patch('backend.plugins.builders.pod.verify_build_pod_access'), \
                patch('backend.apps.packages.distribution_conversion.time.monotonic', side_effect=[0, 21]), \
                patch('backend.plugins.builders.pod.delete_build_pods') as delete_pods:
            inspector = app.control.inspect.return_value
            inspector.active.return_value = {'worker': [task]}
            inspector.reserved.return_value = inspector.scheduled.return_value = {'worker': []}
            response = self.convert(provider, cancel_build_ids=[self.consumer.pk])
        self.assertEqual(response.status_code, 409)
        self.assertIn('not stopped yet', response.data['detail'])
        delete_pods.assert_not_called()
        self.assertTrue((self.root / 'package_builds' / str(self.consumer.pk)).exists())

    def test_cancelled_legacy_queue_is_not_reported_as_a_successful_build_job(self):
        from backend.apps.builds.tasks import check_build_job_completion

        provider = self.scan()
        job = BuildJob.objects.create(project=self.project, rhel_versions=['10'], status='running')
        item = BuildQueue.objects.create(
            build_job=job, package=self.consumer, rhel_version='10',
            status='queued', celery_task_id='queued-build',
        )
        task = {'id': 'queued-build', 'name': 'backend.apps.builds.tasks.build_package_task',
                'args': str([item.pk]), 'kwargs': '{}'}
        with patch('celery.current_app') as app, \
                patch('backend.apps.builds.tasks.send_queue_item_update'), \
                patch('backend.apps.builds.tasks.check_build_job_completion.delay') as complete, \
                patch.object(Package, 'source_fetched', new_callable=PropertyMock, return_value=True), \
                patch('backend.apps.packages.tasks.build_single_package_task.delay') as dispatch, \
                self.captureOnCommitCallbacks(execute=True):
            inspector = app.control.inspect.return_value
            inspector.active.return_value = inspector.reserved.return_value = {'worker': []}
            inspector.scheduled.return_value = {'worker': [{'request': task}]}
            response = self.convert(provider, cancel_build_ids=[self.consumer.pk])
        self.assertEqual(response.status_code, 200, response.data)
        app.control.revoke.assert_called_once_with('queued-build', terminate=False, signal='SIGKILL')
        item.refresh_from_db()
        self.assertEqual(item.status, 'cancelled')
        complete.assert_called_once_with(job.pk)
        dispatch.assert_called_once_with(self.consumer.pk)
        with patch('backend.apps.builds.tasks.send_build_job_update'):
            check_build_job_completion.run(job.pk)
        job.refresh_from_db()
        self.assertEqual(job.status, 'cancelled')

    def test_bulk_conversion_can_confirm_and_reschedule_busy_dependents(self):
        self.scan()
        self.consumer.build_status = 'pending'
        self.consumer.save(update_fields=['build_status'])
        initial = self.bulk_convert([self.package.pk])
        self.assertEqual(initial.data['converted'], [])
        self.assertEqual(initial.data['failed'][0]['code'], 'affected_builds_active')
        with patch('celery.current_app') as app, \
                patch.object(Package, 'source_fetched', new_callable=PropertyMock, return_value=True), \
                patch('backend.apps.packages.tasks.build_single_package_task.delay') as dispatch, \
                self.captureOnCommitCallbacks(execute=True):
            inspector = app.control.inspect.return_value
            inspector.active.return_value = inspector.reserved.return_value = inspector.scheduled.return_value = {'worker': []}
            response = self.bulk_convert([self.package.pk], cancel_build_ids=[self.consumer.pk])
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['failed'], [])
        self.assertEqual(response.data['rebuild_queued'], [self.consumer.pk])
        dispatch.assert_called_once_with(self.consumer.pk)

    def test_bulk_confirmation_handles_overlapping_affected_builds(self):
        self.package.build_status = self.consumer.build_status = 'pending'
        self.package.save(update_fields=['build_status'])
        self.consumer.is_direct_dependency = True
        self.consumer.direct_requirements = ['consumer>=1']
        self.consumer.save(update_fields=['build_status', 'is_direct_dependency', 'direct_requirements'])
        with patch('backend.apps.packages.distribution.query_distribution', return_value={
            'requests': [PROVIDER],
            'consumer': [{**PROVIDER, 'name': 'python3-consumer', 'evr': '1-1', 'version': '1'}],
        }):
            refresh_distribution_availability_task.run(self.project.pk)
        with patch('celery.current_app') as app:
            inspector = app.control.inspect.return_value
            inspector.active.return_value = inspector.reserved.return_value = inspector.scheduled.return_value = {'worker': []}
            response = self.bulk_convert(
                [self.package.pk, self.consumer.pk], cancel_build_ids=[self.package.pk, self.consumer.pk],
            )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['failed'], [])
        self.assertEqual([item['id'] for item in response.data['converted']], [self.package.pk, self.consumer.pk])
        self.assertEqual(response.data['rebuild_queued'], [])

    def test_updated_distribution_list_filter_preserves_pagination(self):
        self.package.distribution_update_available = True
        self.package.save(update_fields=['distribution_update_available'])
        request = self.factory.get('/api/packages/', {'distribution_updates': 'true'})
        force_authenticate(request, self.user)
        response = PackageViewSet.as_view({'get': 'list'})(request)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['count'], 1)
        self.assertEqual(response.data['results'][0]['id'], self.package.pk)

    def test_old_workers_can_insert_packages_without_the_new_update_column(self):
        legacy = Package(project=self.project, name='legacy-worker-package')
        fields = [
            field for field in Package._meta.local_concrete_fields
            if field.name not in ('id', 'distribution_update_available')
        ]
        columns = ', '.join(connection.ops.quote_name(field.column) for field in fields)
        placeholders = ', '.join(['%s'] * len(fields))
        values = [
            field.get_db_prep_save(field.pre_save(legacy, add=True), connection)
            for field in fields
        ]
        table = connection.ops.quote_name(Package._meta.db_table)
        with connection.cursor() as cursor:
            cursor.execute(f'INSERT INTO {table} ({columns}) VALUES ({placeholders})', values)
        self.assertFalse(Package.objects.get(name=legacy.name).distribution_update_available)

    def test_refreshed_compatible_provider_resumes_waiters_after_graph_change(self):
        provider = self.scan()
        self.assertEqual(self.convert(provider).status_code, 200)
        other = Package.objects.create(project=self.project, name='other', version='1')
        PackageDependency.objects.create(package=other, depends_on=self.package, version_constraint='requests>=2')
        self.package.refresh_from_db()
        self.assertFalse(dependency_satisfied(self.package))
        with patch('backend.apps.packages.distribution.query_distribution', return_value={'requests': [PROVIDER]}), \
             patch('backend.apps.packages.tasks.trigger_waiting_builds') as wake:
            refresh_distribution_availability_task.run(self.project.pk)
        self.package.refresh_from_db()
        self.assertTrue(dependency_satisfied(self.package))
        wake.assert_called_once_with(self.package.pk)

    def test_refresh_wakes_waiters_even_if_selection_was_already_valid(self):
        self.assertEqual(self.convert(self.scan()).status_code, 200)
        with patch('backend.apps.packages.distribution.query_distribution', return_value={'requests': [PROVIDER]}), \
             patch('backend.apps.packages.tasks.trigger_waiting_builds') as wake:
            refresh_distribution_availability_task.run(self.project.pk)
        wake.assert_called_once_with(self.package.pk)

    def test_selected_provider_overrides_project_pin_after_refresh(self):
        from backend.apps.packages.serializers import get_dependency_blockers

        self.assertEqual(self.convert(self.scan()).status_code, 200)
        self.package.direct_requirements = ['requests==3']
        self.package.save(update_fields=['direct_requirements'])
        self.consumer.build_status = 'waiting_for_deps'
        self.consumer.save(update_fields=['build_status'])
        with patch('backend.apps.packages.distribution.query_distribution', return_value={'requests': [PROVIDER]}), \
             patch('backend.apps.packages.tasks.trigger_waiting_builds') as wake:
            refresh_distribution_availability_task.run(self.project.pk)
        self.package.refresh_from_db()
        self.assertTrue(self.package.distribution_providers[0]['compatible'])
        self.assertTrue(dependency_satisfied(self.package))
        self.assertEqual(get_dependency_blockers(self.consumer), [])
        wake.assert_called_once_with(self.package.pk)
        self.assertEqual(self.package.direct_requirements, ['requests==3'])

        self.assertEqual(self.convert(mode='local').status_code, 200)
        provider = self.scan()
        self.assertFalse(provider['compatible'])
        self.assertIn('Version 2.32.4 does not satisfy requests==3.', provider['compatibility_reasons'])

    def test_selected_provider_still_checks_consumer_constraints_and_direct_extras(self):
        self.assertEqual(self.convert(self.scan()).status_code, 200)
        self.package.direct_requirements = ['requests==3']
        self.package.save(update_fields=['direct_requirements'])
        self.relation.version_constraint = 'requests>=3'
        self.relation.save(update_fields=['version_constraint'])
        provider = self.scan()
        self.assertFalse(provider['compatible'])
        self.assertIn('Version 2.32.4 does not satisfy requests>=3.', provider['compatibility_reasons'])
        self.assertNotIn('Version 2.32.4 does not satisfy requests==3.', provider['compatibility_reasons'])
        self.assertFalse(dependency_satisfied(self.package))

        self.relation.version_constraint = 'requests>=2'
        self.relation.save(update_fields=['version_constraint'])
        self.package.direct_requirements = ['requests[security]==3']
        self.package.save(update_fields=['direct_requirements'])
        provider = self.scan()
        self.assertFalse(provider['compatible'])
        self.assertIn('Missing RPM extras: security.', provider['compatibility_reasons'])
        self.assertFalse(dependency_satisfied(self.package))

    def test_forced_direct_pin_override_survives_refresh_and_pin_changes(self):
        self.package.direct_requirements = ['requests==3']
        self.package.save(update_fields=['direct_requirements'])
        self.assertEqual(self.convert(self.scan(), force=True).status_code, 200)
        self.package.refresh_from_db()
        self.assertTrue(dependency_satisfied(self.package))
        self.package.direct_requirements = ['requests==4']
        self.package.save(update_fields=['direct_requirements'])
        provider = self.scan()
        self.assertTrue(provider['compatible'])
        self.assertTrue(dependency_satisfied(self.package))

    def _store_legacy_force_approval(self):
        from backend.apps.packages.distribution import availability_input_hash

        self.package.refresh_from_db()
        legacy_hash = availability_input_hash(
            self.package,
            [(link.package_id, link.version_constraint) for link in self.package.dependents.all()],
            legacy=True,
        )
        self.package.distribution_selection['input_hash'] = legacy_hash
        self.package.distribution_input_hash = legacy_hash
        self.package.save(update_fields=['distribution_selection', 'distribution_input_hash'])
        return legacy_hash

    def test_refresh_preserves_legacy_force_approval_for_unchanged_inputs(self):
        self.relation.version_constraint = 'requests>=3'
        self.relation.save(update_fields=['version_constraint'])
        self.assertEqual(self.convert(self.scan(), force=True).status_code, 200)
        legacy_hash = self._store_legacy_force_approval()
        provider = self.scan()
        self.assertTrue(provider['compatible'])
        self.assertTrue(dependency_satisfied(self.package))
        self.assertNotEqual(self.package.distribution_selection['input_hash'], legacy_hash)
        self.assertEqual(self.package.distribution_selection['input_hash'], self.package.distribution_input_hash)

    def test_legacy_force_approval_respects_new_completed_build_evidence(self):
        self.package.requested_extras = ['security']
        self.package.save(update_fields=['requested_extras'])
        self.assertEqual(self.convert(self.scan(), force=True).status_code, 200)
        self.consumer.build_log = 'build.log - Handling requests >=2,<3 from build-system.requires\n'
        self.consumer.save(update_fields=['build_log'])
        legacy_hash = self._store_legacy_force_approval()
        self.scan()
        self.assertTrue(dependency_satisfied(self.package))
        self.assertNotEqual(self.package.distribution_selection['input_hash'], legacy_hash)

        legacy_hash = self._store_legacy_force_approval()
        self.consumer.build_log = 'build.log - Handling requests >=3,<4 from build-system.requires\n'
        self.consumer.save(update_fields=['build_log'])
        self.scan()
        self.assertFalse(dependency_satisfied(self.package))
        self.assertEqual(self.package.distribution_selection['input_hash'], legacy_hash)

    def test_refresh_does_not_extend_legacy_force_approval_after_graph_changes(self):
        self.relation.version_constraint = 'requests>=3'
        self.relation.save(update_fields=['version_constraint'])
        self.assertEqual(self.convert(self.scan(), force=True).status_code, 200)
        legacy_hash = self._store_legacy_force_approval()
        other = Package.objects.create(project=self.project, name='other', version='1')
        PackageDependency.objects.create(package=other, depends_on=self.package, version_constraint='requests>=3')
        self.scan()
        self.assertFalse(dependency_satisfied(self.package))
        self.assertEqual(self.package.distribution_selection['input_hash'], legacy_hash)

    def test_refreshed_valid_override_remains_usable_after_compatible_graph_change(self):
        from backend.apps.packages.serializers import get_dependency_blockers

        self.relation.version_constraint = 'requests>=3'
        self.relation.save(update_fields=['version_constraint'])
        self.assertEqual(self.convert(self.scan(), force=True).status_code, 200)
        self.consumer.build_status = 'waiting_for_deps'
        self.consumer.save(update_fields=['build_status'])
        other = Package.objects.create(project=self.project, name='other', version='1')
        PackageDependency.objects.create(package=other, depends_on=self.package, version_constraint='requests>=2')
        with patch('backend.apps.packages.distribution.query_distribution', return_value={'requests': [PROVIDER]}), \
             patch('backend.apps.packages.tasks.trigger_waiting_builds') as wake:
            refresh_distribution_availability_task.run(self.project.pk)
        self.package.refresh_from_db()
        self.assertTrue(dependency_satisfied(self.package))
        self.assertEqual(get_dependency_blockers(self.consumer), [])
        wake.assert_called_once_with(self.package.pk)

    def test_invalidated_override_does_not_make_provider_compatible(self):
        self.relation.version_constraint = 'requests>=3'
        self.relation.save(update_fields=['version_constraint'])
        self.assertEqual(self.convert(self.scan(), force=True).status_code, 200)
        latest = self.consumer.spec_revisions.order_by('-id').first()
        SpecFileRevision.objects.create(
            package=self.consumer,
            content=latest.content.replace('# ReqPM: ignore version requirement for requests',
                                           '# Removed override'),
            commit_message='Remove override',
        )
        provider = self.scan()
        self.assertFalse(provider['compatible'])
        self.assertFalse(dependency_satisfied(self.package))

    def test_refreshed_existing_override_requeues_waiting_dependent(self):
        self.relation.version_constraint = 'requests<2'
        self.relation.save(update_fields=['version_constraint'])
        self.assertEqual(self.convert(self.scan(), force=True).status_code, 200)
        self.package.refresh_from_db()
        self.package.distribution_selection['input_hash'] = 'old-approval-hash'
        self.package.save(update_fields=['distribution_selection'])
        self.consumer.build_status = 'waiting_for_deps'
        self.consumer.save(update_fields=['build_status'])

        self.scan()
        with patch('backend.apps.packages.tasks.build_single_package_task.delay') as queue, \
                self.captureOnCommitCallbacks(execute=True):
            trigger_waiting_builds(self.package.pk)
        self.consumer.refresh_from_db()
        self.assertTrue(dependency_satisfied(self.package))
        self.assertEqual(self.consumer.build_status, 'pending')
        queue.assert_called_once_with(self.consumer.pk)

    def test_override_does_not_ignore_required_extras(self):
        self.relation.version_constraint = 'requests[security]>=3'
        self.relation.save(update_fields=['version_constraint'])
        self.assertEqual(self.convert(self.scan(), force=True).status_code, 200)
        provider = self.scan()
        self.assertFalse(provider['compatible'])
        self.assertIn('Missing RPM extras: security.', provider['compatibility_reasons'])

    def test_waiting_blocker_identifies_selected_provider_version_and_review(self):
        from backend.apps.packages.serializers import get_dependency_blockers

        self.assertEqual(self.convert(self.scan()).status_code, 200)
        self.consumer.build_status = 'waiting_for_deps'
        self.consumer.save(update_fields=['build_status'])
        Package.objects.filter(pk=self.package.pk).update(distribution_error='repository unavailable')
        blocker = get_dependency_blockers(self.consumer)[0]['candidates'][0]
        self.assertEqual(blocker['version'], PROVIDER['version'])
        self.assertEqual(blocker['reason'], 'Distribution availability check failed; refresh required')

    def test_waiting_blocker_identifies_stale_distribution_availability(self):
        from backend.apps.packages.serializers import get_dependency_blockers

        self.assertEqual(self.convert(self.scan()).status_code, 200)
        self.consumer.build_status = 'waiting_for_deps'
        self.consumer.save(update_fields=['build_status'])
        Package.objects.filter(pk=self.package.pk).update(
            distribution_checked_at=timezone.now() - timedelta(hours=7),
        )
        blocker = get_dependency_blockers(self.consumer)[0]['candidates'][0]
        self.assertEqual(blocker['reason'], 'Distribution availability is stale; it is refreshed automatically')

    def test_waiting_blocker_explains_fresh_distribution_version_conflict(self):
        from backend.apps.packages.serializers import get_dependency_blockers

        self.assertEqual(self.convert(self.scan()).status_code, 200)
        self.consumer.build_status = 'waiting_for_deps'
        self.consumer.save(update_fields=['build_status'])
        self.relation.version_constraint = 'requests>=3'
        self.relation.save(update_fields=['version_constraint'])
        self.scan()
        blocker = get_dependency_blockers(self.consumer)[0]['candidates'][0]
        self.assertIn('Distribution provider incompatible:', blocker['reason'])
        self.assertIn('requests>=3', blocker['reason'])

    def test_forced_provider_with_valid_override_does_not_block_waiter(self):
        from backend.apps.packages.serializers import get_dependency_blockers

        self.relation.version_constraint = 'requests>=3'
        self.relation.save(update_fields=['version_constraint'])
        self.assertEqual(self.convert(self.scan(), force=True).status_code, 200)
        self.consumer.build_status = 'waiting_for_deps'
        self.consumer.save(update_fields=['build_status'])
        self.assertEqual(get_dependency_blockers(self.consumer), [])

    def test_conversion_preserves_distribution_selected_dependents_with_build_history(self):
        consumer_provider = {
            **PROVIDER, 'name': 'python3-consumer', 'version': '1',
            'requires': ['python3dist(requests) >= 2'],
            'provides': ['python3dist(consumer) = 1'],
        }
        self.consumer.distribution_selection = {'provider': consumer_provider}
        self.consumer.build_status = 'not_required'
        self.consumer.rpm_path = ''
        self.consumer.save(update_fields=['distribution_selection', 'build_status', 'rpm_path'])
        PackageBuild.objects.create(
            package=self.consumer, rhel_version='10', mock_config='test', status='completed',
        )
        with patch('backend.apps.packages.distribution.query_distribution', return_value={
            'requests': [{**PROVIDER, 'requires': [], 'provides': ['python3dist(requests) = 2.32.4']}],
            'consumer': [consumer_provider],
        }):
            refresh_distribution_availability_task.run(self.project.pk)
        self.package.refresh_from_db()
        provider = self.package.distribution_providers[0]

        response = self.convert(provider)

        self.assertEqual(response.status_code, 200, response.data)
        self.consumer.refresh_from_db()
        self.assertEqual(self.consumer.build_status, 'not_required')
        self.assertEqual(self.consumer.distribution_selection['provider']['name'], 'python3-consumer')
        self.assertTrue(self.consumer.builds.exists())

    def test_bulk_conversion_reports_busy_stale_and_unverified_packages(self):
        busy = Package.objects.create(
            project=self.project, name='busy', version='1', build_status='building',
            is_direct_dependency=True, direct_requirements=['busy>=1'],
        )
        stale = Package.objects.create(
            project=self.project, name='stale', version='1',
            is_direct_dependency=True, direct_requirements=['stale>=1'],
        )
        unverified = Package.objects.create(
            project=self.project, name='unverified', version='1',
            is_direct_dependency=True,
        )
        providers = {
            'requests': [PROVIDER],
            'busy': [{**PROVIDER, 'name': 'python3-busy', 'version': '2'}],
            'stale': [{**PROVIDER, 'name': 'python3-stale', 'version': '2'}],
            'unverified': [{**PROVIDER, 'name': 'python3-unverified', 'version': '2'}],
        }
        with patch('backend.apps.packages.distribution.query_distribution', return_value=providers):
            refresh_distribution_availability_task.run(self.project.pk)
        Package.objects.filter(pk=stale.pk).update(distribution_checked_at=timezone.now() - timedelta(hours=7))

        response = self.bulk_convert([self.package.pk, busy.pk, stale.pk, unverified.pk])

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual([item['id'] for item in response.data['converted']], [self.package.pk])
        errors = {item['id']: item['detail'] for item in response.data['failed']}
        self.assertIn('active or queued', errors[busy.pk])
        self.assertIn('stale', errors[stale.pk])
        self.assertIn('No verified compatible provider', errors[unverified.pk])
        self.package.refresh_from_db()
        self.assertEqual(self.package.build_status, 'not_required')
        for package in (busy, stale, unverified):
            package.refresh_from_db()
            self.assertFalse(package.distribution_selection)

    def test_bulk_converts_dependent_and_dependency_before_resuming_waiting_builds(self):
        self.consumer.is_direct_dependency = True
        self.consumer.direct_requirements = ['consumer>=1']
        self.consumer.save(update_fields=['is_direct_dependency', 'direct_requirements'])
        providers = {
            'requests': [PROVIDER],
            'consumer': [{**PROVIDER, 'name': 'python3-consumer', 'version': '1'}],
        }
        with patch('backend.apps.packages.distribution.query_distribution', return_value=providers):
            refresh_distribution_availability_task.run(self.project.pk)

        def verify_both_converted(_package_id):
            for package in (self.package, self.consumer):
                package.refresh_from_db()
                self.assertEqual(package.build_status, 'not_required')
                self.assertTrue(package.distribution_selection)

        with patch('backend.apps.packages.tasks.trigger_waiting_builds', side_effect=verify_both_converted) as trigger:
            response = self.bulk_convert([self.consumer.pk, self.package.pk])

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(len(response.data['converted']), 2)
        self.assertEqual(response.data['failed'], [])
        self.assertEqual(trigger.call_count, 1)

    def test_bulk_conversion_requires_confirmation_and_project_membership(self):
        self.scan()
        outsider_project = Project.objects.create(name='other', owner=self.user)
        outsider = Package.objects.create(project=outsider_project, name='other')

        self.assertEqual(self.bulk_convert([self.package.pk], confirm=False).status_code, 400)
        self.assertEqual(self.bulk_convert([self.package.pk, outsider.pk]).status_code, 400)
        self.package.refresh_from_db()
        self.assertFalse(self.package.distribution_selection)

    def test_forced_conversion_relaxes_and_reverses_dependent_spec(self):
        self.relation.version_constraint = 'requests>=3'
        self.relation.save(update_fields=['version_constraint'])
        provider = self.scan()
        self.assertTrue(provider['can_force_version'])
        self.assertEqual(self.convert(provider).status_code, 409)
        self.assertEqual(self.convert(provider, force=True).status_code, 200)
        self.package.refresh_from_db()
        self.assertTrue(dependency_satisfied(self.package))
        spec = self.consumer.spec_revisions.order_by('-id').first().content
        self.assertIn('BuildRequires: python3dist(requests)\n', spec)
        self.assertIn('# ReqPM: ignore version requirement for requests', spec)
        self.assertEqual(self.convert(mode='local').status_code, 200)
        self.package.refresh_from_db()
        self.assertEqual(self.package.build_status, 'not_built')
        self.assertFalse(self.package.distribution_selection)
        self.assertEqual(self.consumer.spec_revisions.order_by('-id').first().content, SPEC)

    def test_force_unrecorded_direct_requirement_with_version_mismatch(self):
        self.package.direct_requirements = []
        self.package.save(update_fields=['direct_requirements'])
        self.relation.version_constraint = 'requests>=3'
        self.relation.save(update_fields=['version_constraint'])
        provider = self.scan()
        self.assertTrue(provider['missing_direct_requirement'])
        self.assertEqual(self.convert(provider).status_code, 409)
        response = self.convert(provider, force=True)
        self.assertEqual(response.status_code, 200, response.data)
        self.package.refresh_from_db()
        self.assertTrue(dependency_satisfied(self.package))
        self.assertIn('BuildRequires: python3dist(requests)\n', self.consumer.spec_revisions.order_by('-id').first().content)
        self.assertEqual(self.convert(mode='local').status_code, 200)
        self.assertEqual(self.consumer.spec_revisions.order_by('-id').first().content, SPEC)

    def test_force_can_override_missing_extras_with_explicit_confirmation(self):
        self.package.direct_requirements = []
        self.package.requested_extras = ['security']
        self.package.save(update_fields=['direct_requirements', 'requested_extras'])
        provider = self.scan()
        self.assertTrue(provider['can_force_version'])
        self.assertEqual(self.convert(provider).status_code, 409)
        self.assertEqual(self.convert(provider, force=True, confirm=False).status_code, 400)
        self.assertEqual(self.convert(provider, force=True).status_code, 200)
        self.package.refresh_from_db()
        self.assertTrue(dependency_satisfied(self.package))

    def test_force_unverified_marker_preserves_warnings_and_relaxes_version_if_needed(self):
        self.relation.version_constraint = 'requests[security]>=3; sys_platform == "linux"'
        self.relation.save(update_fields=['version_constraint'])
        provider = self.scan()
        self.assertIsNone(provider['compatible'])
        self.assertTrue(provider['can_force_version'])
        self.assertEqual(self.convert(provider).status_code, 409)
        response = self.convert(provider, force=True)
        self.assertEqual(response.status_code, 200, response.data)
        self.package.refresh_from_db()
        self.assertTrue(dependency_satisfied(self.package))
        self.assertTrue(self.package.distribution_selection['forced'])
        self.assertIn('environment marker', self.package.distribution_selection['provider']['compatibility_reasons'][0])
        self.assertIn('# ReqPM: ignore version requirement', self.consumer.spec_revisions.order_by('-id').first().content)

    def test_edited_override_blocks_reversal_and_future_builds(self):
        self.relation.version_constraint = 'requests>=3'
        self.relation.save(update_fields=['version_constraint'])
        self.assertEqual(self.convert(self.scan(), force=True).status_code, 200)
        spec = self.consumer.spec_revisions.order_by('-id').first().content.replace(
            'BuildRequires: python3dist(requests)\n', 'BuildRequires: python3dist(requests) >= 4\n',
        )
        SpecFileRevision.objects.create(package=self.consumer, content=spec, commit_message='manual edit')
        self.package.refresh_from_db()
        self.assertFalse(dependency_satisfied(self.package))
        self.assertEqual(self.convert(mode='local').status_code, 409)

    def test_explicit_spec_mismatch_requires_confirmation_and_blocks_if_added_later(self):
        SpecFileRevision.objects.create(
            package=self.consumer, content=SPEC.replace('>= 2', '>= 3'), commit_message='explicit pin',
        )
        provider = self.scan()
        self.assertFalse(provider['compatible'])
        self.assertEqual(self.convert(provider).status_code, 409)
        self.assertEqual(self.convert(provider, force=True).status_code, 200)
        self.package.refresh_from_db()
        self.assertTrue(dependency_satisfied(self.package))
        latest = self.consumer.spec_revisions.order_by('-id').first()
        SpecFileRevision.objects.create(
            package=self.consumer,
            content=latest.content.replace('%prep', 'Requires: python3dist(requests) >= 4\n%prep'),
            commit_message='new pin',
        )
        self.assertFalse(dependency_satisfied(self.package))

    def test_busy_or_unconfirmed_conversion_does_not_remove_artifacts(self):
        provider = self.scan()
        self.assertEqual(self.convert(provider, confirm=False).status_code, 400)
        self.consumer.build_status = 'pending'
        self.consumer.save(update_fields=['build_status'])
        self.assertEqual(self.convert(provider).status_code, 409)
        self.assertTrue((self.root / 'package_builds' / str(self.package.pk)).exists())

    def test_force_cannot_change_requirements_of_a_distribution_rpm(self):
        self.relation.version_constraint = 'requests>=3'
        self.relation.save(update_fields=['version_constraint'])
        self.consumer.distribution_selection = {'provider': {'name': 'external-consumer'}}
        self.consumer.build_status = 'not_required'
        self.consumer.save(update_fields=['distribution_selection', 'build_status'])
        self.relation.version_constraint = 'requests<2'
        self.relation.save(update_fields=['version_constraint'])
        response = self.convert(self.scan(), force=True)
        self.assertEqual(response.status_code, 409)
        self.assertIn('verified compatible RPM dependencies', response.data['detail'])
        self.package.refresh_from_db()
        self.assertFalse(self.package.distribution_selection)

    def test_auto_selection_applies_only_to_new_packages_without_build_history(self):
        self.consumer.build_status = 'not_built'
        self.consumer.rpm_path = ''
        self.consumer.save(update_fields=['build_status', 'rpm_path'])
        self.package.rpm_path = ''
        self.package.distribution_auto_select_pending = True
        self.package.save(update_fields=['rpm_path', 'distribution_auto_select_pending'])
        output = self.root / 'package_builds' / str(self.package.pk)
        (output / f'{self.package.name}-1.noarch.rpm').unlink()
        output.rmdir()
        self.scan()
        self.assertEqual(self.package.build_status, 'not_required')
        self.assertTrue(dependency_satisfied(self.package))
        self.assertFalse(self.package.distribution_auto_select_pending)

    def test_auto_selection_does_not_replace_preexisting_or_built_packages(self):
        self.scan()
        self.assertFalse(self.package.distribution_selection)
        self.package.distribution_auto_select_pending = True
        self.package.save(update_fields=['distribution_auto_select_pending'])
        self.scan()
        self.assertFalse(self.package.distribution_selection)
        self.assertFalse(self.package.distribution_auto_select_pending)

    def test_discovered_dependency_checks_provider_before_queuing_a_build(self):
        self.consumer.build_status = 'missing_packages'
        self.consumer.rpm_path = ''
        self.consumer.save(update_fields=['build_status', 'rpm_path'])
        self.package.rpm_path = ''
        self.package.distribution_auto_select_pending = True
        self.package.save(update_fields=['rpm_path', 'distribution_auto_select_pending'])
        output = self.root / 'package_builds' / str(self.package.pk)
        (output / f'{self.package.name}-1.noarch.rpm').unlink()
        output.rmdir()
        with patch('backend.apps.packages.distribution.query_distribution', return_value={'requests': [PROVIDER]}), \
             patch('backend.apps.packages.tasks.generate_spec_file_task.delay') as generate:
            prepare_discovered_dependency_task.run(self.package.pk)
        self.package.refresh_from_db()
        self.assertEqual(self.package.build_status, 'not_required')
        generate.assert_not_called()

    def test_discovered_rpm_requirements_preserve_versions_and_extras(self):
        self.assertEqual(
            _discovered_python_requirement('requests', ['python3dist(requests[security]) >= 2'], '3.12'),
            'requests[security]>=2',
        )
        self.assertEqual(_discovered_python_requirement('requests', ['python3.11dist(requests) >= 2'], '3.12'), '')
        self.assertEqual(_discovered_python_requirement('requests', ['(python3dist(requests) >= 2 with other)'], '3.12'), '')

    def test_discovery_query_failure_is_reported_and_builds_locally(self):
        self.package.distribution_auto_select_pending = True
        self.package.save(update_fields=['distribution_auto_select_pending'])
        with patch('backend.apps.packages.distribution.query_distribution', side_effect=DistributionQueryError('offline')), \
             patch('backend.apps.packages.tasks.generate_spec_file_task.delay') as generate, \
             patch('backend.apps.packages.tasks.log_package') as log:
            prepare_discovered_dependency_task.run(self.package.pk)
        self.package.refresh_from_db()
        self.assertIn('offline', self.package.distribution_error)
        self.assertFalse(self.package.distribution_auto_select_pending)
        generate.assert_called_once_with(self.package.pk, force=False, auto_build=True)
        self.assertIn('offline', log.call_args.args[2])

    def test_distribution_owned_override_cannot_be_removed_manually(self):
        self.relation.version_constraint = 'requests>=3'
        self.relation.save(update_fields=['version_constraint'])
        self.assertEqual(self.convert(self.scan(), force=True).status_code, 200)
        request = self.factory.delete(
            '/api/packages/1/ignore-version-requirement/', {'dependency': 'requests'}, format='json',
        )
        force_authenticate(request, self.user)
        response = PackageViewSet.as_view({'delete': 'ignore_version_requirement'})(request, pk=self.consumer.pk)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(self.convert(mode='local').status_code, 200)

    def test_cancelled_fix_task_does_not_restart_or_remove_artifacts(self):
        SpecFileRevision.objects.create(package=self.package, content=SPEC, commit_message='original')
        self.package.build_status = 'pending'
        self.package.save(update_fields=['build_status'])
        request = self.factory.post('/api/packages/1/cancel_build/', {}, format='json')
        force_authenticate(request, self.user)
        response = PackageViewSet.as_view({'post': 'cancel_build'})(request, pk=self.package.pk)
        self.assertEqual(response.status_code, 200)
        with patch('backend.apps.packages.artifact_cleanup.wipe_package_build_artifacts_for_rebuild') as wipe, \
             patch('backend.apps.packages.tasks.build_single_package_task.delay') as build:
            fix_and_rebuild_task.run(self.package.pk)
        wipe.assert_not_called()
        build.assert_not_called()
        self.assertTrue((self.root / 'package_builds' / str(self.package.pk)).exists())

    def test_fix_and_rebuild_preserves_errors_until_the_fixer_runs(self):
        errors = [{'category': 'Missing Files', 'items': ['example']}]
        self.package.analyzed_errors = errors
        self.package.save(update_fields=['analyzed_errors'])
        SpecFileRevision.objects.create(package=self.package, content=SPEC, commit_message='original')
        request = self.factory.post('/api/packages/1/fix_and_rebuild/', {}, format='json')
        force_authenticate(request, self.user)
        with patch.object(Package, 'source_fetched', new_callable=PropertyMock, return_value=True), \
             patch('backend.apps.packages.tasks.fix_and_rebuild_task.delay'), \
             patch('backend.apps.packages.tasks.mark_dependents_waiting_for_rebuild'), \
             patch('backend.apps.packages.tasks.build_single_package_task.delay'), \
             patch('backend.core.spec_fixer.has_auto_fix', return_value=True) as has_fix, \
             patch('backend.core.spec_fixer.SpecFixer') as fixer:
            fixer.return_value.apply_fixes.return_value = (SPEC, [])
            response = PackageViewSet.as_view({'post': 'fix_and_rebuild'})(request, pk=self.package.pk)
            self.assertEqual(response.status_code, 200)
            fix_and_rebuild_task.run(self.package.pk)
        has_fix.assert_called_once_with(errors)
        fixer.return_value.apply_fixes.assert_called_once_with(SPEC, errors)

    def test_selected_provider_becomes_unusable_when_repositories_change(self):
        self.assertEqual(self.convert(self.scan()).status_code, 200)
        self.project.enable_epel = True
        self.project.save(update_fields=['enable_epel'])
        self.package.refresh_from_db()
        self.assertFalse(dependency_satisfied(self.package))

    def test_queue_entries_block_conversion_without_removing_artifacts(self):
        provider = self.scan()
        job = BuildJob.objects.create(project=self.project, rhel_versions=['10'])
        BuildQueue.objects.create(build_job=job, package=self.consumer, rhel_version='10', status='queued')
        self.assertEqual(self.convert(provider).status_code, 409)
        self.assertTrue((self.root / 'package_builds' / str(self.package.pk)).exists())

    def test_cleanup_failure_does_not_switch_provider(self):
        provider = self.scan()
        with patch(
            'backend.apps.packages.distribution_conversion.wipe_package_build_artifacts_for_rebuild',
            side_effect=OSError('cleanup failed'),
        ):
            response = self.convert(provider)
        self.assertEqual(response.status_code, 500)
        self.assertIn('cleanup failed', response.data['detail'])
        self.package.refresh_from_db()
        self.assertFalse(self.package.distribution_selection)

    def test_failed_metadata_update_preserves_cleanup_information_for_retry(self):
        self.relation.delete()
        repo = self.root / 'projects' / str(self.project.pk) / 'el10'
        repo.mkdir(parents=True)
        (repo / Path(self.package.rpm_path).name).write_bytes(b'rpm')
        provider = self.scan()
        original_path = self.package.rpm_path
        error = subprocess.SubprocessError('metadata is locked')
        with patch('backend.apps.packages.artifact_cleanup.refresh_project_repository', side_effect=error):
            response = self.convert(provider)
        self.assertEqual(response.status_code, 500)
        self.assertIn('metadata is locked', response.data['detail'])
        self.package.refresh_from_db()
        self.assertEqual(self.package.rpm_path, original_path)
        self.assertFalse(self.package.distribution_selection)
        with patch('backend.apps.packages.artifact_cleanup.refresh_project_repository') as update:
            response = self.convert(provider)
        self.assertEqual(response.status_code, 200, response.data)
        update.assert_called()

    def test_cycle_does_not_prevent_compatible_conversion(self):
        PackageDependency.objects.create(
            package=self.package, depends_on=self.consumer, version_constraint='consumer>=1',
        )
        self.assertEqual(self.convert(self.scan()).status_code, 200)
        self.package.refresh_from_db()
        self.assertTrue(dependency_satisfied(self.package))

    def test_inflight_spec_generation_does_not_modify_a_selected_provider(self):
        def metadata(*_args):
            Package.objects.filter(pk=self.package.pk).update(
                distribution_selection={'provider': {'name': 'external'}}, build_status='not_required',
            )
            return object()

        with patch('backend.apps.builds.concurrency.task_limiter.try_acquire', return_value=nullcontext()), \
             patch('backend.apps.packages.tasks.PyPIClient') as client, \
             patch('backend.apps.packages.tasks.SpecFileGenerator') as generator:
            client.return_value.get_package_info.side_effect = metadata
            generate_spec_file_task.run(self.package.pk, force=True, auto_fetch=False)
        self.package.refresh_from_db()
        self.assertEqual(self.package.distribution_selection['provider']['name'], 'external')
        self.assertEqual(self.package.build_status, 'not_required')
        generator.return_value.generate_spec.assert_not_called()
