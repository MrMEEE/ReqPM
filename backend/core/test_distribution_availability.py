from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from backend.apps.packages.distribution import DistributionQueryError
from backend.apps.packages.models import Package, PackageDependency, PackageExtra
from backend.apps.packages.serializers import PackageDetailSerializer, PackageStatusSerializer
from backend.apps.projects.models import Project
from backend.apps.projects.serializers import ProjectUpdateSerializer
from backend.apps.projects.tasks import refresh_distribution_availability_task


PROVIDER = {
    'name': 'python3-requests', 'arch': 'noarch', 'evr': '2.32.4-1.el10',
    'repository': 'baseos', 'python': '3', 'version': '2.32.4', 'extras': [],
}


class DistributionAvailabilityTests(TestCase):
    def test_scheduled_refresh_runs_before_provider_checks_expire(self):
        from backend.reqpm.celery import app

        schedule = app.conf.beat_schedule['refresh-distribution-availability']['schedule']
        minutes = sorted(hour * 60 + minute for hour in schedule.hour for minute in schedule.minute)
        gaps = [later - earlier for earlier, later in zip(minutes, minutes[1:] + [minutes[0] + 1440])]
        self.assertLess(max(gaps), 6 * 60)

    @override_settings(CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}})
    @patch('backend.apps.projects.tasks.refresh_distribution_availability_task.delay')
    def test_stale_availability_that_keeps_a_package_waiting_is_refreshed(self, refresh):
        from django.core.cache import cache
        from backend.apps.projects.tasks import refresh_stale_distribution_availability_task

        cache.clear()
        # Selected but never checked, so its availability is stale.
        self.package.build_status = 'not_required'
        self.package.distribution_selection = {'provider': PROVIDER}
        self.package.save(update_fields=['build_status', 'distribution_selection'])
        consumer = Package.objects.create(project=self.project, name='msal', build_status='completed')
        PackageDependency.objects.create(package=consumer, depends_on=self.package)

        refresh_stale_distribution_availability_task.run()
        refresh.assert_not_called()

        consumer.build_status = 'waiting_for_deps'
        consumer.save(update_fields=['build_status'])
        refresh_stale_distribution_availability_task.run()
        # A refresh that did not help is not queued again right away.
        refresh_stale_distribution_availability_task.run()
        refresh.assert_called_once_with(self.project.pk)

    @patch('backend.apps.projects.tasks.send_project_update')
    @patch('backend.apps.packages.distribution.query_distribution')
    def test_selected_rpm_requirements_replace_stale_source_constraints(self, query, _send):
        self.package.name = 'cryptography'
        self.package.direct_requirements = ['cryptography>=2']
        self.package.save(update_fields=['name', 'direct_requirements'])
        consumer = Package.objects.create(project=self.project, name='msal')
        rpm = {
            **PROVIDER, 'name': 'python3-msal', 'version': '1.39',
            'evr': '1.39.0-1.el10', 'provides': ['python3dist(msal) = 1.39'],
            'requires': ['(python3dist(cryptography) < 51~~ with python3dist(cryptography) >= 2.5)'],
        }
        consumer.distribution_selection = {'provider': rpm}
        consumer.save(update_fields=['distribution_selection'])
        PackageDependency.objects.create(
            package=consumer, depends_on=self.package, version_constraint='cryptography<49',
        )
        query.return_value = {
            'cryptography': [{
                **PROVIDER, 'name': 'python3-cryptography', 'version': '49',
                'evr': '49.0.0-1.el10', 'requires': [], 'provides': ['python3dist(cryptography) = 49'],
            }],
            'msal': [rpm],
        }
        refresh_distribution_availability_task.run(self.project.pk)
        self.package.refresh_from_db()
        self.assertTrue(self.package.distribution_providers[0]['compatible'])
        consumer.dependencies.all().delete()
        rpm['requires'] = ['python3dist(cryptography) < 49']
        refresh_distribution_availability_task.run(self.project.pk, force=True)
        self.package.refresh_from_db()
        self.assertFalse(self.package.distribution_providers[0]['compatible'])
        self.assertFalse(self.package.distribution_providers[0]['can_force_version'])

    def setUp(self):
        user = get_user_model().objects.create_user(username='distro-test', email='distro@example.com')
        self.client = APIClient()
        self.client.force_authenticate(user)
        self.project = Project.objects.create(name='distro', owner=user, status='ready', rhel_version='10')
        self.package = Package.objects.create(
            project=self.project, name='requests', version='2.32.4',
            is_direct_dependency=True, direct_requirements=['requests>=2,<3'],
        )

    @patch('backend.apps.projects.tasks.send_project_update')
    @patch('backend.apps.packages.distribution.query_distribution')
    @patch('backend.apps.packages.distribution_conversion.convert_distribution')
    def test_skipped_requirement_is_not_automatically_converted(self, convert, query, _send):
        self.project.source_update_skipped = ['requests']
        self.project.save(update_fields=['source_update_skipped'])
        self.package.distribution_auto_select_pending = True
        self.package.save(update_fields=['distribution_auto_select_pending'])
        query.return_value = {'requests': [PROVIDER]}
        refresh_distribution_availability_task.run(self.project.pk)
        self.package.refresh_from_db()
        self.assertTrue(self.package.distribution_providers[0]['compatible'])
        self.assertFalse(self.package.distribution_selection)
        self.assertTrue(self.package.distribution_auto_select_pending)
        convert.assert_not_called()

    def test_automatic_conversion_rechecks_skipped_decision_under_project_lock(self):
        from backend.apps.packages.distribution_conversion import DistributionConversionError, convert_distribution

        self.project.source_update_skipped = ['Requests']
        self.project.save(update_fields=['source_update_skipped'])
        self.package.distribution_auto_select_pending = True
        self.package.save(update_fields=['distribution_auto_select_pending'])
        with self.assertRaisesRegex(DistributionConversionError, 'was skipped'):
            convert_distribution(self.package.pk, provider=PROVIDER, automatic=True)
        self.package.refresh_from_db()
        self.assertTrue(self.package.distribution_auto_select_pending)
        self.assertFalse(self.package.distribution_selection)

    @patch('backend.apps.projects.tasks.send_project_update')
    @patch('backend.apps.packages.distribution.query_distribution')
    @patch('backend.apps.packages.distribution_conversion.convert_distribution')
    def test_skip_recorded_during_refresh_preserves_pending_selection(self, convert, query, _send):
        from backend.apps.packages.distribution_conversion import DistributionConversionError

        self.package.distribution_auto_select_pending = True
        self.package.save(update_fields=['distribution_auto_select_pending'])
        query.return_value = {'requests': [PROVIDER]}

        def skipped_before_conversion(*args, **kwargs):
            Project.objects.filter(pk=self.project.pk).update(source_update_skipped=['requests'])
            raise DistributionConversionError('Source update was skipped.')

        convert.side_effect = skipped_before_conversion
        refresh_distribution_availability_task.run(self.project.pk)
        self.package.refresh_from_db()
        self.assertTrue(self.package.distribution_auto_select_pending)
        self.assertFalse(self.package.distribution_selection)

    @patch('backend.apps.projects.tasks.send_project_update')
    @patch('backend.apps.packages.distribution.query_distribution')
    def test_refresh_preserves_skipped_package_distribution_selection(self, query, _send):
        selected = {
            **PROVIDER, 'requires': ['python3dist(other) >= 1'],
            'provides': ['python3dist(requests) = 2.32.4'],
        }
        selection = {'provider': selected, 'forced': True, 'overrides': {}, 'input_hash': 'original'}
        self.package.distribution_selection = selection
        self.package.build_status = 'not_required'
        self.package.save(update_fields=['distribution_selection', 'build_status'])
        self.project.source_update_skipped = ['requests']
        self.project.save(update_fields=['source_update_skipped'])
        query.return_value = {'requests': [{**selected, 'requires': ['python3dist(other) >= 2']}]}
        with patch('backend.apps.packages.tasks.trigger_waiting_builds'):
            refresh_distribution_availability_task.run(self.project.pk)
        self.package.refresh_from_db()
        self.assertEqual(self.package.distribution_selection, selection)

    @patch('backend.apps.projects.tasks.send_project_update')
    @patch('backend.apps.packages.distribution.query_distribution')
    @patch('backend.apps.packages.distribution_conversion.convert_distribution')
    def test_reviewed_refresh_does_not_auto_select(self, convert, query, _send):
        from backend.apps.projects.source_update import source_review_fingerprint

        self.package.distribution_auto_select_pending = True
        self.package.save(update_fields=['distribution_auto_select_pending'])
        query.return_value = {'requests': [{
            **PROVIDER, 'requires': [], 'provides': ['python3dist(requests) = 2.32.4'],
        }]}
        result = refresh_distribution_availability_task.run(
            self.project.pk, force=True, auto_select=False,
            expected_fingerprint=source_review_fingerprint(self.project),
        )
        self.package.refresh_from_db()
        self.assertTrue(self.package.distribution_providers[0]['compatible'])
        self.assertTrue(self.package.distribution_auto_select_pending)
        self.assertFalse(self.package.distribution_selection)
        self.assertEqual(result['fingerprint'], source_review_fingerprint(self.project))
        convert.assert_not_called()

    @patch('backend.apps.projects.tasks.send_project_update')
    @patch('backend.apps.packages.distribution.query_distribution')
    def test_reviewed_refresh_rejects_changes_during_repository_query(self, query, _send):
        from backend.apps.projects.source_update import source_review_fingerprint

        fingerprint = source_review_fingerprint(self.project)

        def mutate(*args, **kwargs):
            Package.objects.filter(pk=self.package.pk).update(version='3')
            return {'requests': [PROVIDER]}

        query.side_effect = mutate
        with self.assertRaisesRegex(ValueError, 'project changed during reviewed distribution refresh'):
            refresh_distribution_availability_task.run(
                self.project.pk, force=True, auto_select=False, expected_fingerprint=fingerprint,
            )
        self.package.refresh_from_db()
        self.assertEqual(self.package.version, '3')
        self.assertEqual(self.package.distribution_providers, [])
        self.assertEqual(self.package.distribution_error, '')

    def test_newer_distribution_compares_python_versions_for_local_builds(self):
        serializer = PackageStatusSerializer()
        self.package.version = '2.9'
        self.package.distribution_providers = [
            {**PROVIDER, 'version': '2.10', 'compatible': False},
        ]
        with patch.object(serializer, 'get_distribution_stale', return_value=False):
            self.assertTrue(serializer.get_distribution_newer(self.package))
            self.package.version = '2.10'
            self.assertFalse(serializer.get_distribution_newer(self.package))
            self.package.git_python_version = '2.10rc1'
            self.assertTrue(serializer.get_distribution_newer(self.package))
            self.package.distribution_selection = {'provider': PROVIDER}
            self.assertFalse(serializer.get_distribution_newer(self.package))
            self.package.distribution_selection = {}
            self.package.git_python_version = 'invalid'
            self.assertIsNone(serializer.get_distribution_newer(self.package))
        with patch.object(serializer, 'get_distribution_stale', return_value=True):
            self.assertFalse(serializer.get_distribution_newer(self.package))

    @patch('backend.apps.projects.tasks.send_project_update')
    @patch('backend.apps.packages.distribution.query_distribution')
    def test_project_package_list_includes_newer_distribution_indicator(self, query, _send):
        self.package.version = '2.9'
        self.package.save(update_fields=['version'])
        query.return_value = {'requests': [{**PROVIDER, 'version': '2.10'}]}
        refresh_distribution_availability_task.run(self.project.pk)
        response = self.client.get(f'/api/projects/{self.project.pk}/packages/')
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.data['packages'][0]['distribution_newer'])

    @patch('backend.apps.projects.tasks.refresh_distribution_availability_task.apply_async')
    @patch('backend.reqpm.celery.app.AsyncResult')
    def test_manual_refresh_stays_locked_until_task_finishes(self, result, dispatch):
        url = f'/api/projects/{self.project.pk}/refresh-distribution-availability/'
        self.assertEqual(self.client.get(url).data['status'], 'IDLE')
        response = self.client.post(url)
        self.assertEqual(response.status_code, 202)
        self.project.refresh_from_db()
        dispatch.assert_called_once_with(args=[self.project.pk], kwargs={'force': True},
                                         task_id=self.project.distribution_refresh_task_id)
        result.return_value.state = 'STARTED'
        self.assertEqual(self.client.get(url).data['status'], 'STARTED')
        self.assertEqual(self.client.post(url).status_code, 409)
        dispatch.assert_called_once()
        result.return_value.state = 'SUCCESS'
        self.assertEqual(self.client.post(url).status_code, 202)
        self.assertEqual(dispatch.call_count, 2)

    @patch('backend.apps.projects.tasks.refresh_distribution_availability_task.apply_async', side_effect=RuntimeError('broker unavailable'))
    def test_refresh_dispatch_failure_does_not_leave_project_locked(self, dispatch):
        url = f'/api/projects/{self.project.pk}/refresh-distribution-availability/'
        with self.assertRaises(RuntimeError):
            self.client.post(url)
        self.project.refresh_from_db()
        self.assertEqual(self.project.distribution_refresh_task_id, '')

    @patch('backend.apps.projects.tasks.send_project_update')
    @patch('backend.apps.packages.distribution.query_distribution')
    def test_scans_direct_and_all_recorded_incoming_constraints(self, query, _send):
        query.return_value = {'requests': [PROVIDER]}
        consumer = Package.objects.create(project=self.project, name='consumer')
        relation = PackageDependency.objects.create(
            package=consumer, depends_on=self.package, version_constraint='requests>=2.33',
        )
        self.assertEqual(refresh_distribution_availability_task.run(self.project.pk), 2)
        self.package.refresh_from_db()
        self.assertFalse(self.package.distribution_providers[0]['compatible'])
        self.assertFalse(PackageDetailSerializer(self.package).data['distribution_stale'])
        relation.version_constraint = 'requests>=2'
        relation.save(update_fields=['version_constraint'])
        self.assertTrue(PackageDetailSerializer(self.package).data['distribution_stale'])
        refresh_distribution_availability_task.run(self.project.pk)
        self.package.refresh_from_db()
        self.assertTrue(self.package.distribution_providers[0]['compatible'])
        self.project.python_version = '3.12'
        self.project.save(update_fields=['python_version'])
        self.package.refresh_from_db()
        self.assertTrue(PackageDetailSerializer(self.package).data['distribution_stale'])

    @patch('backend.apps.projects.tasks.send_project_update')
    @patch('backend.apps.packages.distribution.query_distribution')
    def test_unversioned_incoming_dependency_does_not_block_distribution(self, query, _send):
        query.return_value = {'requests': [PROVIDER]}
        self.package.is_direct_dependency = False
        self.package.direct_requirements = []
        self.package.save(update_fields=['is_direct_dependency', 'direct_requirements'])
        consumer = Package.objects.create(project=self.project, name='consumer')
        relation = PackageDependency.objects.create(package=consumer, depends_on=self.package)
        for constraint in ('', '  '):
            with self.subTest(constraint=constraint):
                relation.version_constraint = constraint
                relation.save(update_fields=['version_constraint'])
                refresh_distribution_availability_task.run(self.project.pk)
                self.package.refresh_from_db()
                provider = self.package.distribution_providers[0]
                self.assertIs(provider['compatible'], True)
                self.assertEqual(provider['compatibility_reasons'], [])
        constrained_consumer = Package.objects.create(project=self.project, name='constrained-consumer')
        PackageDependency.objects.create(
            package=constrained_consumer, depends_on=self.package, version_constraint='requests>=3',
        )
        refresh_distribution_availability_task.run(self.project.pk)
        self.package.refresh_from_db()
        self.assertIs(self.package.distribution_providers[0]['compatible'], False)
        self.assertIn(
            'Version 2.32.4 does not satisfy requests>=3.',
            self.package.distribution_providers[0]['compatibility_reasons'],
        )
        relation.refresh_from_db()
        self.assertEqual(relation.version_constraint, '  ')

    @patch('backend.apps.projects.tasks.send_project_update')
    @patch('backend.apps.packages.distribution.query_distribution')
    def test_old_direct_requirement_is_unknown_not_compatible(self, query, _send):
        query.return_value = {'requests': [PROVIDER]}
        self.package.direct_requirements = []
        self.package.save(update_fields=['direct_requirements'])
        refresh_distribution_availability_task.run(self.project.pk)
        self.package.refresh_from_db()
        self.assertIsNone(self.package.distribution_providers[0]['compatible'])
        self.assertTrue(self.package.distribution_providers[0]['can_force_version'])
        self.assertTrue(self.package.distribution_providers[0]['missing_direct_requirement'])

    @patch('backend.apps.projects.tasks.send_project_update')
    @patch('backend.apps.packages.distribution.query_distribution')
    def test_build_errors_and_explicit_specs_are_checked_for_all_consumers(self, query, _send):
        from backend.apps.packages.models import SpecFileRevision

        consumer = Package.objects.create(
            project=self.project, name='already-built', build_status='completed',
            analyzed_errors=[{'category': 'Missing Dependencies', 'items': [
                '(python3dist(requests) < 4~~ with python3dist(requests) >= 3)',
            ]}],
        )
        PackageDependency.objects.create(package=consumer, depends_on=self.package, version_constraint='')
        query.return_value = {'requests': [{
            **PROVIDER, 'provides': ['python3dist(requests) = 2.32.4'],
        }]}
        refresh_distribution_availability_task.run(self.project.pk)
        self.package.refresh_from_db()
        provider = self.package.distribution_providers[0]
        self.assertIs(provider['compatible'], False)
        self.assertTrue(any('already-built' in reason and '>= 3' in reason for reason in provider['compatibility_reasons']))
        self.assertFalse(provider['can_force_version'])

        consumer.analyzed_errors = []
        consumer.build_log = 'build.log - Handling requests >=3,<4 from build-system.requires\n'
        consumer.save(update_fields=['analyzed_errors', 'build_log'])
        self.package.refresh_from_db()
        self.assertTrue(PackageDetailSerializer(self.package).data['distribution_stale'])
        refresh_distribution_availability_task.run(self.project.pk)
        self.package.refresh_from_db()
        provider = self.package.distribution_providers[0]
        self.assertIs(provider['compatible'], False)
        self.assertFalse(provider['can_force_version'])
        self.assertTrue(any('build-system requires requests >=3,<4' in reason for reason in provider['compatibility_reasons']))

        consumer.build_log = 'build.log - Handling requests >=2,<3 from build-system.requires\n'
        consumer.save(update_fields=['build_log'])
        self.assertTrue(PackageDetailSerializer(self.package).data['distribution_stale'])
        SpecFileRevision.objects.create(
            package=consumer, content='Name: already-built\nBuildRequires: python3dist(requests) >= 3\n%prep\n',
        )
        refresh_distribution_availability_task.run(self.project.pk)
        self.package.refresh_from_db()
        provider = self.package.distribution_providers[0]
        self.assertIs(provider['compatible'], False)
        self.assertTrue(provider['can_force_version'])
        self.assertTrue(any('already-built' in reason for reason in provider['compatibility_reasons']))

        SpecFileRevision.objects.create(
            package=consumer, content='Name: already-built\nBuildRequires: python3dist(requests) >= 2\n%prep\n',
        )
        self.package.refresh_from_db()
        self.assertTrue(PackageDetailSerializer(self.package).data['distribution_stale'])
        refresh_distribution_availability_task.run(self.project.pk)
        self.package.refresh_from_db()
        self.assertIs(self.package.distribution_providers[0]['compatible'], True)

    @patch('backend.apps.projects.tasks.send_project_update')
    @patch('backend.apps.packages.distribution.query_distribution')
    def test_validated_ignore_version_override_discards_old_build_error(self, query, _send):
        from backend.apps.packages.models import SpecFileRevision
        from backend.apps.packages.version_relax import add_ignore_version_requirement

        consumer = Package.objects.create(
            project=self.project, name='consumer',
            build_log='build.log - Handling requests >=3,<4 from build-system.requires\n',
            analyzed_errors=[{'category': 'Missing Dependencies', 'items': [
                '(python3dist(requests) < 4~~ with python3dist(requests) >= 3)',
            ]}],
        )
        PackageDependency.objects.create(package=consumer, depends_on=self.package, version_constraint='')
        spec, _ = add_ignore_version_requirement('Name: consumer\n%prep\n%autosetup\n', 'requests')
        SpecFileRevision.objects.create(package=consumer, content=spec)
        query.return_value = {'requests': [PROVIDER]}
        refresh_distribution_availability_task.run(self.project.pk)
        self.package.refresh_from_db()
        self.assertIs(self.package.distribution_providers[0]['compatible'], True)

        SpecFileRevision.objects.create(package=consumer, content=spec.replace('find %{_builddir}', 'echo', 1))
        self.assertTrue(PackageDetailSerializer(self.package).data['distribution_stale'])
        refresh_distribution_availability_task.run(self.project.pk)
        self.package.refresh_from_db()
        self.assertIs(self.package.distribution_providers[0]['compatible'], False)
        self.assertFalse(self.package.distribution_providers[0]['can_force_version'])

    @patch('backend.apps.projects.tasks.send_project_update')
    @patch('backend.apps.packages.distribution.query_distribution')
    def test_requirement_and_extra_changes_invalidate_result(self, query, _send):
        query.return_value = {'requests': [PROVIDER]}
        refresh_distribution_availability_task.run(self.project.pk)
        self.package.refresh_from_db()
        self.assertFalse(PackageDetailSerializer(self.package).data['distribution_stale'])
        extra = PackageExtra.objects.create(package=self.package, name='security', enabled=True)
        self.assertTrue(PackageDetailSerializer(self.package).data['distribution_stale'])
        extra.delete()
        self.package.direct_requirements = ['requests>=3']
        self.package.save(update_fields=['direct_requirements'])
        self.assertTrue(PackageDetailSerializer(self.package).data['distribution_stale'])

    @patch('backend.apps.projects.tasks.send_project_update')
    @patch('backend.apps.packages.distribution.query_distribution')
    def test_epel_toggle_invalidates_results_and_is_used_on_refresh(self, query, _send):
        query.return_value = {'requests': [PROVIDER]}
        refresh_distribution_availability_task.run(self.project.pk)
        query.assert_called_with('10', enable_epel=False, repositories='', force=False)
        self.package.refresh_from_db()
        self.project.enable_epel = True
        self.project.save(update_fields=['enable_epel'])
        self.package.refresh_from_db()
        self.assertTrue(PackageDetailSerializer(self.package).data['distribution_stale'])
        refresh_distribution_availability_task.run(self.project.pk)
        query.assert_called_with('10', enable_epel=True, repositories='', force=False)
        self.package.refresh_from_db()
        self.assertFalse(PackageDetailSerializer(self.package).data['distribution_stale'])

    @patch('backend.apps.projects.tasks.send_project_update')
    @patch('backend.apps.packages.distribution.query_distribution')
    def test_external_repository_changes_invalidate_and_feed_refresh(self, query, _send):
        query.return_value = {'requests': [PROVIDER]}
        refresh_distribution_availability_task.run(self.project.pk)
        repositories = 'vendor|https://example.com/repo|https://example.com/key'
        serializer = ProjectUpdateSerializer(self.project, data={'build_repositories': repositories}, partial=True)
        self.assertTrue(serializer.is_valid(), serializer.errors)
        serializer.save()
        self.package.refresh_from_db()
        self.assertTrue(PackageDetailSerializer(self.package).data['distribution_stale'])
        refresh_distribution_availability_task.run(self.project.pk)
        query.assert_called_with('10', enable_epel=False, repositories=repositories, force=False)
        self.package.refresh_from_db()
        self.assertFalse(PackageDetailSerializer(self.package).data['distribution_stale'])

    def test_project_update_rejects_unsigned_repository(self):
        serializer = ProjectUpdateSerializer(
            self.project, data={'build_repositories': 'vendor|https://example.com/repo'}, partial=True,
        )
        self.assertFalse(serializer.is_valid())
        self.assertIn('build_repositories', serializer.errors)

    @patch('backend.apps.projects.tasks.send_project_update')
    @patch('backend.apps.packages.distribution.query_distribution')
    def test_query_failure_is_visible_and_does_not_replace_old_result(self, query, send):
        self.package.distribution_providers = [PROVIDER]
        self.package.save(update_fields=['distribution_providers'])
        query.side_effect = DistributionQueryError('repository unavailable')
        with self.assertRaisesRegex(DistributionQueryError, 'repository unavailable'):
            refresh_distribution_availability_task.run(self.project.pk)
        self.package.refresh_from_db()
        self.assertEqual(self.package.distribution_providers, [PROVIDER])
        self.assertIn('repository unavailable', self.package.distribution_error)
        self.assertTrue(PackageDetailSerializer(self.package).data['distribution_stale'])
        send.assert_called_once_with(self.project.pk)
