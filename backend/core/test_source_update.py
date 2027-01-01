import io
import subprocess
import tarfile
import tempfile
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from unittest import skipUnless

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse
from rest_framework.test import APIRequestFactory, force_authenticate

from backend.apps.builds.models import BuildJob, BuildQueue
from backend.apps.builds.tasks import build_package_task
from backend.apps.packages.models import Package, PackageDependency, PackageExtra, SpecFileRevision
from backend.apps.packages.tasks import build_single_package_task, fetch_package_source_task, generate_spec_file_task
from backend.apps.packages.views import PackageViewSet
from backend.apps.projects.models import Project, ProjectCollaborator
from backend.apps.projects.source_update import (
    SourceUpdateApplyError, SourceUpdateError, SourceUpdateResolutionError, _filter_prospective_rpm_consumers,
    apply_reviewed_change, convert_reviewed_provider,
    apply_source_review,
    change_reviewed_version, prepare_source_review,
    refresh_reviewed_rpm_selections, reviewed_rpm_selections, validate_reviewed_prospective_dependencies,
    resolve_reviewed_dependencies, validate_reviewed_rpm_combination,
    source_review_apply_lock_key, source_review_cache_key, source_review_fingerprint,
    verified_review_sources,
)
from backend.apps.projects.tasks import apply_source_review_task, prepare_source_review_task


