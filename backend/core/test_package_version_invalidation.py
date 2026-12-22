import subprocess
import tempfile
from pathlib import Path
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIRequestFactory, force_authenticate

from backend.apps.builds.models import BuildJob, BuildQueue
from backend.apps.packages.models import Package, PackageBuild, PackageDependency
from backend.apps.packages.views import PackageViewSet
from backend.apps.projects.models import Project


class PackageVersionInvalidationTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username='version-change', email='version-change@example.com',
        )
        self.project = Project.objects.create(name='version-change', owner=self.user)
        self.root = Package.objects.create(project=self.project, name='root', version='1')
        self.direct = Package.objects.create(
            project=self.project, name='direct', version='1', build_status='completed',
            build_log='previous build log',
        )
        self.transitive = Package.objects.create(
            project=self.project, name='transitive', version='1', build_status='completed',
        )
        self.unrelated = Package.objects.create(
            project=self.project, name='unrelated', version='1', build_status='completed',
        )
        PackageDependency.objects.create(package=self.direct, depends_on=self.root, dependency_type='runtime')
        PackageDependency.objects.create(package=self.transitive, depends_on=self.direct, dependency_type='build')
        PackageDependency.objects.create(package=self.root, depends_on=self.transitive, dependency_type='both')

        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.build_root = Path(temp.name) / 'artifacts'
        self.settings_override = self.settings(REQPM={**settings.REQPM, 'BUILD_DIR': str(self.build_root)})
        self.settings_override.enable()
        self.addCleanup(self.settings_override.disable)
        self.factory = APIRequestFactory()
        self.create_artifacts(self.direct)
        self.create_artifacts(self.transitive)
        self.create_artifacts(self.unrelated)

        for target in (
            'backend.apps.packages.views.generate_spec_file_task.delay',
            'backend.apps.projects.tasks.resolve_dependencies_task.delay',
            'backend.apps.packages.tasks.log_package',
            'backend.apps.packages.tasks.send_package_update',
            'backend.apps.packages.artifact_cleanup.subprocess.run',
        ):
            mocker = patch(target)
            mocker.start()
            self.addCleanup(mocker.stop)

    def create_artifacts(self, package):
        directory = self.build_root / 'package_builds' / str(package.pk)
        directory.mkdir(parents=True)
        rpm = directory / f'{package.name}-1.noarch.rpm'
        srpm = directory / f'{package.name}-1.src.rpm'
        rpm.write_bytes(b'rpm')
        srpm.write_bytes(b'srpm')
        source = self.build_root / 'sources' / package.name / 'source.tar.gz'
        source.parent.mkdir(parents=True)
        source.write_bytes(b'source')
        repo = self.build_root / 'projects' / str(self.project.pk) / 'el10'
        repo.mkdir(parents=True, exist_ok=True)
        (repo / rpm.name).write_bytes(b'rpm')
        package.rpm_path = str(rpm)
        package.srpm_path = str(srpm)
        package.save(update_fields=['rpm_path', 'srpm_path'])
        PackageBuild.objects.create(
            package=package, rhel_version='10', mock_config='test', status='completed',
            srpm_path=str(srpm), rpm_paths=[str(rpm)],
        )

    def change(self, version='2', generic=False):
        url = f'/api/packages/{self.root.pk}/'
        if generic:
            action = 'partial_update'
        else:
            action = 'change_version'
            url += 'change-version/'
        request = self.factory.patch(url, {'version': version}, format='json')
        force_authenticate(request, user=self.user)
        return PackageViewSet.as_view({'patch': action})(request, pk=self.root.pk)

    def test_change_invalidates_transitive_build_and_runtime_dependents(self):
        published = self.build_root / 'releases' / '1' / 'repo' / 'direct-1.noarch.rpm'
        published.parent.mkdir(parents=True)
        published.write_bytes(b'published')
        extra = self.build_root / 'package_builds' / str(self.direct.pk) / 'direct-extra-1.noarch.rpm'
        extra.write_bytes(b'extra')
        repo_extra = self.build_root / 'projects' / str(self.project.pk) / 'el10' / extra.name
        repo_extra.write_bytes(b'extra')

        response = self.change()

        self.assertEqual(response.status_code, 200)
        self.assertCountEqual(response.data['invalidated_dependents'], [self.direct.pk, self.transitive.pk])
        self.root.refresh_from_db()
        self.assertEqual(self.root.version, '2')
        for package in (self.direct, self.transitive):
            package.refresh_from_db()
            self.assertEqual(package.build_status, 'not_built')
            self.assertEqual(package.rpm_path, '')
            self.assertFalse(package.builds.exists())
            self.assertFalse((self.build_root / 'package_builds' / str(package.pk)).exists())
            self.assertFalse((self.build_root / 'projects' / str(self.project.pk) / 'el10' /
                              f'{package.name}-1.noarch.rpm').exists())
            self.assertTrue((self.build_root / 'sources' / package.name / 'source.tar.gz').exists())
        self.direct.refresh_from_db()
        self.assertEqual(self.direct.last_build_log, 'previous build log')
        self.unrelated.refresh_from_db()
        self.assertEqual(self.unrelated.build_status, 'completed')
        self.assertTrue(Path(self.unrelated.rpm_path).exists())
        self.assertTrue(published.exists())
        self.assertFalse(repo_extra.exists())

    def test_generic_update_invalidates_dependents(self):
        response = self.change(generic=True)
        self.assertEqual(response.status_code, 200)
        self.direct.refresh_from_db()
        self.transitive.refresh_from_db()
        self.assertEqual(self.direct.build_status, 'not_built')
        self.assertEqual(self.transitive.build_status, 'not_built')

    def test_traverses_dependents_even_if_intermediate_was_not_built(self):
        middle = Package.objects.create(project=self.project, name='middle', version='1')
        leaf = Package.objects.create(
            project=self.project, name='leaf', version='1', build_status='completed',
        )
        self.create_artifacts(leaf)
        PackageDependency.objects.create(package=middle, depends_on=self.root)
        PackageDependency.objects.create(package=leaf, depends_on=middle)

        response = self.change()

        self.assertEqual(response.status_code, 200)
        leaf.refresh_from_db()
        self.assertEqual(leaf.build_status, 'not_built')
        self.assertFalse(leaf.builds.exists())

    def test_active_or_queued_affected_build_blocks_change(self):
        for package in (self.root, self.transitive):
            for state in ('building', 'fixing', 'pending'):
                with self.subTest(package=package.name, state=state):
                    original = package.build_status
                    package.build_status = state
                    package.save(update_fields=['build_status'])
                    response = self.change()
                    self.assertEqual(response.status_code, 409)
                    self.assertIn(package.name, str(response.data))
                    self.root.refresh_from_db()
                    self.direct.refresh_from_db()
                    self.assertEqual(self.root.version, '1')
                    self.assertEqual(self.direct.build_status, 'completed')
                    self.assertTrue(Path(self.direct.rpm_path).exists())
                    package.build_status = original
                    package.save(update_fields=['build_status'])

    def test_same_version_does_not_invalidate_dependents(self):
        response = self.change(version='1')
        self.assertEqual(response.status_code, 200)
        self.direct.refresh_from_db()
        self.assertEqual(self.direct.build_status, 'completed')
        self.assertTrue(Path(self.direct.rpm_path).exists())

    def test_build_job_queue_blocks_version_change(self):
        job = BuildJob.objects.create(project=self.project, build_version='1', git_ref='', git_commit='')
        entry = BuildQueue.objects.create(build_job=job, package=self.transitive, rhel_version='10')
        for state in ('pending', 'queued', 'building', 'blocked'):
            with self.subTest(state=state):
                entry.status = state
                entry.save(update_fields=['status'])
                response = self.change(generic=True)
                self.assertEqual(response.status_code, 409)
                self.root.refresh_from_db()
                self.assertEqual(self.root.version, '1')
                self.assertTrue(Path(self.direct.rpm_path).exists())

    def test_retrying_legacy_build_remains_queued_until_retries_exhausted(self):
        from backend.apps.builds.tasks import build_package_task

        job = BuildJob.objects.create(project=self.project, build_version='1', git_ref='', git_commit='')
        entry = BuildQueue.objects.create(build_job=job, package=self.transitive, rhel_version='10')
        with patch(
            'backend.apps.builds.tasks.limiter.acquire', side_effect=ValueError('build error'),
        ), patch.object(build_package_task, 'retry', side_effect=RuntimeError('retry')):
            with self.assertRaisesRegex(RuntimeError, 'retry'):
                build_package_task.run(entry.id)
            entry.refresh_from_db()
            self.assertEqual(entry.status, 'pending')
            self.assertEqual(self.change().status_code, 409)

            build_package_task.push_request(retries=build_package_task.max_retries)
            try:
                with self.assertRaisesRegex(RuntimeError, 'retry'):
                    build_package_task.run(entry.id)
            finally:
                build_package_task.pop_request()
            entry.refresh_from_db()
            self.assertEqual(entry.status, 'failed')

    def test_published_artifact_path_is_not_deleted(self):
        published = self.build_root / 'releases' / '1' / 'repo' / 'direct-1.noarch.rpm'
        published.parent.mkdir(parents=True)
        published.write_bytes(b'published')
        self.direct.rpm_path = str(published)
        self.direct.save(update_fields=['rpm_path'])

        response = self.change()

        self.assertEqual(response.status_code, 500)
        self.assertTrue(published.exists())
        self.root.refresh_from_db()
        self.assertEqual(self.root.version, '1')

    def test_cleanup_failure_is_reported_without_changing_version(self):
        rpm = Path(self.direct.rpm_path)
        real_unlink = Path.unlink

        def fail_for_rpm(path, *args, **kwargs):
            if path == rpm:
                raise PermissionError('cannot remove rpm')
            return real_unlink(path, *args, **kwargs)

        with patch.object(Path, 'unlink', fail_for_rpm):
            response = self.change()
        self.assertEqual(response.status_code, 500)
        self.assertIn('cannot remove rpm', str(response.data))
        self.root.refresh_from_db()
        self.direct.refresh_from_db()
        self.assertEqual(self.root.version, '1')
        self.assertEqual(self.direct.build_status, 'not_built')
        self.assertEqual(self.direct.rpm_path, str(rpm))
        self.assertTrue(rpm.exists())

    def test_repository_metadata_failure_is_reported(self):
        with patch(
            'backend.apps.packages.artifact_cleanup.subprocess.run',
            side_effect=subprocess.CalledProcessError(1, 'createrepo_c'),
        ):
            response = self.change()
        self.assertEqual(response.status_code, 500)
        self.root.refresh_from_db()
        self.direct.refresh_from_db()
        self.assertEqual(self.root.version, '1')
        self.assertEqual(self.direct.build_status, 'not_built')
        self.assertIn('Could not remove invalidated build artifacts', self.direct.build_error_message)
