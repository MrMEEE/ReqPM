import tempfile
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch, PropertyMock

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIRequestFactory, force_authenticate

from backend.apps.packages.distribution_conversion import dependency_satisfied
from backend.apps.packages.distribution import DistributionQueryError
from backend.apps.packages.models import Package, PackageDependency, SpecFileRevision
from backend.apps.packages.tasks import (
    prepare_discovered_dependency_task, _discovered_python_requirement, fix_and_rebuild_task,
    generate_spec_file_task,
)
from backend.apps.packages.views import PackageViewSet
from backend.apps.builds.models import BuildJob, BuildQueue
from backend.apps.projects.models import Project
from backend.apps.projects.tasks import refresh_distribution_availability_task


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

    def convert(self, provider=None, force=False, mode='distribution', confirm=True):
        request = self.factory.post(
            '/api/packages/1/convert-distribution/',
            {'mode': mode, 'provider': provider, 'force': force, 'confirm': confirm}, format='json',
        )
        force_authenticate(request, self.user)
        return PackageViewSet.as_view({'post': 'convert_distribution'})(request, pk=self.package.pk)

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
        self.assertTrue(provider['compatible'])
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
        response = self.convert(self.scan(), force=True)
        self.assertEqual(response.status_code, 409)
        self.assertIn('RPM requirements cannot be changed', response.data['detail'])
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