class SourceUpdateReviewTests(TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.repo = Path(self.temporary.name) / 'source'
        self.repo.mkdir()
        override = self.settings(REQPM={
            **settings.REQPM, 'GIT_CACHE_DIR': str(Path(self.temporary.name) / 'git-cache'),
            'BUILD_DIR': str(Path(self.temporary.name) / 'build'),
            'RETAINED_ARTIFACTS_DIR': '',
            'PROJECT_REPOSITORY_DIR': '',
        })
        override.enable()
        self.addCleanup(override.disable)
        self.git('init', '-q', '-b', 'main')
        self.git('config', 'user.email', 'test@example.test')
        self.git('config', 'user.name', 'Test')
        self.write_requirements('demo>=2,<4\nnew-package>=1\n')
        owner = get_user_model().objects.create_user(
            username='source-review', email='source-review@example.test',
        )
        self.project = Project.objects.create(
            name='source-review', owner=owner, git_url=str(self.repo), git_branch='main',
            requirements_files=['requirements.txt'], rhel_version='10', status='ready',
        )

    def git(self, *args):
        return subprocess.check_output(['git', *args], cwd=self.repo, text=True).strip()

    def write_requirements(self, contents):
        (self.repo / 'requirements.txt').write_text(contents)
        self.git('add', 'requirements.txt')
        self.git('commit', '-qm', 'Update requirements')

    def pypi_release(self, version='2'):
        return {
            'info': {
                'name': 'demo', 'version': version, 'requires_dist': ['dep>=2; extra == "feature"'],
                'provides_extra': ['feature'],
            },
            'urls': [{
                'packagetype': 'sdist', 'filename': f'demo-{version}.tar.gz',
                'url': 'https://files.example.test/demo.tar.gz', 'digests': {'sha256': 'a' * 64},
            }],
        }

    def git_package(self, version='2'):
        return Package.objects.create(
            project=self.project, name='demo', python_name='demo', version=version,
            is_direct_dependency=True, direct_requirements=['demo @ git+https://example.test/demo.git@main'],
            git_requirement='git+https://example.test/demo.git@main', git_commit='a' * 40,
            git_archive_sha256='b' * 64, git_python_version=version,
            git_metadata={'name': 'demo', 'version': version, 'dependencies': [], 'extras': {'feature': ['old']}},
        )

    @patch('backend.apps.projects.source_update.PyPIClient')
    @patch('backend.apps.projects.source_update.query_distribution', return_value={})
    @patch('backend.apps.packages.distribution.query_distribution', return_value={})
    def test_git_to_pypi_review_and_apply_same_version(self, distribution, query, pypi):
        self.write_requirements('demo[feature]>=2\n')
        package = self.git_package()
        package.build_system = Package.BuildSystem.POETRY
        package.save(update_fields=['build_system'])
        PackageExtra.objects.create(package=package, name='feature', enabled=True, dependencies='old')
        SpecFileRevision.objects.create(package=package, content='Git spec', commit_message='Git')
        old_source = package.source_directory
        old_source.mkdir(parents=True)
        (old_source / f'demo-{package.git_commit}.tar.gz').write_bytes(b'old source')
        pypi.return_value.get_all_versions.return_value = ['2']
        pypi.return_value.get_package_info.return_value = SimpleNamespace(
            name='demo', version='2', requires_dist=['dep>=2; extra == "feature"'],
        )
        pypi.return_value._fetch_metadata.return_value = self.pypi_release()
        review = prepare_source_review(self.project)
        self.assertEqual(review['changes'][0]['source_transition'], 'git-to-pypi')
        with patch('backend.apps.packages.tasks.generate_spec_file_task.delay') as spec, \
             patch('backend.apps.projects.tasks.resolve_dependencies_task.delay') as resolve, \
             patch('backend.apps.projects.tasks.send_project_update'):
            result = apply_source_review(self.project, review, {'demo': True}, {'demo': None})
        package.refresh_from_db()
        self.assertEqual(result['applied'], ['demo'])
        self.assertEqual(package.version, '2')
        self.assertFalse(package.git_requirement)
        self.assertFalse(package.git_commit)
        self.assertFalse(package.git_archive_sha256)
        self.assertFalse(package.git_python_version)
        self.assertEqual(package.git_metadata, {})
        self.assertEqual(package.build_system, Package.BuildSystem.UNKNOWN)
        self.assertTrue(package.source_update_spec_pending)
        self.assertFalse(package.source_fetched)
        self.assertNotEqual(package.source_directory, old_source)
        self.assertEqual(package.extras.get(name='feature').dependencies, 'dep>=2')
        self.project.refresh_from_db()
        self.assertTrue(self.project.source_update_graph_pending)
        spec.assert_called_once_with(package.pk, force=True, auto_fetch=False, respect_source_skips=True)
        resolve.assert_called_once_with(self.project.pk, recursive=True)

    @patch('backend.apps.projects.source_update.PyPIClient')
    @patch('backend.apps.projects.source_update.query_distribution', return_value={})
    @patch('backend.apps.packages.distribution.query_distribution', return_value={})
    def test_git_to_pypi_skip_preserves_source_and_later_sync_guard(self, distribution, query, pypi):
        self.write_requirements('demo>=2\n')
        package = self.git_package()
        pypi.return_value.get_all_versions.return_value = ['2']
        pypi.return_value.get_package_info.return_value = SimpleNamespace(name='demo', version='2', requires_dist=[])
        pypi.return_value._fetch_metadata.return_value = self.pypi_release()
        review = prepare_source_review(self.project)
        with patch('backend.apps.projects.tasks.send_project_update'):
            result = apply_source_review(self.project, review, {'demo': False}, {})
        package.refresh_from_db()
        self.project.refresh_from_db()
        self.assertEqual(result['skipped'], ['demo'])
        self.assertTrue(package.git_requirement)
        self.assertEqual(package.git_commit, 'a' * 40)
        self.assertEqual(self.project.source_update_skipped, ['demo'])

    @skipUnless(subprocess.run(
        ['/usr/bin/python3', '-c', 'import rpm'], capture_output=True, check=False,
    ).returncode == 0, 'system RPM bindings are not available')
    @patch('backend.apps.projects.source_update.PyPIClient')
    @patch('backend.apps.projects.source_update.query_distribution')
    @patch('backend.apps.packages.distribution.query_distribution')
    def test_git_to_pypi_can_select_a_compatible_distribution_provider(self, distribution, query, pypi):
        self.write_requirements('demo>=2\n')
        package = self.git_package()
        provider = {
            'name': 'python3-demo', 'arch': 'noarch', 'evr': '2-1', 'repository': 'baseos',
            'version': '2', 'python': '3', 'extras': [],
            'requires': [], 'provides': ['python3dist(demo) = 2'],
        }
        distribution.return_value = query.return_value = {'demo': [provider]}
        pypi.return_value.get_all_versions.return_value = ['2']
        pypi.return_value._fetch_metadata.return_value = self.pypi_release()
        review = prepare_source_review(self.project)
        choice = review['changes'][0]['providers'][0]
        with patch('backend.apps.packages.tasks.generate_spec_file_task.delay'), \
             patch('backend.apps.projects.tasks.resolve_dependencies_task.delay'), \
             patch('backend.apps.projects.tasks.send_project_update'):
            apply_source_review(self.project, review, {'demo': True}, {'demo': choice})
        package.refresh_from_db()
        self.assertFalse(package.git_requirement)
        self.assertEqual(package.distribution_selection['provider']['evr'], '2-1')
        self.assertEqual(package.build_status, 'not_required')

    @patch('backend.apps.projects.source_update.PyPIClient')
    @patch('backend.apps.projects.source_update.query_distribution', return_value={})
    def test_git_version_not_published_uses_available_pypi_version(self, query, pypi):
        self.write_requirements('demo>=2\n')
        self.git_package(version='2')
        pypi.return_value.get_all_versions.return_value = ['invalid', '3']
        pypi.return_value.get_package_info.return_value = SimpleNamespace(name='demo', version='3', requires_dist=[])
        pypi.return_value._fetch_metadata.return_value = self.pypi_release('3')
        review = prepare_source_review(self.project)
        self.assertEqual(review['changes'][0]['version'], '3')

    @patch('backend.apps.projects.source_update.PyPIClient')
    @patch('backend.apps.projects.source_update.query_distribution', return_value={})
    def test_git_to_pypi_rechecks_metadata_before_modifying_package(self, query, pypi):
        self.write_requirements('demo>=2\n')
        package = self.git_package()
        pypi.return_value.get_all_versions.return_value = ['2']
        pypi.return_value.get_package_info.return_value = SimpleNamespace(name='demo', version='2', requires_dist=[])
        pypi.return_value._fetch_metadata.side_effect = [
            self.pypi_release(),
            {**self.pypi_release(), 'urls': []},
        ]
        review = prepare_source_review(self.project)
        with self.assertRaisesRegex(SourceUpdateError, 'no verifiable source distribution'):
            apply_source_review(self.project, review, {'demo': True}, {'demo': None})
        package.refresh_from_db()
        self.assertTrue(package.git_requirement)
        self.assertEqual(package.git_commit, 'a' * 40)

    @patch('backend.apps.projects.source_update.PyPIClient')
    @patch('backend.apps.projects.source_update.query_distribution', return_value={})
    @patch('backend.apps.packages.distribution.query_distribution', return_value={})
    def test_unavailable_pypi_transition_can_be_skipped_but_not_accepted(self, distribution, query, pypi):
        self.write_requirements('demo>=2\n')
        package = self.git_package()
        pypi.return_value.get_all_versions.return_value = ['2']
        pypi.return_value._fetch_metadata.return_value = {'info': {'name': 'demo', 'version': '2'}, 'urls': []}
        review = prepare_source_review(self.project)
        change = review['changes'][0]
        self.assertIn('no verifiable source distribution', change['unavailable_reason'])
        with self.assertRaisesRegex(SourceUpdateError, 'no verifiable source distribution'):
            reviewed_rpm_selections(self.project, review, {'demo': True}, {'demo': None})
        with patch('backend.apps.projects.tasks.send_project_update'):
            self.assertEqual(apply_source_review(self.project, review, {'demo': False}, {})['skipped'], ['demo'])
        package.refresh_from_db()
        self.assertEqual(package.git_commit, 'a' * 40)

    def test_git_refresh_cannot_restore_a_superseded_source(self):
        from backend.apps.packages.git_sources import GitSourceConflict, apply_git_source

        package = self.git_package()
        expected = (package.git_requirement, package.git_commit, package.source_cache_generation)
        Package.objects.filter(pk=package.pk).update(
            git_requirement='', git_commit='', source_cache_generation='new-generation',
        )
        source = SimpleNamespace(
            commit='a' * 40, metadata={'version': '2', 'extras': {}},
            archive_path=Path(self.temporary.name) / 'snapshot.tar.gz',
        )
        with patch('backend.apps.packages.git_sources.valid_source_archive', return_value=True):
            with self.assertRaisesRegex(GitSourceConflict, 'source changed while refreshing'):
                apply_git_source(package, expected[0], source, [], expected_source=expected)
        package.refresh_from_db()
        self.assertFalse(package.git_requirement)
        self.assertEqual(package.source_cache_generation, 'new-generation')

    def test_git_to_pypi_rejects_busy_build_and_direct_git_consumers(self):
        package = self.git_package()
        consumer = Package.objects.create(project=self.project, name='consumer', version='1')
        relation = PackageDependency.objects.create(
            package=consumer, depends_on=package,
            version_constraint='demo @ git+https://example.test/demo.git@main',
        )
        change = {
            'name': 'demo', 'package_id': package.pk, 'kind': 'update', 'python_name': 'demo',
            'version': '2', 'requirements': ['demo>=2'], 'files': ['requirements.txt'],
            'extras': [], 'source_url': '', 'source_transition': 'git-to-pypi',
        }
        with self.assertRaisesRegex(SourceUpdateError, 'still requires a direct source URL'):
            apply_reviewed_change(
                self.project, change, True, source_review_fingerprint(self.project),
                pypi_transition={'extras': {}},
            )
        relation.delete()
        consumer.build_status = 'building'
        consumer.save(update_fields=['build_status'])
        PackageDependency.objects.create(package=consumer, depends_on=package, version_constraint='demo>=2')
        with self.assertRaisesRegex(SourceUpdateError, 'active or queued'):
            apply_reviewed_change(
                self.project, change, True, source_review_fingerprint(self.project),
                pypi_transition={'extras': {}},
            )
        package.refresh_from_db()
        self.assertTrue(package.git_requirement)

    def test_git_to_pypi_invalidates_dependent_artifacts_even_when_version_matches(self):
        package = self.git_package()
        consumer = Package.objects.create(project=self.project, name='consumer', version='1', build_status='completed')
        PackageDependency.objects.create(package=consumer, depends_on=package, version_constraint='>=2')
        output = Path(settings.REQPM['BUILD_DIR']) / 'package_builds' / str(consumer.pk)
        output.mkdir(parents=True)
        rpm = output / 'consumer-1.noarch.rpm'
        rpm.write_bytes(b'rpm')
        consumer.rpm_path = str(rpm)
        consumer.save(update_fields=['rpm_path'])
        change = {
            'name': 'demo', 'package_id': package.pk, 'kind': 'update', 'python_name': 'demo',
            'version': '2', 'requirements': ['demo>=2'], 'files': ['requirements.txt'],
            'extras': [], 'source_url': '', 'source_transition': 'git-to-pypi',
        }
        apply_reviewed_change(
            self.project, change, True, source_review_fingerprint(self.project),
            pypi_transition={'extras': {}},
        )
        consumer.refresh_from_db()
        self.assertFalse(rpm.exists())
        self.assertFalse(consumer.rpm_path)
        self.assertEqual(consumer.build_status, 'not_built')

    def test_git_to_pypi_cleanup_failure_preserves_failure_state(self):
        package = self.git_package()
        change = {
            'name': 'demo', 'package_id': package.pk, 'kind': 'update', 'python_name': 'demo',
            'version': '2', 'requirements': ['demo>=2'], 'files': ['requirements.txt'],
            'extras': [], 'source_url': '', 'source_transition': 'git-to-pypi',
        }
        with patch(
            'backend.apps.packages.artifact_cleanup.wipe_package_build_artifacts_for_rebuild',
            side_effect=OSError('cleanup failed'),
        ):
            with self.assertRaisesRegex(SourceUpdateError, 'cleanup failed'):
                apply_reviewed_change(
                    self.project, change, True, source_review_fingerprint(self.project),
                    pypi_transition={'extras': {}},
                )
        package.refresh_from_db()
        self.assertTrue(package.git_requirement)
        self.assertEqual(package.build_status, 'failed')
        self.assertIn('cleanup failed', package.build_error_message)
        self.project.refresh_from_db()
        self.assertFalse(self.project.source_update_graph_pending)

    def test_graph_pending_defers_spec_and_both_build_workers(self):
        self.project.source_update_graph_pending = True
        self.project.save(update_fields=['source_update_graph_pending'])
        package = Package.objects.create(project=self.project, name='demo', version='2', build_status='pending')
        job = BuildJob.objects.create(project=self.project, build_version='1', git_ref='', git_commit='')
        entry = BuildQueue.objects.create(build_job=job, package=package, rhel_version='10')
        initial_status = entry.status
        with patch('backend.apps.builds.concurrency.task_limiter.try_acquire', return_value=nullcontext()), \
             patch('backend.apps.packages.tasks.generate_spec_file_task.apply_async') as spec_retry, \
             patch('backend.apps.packages.tasks._claim_build_slot', return_value=nullcontext()), \
             patch('backend.apps.packages.tasks.build_single_package_task.apply_async') as build_retry, \
             patch('backend.apps.builds.tasks.limiter.acquire', return_value=nullcontext()), \
             patch('backend.apps.builds.tasks.build_package_task.apply_async') as queue_retry:
            generate_spec_file_task.run(package.pk, force=True)
            build_single_package_task.run(package.pk)
            build_package_task.run(entry.pk)
        spec_retry.assert_called_once()
        build_retry.assert_called_once()
        queue_retry.assert_called_once()
        entry.refresh_from_db()
        package.refresh_from_db()
        self.assertEqual(entry.status, initial_status)
        self.assertEqual(package.build_status, 'pending')

    def test_graph_pending_prevents_build_jobs_from_being_created_with_stale_graph(self):
        from backend.apps.builds.tasks import create_build_job_task

        self.project.source_update_graph_pending = True
        self.project.save(update_fields=['source_update_graph_pending'])
        Package.objects.create(project=self.project, name='demo', version='2')
        with patch('backend.apps.builds.tasks.send_build_job_update'):
            create_build_job_task.run(self.project.pk, ['10'])
        job = BuildJob.objects.get(project=self.project)
        self.assertEqual(job.status, 'failed')
        self.assertIn('dependency resolution', job.status_message)
        self.assertFalse(BuildQueue.objects.filter(build_job=job).exists())

    def test_graph_guard_is_rechecked_before_starting_a_build(self):
        package = Package.objects.create(project=self.project, name='demo', version='2', build_status='pending')

        def mark_pending(_package):
            Project.objects.filter(pk=self.project.pk).update(source_update_graph_pending=True)
            return False

        with patch('backend.apps.packages.tasks._claim_build_slot', return_value=nullcontext()), \
             patch('backend.apps.packages.tasks._defer_known_dependency_blockers', side_effect=mark_pending), \
             patch('backend.apps.packages.tasks.build_single_package_task.apply_async') as retry:
            build_single_package_task.run(package.pk)
        retry.assert_called_once()
        package.refresh_from_db()
        self.assertEqual(package.build_status, 'pending')

    def test_graph_pending_clears_only_after_recursive_resolution(self):
        from packaging.requirements import Requirement
        from backend.apps.projects.tasks import resolve_dependencies_task

        self.project.source_update_graph_pending = True
        self.project.save(update_fields=['source_update_graph_pending'])
        package = Package.objects.create(
            project=self.project, name='demo', version='2', source_update_spec_pending=True,
        )
        metadata = {
            'demo': SimpleNamespace(version='2', runtime_dependencies=['dep>=1'], requires_dist=['dep>=1']),
            'dep': SimpleNamespace(version='1', runtime_dependencies=[], requires_dist=[]),
        }
        with patch('backend.core.pypi_client.PyPIClient') as client, \
             patch('backend.apps.projects.tasks.resolve_dependencies_task.delay') as resolve, \
             patch('backend.apps.packages.tasks.generate_spec_file_task.delay') as spec, \
             patch('backend.apps.packages.tasks.refresh_missing_packages_state_task.delay'), \
             patch('backend.apps.projects.tasks.scan_unused_dependencies_task.delay'), \
             patch('backend.apps.projects.tasks.refresh_distribution_availability_task.delay'), \
             patch('backend.apps.projects.tasks.send_project_update'):
            client.return_value.get_package_info.side_effect = lambda name, *args: metadata[name]
            client.return_value.get_all_versions.return_value = ['1']
            client.return_value._parse_package_name.side_effect = lambda raw: Requirement(raw).name
            with self.captureOnCommitCallbacks(execute=True):
                resolve_dependencies_task.run(self.project.pk)
            self.project.refresh_from_db()
            self.assertTrue(self.project.source_update_graph_pending)
            resolve.assert_called_once_with(self.project.pk, recursive=True)
            with self.captureOnCommitCallbacks(execute=True):
                resolve_dependencies_task.run(self.project.pk, recursive=True)
            self.project.refresh_from_db()
            self.assertFalse(self.project.source_update_graph_pending)
            spec.assert_any_call(package.pk, force=True, auto_fetch=False, respect_source_skips=True)

    def test_graph_pending_remains_after_resolution_failure(self):
        from backend.apps.projects.tasks import resolve_dependencies_task

        self.project.source_update_graph_pending = True
        self.project.save(update_fields=['source_update_graph_pending'])
        Package.objects.create(project=self.project, name='demo', version='2', source_update_spec_pending=True)
        with patch('backend.core.pypi_client.PyPIClient') as client, \
             patch.object(resolve_dependencies_task, 'retry', side_effect=ValueError('retry required')):
            client.return_value.get_package_info.return_value = None
            with self.assertRaisesRegex(ValueError, 'retry required'):
                resolve_dependencies_task.run(self.project.pk)
        self.project.refresh_from_db()
        self.assertTrue(self.project.source_update_graph_pending)

    def test_graph_pending_cannot_be_cleared_by_unscheduled_resolution(self):
        from backend.apps.projects.tasks import resolve_dependencies_task

        self.project.source_update_graph_pending = True
        self.project.save(update_fields=['source_update_graph_pending'])
        with self.assertRaisesRegex(ValueError, 'require scheduled dependency resolution'):
            resolve_dependencies_task.run(
                self.project.pk, recursive=True, schedule_followups=False,
                expected_fingerprint=source_review_fingerprint(self.project),
            )
        self.project.refresh_from_db()
        self.assertTrue(self.project.source_update_graph_pending)

    def test_graph_guard_cannot_clear_while_source_apply_is_running(self):
        from backend.apps.projects.tasks import resolve_dependencies_task

        self.project.source_update_graph_pending = True
        self.project.save(update_fields=['source_update_graph_pending'])
        Package.objects.create(project=self.project, name='demo', version='2', source_update_spec_pending=True)
        key = source_review_apply_lock_key(self.project.pk)
        cache.set(key, 'review', 60)
        self.addCleanup(cache.delete, key)
        with patch('backend.core.pypi_client.PyPIClient') as client, \
             patch.object(resolve_dependencies_task, 'retry', side_effect=ValueError('retry required')):
            client.return_value.get_package_info.return_value = SimpleNamespace(
                version='2', runtime_dependencies=[], requires_dist=[],
            )
            with self.assertRaisesRegex(ValueError, 'retry required'):
                resolve_dependencies_task.run(self.project.pk)
        self.project.refresh_from_db()
        self.assertTrue(self.project.source_update_graph_pending)

    def test_graph_guard_cannot_clear_if_packages_change_during_resolution(self):
        from backend.apps.projects.tasks import resolve_dependencies_task

        self.project.source_update_graph_pending = True
        self.project.save(update_fields=['source_update_graph_pending'])
        package = Package.objects.create(project=self.project, name='demo', version='2', source_update_spec_pending=True)

        def metadata(*args):
            Package.objects.filter(pk=package.pk).update(version='3')
            return SimpleNamespace(version='2', runtime_dependencies=[], requires_dist=[])

        with patch('backend.core.pypi_client.PyPIClient') as client, \
             patch.object(resolve_dependencies_task, 'retry', side_effect=ValueError('retry required')):
            client.return_value.get_package_info.side_effect = metadata
            with self.assertRaisesRegex(ValueError, 'retry required'):
                resolve_dependencies_task.run(self.project.pk)
        self.project.refresh_from_db()
        self.assertTrue(self.project.source_update_graph_pending)

    def test_git_to_pypi_rejects_review_after_build_system_changes(self):
        package = self.git_package()
        fingerprint = source_review_fingerprint(self.project)
        package.build_system = Package.BuildSystem.POETRY
        package.save(update_fields=['build_system'])
        change = {
            'name': 'demo', 'package_id': package.pk, 'kind': 'update', 'python_name': 'demo',
            'version': '2', 'requirements': ['demo>=2'], 'files': ['requirements.txt'],
            'extras': [], 'source_url': '', 'source_transition': 'git-to-pypi',
        }
        with self.assertRaisesRegex(SourceUpdateError, 'changed after'):
            apply_reviewed_change(self.project, change, True, fingerprint, pypi_transition={'extras': {}})
        package.refresh_from_db()
        self.assertTrue(package.git_requirement)

    @patch('backend.apps.projects.source_update.PyPIClient')
    @patch('backend.apps.projects.source_update.query_distribution')
    def test_preview_uses_latest_branch_and_does_not_change_packages(self, query, pypi):
        demo = Package.objects.create(
            project=self.project, name='demo', version='2.5', is_direct_dependency=True,
            direct_requirements=['demo>=1'],
        )
        removed = Package.objects.create(
            project=self.project, name='removed', version='1', is_direct_dependency=True,
            direct_requirements=['removed==1'],
        )
        query.return_value = {'new-package': [{
            'name': 'python3-new-package', 'arch': 'noarch', 'evr': '1.2-1',
            'repository': 'baseos', 'python': '3', 'version': '1.2', 'extras': [], 'requires': [],
        }]}
        pypi.return_value.get_all_versions.return_value = ['0.9', '1.2', '1.4']
        pypi.return_value.get_package_info.return_value = SimpleNamespace(requires_dist=[])
        self.write_requirements('demo>=2,<4\nnew-package>=1\nnew-package<2\n')
        preview = prepare_source_review(self.project)
        self.assertEqual(preview['commit'], self.git('rev-parse', 'HEAD'))
        changes = {change['name']: change for change in preview['changes']}
        self.assertEqual(changes['demo']['version'], '2.5')
        self.assertEqual(changes['new-package']['version'], '1.4')
        self.assertEqual(changes['new-package']['providers'][0]['version'], '1.2')
        self.assertEqual(changes['removed']['kind'], 'remove')
        demo.refresh_from_db()
        removed.refresh_from_db()
        self.assertEqual(demo.direct_requirements, ['demo>=1'])
        self.assertTrue(removed.is_direct_dependency)
        self.assertFalse(Package.objects.filter(project=self.project, name='new-package').exists())

    @patch('backend.apps.projects.source_update.PyPIClient')
    @patch('backend.apps.projects.source_update.query_distribution')
    def test_preview_checks_new_consumers_before_offering_distribution(self, query, pypi):
        query.return_value = {'new-package': [{
            'name': 'python3-new-package', 'arch': 'noarch', 'evr': '1.2-1',
            'repository': 'baseos', 'python': '3', 'version': '1.2', 'extras': [],
        }]}
        pypi.return_value.get_all_versions.return_value = ['1.2', '3.0']
        pypi.return_value.get_package_info.side_effect = lambda name, version: SimpleNamespace(
            requires_dist=['new-package>=2'] if name == 'demo' else [],
        )
        review = prepare_source_review(self.project)
        change = next(item for item in review['changes'] if item['name'] == 'new-package')
        self.assertEqual(change['providers'], [])

    @patch('backend.apps.projects.source_update.PyPIClient')
    @patch('backend.apps.projects.source_update.query_distribution')
    @patch('backend.apps.packages.rpm_dependency_metadata.inspect_rpm_candidates')
    def test_new_provider_checks_existing_distribution_consumers_without_recorded_links(self, inspect, query, pypi):
        selected = {
            'name': 'python3-consumer', 'arch': 'noarch', 'evr': '1-1', 'repository': 'baseos',
            'python': '3', 'version': '1', 'extras': [],
            'requires': ['python3dist(new-package) >= 2'],
        }
        Package.objects.create(
            project=self.project, name='consumer', version='1',
            distribution_selection={'provider': selected},
        )
        query.return_value = {
            'consumer': [selected],
            'new-package': [{
                'name': 'python3-new-package', 'arch': 'noarch', 'evr': '1-1',
                'repository': 'baseos', 'python': '3', 'version': '1', 'extras': [],
            }],
        }
        pypi.return_value.get_all_versions.return_value = ['1', '3']
        pypi.return_value.get_package_info.return_value = SimpleNamespace(requires_dist=[])

        def verify(candidates, consumers, package_name, selected=None):
            self.assertEqual(package_name, 'new-package')
            self.assertEqual(consumers[0]['name'], 'python3-consumer')
            return [{**candidate, 'rpm_compatible': False, 'rpm_compatibility_reasons': ['incompatible']}
                    for candidate in candidates]

        inspect.side_effect = verify
        review = prepare_source_review(self.project)
        change = next(item for item in review['changes'] if item['name'] == 'new-package')
        self.assertEqual(change['providers'], [])
        inspect.assert_called()

    @patch('backend.apps.projects.source_update.PyPIClient')
    @patch('backend.apps.projects.source_update.query_distribution')
    @patch('backend.apps.packages.rpm_dependency_metadata.inspect_rpm_candidates')
    def test_preview_checks_prospective_rpm_consumers_against_other_candidates(self, inspect, query, pypi):
        query.return_value = {
            name: [{
                'name': f'python3-{name}', 'arch': 'noarch', 'evr': f'{version}-1',
                'repository': 'baseos', 'python': '3', 'version': version, 'extras': [],
                'provides': [f'python3dist({name}) = {version}'],
                'requires': ['python3dist(new-package) >= 2'] if name == 'demo' else [],
            }]
            for name, version in [('demo', '3'), ('new-package', '1')]
        }
        pypi.return_value.get_all_versions.return_value = ['1', '3']
        pypi.return_value.get_package_info.return_value = SimpleNamespace(requires_dist=[])

        def verify(candidates, consumers, package_name, selected=None):
            return [{
                **candidate, 'rpm_compatible': package_name != 'new-package',
                'rpm_compatibility_reasons': [],
            } for candidate in candidates]

        inspect.side_effect = verify
        review = prepare_source_review(self.project)
        changes = {change['name']: change for change in review['changes']}
        self.assertEqual(changes['demo']['providers'], [])
        self.assertEqual(changes['new-package']['providers'], [])
        self.assertEqual(inspect.call_count, 2)

    @patch('backend.apps.projects.source_update.PyPIClient')
    @patch('backend.apps.projects.source_update.query_distribution')
    @patch('backend.apps.packages.rpm_dependency_metadata.inspect_rpm_candidates')
    def test_candidate_cannot_break_an_existing_selected_provider(self, inspect, query, pypi):
        selected = {
            'name': 'python3-consumer', 'arch': 'noarch', 'evr': '1-1', 'repository': 'baseos',
            'python': '3', 'version': '1', 'extras': [],
            'provides': ['python3dist(consumer) = 1'], 'requires': [],
        }
        Package.objects.create(
            project=self.project, name='consumer', version='1',
            distribution_selection={'provider': selected},
        )
        query.return_value = {
            'consumer': [selected],
            'new-package': [{
                'name': 'python3-new-package', 'arch': 'noarch', 'evr': '1-1',
                'repository': 'baseos', 'python': '3', 'version': '1', 'extras': [],
                'provides': ['python3dist(new-package) = 1'],
                'requires': ['python3dist(consumer) >= 2'],
            }],
        }
        pypi.return_value.get_all_versions.return_value = ['1', '3']
        pypi.return_value.get_package_info.return_value = SimpleNamespace(requires_dist=[])
        inspect.side_effect = lambda candidates, consumers, package_name, selected=None: [{
            **item, 'rpm_compatible': package_name != 'consumer', 'rpm_compatibility_reasons': [],
        } for item in candidates]
        review = prepare_source_review(self.project)
        change = next(item for item in review['changes'] if item['name'] == 'new-package')
        self.assertEqual(change['providers'], [])

    @skipUnless(subprocess.run(
        ['/usr/bin/python3', '-c', 'import rpm'], capture_output=True, check=False,
    ).returncode == 0, 'system RPM bindings are not available')
    def test_rpm_validation_rejects_conflicting_prospective_consumers(self):
        dependency = {
            'name': 'python3-dependency', 'arch': 'noarch', 'evr': '1-1', 'repository': 'baseos',
            'version': '1', 'provides': ['python3dist(dependency) = 1'], 'requires': [],
        }
        consumer = {
            'name': 'python3-consumer', 'arch': 'noarch', 'evr': '1-1', 'repository': 'baseos',
            'version': '1', 'provides': ['python3dist(consumer) = 1'],
            'requires': ['python3dist(dependency) >= 2'],
        }
        changes = [
            {'name': 'dependency', 'python_name': 'dependency', 'providers': [dependency]},
            {'name': 'consumer', 'python_name': 'consumer', 'providers': [consumer]},
        ]
        _filter_prospective_rpm_consumers(changes, {}, set())
        self.assertEqual(changes[0]['providers'], [])
        self.assertEqual(changes[1]['providers'], [])

    @skipUnless(subprocess.run(
        ['/usr/bin/python3', '-c', 'import rpm'], capture_output=True, check=False,
    ).returncode == 0, 'system RPM bindings are not available')
    def test_rpm_validation_keeps_independent_compatible_candidates(self):
        changes = [{
            'name': name, 'python_name': name, 'providers': [{
                'name': f'python3-{name}', 'arch': 'noarch', 'evr': '1-1', 'repository': 'baseos',
                'version': '1', 'provides': [f'python3dist({name}) = 1'], 'requires': [],
            }],
        } for name in ('one', 'two')]
        _filter_prospective_rpm_consumers(changes, {}, set())
        self.assertTrue(all(len(change['providers']) == 1 for change in changes))

    def test_reviewed_rpm_selections_respect_skips_and_use_server_metadata(self):
        selected = {
            'name': 'python3-skipped', 'arch': 'noarch', 'evr': '1-1', 'repository': 'baseos',
            'version': '1', 'python': '3', 'requires': [], 'provides': ['python3dist(skipped) = 1'],
        }
        Package.objects.create(
            project=self.project, name='skipped', version='1', distribution_selection={'provider': selected},
        )
        Package.objects.create(project=self.project, name='existing-local', version='1')
        proposed = {
            'name': 'python3-new', 'arch': 'noarch', 'evr': '2-1', 'repository': 'baseos',
            'version': '2', 'python': '3', 'compatible': True,
            'requires': ['python3dist(other) >= 1'], 'provides': ['python3dist(new) = 2'],
        }
        review = {'changes': [
            {'name': 'skipped', 'kind': 'update', 'providers': []},
            {'name': 'existing-local', 'kind': 'remove', 'providers': []},
            {'name': 'new', 'kind': 'add', 'providers': [proposed]},
            {'name': 'local-new', 'kind': 'add', 'providers': []},
        ]}
        choices = {'new': {**proposed, 'requires': []}, 'local-new': None}
        result, local = reviewed_rpm_selections(self.project, review, {
            'skipped': False, 'existing-local': True, 'new': True, 'local-new': True,
        }, choices)
        self.assertEqual(result, {'skipped': selected, 'new': proposed})
        self.assertEqual(local, {'existing-local', 'local-new'})

    def test_reviewed_rpm_selections_reject_unreviewed_or_missing_choices(self):
        proposed = {
            'name': 'python3-new', 'arch': 'noarch', 'evr': '2-1', 'repository': 'baseos',
            'version': '2', 'python': '3', 'compatible': True,
        }
        review = {'changes': [{'name': 'new', 'kind': 'add', 'providers': [proposed]}]}
        with self.assertRaisesRegex(SourceUpdateError, 'Choose a local build'):
            reviewed_rpm_selections(self.project, review, {'new': True}, {})
        with self.assertRaisesRegex(SourceUpdateError, 'not in this review'):
            reviewed_rpm_selections(self.project, review, {'new': True}, {
                'new': {**proposed, 'evr': '3-1'},
            })
        with self.assertRaisesRegex(SourceUpdateError, 'Choose a local build'):
            reviewed_rpm_selections(self.project, review, {'new': False}, {'new': None})

    @patch('backend.apps.projects.source_update.query_distribution')
    def test_selected_rpm_metadata_is_refreshed_from_repository(self, query):
        selected = {
            'name': 'python3-demo', 'arch': 'noarch', 'evr': '2-1', 'repository': 'baseos',
            'version': '2', 'python': '3', 'extras': ['extra'],
            'requires': [], 'provides': ['python3dist(demo) = 2'],
        }
        updated = {**selected, 'requires': ['python3dist(other) >= 2']}
        query.return_value = {'demo': [{**updated, 'extras': []}, updated]}
        refreshed = refresh_reviewed_rpm_selections(self.project, {'demo': selected})
        self.assertEqual(refreshed['demo']['requires'], ['python3dist(other) >= 2'])
        self.assertEqual(selected['requires'], [])
        query.assert_called_once_with('10', enable_epel=False, repositories='', force=True)

    @patch('backend.apps.projects.source_update.query_distribution')
    def test_selected_rpm_refresh_rejects_missing_or_inconsistent_metadata(self, query):
        selected = {
            'name': 'python3-demo', 'arch': 'noarch', 'evr': '2-1', 'repository': 'baseos',
            'version': '2', 'python': '3', 'extras': ['extra'],
            'requires': [], 'provides': ['python3dist(demo) = 2'],
        }
        for records, error in (
            ([], 'no longer available'),
            ([{**selected, 'extras': []}], 'extras changed'),
            ([{**selected, 'extras': [], 'requires': None}, selected], 'complete RPM dependency metadata'),
            ([{**selected, 'extras': [], 'requires': ['a']}, selected], 'inconsistent RPM dependency metadata'),
        ):
            with self.subTest(error=error):
                query.return_value = {'demo': records}
                with self.assertRaisesRegex(SourceUpdateError, error):
                    refresh_reviewed_rpm_selections(self.project, {'demo': selected})

    @skipUnless(subprocess.run(
        ['/usr/bin/python3', '-c', 'import rpm'], capture_output=True, check=False,
    ).returncode == 0, 'system RPM bindings are not available')
    def test_reviewed_rpm_combination_checks_actual_consumer_choices(self):
        dependency = {
            'name': 'python3-dependency', 'evr': '2-1',
            'provides': ['python3dist(dependency) = 2'], 'requires': [],
        }
        consumer = {
            'name': 'python3-consumer', 'evr': '1-1',
            'provides': ['python3dist(consumer) = 1'], 'requires': ['python3dist(dependency) >= 2'],
        }
        validate_reviewed_rpm_combination({'dependency': dependency, 'consumer': consumer}, set())
        with self.assertRaisesRegex(SourceUpdateError, 'consumer.*requires'):
            validate_reviewed_rpm_combination({
                'dependency': {**dependency, 'provides': ['python3dist(dependency) = 1']},
                'consumer': consumer,
            }, set())
        with self.assertRaisesRegex(SourceUpdateError, 'cannot yet verify.*local packages: dependency'):
            validate_reviewed_rpm_combination({'consumer': consumer}, {'dependency'})

    def test_reviewed_rpm_combination_rejects_missing_metadata(self):
        with self.assertRaisesRegex(SourceUpdateError, 'complete RPM dependency metadata'):
            validate_reviewed_rpm_combination({'consumer': {'name': 'python3-consumer'}}, set())
        with self.assertRaisesRegex(SourceUpdateError, 'both local'):
            validate_reviewed_rpm_combination({'demo': {}}, {'demo'})

    @skipUnless(subprocess.run(
        ['/usr/bin/python3', '-c', 'import rpm'], capture_output=True, check=False,
    ).returncode == 0, 'system RPM bindings are not available')
    @patch('backend.apps.projects.source_update.query_distribution')
    @patch('backend.apps.projects.source_update.verified_review_sources', return_value=nullcontext({}))
    def test_apply_preflight_rejects_conflicting_existing_rpms_before_changes(self, verified, query):
        dependency = {
            'name': 'python3-dependency', 'arch': 'noarch', 'evr': '1-1', 'repository': 'baseos',
            'version': '1', 'python': '3', 'extras': [],
            'provides': ['python3dist(dependency) = 1'], 'requires': [],
        }
        consumer = {
            'name': 'python3-consumer', 'arch': 'noarch', 'evr': '1-1', 'repository': 'baseos',
            'version': '1', 'python': '3', 'extras': [],
            'provides': ['python3dist(consumer) = 1'], 'requires': ['python3dist(dependency) >= 2'],
        }
        for name, provider in [('dependency', dependency), ('consumer', consumer)]:
            Package.objects.create(project=self.project, name=name, version='1', distribution_selection={'provider': provider})
        query.return_value = {'dependency': [dependency], 'consumer': [consumer]}
        review = {'changes': [{'name': 'new', 'kind': 'add'}], 'fingerprint': 'unused'}
        with self.assertRaisesRegex(SourceUpdateError, 'consumer.*requires'):
            apply_source_review(self.project, review, {'new': True})
        self.assertFalse(Package.objects.filter(project=self.project, name='new').exists())
        self.project.refresh_from_db()
        self.assertEqual(self.project.source_update_skipped, [])

    @patch('backend.apps.projects.source_update.PyPIClient')
    def test_prospective_local_consumers_are_checked_against_selected_rpms(self, pypi):
        review = {'changes': [{
            'name': 'consumer', 'kind': 'add', 'source_url': '', 'version': '2', 'extras': [],
        }]}
        selected = {'dependency': {
            'name': 'python3-dependency', 'version': '1', 'extras': [],
        }}
        pypi.return_value.get_package_info.return_value = SimpleNamespace(
            version='2', requires_dist=['dependency>=2'],
        )
        with self.assertRaisesRegex(SourceUpdateError, 'dependency>=2.*incompatible'):
            validate_reviewed_prospective_dependencies(self.project, review, {'consumer': True}, {}, selected)
        validate_reviewed_prospective_dependencies(self.project, review, {'consumer': False}, {}, selected)
        pypi.return_value.get_package_info.assert_called_once_with('consumer', '2')

    @patch('backend.apps.projects.source_update.PyPIClient')
    def test_prospective_dependency_rejects_missing_extras_or_unverified_marker(self, pypi):
        review = {'changes': [{
            'name': 'consumer', 'kind': 'add', 'source_url': '', 'version': '2', 'extras': [],
        }]}
        selected = {'dependency': {'name': 'python3-dependency', 'version': '2', 'extras': []}}
        for requirement, error in (
            ('dependency[extra]>=1', 'incompatible'),
            ('dependency>=1; sys_platform == "linux"', 'cannot verify'),
        ):
            with self.subTest(requirement=requirement):
                pypi.return_value.get_package_info.return_value = SimpleNamespace(
                    version='2', requires_dist=[requirement],
                )
                with self.assertRaisesRegex(SourceUpdateError, error):
                    validate_reviewed_prospective_dependencies(self.project, review, {'consumer': True}, {}, selected)

    @patch('backend.apps.projects.source_update.PyPIClient')
    @patch('backend.apps.projects.source_update.query_distribution')
    @patch('backend.apps.projects.source_update.verified_review_sources', return_value=nullcontext({}))
    def test_apply_preflight_rejects_new_consumer_conflict_before_changes(self, verified, query, pypi):
        dependency = {
            'name': 'python3-dependency', 'arch': 'noarch', 'evr': '1-1', 'repository': 'baseos',
            'version': '1', 'python': '3', 'extras': [],
            'provides': ['python3dist(dependency) = 1'], 'requires': [],
        }
        Package.objects.create(
            project=self.project, name='dependency', version='1', distribution_selection={'provider': dependency},
        )
        query.return_value = {'dependency': [dependency]}
        pypi.return_value.get_package_info.return_value = SimpleNamespace(
            version='2', requires_dist=['dependency>=2'],
        )
        review = {'changes': [{
            'name': 'consumer', 'kind': 'add', 'source_url': '', 'version': '2', 'extras': [],
        }], 'fingerprint': 'unused'}
        with self.assertRaisesRegex(SourceUpdateError, 'dependency>=2.*incompatible'):
            apply_source_review(self.project, review, {'consumer': True})
        self.assertFalse(Package.objects.filter(project=self.project, name='consumer').exists())

    @patch('backend.apps.projects.source_update.verified_review_sources', return_value=nullcontext({}))
    def test_apply_review_can_convert_selected_rpm_to_local_and_keep_skips(self, verified):
        package = Package.objects.create(
            project=self.project, name='demo', version='1',
            distribution_selection={'provider': {'name': 'python3-demo'}}, build_status='not_required',
        )
        review = {'changes': [
            {'name': 'new', 'kind': 'add', 'package_id': None},
            {'name': 'demo', 'kind': 'update', 'package_id': package.pk, 'python_name': 'demo',
             'version': '2', 'requirements': ['demo>=2'], 'files': ['requirements.txt'],
             'extras': [], 'source_url': ''},
        ], 'fingerprint': source_review_fingerprint(self.project)}
        with patch('backend.apps.packages.tasks.generate_spec_file_task.delay') as generate, \
             patch('backend.apps.projects.tasks.resolve_dependencies_task.delay') as resolve, \
             patch('backend.apps.packages.tasks.refresh_missing_packages_state_task.delay'):
            result = apply_source_review(self.project, review, {'new': False, 'demo': True})
        self.project.refresh_from_db()
        package.refresh_from_db()
        self.assertEqual(result, {'applied': ['demo'], 'skipped': ['new']})
        self.assertEqual(self.project.source_update_skipped, ['new'])
        self.assertEqual(package.distribution_selection, {})
        self.assertEqual(package.version, '2')
        self.assertTrue(package.source_update_spec_pending)
        generate.assert_called_once()
        resolve.assert_called_once_with(self.project.pk, recursive=True)

    @patch('backend.apps.projects.source_update.PyPIClient')
    @patch('backend.apps.projects.source_update.query_distribution', return_value={})
    def test_preview_fails_when_proposed_dependencies_cannot_be_verified(self, query, pypi):
        pypi.return_value.get_all_versions.return_value = ['1.2', '1.4', '3.0']
        pypi.return_value.get_package_info.return_value = None
        with self.assertRaisesRegex(SourceUpdateError, 'Cannot verify dependencies'):
            prepare_source_review(self.project)

    @patch('backend.apps.projects.source_update.query_distribution', return_value={})
    def test_unreadable_or_unsupported_requirements_fail_instead_of_removing_packages(self, query):
        self.write_requirements('-c other.txt\n')
        with self.assertRaisesRegex(SourceUpdateError, 'unsupported or invalid requirement'):
            prepare_source_review(self.project)
        query.assert_not_called()

    @patch('backend.apps.projects.source_update.PyPIClient')
    @patch('backend.apps.projects.source_update.query_distribution', return_value={})
    def test_preview_reads_nested_relative_requirements(self, query, pypi):
        (self.repo / 'config').mkdir()
        (self.repo / 'config' / 'base.txt').write_text('-r ../common.txt\n')
        (self.repo / 'common.txt').write_text('demo>=2\n')
        (self.repo / 'requirements.txt').write_text('-rconfig/base.txt\nnew-package>=1\n')
        self.git('add', '.')
        self.git('commit', '-qm', 'Add included requirements')
        pypi.return_value.get_all_versions.return_value = ['1.2', '3.0']
        pypi.return_value.get_package_info.return_value = SimpleNamespace(requires_dist=[])
        review = prepare_source_review(self.project)
        changes = {change['name']: change for change in review['changes']}
        self.assertEqual(changes['demo']['files'], ['common.txt'])
        self.assertEqual(changes['new-package']['files'], ['requirements.txt'])

    @patch('backend.apps.projects.source_update.PyPIClient')
    @patch('backend.apps.projects.source_update.query_distribution', return_value={})
    def test_preview_prefers_the_selected_tag_to_the_branch(self, query, pypi):
        tagged_commit = self.git('rev-parse', 'HEAD')
        self.git('tag', 'reviewed-tag')
        self.write_requirements('different-package>=1\n')
        self.project.git_tag = 'reviewed-tag'
        self.project.save(update_fields=['git_tag'])
        pypi.return_value.get_all_versions.return_value = ['1.2', '3.0']
        pypi.return_value.get_package_info.return_value = SimpleNamespace(requires_dist=[])
        review = prepare_source_review(self.project)
        self.assertEqual(review['commit'], tagged_commit)
        self.assertEqual({change['name'] for change in review['changes']}, {'demo', 'new-package'})

    @patch('backend.apps.projects.source_update.query_distribution', return_value={})
    def test_preview_rejects_missing_cyclic_or_outside_includes(self, query):
        for contents, error in (
            ('-r absent.txt\n', 'Cannot read requirements file'),
            ('-r requirements.txt\n', 'include cycle'),
            ('-r ../outside.txt\n', 'Invalid requirements file path'),
        ):
            with self.subTest(contents=contents):
                self.write_requirements(contents)
                with self.assertRaisesRegex(SourceUpdateError, error):
                    prepare_source_review(self.project)
        query.assert_not_called()

    @patch('backend.apps.projects.source_update.query_distribution', return_value={})
    def test_preview_rejects_symlinked_requirements(self, query):
        (self.repo / 'linked.txt').symlink_to('requirements.txt')
        (self.repo / 'requirements.txt').write_text('-r linked.txt\n')
        self.git('add', '.')
        self.git('commit', '-qm', 'Add symlink include')
        with self.assertRaisesRegex(SourceUpdateError, 'not a regular file'):
            prepare_source_review(self.project)
        query.assert_not_called()

    @patch('backend.apps.projects.source_update.query_distribution', return_value={})
    def test_preview_rejects_requirements_beneath_a_symlink(self, query):
        (self.repo / 'linked-dir').symlink_to('config', target_is_directory=True)
        (self.repo / 'requirements.txt').write_text('-r linked-dir/base.txt\n')
        self.git('add', '.')
        self.git('commit', '-qm', 'Add symlink directory include')
        with self.assertRaises(SourceUpdateError):
            prepare_source_review(self.project)
        query.assert_not_called()

    @patch('backend.apps.projects.source_update.PyPIClient')
    @patch('backend.apps.projects.source_update.query_distribution', return_value={})
    def test_conflicting_versions_fail_without_changes(self, query, pypi):
        self.write_requirements('demo>=2\ndemo<2\n')
        pypi.return_value.get_all_versions.return_value = ['1.0', '2.0']
        with self.assertRaisesRegex(SourceUpdateError, 'satisfies all'):
            prepare_source_review(self.project)
        self.assertFalse(Package.objects.filter(project=self.project).exists())

    @patch('backend.apps.projects.source_update.PyPIClient')
    @patch('backend.apps.projects.source_update.query_distribution')
    def test_preview_rejects_concurrent_changes(self, query, pypi):
        package = Package.objects.create(
            project=self.project, name='demo', version='2.5', is_direct_dependency=True,
            direct_requirements=['demo>=1'],
        )
        def mutate(*args, **kwargs):
            Package.objects.filter(pk=package.pk).update(direct_requirements=['demo>=2'])
            return {}
        query.side_effect = mutate
        pypi.return_value.get_all_versions.return_value = ['1.2']
        pypi.return_value.get_package_info.return_value = SimpleNamespace(requires_dist=[])
        with self.assertRaisesRegex(SourceUpdateError, 'changed while preparing'):
            prepare_source_review(self.project)

    def test_preview_rejects_duplicate_normalized_package_names(self):
        Package.objects.create(project=self.project, name='demo', version='1')
        Package.objects.create(project=self.project, name='demo', version='2')
        with self.assertRaisesRegex(SourceUpdateError, 'same normalized name'):
            prepare_source_review(self.project)

    def test_project_git_cache_fetches_current_branch_and_selected_tag(self):
        from backend.core.git_manager import GitManager, project_cache_name

        manager = GitManager(settings.REQPM['GIT_CACHE_DIR'])
        cache_name = project_cache_name(self.project.pk, self.project.git_url)
        first_commit = self.git('rev-parse', 'HEAD')
        self.git('tag', 'reviewed')
        success, checkout, error = manager.clone_or_update(
            self.project.git_url, branch='main', cache_name=cache_name,
        )
        self.assertTrue(success, error)
        self.write_requirements('demo>=3\n')
        success, _, error = manager.clone_or_update(
            self.project.git_url, branch='main', cache_name=cache_name,
        )
        self.assertTrue(success, error)
        self.assertEqual(manager.get_commit_hash(checkout), self.git('rev-parse', 'HEAD'))
        self.assertEqual(manager.read_file(checkout, 'requirements.txt'), 'demo>=3\n')
        success, _, error = manager.clone_or_update(
            self.project.git_url, branch='main', tag='reviewed', cache_name=cache_name,
        )
        self.assertTrue(success, error)
        self.assertEqual(manager.get_commit_hash(checkout), first_commit)
        self.assertIn('main', manager.get_branches_and_tags(checkout)[0])
        success, _, _ = manager.clone_or_update(
            self.project.git_url, branch='missing', cache_name=cache_name,
        )
        self.assertFalse(success)

    def test_project_git_cache_names_do_not_collide_for_equal_repository_names(self):
        from backend.core.git_manager import GitManager, project_cache_name

        other = Path(self.temporary.name) / 'other' / 'source'
        other.mkdir(parents=True)
        subprocess.run(['git', 'init', '-q', '-b', 'main'], cwd=other, check=True)
        subprocess.run(['git', 'config', 'user.email', 'test@example.test'], cwd=other, check=True)
        subprocess.run(['git', 'config', 'user.name', 'Test'], cwd=other, check=True)
        (other / 'requirements.txt').write_text('different==1\n')
        subprocess.run(['git', 'add', 'requirements.txt'], cwd=other, check=True)
        subprocess.run(['git', 'commit', '-qm', 'Initial'], cwd=other, check=True)
        manager = GitManager(settings.REQPM['GIT_CACHE_DIR'])
        paths = []
        for project_id, url in [(self.project.pk, str(self.repo)), (self.project.pk + 1, str(other))]:
            success, path, error = manager.clone_or_update(
                url, branch='main', cache_name=project_cache_name(project_id, url),
            )
            self.assertTrue(success, error)
            paths.append(path)
        self.assertNotEqual(*paths)
        self.assertEqual(manager.read_file(paths[1], 'requirements.txt'), 'different==1\n')
        self.assertIn('demo', manager.read_file(paths[0], 'requirements.txt'))

    def test_analysis_reads_recorded_commit_not_cached_worktree(self):
        from backend.apps.projects.tasks import analyze_requirements_task, clone_project_task
        from backend.core.git_manager import project_cache_name

        with patch('backend.apps.projects.tasks.analyze_requirements_task.delay'), \
             patch('backend.apps.packages.tasks.generate_all_spec_files_task.delay'), \
             patch('backend.apps.packages.tasks.refresh_missing_packages_state_task.delay'), \
             patch('backend.apps.projects.tasks.resolve_dependencies_task.delay'):
            clone_project_task.run(self.project.pk, sync=True)
            self.project.refresh_from_db()
            checkout = Path(settings.REQPM['GIT_CACHE_DIR']) / project_cache_name(
                self.project.pk, self.project.git_url,
            )
            (checkout / 'requirements.txt').write_text('unreviewed==99\n')
            analyze_requirements_task.run(self.project.pk, sync=True)
        self.assertTrue(Package.objects.filter(project=self.project, name='demo').exists())
        self.assertFalse(Package.objects.filter(project=self.project, name='unreviewed').exists())

    def test_every_pull_is_recorded_even_without_new_commits(self):
        from backend.apps.projects.tasks import clone_project_task

        with patch('backend.apps.projects.tasks.analyze_requirements_task.delay'), \
             patch('backend.apps.packages.tasks.generate_all_spec_files_task.delay'), \
             patch('backend.apps.packages.tasks.refresh_missing_packages_state_task.delay'), \
             patch('backend.apps.projects.tasks.resolve_dependencies_task.delay'):
            clone_project_task.run(self.project.pk, sync=True)
            self.project.refresh_from_db()
            first = self.project.last_pulled_at
            self.assertIsNotNone(first)
            clone_project_task.run(self.project.pk, sync=True)
        self.project.refresh_from_db()
        self.assertGreater(self.project.last_pulled_at, first)

    @patch('backend.apps.projects.source_update.PyPIClient')
    @patch('backend.apps.projects.source_update.query_distribution', return_value={})
    def test_previously_skipped_change_can_be_accepted_if_source_reverts(self, query, pypi):
        self.write_requirements('demo==1\n')
        self.project.source_update_skipped = ['demo']
        self.project.save(update_fields=['source_update_skipped'])
        Package.objects.create(
            project=self.project, name='demo', version='1', is_direct_dependency=True,
            direct_requirements=['demo==1'],
        )
        pypi.return_value.get_package_info.return_value = SimpleNamespace(requires_dist=[])
        review = prepare_source_review(self.project)
        self.assertEqual([change['name'] for change in review['changes']], ['demo'])

    def test_apply_local_change_persists_skips_and_later_acceptance(self):
        package = Package.objects.create(
            project=self.project, name='demo', version='1', is_direct_dependency=True,
            direct_requirements=['demo==1'],
        )
        change = {
            'name': 'demo', 'package_id': package.pk, 'kind': 'update', 'python_name': 'demo',
            'version': '2', 'requirements': ['demo>=2'], 'files': ['requirements.txt'],
            'extras': [], 'source_url': '',
        }
        skipped = apply_reviewed_change(self.project, change, False, source_review_fingerprint(self.project))
        package.refresh_from_db()
        self.assertEqual(package.version, '1')
        self.project.refresh_from_db()
        self.assertEqual(self.project.source_update_skipped, ['demo'])
        applied = apply_reviewed_change(self.project, change, True, skipped['fingerprint'])
        package.refresh_from_db()
        self.project.refresh_from_db()
        self.assertEqual(package.version, '2')
        self.assertEqual(package.direct_requirements, ['demo>=2'])
        self.assertTrue(package.source_update_spec_pending)
        self.assertTrue(applied['generate_spec'])
        self.assertEqual(self.project.source_update_skipped, [])

    @patch('backend.core.pypi_client.PyPIClient')
    def test_reviewed_graph_resolution_runs_all_passes_without_scheduling(self, client):
        from packaging.requirements import Requirement

        root = Package.objects.create(project=self.project, name='root', version='1')
        metadata = {
            'root': SimpleNamespace(version='1', runtime_dependencies=['middle>=1'], requires_dist=[]),
            'middle': SimpleNamespace(version='1', runtime_dependencies=['leaf>=1'], requires_dist=[]),
            'leaf': SimpleNamespace(version='1', runtime_dependencies=[], requires_dist=[]),
        }
        client.return_value.get_package_info.side_effect = lambda name, *args: metadata[name]
        client.return_value.get_all_versions.return_value = ['1']
        client.return_value._parse_package_name.side_effect = lambda raw: Requirement(raw).name
        with patch('backend.apps.projects.tasks.resolve_dependencies_task.delay') as enqueue, \
             patch('backend.apps.packages.tasks.generate_spec_file_task.delay') as generate:
            result = resolve_reviewed_dependencies(self.project, source_review_fingerprint(self.project))
        middle = root.dependencies.get().depends_on
        leaf = middle.dependencies.get().depends_on
        self.assertEqual(set(result['new_package_ids']), {middle.pk, leaf.pk})
        self.assertEqual(result['fingerprint'], source_review_fingerprint(self.project))
        enqueue.assert_not_called()
        generate.assert_not_called()

    @patch('backend.core.pypi_client.PyPIClient')
    def test_reviewed_graph_resolution_reports_packages_created_before_failure(self, client):
        from packaging.requirements import Requirement

        root = Package.objects.create(project=self.project, name='root', version='1')
        def metadata(name, *args):
            if name == 'root':
                return SimpleNamespace(version='1', runtime_dependencies=['middle>=1'], requires_dist=[])
            return None if args else SimpleNamespace(version='1')
        client.return_value.get_package_info.side_effect = metadata
        client.return_value.get_all_versions.return_value = ['1']
        client.return_value._parse_package_name.side_effect = lambda raw: Requirement(raw).name
        with self.assertRaisesRegex(SourceUpdateResolutionError, 'metadata is unavailable') as error:
            resolve_reviewed_dependencies(self.project, source_review_fingerprint(self.project))
        middle = root.dependencies.get().depends_on
        self.assertEqual(error.exception.new_package_ids, [middle.pk])

    def test_apply_local_change_adds_and_demotes_packages(self):
        removed = Package.objects.create(
            project=self.project, name='removed', version='1', is_direct_dependency=True,
            direct_requirements=['removed==1'],
        )
        added = {
            'name': 'demo', 'package_id': None, 'kind': 'add', 'python_name': 'Demo',
            'version': '2', 'requirements': ['Demo>=2'], 'files': ['requirements.txt'],
            'extras': [], 'source_url': '',
        }
        result = apply_reviewed_change(self.project, added, True, source_review_fingerprint(self.project))
        package = Package.objects.get(pk=result['package_id'])
        self.assertTrue(package.source_cache_isolated)
        self.assertTrue(package.source_update_spec_pending)
        self.assertEqual(package.direct_requirements, ['Demo>=2'])
        result = apply_reviewed_change(self.project, {
            'name': 'removed', 'package_id': removed.pk, 'kind': 'remove',
        }, True, result['fingerprint'])
        removed.refresh_from_db()
        self.assertFalse(removed.is_direct_dependency)
        self.assertEqual(removed.direct_requirements, [])
        self.assertEqual(removed.version, '1')
        self.assertFalse(result['generate_spec'])

    def test_apply_local_change_rejects_stale_review(self):
        package = Package.objects.create(project=self.project, name='demo', version='1')
        change = {
            'name': 'demo', 'package_id': package.pk, 'kind': 'update', 'python_name': 'demo',
            'version': '2', 'requirements': ['demo>=2'], 'files': ['requirements.txt'],
            'extras': [], 'source_url': '',
        }
        fingerprint = source_review_fingerprint(self.project)
        Package.objects.filter(pk=package.pk).update(version='3')
        with self.assertRaisesRegex(SourceUpdateError, 'changed after'):
            apply_reviewed_change(self.project, change, True, fingerprint)
        package.refresh_from_db()
        self.assertEqual(package.version, '3')

    def test_apply_local_change_rejects_busy_selected_rpm(self):
        package = Package.objects.create(
            project=self.project, name='demo', version='1', build_status='building',
            distribution_selection={'provider': {'name': 'python3-demo'}},
        )
        change = {
            'name': 'demo', 'package_id': package.pk, 'kind': 'update', 'python_name': 'demo',
            'version': '2', 'requirements': ['demo>=2'], 'files': ['requirements.txt'],
            'extras': [], 'source_url': '',
        }
        with self.assertRaisesRegex(SourceUpdateError, 'active or queued'):
            apply_reviewed_change(self.project, change, True, source_review_fingerprint(self.project))
        package.refresh_from_db()
        self.assertTrue(package.distribution_selection)
        self.assertEqual(package.version, '1')

    def test_apply_local_change_surfaces_distribution_cleanup_failure(self):
        package = Package.objects.create(
            project=self.project, name='demo', version='1', build_status='not_required',
            distribution_selection={'provider': {'name': 'python3-demo'}},
        )
        change = {
            'name': 'demo', 'package_id': package.pk, 'kind': 'update', 'python_name': 'demo',
            'version': '2', 'requirements': ['demo>=2'], 'files': ['requirements.txt'],
            'extras': [], 'source_url': '',
        }
        with patch('backend.apps.packages.distribution_conversion.wipe_package_build_artifacts_for_rebuild',
                   side_effect=OSError('cleanup failed')):
            with self.assertRaisesRegex(SourceUpdateError, 'cleanup failed'):
                apply_reviewed_change(self.project, change, True, source_review_fingerprint(self.project))
        package.refresh_from_db()
        self.assertTrue(package.distribution_selection)
        self.assertEqual(package.version, '1')
        self.assertEqual(package.build_status, 'not_built')
        self.assertIn('cleanup failed', package.build_error_message)

    def test_apply_local_conversion_failure_does_not_restore_deleted_dependent_build(self):
        dependency = Package.objects.create(
            project=self.project, name='demo', version='1', build_status='not_required',
            distribution_selection={'provider': {'name': 'python3-demo'}},
        )
        consumer = Package.objects.create(project=self.project, name='consumer', version='1', build_status='completed')
        PackageDependency.objects.create(package=consumer, depends_on=dependency, version_constraint='demo>=1')
        output = Path(settings.REQPM['BUILD_DIR']) / 'package_builds' / str(consumer.pk)
        output.mkdir(parents=True)
        rpm = output / 'consumer-1.noarch.rpm'
        rpm.write_bytes(b'rpm')
        consumer.rpm_path = str(rpm)
        consumer.save(update_fields=['rpm_path'])
        change = {
            'name': 'demo', 'package_id': dependency.pk, 'kind': 'update', 'python_name': 'demo',
            'version': '2', 'requirements': ['demo>=2'], 'files': ['requirements.txt'],
            'extras': [], 'source_url': '',
        }
        with patch('backend.apps.packages.distribution_conversion.reset_package_build_state',
                   side_effect=RuntimeError('database write failed')):
            with self.assertRaisesRegex(SourceUpdateError, 'database write failed'):
                apply_reviewed_change(self.project, change, True, source_review_fingerprint(self.project))
        consumer.refresh_from_db()
        dependency.refresh_from_db()
        self.assertFalse(rpm.exists())
        self.assertEqual(consumer.build_status, 'failed')
        self.assertFalse(consumer.rpm_path)
        self.assertTrue(dependency.distribution_selection)

    @skipUnless(subprocess.run(
        ['/usr/bin/python3', '-c', 'import rpm'], capture_output=True, check=False,
    ).returncode == 0, 'system RPM bindings are not available')
    @patch('backend.apps.projects.tasks.send_project_update')
    @patch('backend.apps.packages.distribution.query_distribution')
    def test_reviewed_provider_conversion_uses_fresh_verified_snapshot(self, query, send):
        from backend.apps.projects.tasks import refresh_distribution_availability_task

        package = Package.objects.create(
            project=self.project, name='demo', version='1', is_direct_dependency=True,
            direct_requirements=['demo>=1'],
        )
        query.return_value = {'demo': [{
            'name': 'python3-demo', 'arch': 'noarch', 'evr': '2-1', 'repository': 'baseos',
            'python': '3', 'version': '2', 'extras': [],
            'requires': [], 'provides': ['python3dist(demo) = 2'],
        }]}
        refreshed = refresh_distribution_availability_task.run(
            self.project.pk, force=True, auto_select=False,
            expected_fingerprint=source_review_fingerprint(self.project),
        )
        package.refresh_from_db()
        result = convert_reviewed_provider(
            self.project, package.pk, package.distribution_providers[0], refreshed['fingerprint'],
        )
        package.refresh_from_db()
        self.assertEqual(package.distribution_selection['provider']['evr'], '2-1')
        self.assertEqual(package.build_status, 'not_required')
        self.assertEqual(result['fingerprint'], source_review_fingerprint(self.project))

    def test_reviewed_provider_conversion_refuses_stale_fingerprint(self):
        package = Package.objects.create(project=self.project, name='demo', version='1')
        fingerprint = source_review_fingerprint(self.project)
        Package.objects.filter(pk=package.pk).update(version='2')
        with patch('backend.apps.packages.distribution_conversion.convert_distribution') as convert:
            with self.assertRaisesRegex(SourceUpdateError, 'project changed'):
                convert_reviewed_provider(self.project, package.pk, {}, fingerprint)
        convert.assert_not_called()

    def test_reviewed_provider_conversion_marks_only_possible_partial_mutations(self):
        package = Package.objects.create(project=self.project, name='demo', version='1', build_status='completed')

        def fail_before(*args, **kwargs):
            raise RuntimeError('validation failed')

        def fail_after(*args, **kwargs):
            kwargs['on_mutation_start']()
            raise RuntimeError('write failed')

        with patch('backend.apps.packages.distribution_conversion.convert_distribution', side_effect=fail_before):
            with self.assertRaisesRegex(SourceUpdateError, 'validation failed'):
                convert_reviewed_provider(self.project, package.pk, {}, source_review_fingerprint(self.project))
        package.refresh_from_db()
        self.assertEqual(package.build_status, 'completed')
        with patch('backend.apps.packages.distribution_conversion.convert_distribution', side_effect=fail_after):
            with self.assertRaisesRegex(SourceUpdateError, 'write failed'):
                convert_reviewed_provider(self.project, package.pk, {}, source_review_fingerprint(self.project))
        package.refresh_from_db()
        self.assertEqual(package.build_status, 'failed')
        self.assertIn('write failed', package.build_error_message)

    @skipUnless(subprocess.run(
        ['/usr/bin/python3', '-c', 'import rpm'], capture_output=True, check=False,
    ).returncode == 0, 'system RPM bindings are not available')
    @patch('backend.apps.projects.tasks.send_project_update')
    @patch('backend.apps.packages.distribution.query_distribution')
    def test_reviewed_conversion_does_not_restore_deleted_build_after_failure(self, query, send):
        from backend.apps.projects.tasks import refresh_distribution_availability_task

        package = Package.objects.create(
            project=self.project, name='demo', version='1', build_status='completed',
            is_direct_dependency=True, direct_requirements=['demo>=1'],
        )
        output = Path(settings.REQPM['BUILD_DIR']) / 'package_builds' / str(package.pk)
        output.mkdir(parents=True)
        rpm = output / 'demo-1.noarch.rpm'
        rpm.write_bytes(b'rpm')
        package.rpm_path = str(rpm)
        package.save(update_fields=['rpm_path'])
        query.return_value = {'demo': [{
            'name': 'python3-demo', 'arch': 'noarch', 'evr': '2-1', 'repository': 'baseos',
            'python': '3', 'version': '2', 'extras': [],
            'requires': [], 'provides': ['python3dist(demo) = 2'],
        }]}
        refreshed = refresh_distribution_availability_task.run(
            self.project.pk, force=True, auto_select=False,
            expected_fingerprint=source_review_fingerprint(self.project),
        )
        package.refresh_from_db()
        with patch('backend.apps.packages.distribution_conversion.reset_package_build_state',
                   side_effect=RuntimeError('database write failed')):
            with self.assertRaisesRegex(SourceUpdateError, 'database write failed'):
                convert_reviewed_provider(
                    self.project, package.pk, package.distribution_providers[0], refreshed['fingerprint'],
                )
        package.refresh_from_db()
        self.assertFalse(rpm.exists())
        self.assertEqual(package.build_status, 'failed')
        self.assertFalse(package.rpm_path)
        self.assertFalse(package.distribution_selection)

    def test_apply_git_change_uses_verified_snapshot_and_isolated_cache(self):
        from backend.core.git_sources import GitSource

        commit = 'a' * 40
        archive = Path(self.temporary.name) / 'snapshot.tar.gz'
        with tarfile.open(archive, 'w:gz') as tar:
            content = b'[project]\nname="demo"\nversion="2"\n'
            member = tarfile.TarInfo(f'demo-{commit}/pyproject.toml')
            member.size = len(content)
            tar.addfile(member, io.BytesIO(content))
        source = GitSource(commit, archive, f'demo-{commit}', {
            'name': 'demo', 'version': '2', 'dependencies': [], 'extras': {},
        })
        change = {
            'name': 'demo', 'package_id': None, 'kind': 'add', 'python_name': 'demo',
            'version': '2', 'requirements': ['demo @ git+https://example.test/demo.git@main'],
            'files': ['requirements.txt'], 'extras': [],
            'source_url': 'git+https://example.test/demo.git@main', 'git_commit': commit,
        }
        with self.assertRaisesRegex(SourceUpdateError, 'verified Git source'):
            apply_reviewed_change(self.project, change, True, source_review_fingerprint(self.project))
        result = apply_reviewed_change(
            self.project, change, True, source_review_fingerprint(self.project), git_source=source,
        )
        package = Package.objects.get(pk=result['package_id'])
        self.assertEqual(package.git_commit, commit)
        self.assertTrue(package.source_cache_isolated)
        self.assertTrue(package.source_fetched)
        self.assertTrue(package.spec_revisions.exists())
        self.assertFalse(result['generate_spec'])

    def test_apply_git_change_does_not_move_busy_package_source_cache(self):
        package = Package.objects.create(
            project=self.project, name='demo', version='1', build_status='building',
            git_requirement='git+https://example.test/demo.git@main', git_commit='a' * 40,
        )
        change = {
            'name': 'demo', 'package_id': package.pk, 'kind': 'update', 'python_name': 'demo',
            'version': '2', 'requirements': ['demo @ git+https://example.test/demo.git@main'],
            'files': ['requirements.txt'], 'extras': [],
            'source_url': 'git+https://example.test/demo.git@main', 'git_commit': 'b' * 40,
        }
        source = SimpleNamespace(
            commit='b' * 40, metadata={'version': '2', 'extras': {}},
            archive_path=Path(self.temporary.name) / 'snapshot.tar.gz',
        )
        with patch('backend.apps.packages.git_sources.valid_source_archive', return_value=True):
            with self.assertRaisesRegex(SourceUpdateError, 'active or queued'):
                apply_reviewed_change(
                    self.project, change, True, source_review_fingerprint(self.project), git_source=source,
                )
        package.refresh_from_db()
        self.assertFalse(package.source_cache_isolated)
        self.assertEqual(package.git_commit, 'a' * 40)
        self.assertEqual(package.version, '1')

    def test_failed_local_apply_preserves_failure_state_after_invalidation(self):
        package = Package.objects.create(project=self.project, name='demo', version='1', build_status='completed')
        change = {
            'name': 'demo', 'package_id': package.pk, 'kind': 'update', 'python_name': 'demo',
            'version': '2', 'requirements': ['demo>=2'], 'files': ['requirements.txt'],
            'extras': [], 'source_url': '',
        }
        with patch(
            'backend.apps.packages.artifact_cleanup.wipe_package_build_artifacts_for_rebuild',
            side_effect=OSError('cleanup failed'),
        ):
            with self.assertRaisesRegex(SourceUpdateError, 'cleanup failed'):
                apply_reviewed_change(self.project, change, True, source_review_fingerprint(self.project))
        package.refresh_from_db()
        self.assertEqual(package.version, '1')
        self.assertEqual(package.build_status, 'failed')
        self.assertIn('cleanup failed', package.build_error_message)

    @patch('backend.apps.projects.source_update.PyPIClient')
    @patch('backend.apps.projects.source_update.query_distribution', return_value={})
    def test_apply_review_records_skips_and_queues_followup_work(self, query, pypi):
        package = Package.objects.create(
            project=self.project, name='demo', version='1', is_direct_dependency=True,
            direct_requirements=['demo==1'],
        )
        pypi.return_value.get_all_versions.return_value = ['1', '2']
        pypi.return_value.get_package_info.return_value = SimpleNamespace(requires_dist=[])
        review = prepare_source_review(self.project)
        with patch('backend.apps.packages.tasks.generate_spec_file_task.delay') as generate, \
             patch('backend.apps.projects.tasks.resolve_dependencies_task.delay') as resolve, \
             patch('backend.apps.packages.tasks.refresh_missing_packages_state_task.delay') as refresh:
            result = apply_source_review(self.project, review, {'demo': False, 'new-package': True})
        package.refresh_from_db()
        self.project.refresh_from_db()
        added = Package.objects.get(project=self.project, name='new-package')
        self.assertEqual(package.version, '1')
        self.assertEqual(self.project.source_update_skipped, ['demo'])
        self.assertEqual(result, {'applied': ['new-package'], 'skipped': ['demo']})
        generate.assert_called_once_with(added.pk, force=True, auto_fetch=False, respect_source_skips=True)
        resolve.assert_called_once_with(self.project.pk, recursive=True)
        refresh.assert_called_once_with(self.project.pk)

    @patch('backend.apps.projects.source_update.PyPIClient')
    @patch('backend.apps.projects.source_update.query_distribution', return_value={})
    def test_apply_review_reports_partial_failure_and_queues_completed_changes(self, query, pypi):
        Package.objects.create(
            project=self.project, name='demo', version='1', is_direct_dependency=True,
            direct_requirements=['demo==1'],
        )
        pypi.return_value.get_all_versions.return_value = ['1', '2']
        pypi.return_value.get_package_info.return_value = SimpleNamespace(requires_dist=[])
        review = prepare_source_review(self.project)

        def apply(project, change, accepted, fingerprint, **kwargs):
            if change['name'] == 'new-package':
                raise SourceUpdateError('Cannot apply new-package.')
            return apply_reviewed_change(project, change, accepted, fingerprint, **kwargs)

        with patch('backend.apps.projects.source_update.apply_reviewed_change', side_effect=apply), \
             patch('backend.apps.packages.tasks.generate_spec_file_task.delay') as generate, \
             patch('backend.apps.projects.tasks.resolve_dependencies_task.delay') as resolve, \
             patch('backend.apps.packages.tasks.refresh_missing_packages_state_task.delay') as refresh:
            with self.assertRaises(SourceUpdateApplyError) as error:
                apply_source_review(self.project, review, {'demo': True, 'new-package': True})
        self.assertIn('Cannot apply new-package', str(error.exception))
        self.assertEqual(error.exception.applied, ['demo'])
        self.assertEqual(error.exception.skipped, [])
        self.assertEqual(error.exception.failed, 'new-package')
        self.assertIn('may have partially modified it', str(error.exception))
        self.assertEqual(error.exception.scheduling_errors, [])
        generate.assert_called_once()
        resolve.assert_called_once_with(self.project.pk, recursive=True)
        refresh.assert_not_called()
        self.assertFalse(Package.objects.filter(project=self.project, name='new-package').exists())

    @patch('backend.apps.projects.source_update.PyPIClient')
    @patch('backend.apps.projects.source_update.query_distribution', return_value={})
    def test_apply_review_reports_failed_followup_scheduling(self, query, pypi):
        self.write_requirements('demo>=2\n')
        pypi.return_value.get_all_versions.return_value = ['2']
        pypi.return_value.get_package_info.return_value = SimpleNamespace(requires_dist=[])
        review = prepare_source_review(self.project)
        with patch('backend.apps.packages.tasks.generate_spec_file_task.delay', side_effect=OSError('broker down')), \
             patch('backend.apps.projects.tasks.resolve_dependencies_task.delay') as resolve, \
             patch('backend.apps.packages.tasks.refresh_missing_packages_state_task.delay'):
            with self.assertRaises(SourceUpdateApplyError) as error:
                apply_source_review(self.project, review, {'demo': True})
        self.assertEqual(error.exception.applied, ['demo'])
        self.assertIsNone(error.exception.failed)
        self.assertIn('broker down', error.exception.scheduling_errors[0])
        self.assertTrue(Package.objects.get(project=self.project, name='demo').source_update_spec_pending)
        resolve.assert_called_once_with(self.project.pk, recursive=True)

    def test_validating_review_rejects_a_moved_project_ref_and_invalid_decisions(self):
        review = {
            'commit': self.git('rev-parse', 'HEAD'), 'fingerprint': source_review_fingerprint(self.project),
            'changes': [{
                'name': 'demo', 'kind': 'update', 'requirements': ['demo>=2,<4'], 'source_url': '',
            }],
        }
        with self.assertRaisesRegex(SourceUpdateError, 'exactly one decision'):
            with verified_review_sources(self.project, review, {}):
                pass
        with self.assertRaisesRegex(SourceUpdateError, 'exactly one decision'):
            with verified_review_sources(self.project, review, None):
                pass
        with self.assertRaisesRegex(SourceUpdateError, 'true or false'):
            with verified_review_sources(self.project, review, {'demo': 'yes'}):
                pass
        self.write_requirements('demo>=3\n')
        with self.assertRaisesRegex(SourceUpdateError, 'ref changed'):
            with verified_review_sources(self.project, review, {'demo': True}):
                pass

    @patch('backend.apps.projects.source_update.prepare_git_source')
    def test_accepted_git_snapshot_is_verified_and_retained_until_apply(self, prepare):
        url = 'git+https://example.test/demo.git@main'
        self.write_requirements(f'demo @ {url}\n')
        review = {
            'commit': self.git('rev-parse', 'HEAD'), 'fingerprint': source_review_fingerprint(self.project),
            'changes': [{
                'name': 'demo', 'kind': 'add', 'requirements': [f'demo @ {url}'], 'source_url': url,
                'git_commit': 'reviewed', 'version': '2.0',
            }],
        }

        def create_snapshot(requirement, name, directory):
            directory.mkdir()
            archive = directory / 'snapshot.tar.gz'
            archive.write_text('snapshot')
            return SimpleNamespace(commit='reviewed', metadata={'version': '2.0'}, archive_path=archive)

        prepare.side_effect = create_snapshot
        with verified_review_sources(self.project, review, {'demo': False}) as snapshots:
            self.assertEqual(snapshots, {})
        prepare.assert_not_called()
        with verified_review_sources(self.project, review, {'demo': True}) as snapshots:
            archive = snapshots['demo'].archive_path
            self.assertTrue(archive.is_file())
        self.assertFalse(archive.exists())
        prepare.side_effect = lambda *args: SimpleNamespace(commit='moved', metadata={'version': '2.0'})
        with self.assertRaisesRegex(SourceUpdateError, 'Git source changed'):
            with verified_review_sources(self.project, review, {'demo': True}):
                pass

    @patch('backend.apps.projects.source_update.prepare_git_source')
    def test_validating_review_rejects_project_changes_during_snapshot(self, prepare):
        url = 'git+https://example.test/demo.git@main'
        self.write_requirements(f'demo @ {url}\n')
        package = Package.objects.create(project=self.project, name='demo', version='1')
        review = {
            'commit': self.git('rev-parse', 'HEAD'), 'fingerprint': source_review_fingerprint(self.project),
            'changes': [{
                'name': 'demo', 'kind': 'update', 'requirements': [f'demo @ {url}'], 'source_url': url,
                'git_commit': 'reviewed', 'version': '2.0',
            }],
        }

        def mutate(*args):
            Package.objects.filter(pk=package.pk).update(version='3')
            return SimpleNamespace(commit='reviewed', metadata={'version': '2.0'})

        prepare.side_effect = mutate
        with self.assertRaisesRegex(SourceUpdateError, 'changed while validating'):
            with verified_review_sources(self.project, review, {'demo': True}):
                pass

    def test_reviewed_version_invalidates_dependents_and_isolates_sources(self):
        package = Package.objects.create(project=self.project, name='demo', version='1', build_status='completed')
        dependent = Package.objects.create(project=self.project, name='consumer', version='1', build_status='completed')
        PackageDependency.objects.create(package=dependent, depends_on=package)
        source = package.source_directory / 'demo-1.tar.gz'
        source.parent.mkdir(parents=True)
        source.write_text('source')
        artifact = Path(settings.REQPM['BUILD_DIR']) / 'package_builds' / str(dependent.pk) / 'consumer.rpm'
        artifact.parent.mkdir(parents=True)
        artifact.write_text('artifact')
        dependent.rpm_path = str(artifact)
        dependent.save(update_fields=['rpm_path'])

        invalidated = change_reviewed_version(package, '2')
        dependent.refresh_from_db()
        self.assertIn(dependent.pk, invalidated)
        self.assertEqual(package.version, '2')
        self.assertTrue(package.source_cache_isolated)
        self.assertTrue(package.source_update_spec_pending)
        self.assertFalse(package.source_fetched)
        self.assertEqual(dependent.build_status, 'not_built')
        self.assertFalse(artifact.exists())
        self.assertTrue(source.exists())

    def test_reviewed_version_refuses_active_builds(self):
        package = Package.objects.create(project=self.project, name='demo', version='1', build_status='building')
        with self.assertRaisesRegex(SourceUpdateError, 'active or queued'):
            change_reviewed_version(package, '2')
        package.refresh_from_db()
        self.assertEqual(package.version, '1')
        self.assertEqual(package.build_status, 'building')
        self.assertFalse(package.source_cache_isolated)

    def test_returning_to_a_reviewed_version_does_not_reuse_its_old_source_cache(self):
        package = Package.objects.create(project=self.project, name='demo', version='1')
        change_reviewed_version(package, '2')
        first_directory = package.source_directory
        first_directory.mkdir(parents=True)
        (first_directory / 'demo-2.tar.gz').write_bytes(b'old source')
        package.source_update_spec_pending = False
        package.save(update_fields=['source_update_spec_pending'])
        self.assertTrue(package.source_fetched)
        change_reviewed_version(package, '3')
        change_reviewed_version(package, '2')
        package.source_update_spec_pending = False
        package.save(update_fields=['source_update_spec_pending'])
        self.assertNotEqual(package.source_directory, first_directory)
        self.assertFalse(package.source_fetched)
        self.assertTrue((first_directory / 'demo-2.tar.gz').exists())

    @patch('backend.apps.packages.artifact_cleanup.wipe_package_build_artifacts_for_rebuild')
    def test_reviewed_version_surfaces_cleanup_failure_and_marks_build_failed(self, cleanup):
        package = Package.objects.create(project=self.project, name='demo', version='1', build_status='completed')
        cleanup.side_effect = OSError('cleanup failed')
        with self.assertRaisesRegex(SourceUpdateError, 'cleanup failed'):
            change_reviewed_version(package, '2')
        package.refresh_from_db()
        self.assertEqual(package.version, '1')
        self.assertFalse(package.source_cache_isolated)
        self.assertEqual(package.build_status, 'failed')
        self.assertIn('cleanup failed', package.build_error_message)

    @patch('backend.apps.packages.version_invalidation.invalidate_built_dependents')
    def test_partial_artifact_cleanup_never_restores_a_successful_build(self, invalidate):
        package = Package.objects.create(project=self.project, name='demo', version='1')
        dependent = Package.objects.create(
            project=self.project, name='consumer', version='1', build_status='completed',
        )
        PackageDependency.objects.create(package=dependent, depends_on=package)
        artifact = Path(settings.REQPM['BUILD_DIR']) / 'package_builds' / str(dependent.pk) / 'consumer.rpm'
        artifact.parent.mkdir(parents=True)
        artifact.write_bytes(b'rpm')
        dependent.rpm_path = str(artifact)
        dependent.save(update_fields=['rpm_path'])

        def partial_cleanup(*args):
            artifact.unlink()
            return [dependent.pk], ['repository update failed']

        invalidate.side_effect = partial_cleanup
        with self.assertRaisesRegex(SourceUpdateError, 'repository update failed'):
            change_reviewed_version(package, '2')
        package.refresh_from_db()
        dependent.refresh_from_db()
        self.assertEqual(package.version, '1')
        self.assertEqual(dependent.build_status, 'failed')
        self.assertEqual(dependent.rpm_path, '')
        self.assertFalse(artifact.exists())

    @patch('backend.apps.packages.views.generate_spec_file_task.delay')
    def test_pending_spec_blocks_build_and_fetch_but_allows_regeneration(self, generate):
        package = Package.objects.create(
            project=self.project, name='demo', version='2',
            source_cache_isolated=True, source_update_spec_pending=True,
        )
        SpecFileRevision.objects.create(package=package, content='Version: 1', commit_message='old')
        source = package.source_directory / 'demo-2.tar.gz'
        source.parent.mkdir(parents=True)
        source.write_bytes(b'old cached source')
        self.assertFalse(package.source_fetched)
        factory = APIRequestFactory()
        for action in ('fetch_source', 'build_package', 'rebuild_package'):
            request = factory.post('/', {}, format='json')
            force_authenticate(request, self.project.owner)
            response = PackageViewSet.as_view({'post': action})(request, pk=package.pk)
            self.assertEqual(response.status_code, 409, action)
            self.assertIn('spec', response.data['detail'])
        request = factory.post('/', {}, format='json')
        force_authenticate(request, self.project.owner)
        response = PackageViewSet.as_view({'post': 'generate_spec'})(request, pk=package.pk)
        self.assertEqual(response.status_code, 200)
        generate.assert_called_once_with(package.pk, force=False)

    def test_pending_spec_regenerates_before_sources_are_allowed(self):
        package = Package.objects.create(
            project=self.project, name='demo', version='2',
            build_system='setuptools', source_cache_isolated=True, source_update_spec_pending=True,
        )
        SpecFileRevision.objects.create(package=package, content='Version: 1', commit_message='old')
        source = package.source_directory / 'demo-2.tar.gz'
        source.parent.mkdir(parents=True)
        source.write_bytes(b'cached')
        with patch('backend.apps.builds.concurrency.task_limiter.try_acquire', return_value=nullcontext()), \
                patch('backend.apps.packages.tasks.PyPIClient') as client, \
                patch('backend.apps.packages.tasks.SpecFileGenerator') as generator, \
                patch('backend.apps.packages.tasks.sync_package_extras_task.delay'), \
                patch('backend.apps.packages.tasks.send_package_update'), \
                patch('backend.plugins.builders.mock.MockBuilder') as builder:
            client.return_value.get_package_info.return_value = SimpleNamespace(version='2', source_url='')
            generator.return_value.generate_spec.return_value = 'Name: demo\nVersion: 2\n'
            fetch_package_source_task.run(package.pk)
            builder.assert_not_called()
            generate_spec_file_task.run(package.pk, force=False, auto_fetch=False)
        package.refresh_from_db()
        self.assertFalse(package.source_update_spec_pending)
        self.assertTrue(package.source_fetched)
        self.assertEqual(package.spec_revisions.count(), 2)

    def test_wrong_version_metadata_does_not_clear_pending_spec(self):
        package = Package.objects.create(
            project=self.project, name='demo', version='2',
            build_system='setuptools', source_cache_isolated=True, source_update_spec_pending=True,
        )
        with patch('backend.apps.builds.concurrency.task_limiter.try_acquire', return_value=nullcontext()), \
                patch('backend.apps.packages.tasks.PyPIClient') as client, \
                patch('backend.apps.packages.tasks.SpecFileGenerator') as generator:
            client.return_value.get_package_info.return_value = SimpleNamespace(
                version='1', source_url='https://example.test/other-1.tar.gz',
            )
            generate_spec_file_task.run(package.pk, auto_fetch=False)
        package.refresh_from_db()
        self.assertTrue(package.source_update_spec_pending)
        self.assertEqual(package.python_name, '')
        generator.return_value.generate_spec.assert_not_called()

    def test_inflight_git_spec_does_not_clear_pending_for_changed_source(self):
        package = Package.objects.create(
            project=self.project, name='demo', version='2',
            git_requirement='git+https://example.test/a.git@main', git_commit='a' * 40,
            git_metadata={'version': '2'}, source_update_spec_pending=True,
        )

        def generate(*args):
            Package.objects.filter(pk=package.pk).update(
                git_requirement='git+https://example.test/b.git@main',
            )
            return 'Name: demo\nVersion: 2\n'

        with patch('backend.apps.builds.concurrency.task_limiter.try_acquire', return_value=nullcontext()), \
                patch('backend.core.git_spec.generate_git_spec', side_effect=generate):
            generate_spec_file_task.run(package.pk, force=True, auto_fetch=False)
        package.refresh_from_db()
        self.assertTrue(package.source_update_spec_pending)
        self.assertFalse(package.spec_revisions.exists())

    def test_inflight_spec_does_not_clear_pending_for_changed_python_target(self):
        package = Package.objects.create(
            project=self.project, name='demo', version='2', python_name='demo',
            build_system='setuptools', source_cache_isolated=True, source_update_spec_pending=True,
        )

        def generate(**kwargs):
            Project.objects.filter(pk=self.project.pk).update(python_version='3.11')
            return 'Name: demo\nVersion: 2\n'

        with patch('backend.apps.builds.concurrency.task_limiter.try_acquire', return_value=nullcontext()), \
                patch('backend.apps.packages.tasks.PyPIClient') as client, \
                patch('backend.apps.packages.tasks.SpecFileGenerator') as generator:
            client.return_value.get_package_info.return_value = SimpleNamespace(version='2', source_url='')
            generator.return_value.generate_spec.side_effect = generate
            generate_spec_file_task.run(package.pk, force=True, auto_fetch=False)
        package.refresh_from_db()
        self.assertTrue(package.source_update_spec_pending)
        self.assertFalse(package.spec_revisions.exists())

    def test_inflight_automatic_spec_generation_respects_new_skip(self):
        package = Package.objects.create(
            project=self.project, name='demo', version='2',
            build_system='setuptools', source_update_spec_pending=True,
        )

        def generate(**kwargs):
            Project.objects.filter(pk=self.project.pk).update(source_update_skipped=['Demo'])
            return 'Name: demo\nVersion: 2\n'

        with patch('backend.apps.builds.concurrency.task_limiter.try_acquire', return_value=nullcontext()), \
                patch('backend.apps.packages.tasks.PyPIClient') as client, \
                patch('backend.apps.packages.tasks.SpecFileGenerator') as generator:
            client.return_value.get_package_info.return_value = SimpleNamespace(version='2', source_url='')
            generator.return_value.generate_spec.side_effect = generate
            generate_spec_file_task.run(package.pk, force=True, auto_fetch=False, respect_source_skips=True)
        package.refresh_from_db()
        self.assertTrue(package.source_update_spec_pending)
        self.assertFalse(package.spec_revisions.exists())

    def test_inflight_spec_cannot_clear_pending_after_version_returns_to_same_value(self):
        package = Package.objects.create(
            project=self.project, name='demo', version='2', python_name='demo',
            build_system='setuptools', source_cache_isolated=True, source_update_spec_pending=True,
            source_cache_generation='a' * 32,
        )

        def generate(**kwargs):
            Package.objects.filter(pk=package.pk).update(source_cache_generation='b' * 32)
            return 'Name: demo\nVersion: 2\n'

        with patch('backend.apps.builds.concurrency.task_limiter.try_acquire', return_value=nullcontext()), \
                patch('backend.apps.packages.tasks.PyPIClient') as client, \
                patch('backend.apps.packages.tasks.SpecFileGenerator') as generator:
            client.return_value.get_package_info.return_value = SimpleNamespace(version='2', source_url='')
            generator.return_value.generate_spec.side_effect = generate
            generate_spec_file_task.run(package.pk, force=True, auto_fetch=False)
        package.refresh_from_db()
        self.assertTrue(package.source_update_spec_pending)
        self.assertFalse(package.spec_revisions.exists())

    def test_pending_spec_blocks_a_queued_package_build(self):
        package = Package.objects.create(
            project=self.project, name='demo', version='2',
            build_status='pending', source_update_spec_pending=True,
        )
        with patch('backend.apps.packages.tasks._claim_build_slot', return_value=nullcontext()), \
                patch('backend.apps.packages.tasks.send_package_update'):
            build_single_package_task.run(package.pk)
        package.refresh_from_db()
        self.assertEqual(package.build_status, 'failed')
        self.assertIn('new spec', package.build_error_message)

    def test_build_rechecks_pending_spec_after_dependency_inspection(self):
        package = Package.objects.create(
            project=self.project, name='demo', version='1', build_status='waiting_for_deps',
        )

        def update_during_build(_package):
            Package.objects.filter(pk=package.pk).update(source_update_spec_pending=True, version='2')
            return False

        with patch('backend.apps.packages.tasks._claim_build_slot', return_value=nullcontext()), \
                patch('backend.apps.packages.tasks._defer_known_dependency_blockers', side_effect=update_during_build), \
                patch('backend.apps.packages.tasks.send_package_update'):
            build_single_package_task.run(package.pk)
        package.refresh_from_db()
        self.assertEqual(package.version, '2')
        self.assertEqual(package.build_status, 'failed')
        self.assertIn('new spec', package.build_error_message)

    def test_pending_spec_blocks_a_queued_build_job(self):
        package = Package.objects.create(
            project=self.project, name='demo', version='2', source_update_spec_pending=True,
        )
        job = BuildJob.objects.create(project=self.project, build_version='1', git_ref='', git_commit='')
        entry = BuildQueue.objects.create(build_job=job, package=package, rhel_version='10')
        with patch('backend.apps.builds.tasks.limiter.acquire', return_value=nullcontext()), \
                patch('backend.apps.builds.tasks.send_queue_item_update'), \
                patch('backend.apps.builds.tasks.send_build_job_update'):
            build_package_task.run(entry.pk)
        entry.refresh_from_db()
        self.assertEqual(entry.status, 'failed')
        self.assertIn('new spec', entry.error_message)


@override_settings(CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}})
class SourceUpdateReviewApiTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.owner = get_user_model().objects.create_user(username='owner', email='owner@example.test')
        self.other = get_user_model().objects.create_user(username='other', email='other@example.test')
        self.project = Project.objects.create(name='review', owner=self.owner, status='ready')
        self.client.force_login(self.owner)

    def test_pending_graph_is_visible_and_blocks_new_source_review(self):
        self.project.source_update_graph_pending = True
        self.project.save(update_fields=['source_update_graph_pending'])
        detail = self.client.get(reverse('project-detail', args=[self.project.pk]))
        self.assertTrue(detail.json()['source_update_graph_pending'])
        response = self.client.post(reverse('project-start-source-review', args=[self.project.pk]))
        self.assertEqual(response.status_code, 409)
        self.assertIn('dependency resolution', response.json()['detail'])

    def ready_review(self, *, distribution_complete=True):
        review_id = '00000000-0000-0000-0000-000000000001'
        key = source_review_cache_key(self.project.pk, self.owner.pk, review_id)
        review = {
            'fingerprint': source_review_fingerprint(self.project),
            'changes': [{'name': 'demo', 'kind': 'add'}],
            'trusted_review': {'fingerprint': source_review_fingerprint(self.project),
                              'changes': [{'name': 'demo', 'kind': 'add'}]},
            'distribution_review_complete': distribution_complete,
        }
        cache.set(key, {'status': 'ready', 'review': review, 'trusted_review': review})
        return review_id, key

    @patch('backend.apps.projects.tasks.apply_source_review_task.apply_async')
    def test_apply_requires_complete_distribution_review_and_exact_decisions(self, enqueue):
        review_id, key = self.ready_review(distribution_complete=False)
        url = reverse('project-apply-source-review', args=[self.project.pk, review_id])
        self.assertEqual(self.client.post(url, {'decisions': {'demo': True}, 'providers': {'demo': None}}, content_type='application/json').status_code, 409)
        state = cache.get(key)
        state['review']['distribution_review_complete'] = True
        cache.set(key, state)
        for decisions in ({}, {'demo': 'true'}, {'demo': True, 'extra': False}):
            self.assertEqual(self.client.post(url, {'decisions': decisions, 'providers': {'demo': None}}, content_type='application/json').status_code, 400)
        self.assertEqual(self.client.post(
            url, {'decisions': {'demo': True}, 'providers': {'demo': 'rpm'}}, content_type='application/json',
        ).status_code, 400)
        enqueue.assert_not_called()

    @patch('backend.apps.projects.tasks.apply_source_review_task.apply_async')
    def test_apply_requires_the_private_review(self, enqueue):
        review_id, key = self.ready_review()
        state = cache.get(key)
        del state['trusted_review']
        cache.set(key, state)
        url = reverse('project-apply-source-review', args=[self.project.pk, review_id])
        response = self.client.post(url, {'decisions': {'demo': True}, 'providers': {'demo': None}}, content_type='application/json')
        self.assertEqual(response.status_code, 409)
        self.assertIn('start a new review', response.json()['detail'])
        enqueue.assert_not_called()

    @patch('backend.apps.projects.tasks.apply_source_review_task.apply_async')
    def test_private_candidates_are_not_exposed_and_reach_the_worker(self, enqueue):
        review_id, key = self.ready_review()
        state = cache.get(key)
        state['trusted_review'] = {
            **state['review'],
            'changes': [{'name': 'demo', 'providers': [{'name': 'private-candidate'}]}],
        }
        cache.set(key, state)
        status_url = reverse('project-source-review', args=[self.project.pk, review_id])
        self.assertNotIn('private-candidate', str(self.client.get(status_url).json()))
        url = reverse('project-apply-source-review', args=[self.project.pk, review_id])
        response = self.client.post(
            url, {'decisions': {'demo': True}, 'providers': {'demo': None}},
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 202, response.json())
        self.assertNotIn('private-candidate', str(self.client.get(status_url).json()))
        with patch(
            'backend.apps.projects.source_update.apply_source_review',
            return_value={'applied': ['demo'], 'skipped': []},
        ) as apply:
            apply_source_review_task.run(self.project.pk, self.owner.pk, review_id, {'demo': True})
        self.assertEqual(apply.call_args.args[1], state['trusted_review'])

    @patch('backend.apps.projects.tasks.apply_source_review_task.apply_async')
    def test_apply_is_private_locked_and_reports_completion(self, enqueue):
        review_id, key = self.ready_review()
        url = reverse('project-apply-source-review', args=[self.project.pk, review_id])
        status_url = reverse('project-source-review', args=[self.project.pk, review_id])
        ProjectCollaborator.objects.create(project=self.project, user=self.other)
        self.client.force_login(self.other)
        self.assertEqual(self.client.post(url, {'decisions': {'demo': True}, 'providers': {'demo': None}}, content_type='application/json').status_code, 404)
        self.client.force_login(self.owner)
        self.assertEqual(self.client.post(url, {'decisions': {'demo': True}, 'providers': {'demo': None}}, content_type='application/json').status_code, 202)
        self.assertEqual(enqueue.call_args.kwargs['args'], [self.project.pk, self.owner.pk, review_id, {'demo': True}, {'demo': None}])
        self.assertEqual(enqueue.call_args.kwargs['task_id'], cache.get(key)['task_id'])
        self.assertEqual(self.client.post(url, {'decisions': {'demo': True}, 'providers': {'demo': None}}, content_type='application/json').status_code, 409)
        self.assertEqual(self.client.get(status_url).json()['status'], 'applying')
        with patch('backend.apps.projects.source_update.apply_source_review', return_value={'applied': ['demo'], 'skipped': []}):
            apply_source_review_task.run(self.project.pk, self.owner.pk, review_id, {'demo': True})
        self.assertEqual(cache.get(key)['result']['applied'], ['demo'])
        self.assertIsNone(cache.get(source_review_apply_lock_key(self.project.pk)))

    @patch('backend.apps.projects.tasks.apply_source_review_task.apply_async')
    def test_apply_reports_partial_failure_and_releases_lock(self, enqueue):
        review_id, key = self.ready_review()
        url = reverse('project-apply-source-review', args=[self.project.pk, review_id])
        self.assertEqual(self.client.post(url, {'decisions': {'demo': True}, 'providers': {'demo': None}}, content_type='application/json').status_code, 202)
        error = SourceUpdateApplyError('failed', applied=[], skipped=[], failed='demo', scheduling_errors=[])
        with patch('backend.apps.projects.source_update.apply_source_review', side_effect=error):
            with self.assertRaises(SourceUpdateApplyError):
                apply_source_review_task.run(self.project.pk, self.owner.pk, review_id, {'demo': True})
        self.assertEqual(cache.get(key)['result']['failed'], 'demo')
        self.assertIsNone(cache.get(source_review_apply_lock_key(self.project.pk)))

    @patch('backend.apps.projects.tasks.apply_source_review_task.apply_async')
    def test_apply_serializes_reviews_across_collaborators(self, enqueue):
        review_id, _key = self.ready_review()
        ProjectCollaborator.objects.create(project=self.project, user=self.other)
        other_review_id = '00000000-0000-0000-0000-000000000002'
        other_key = source_review_cache_key(self.project.pk, self.other.pk, other_review_id)
        cache.set(other_key, {
            'status': 'ready', 'review': {
                'fingerprint': source_review_fingerprint(self.project),
                'changes': [{'name': 'demo'}], 'distribution_review_complete': True,
            },
            'trusted_review': {'changes': [{'name': 'demo'}]},
        })
        url = reverse('project-apply-source-review', args=[self.project.pk, review_id])
        self.assertEqual(self.client.post(url, {'decisions': {'demo': True}, 'providers': {'demo': None}}, content_type='application/json').status_code, 202)
        self.client.force_login(self.other)
        other_url = reverse('project-apply-source-review', args=[self.project.pk, other_review_id])
        self.assertEqual(self.client.post(other_url, {'decisions': {'demo': True}, 'providers': {'demo': None}}, content_type='application/json').status_code, 409)
        enqueue.assert_called_once()

    @patch('backend.apps.projects.tasks.apply_source_review_task.apply_async', side_effect=RuntimeError('broker unavailable'))
    def test_uncertain_enqueue_keeps_review_locked_in_case_worker_received_task(self, enqueue):
        review_id, key = self.ready_review()
        url = reverse('project-apply-source-review', args=[self.project.pk, review_id])
        response = self.client.post(url, {'decisions': {'demo': True}, 'providers': {'demo': None}}, content_type='application/json')
        self.assertEqual(response.status_code, 503)
        self.assertIn('may still run', response.json()['detail'])
        self.assertEqual(cache.get(key)['status'], 'applying')
        self.assertEqual(cache.get(source_review_apply_lock_key(self.project.pk)), review_id)
        with patch('backend.apps.projects.source_update.apply_source_review', return_value={'applied': ['demo'], 'skipped': []}):
            apply_source_review_task.run(self.project.pk, self.owner.pk, review_id, {'demo': True})
        self.assertEqual(cache.get(key)['status'], 'completed')

    @patch('backend.apps.projects.tasks.apply_source_review_task.apply_async')
    def test_worker_failure_is_visible_even_without_worker_cleanup(self, enqueue):
        review_id, key = self.ready_review()
        url = reverse('project-apply-source-review', args=[self.project.pk, review_id])
        self.assertEqual(self.client.post(url, {'decisions': {'demo': True}, 'providers': {'demo': None}}, content_type='application/json').status_code, 202)
        status_url = reverse('project-source-review', args=[self.project.pk, review_id])
        with patch('backend.reqpm.celery.app.AsyncResult') as result:
            result.return_value.state = 'FAILURE'
            response = self.client.get(status_url)
        self.assertEqual(response.json()['status'], 'failed')
        self.assertIn('may have changed', response.json()['detail'])
        self.assertEqual(cache.get(key)['status'], 'failed')
        self.assertIsNone(cache.get(source_review_apply_lock_key(self.project.pk)))

    @patch('backend.apps.projects.tasks.prepare_source_review_task.delay')
    def test_review_is_queued_and_private_to_requester(self, enqueue):
        start = self.client.post(reverse('project-start-source-review', args=[self.project.pk]))
        self.assertEqual(start.status_code, 202)
        review_id = start.json()['review_id']
        enqueue.assert_called_once_with(self.project.pk, self.owner.pk, review_id)
        url = reverse('project-source-review', args=[self.project.pk, review_id])
        self.assertEqual(self.client.get(url).json()['status'], 'pending')

        fingerprint = source_review_fingerprint(self.project)
        preliminary = {
            'fingerprint': fingerprint,
            'changes': [{'name': 'demo', 'providers': [{'name': 'python3-demo'}]}],
        }
        with patch('backend.apps.projects.source_update.prepare_source_review', return_value=preliminary):
            prepare_source_review_task.run(self.project.pk, self.owner.pk, review_id)
        cached = cache.get(source_review_cache_key(self.project.pk, self.owner.pk, review_id))
        self.assertEqual(cached['trusted_review'], preliminary)
        self.assertEqual(cached['trusted_review']['changes'][0]['providers'], [{'name': 'python3-demo'}])
        self.assertEqual(self.client.get(url).json(), {
            'status': 'ready',
            'review': {
                'fingerprint': fingerprint,
                'changes': [{'name': 'demo', 'providers': [{'name': 'python3-demo'}]}],
                'distribution_review_complete': True,
            },
        })
        ProjectCollaborator.objects.create(project=self.project, user=self.other)
        self.client.force_login(self.other)
        self.assertEqual(self.client.post(reverse('project-start-source-review', args=[self.project.pk])).status_code, 202)
        self.assertEqual(self.client.get(url).status_code, 404)

    @patch('backend.apps.projects.tasks.prepare_source_review_task.delay')
    def test_completed_review_is_rejected_if_project_changes(self, enqueue):
        start = self.client.post(reverse('project-start-source-review', args=[self.project.pk]))
        review_id = start.json()['review_id']
        url = reverse('project-source-review', args=[self.project.pk, review_id])
        review = {'changes': [], 'fingerprint': source_review_fingerprint(self.project)}
        with patch('backend.apps.projects.source_update.prepare_source_review', return_value=review):
            prepare_source_review_task.run(self.project.pk, self.owner.pk, review_id)
        self.project.git_branch = 'other'
        self.project.save(update_fields=['git_branch'])
        response = self.client.get(url)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()['status'], 'stale')

    @patch('backend.apps.projects.tasks.prepare_source_review_task.delay')
    def test_completed_review_is_rejected_if_skipped_decisions_change(self, enqueue):
        start = self.client.post(reverse('project-start-source-review', args=[self.project.pk]))
        review_id = start.json()['review_id']
        url = reverse('project-source-review', args=[self.project.pk, review_id])
        review = {'changes': [], 'fingerprint': source_review_fingerprint(self.project)}
        with patch('backend.apps.projects.source_update.prepare_source_review', return_value=review):
            prepare_source_review_task.run(self.project.pk, self.owner.pk, review_id)
        Project.objects.filter(pk=self.project.pk).update(source_update_skipped=['demo'])
        self.assertEqual(self.client.get(url).status_code, 409)

    @patch('backend.apps.projects.tasks.prepare_source_review_task.delay')
    def test_completed_review_is_rejected_if_spec_evidence_changes(self, enqueue):
        package = Package.objects.create(project=self.project, name='demo', version='1')
        spec = SpecFileRevision.objects.create(package=package, content='original', commit_message='Initial')
        start = self.client.post(reverse('project-start-source-review', args=[self.project.pk]))
        review_id = start.json()['review_id']
        url = reverse('project-source-review', args=[self.project.pk, review_id])
        review = {'changes': [], 'fingerprint': source_review_fingerprint(self.project)}
        with patch('backend.apps.projects.source_update.prepare_source_review', return_value=review):
            prepare_source_review_task.run(self.project.pk, self.owner.pk, review_id)
        SpecFileRevision.objects.filter(pk=spec.pk).update(content='changed')
        self.assertEqual(self.client.get(url).status_code, 409)

    @patch('backend.apps.projects.tasks.prepare_source_review_task.delay')
    def test_completed_review_is_rejected_if_extra_dependencies_change(self, enqueue):
        package = Package.objects.create(project=self.project, name='demo', version='1')
        extra = PackageExtra.objects.create(package=package, name='test', enabled=True, dependencies='dep>=1')
        start = self.client.post(reverse('project-start-source-review', args=[self.project.pk]))
        review_id = start.json()['review_id']
        url = reverse('project-source-review', args=[self.project.pk, review_id])
        review = {'changes': [], 'fingerprint': source_review_fingerprint(self.project)}
        with patch('backend.apps.projects.source_update.prepare_source_review', return_value=review):
            prepare_source_review_task.run(self.project.pk, self.owner.pk, review_id)
        PackageExtra.objects.filter(pk=extra.pk).update(dependencies='dep>=2')
        self.assertEqual(self.client.get(url).status_code, 409)

    @patch('backend.apps.projects.tasks.prepare_source_review_task.delay')
    def test_errors_are_visible_and_failed_queue_does_not_leave_review(self, enqueue):
        start = self.client.post(reverse('project-start-source-review', args=[self.project.pk]))
        review_id = start.json()['review_id']
        url = reverse('project-source-review', args=[self.project.pk, review_id])
        with patch('backend.apps.projects.source_update.prepare_source_review', side_effect=SourceUpdateError('bad input')):
            with self.assertRaises(SourceUpdateError):
                prepare_source_review_task.run(self.project.pk, self.owner.pk, review_id)
        self.assertEqual(self.client.get(url).json(), {'status': 'failed', 'detail': 'bad input'})
        enqueue.assert_called_once()

        enqueue.side_effect = RuntimeError('queue unavailable')
        with self.assertRaisesRegex(RuntimeError, 'queue unavailable'):
            self.client.post(reverse('project-start-source-review', args=[self.project.pk]))

    @patch('backend.apps.projects.tasks.prepare_source_review_task.delay')
    def test_unavailable_review_is_not_started(self, enqueue):
        self.project.status = 'analyzing'
        self.project.save(update_fields=['status'])
        response = self.client.post(reverse('project-start-source-review', args=[self.project.pk]))
        self.assertEqual(response.status_code, 409)
        enqueue.assert_not_called()
        self.assertIsNone(cache.get(source_review_cache_key(self.project.pk, self.owner.pk, 'missing')))

