from unittest.mock import AsyncMock, Mock, patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import connection, transaction
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from backend.apps.packages.models import Package, PackageDependency, PackageExtra
from backend.apps.packages.serializers import PackageListSerializer
from backend.apps.projects.models import Project, ProjectCollaborator


PROVIDER = {
    'name': 'python3-one', 'arch': 'noarch', 'evr': '2-1.el10',
    'repository': 'baseos', 'python': '3', 'version': '2', 'extras': [],
}


@override_settings(CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}})
class PackageListCacheTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = get_user_model().objects.create_user(username='list-owner', email='list@example.com')
        self.client = APIClient()
        self.client.force_authenticate(self.user)
        self.project = Project.objects.create(name='list-project', owner=self.user)
        self.package = Package.objects.create(project=self.project, name='one', version='1')
        self.url = f'/api/projects/{self.project.pk}/packages/'

    def test_cache_hit_preserves_response_without_reserializing(self):
        for url in (self.url, '/api/packages/?page_size=50'):
            first = self.client.get(url)
            self.assertEqual(first.status_code, 200)
            with patch.object(PackageListSerializer, 'to_representation', side_effect=AssertionError('cache miss')):
                second = self.client.get(url)
            self.assertEqual(second.data, first.data)

    @patch('backend.apps.projects.tasks.send_project_update')
    @patch('backend.apps.packages.distribution.query_distribution')
    def test_bulk_distribution_refresh_invalidates_project_and_global_lists(self, query, _send):
        from backend.apps.projects.tasks import refresh_distribution_availability_task

        self.package.is_direct_dependency = True
        self.package.direct_requirements = ['one>=1']
        self.package.save(update_fields=['is_direct_dependency', 'direct_requirements'])
        self.assertEqual(self.client.get(self.url).data['packages'][0]['distribution_providers'], [])
        self.assertEqual(self.client.get('/api/packages/').data['results'][0]['distribution_providers'], [])
        query.return_value = {'one': [PROVIDER]}
        with self.captureOnCommitCallbacks(execute=True):
            refresh_distribution_availability_task.run(self.project.pk)
        project = self.client.get(self.url).data['packages'][0]
        global_row = self.client.get('/api/packages/').data['results'][0]
        self.assertEqual(project['distribution_providers'][0]['version'], '2')
        self.assertEqual(global_row['distribution_providers'][0]['version'], '2')

    @patch('backend.apps.projects.tasks.send_project_update')
    @patch('backend.apps.packages.distribution.query_distribution')
    def test_failed_distribution_refresh_invalidates_cached_error(self, query, _send):
        from backend.apps.packages.distribution import DistributionQueryError
        from backend.apps.projects.tasks import refresh_distribution_availability_task

        self.client.get(self.url)
        self.client.get('/api/packages/')
        query.side_effect = DistributionQueryError('repository unavailable')
        with self.captureOnCommitCallbacks(execute=True):
            with self.assertRaises(DistributionQueryError):
                refresh_distribution_availability_task.run(self.project.pk)
        self.assertEqual(self.client.get(self.url).data['packages'][0]['distribution_error'], 'repository unavailable')
        self.assertEqual(self.client.get('/api/packages/').data['results'][0]['distribution_error'], 'repository unavailable')

    def test_package_websocket_update_includes_distribution_update_flag(self):
        from backend.apps.packages.tasks import send_package_update

        self.package.distribution_update_available = True
        self.package.save(update_fields=['distribution_update_available'])
        layer = Mock(group_send=AsyncMock())
        with patch('channels.layers.get_channel_layer', return_value=layer):
            with self.captureOnCommitCallbacks(execute=True):
                send_package_update(self.package.pk)
        event = layer.group_send.call_args.args[1]
        self.assertIs(event['package']['distribution_update_available'], True)

    def test_every_committed_state_write_is_pushed_to_clients(self):
        layer = Mock(group_send=AsyncMock())

        def sent(write):
            connection.run_on_commit = []
            layer.group_send.reset_mock()
            with patch('backend.apps.packages.realtime.get_channel_layer', return_value=layer), \
                    patch('channels.layers.get_channel_layer', return_value=layer):
                with self.captureOnCommitCallbacks(execute=True):
                    write()
            return [call.args[1] for call in layer.group_send.call_args_list]

        def save_status():
            self.package.build_status = 'building'
            self.package.save(update_fields=['build_status'])
            self.package.save()

        def bulk_write():
            self.package.build_status = 'failed'
            Package.objects.bulk_update([self.package], ['build_status'])

        def update():
            self.project.packages.filter(pk=self.package.pk, build_status='building').update(build_status='pending')

        for write, status in ((save_status, 'building'), (update, 'pending'), (bulk_write, 'failed')):
            events = sent(write)
            self.assertEqual([event['type'] for event in events], ['package_update'])
            self.assertEqual(events[0]['package']['build_status'], status)

        self.assertEqual(sent(lambda: self.package.save(update_fields=['build_log', 'updated_at'])), [])
        self.assertEqual(sent(lambda: Package.objects.filter(pk=self.package.pk).update(build_log='x')), [])

        def rolled_back():
            with self.assertRaises(RuntimeError), transaction.atomic():
                Package.objects.filter(pk=self.package.pk).update(build_status='completed')
                raise RuntimeError

        self.assertEqual(sent(rolled_back), [])
        with patch('backend.apps.packages.realtime.BULK_LIMIT', 0):
            events = sent(lambda: Package.objects.update(build_status='not_built'))
        self.assertEqual([event['type'] for event in events], ['project_update'])
        self.assertEqual([event['type'] for event in sent(self.package.delete)], ['project_update'])

    def test_committed_build_and_related_changes_invalidate_lists(self):
        self.client.get(self.url)
        self.client.get('/api/packages/')
        with self.captureOnCommitCallbacks(execute=True):
            self.package.build_status = 'completed'
            self.package.save(update_fields=['build_status'])
        self.assertEqual(self.client.get(self.url).data['packages'][0]['build_status'], 'completed')
        self.assertEqual(self.client.get('/api/packages/').data['results'][0]['build_status'], 'completed')
        with self.captureOnCommitCallbacks(execute=True):
            extra = PackageExtra.objects.create(package=self.package, name='security', enabled=True)
        self.assertEqual(self.client.get(self.url).data['packages'][0]['extras'][0]['name'], 'security')
        with self.captureOnCommitCallbacks(execute=True):
            extra.delete()
        self.assertEqual(self.client.get(self.url).data['packages'][0]['extras'], [])
        with self.captureOnCommitCallbacks(execute=True):
            self.package.delete()
        self.assertEqual(self.client.get(self.url).data['count'], 0)

    def test_cache_rechecks_access_and_keeps_searches_separate(self):
        colleague = get_user_model().objects.create_user(username='list-colleague', email='colleague@example.com')
        membership = ProjectCollaborator.objects.create(project=self.project, user=colleague)
        self.client.force_authenticate(colleague)
        self.assertEqual(self.client.get(self.url).status_code, 200)
        self.assertEqual(self.client.get('/api/packages/').data['count'], 1)
        membership.delete()
        self.assertEqual(self.client.get(self.url).status_code, 404)
        self.assertEqual(self.client.get('/api/packages/').data['count'], 0)
        self.client.force_authenticate(self.user)
        self.assertEqual(self.client.get('/api/packages/?search=absent').data['count'], 0)
        self.assertEqual(self.client.get('/api/packages/?search=one').data['count'], 1)

    def test_waiting_dependency_lists_do_not_load_logs_or_deferred_dependency_fields(self):
        dependency = Package.objects.create(project=self.project, name='dependency', version='1')
        self.package.build_status = 'waiting_for_deps'
        self.package.save(update_fields=['build_status'])
        PackageDependency.objects.create(package=self.package, depends_on=dependency)
        with self.assertNumQueries(6):
            response = self.client.get(self.url)
        row = next(pkg for pkg in response.data['packages'] if pkg['id'] == self.package.pk)
        self.assertEqual(row['waiting_for_dep_names'], ['dependency'])
        self.assertEqual(row['dependency_blockers'][0]['candidates'][0]['id'], dependency.pk)
        self.assertEqual(row['dependency_count'], 1)

    def test_project_socket_initial_data_prefetches_dependents_and_spec_presence(self):
        from backend.apps.projects.consumers import ProjectConsumer
        from backend.apps.packages.models import SpecFileRevision

        other = Package.objects.create(project=self.project, name='other', version='1')
        PackageDependency.objects.create(package=other, depends_on=self.package)
        SpecFileRevision.objects.create(package=self.package, content='Name: one')
        consumer = ProjectConsumer()
        consumer.project_id = self.project.pk
        with self.assertNumQueries(3):
            data = ProjectConsumer.get_project_data.__wrapped__(consumer)
        row = next(pkg for pkg in data['packages'] if pkg['id'] == self.package.pk)
        self.assertEqual(row['dependent_packages'], ['other'])
        self.assertTrue(row['has_spec'])
