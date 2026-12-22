from contextlib import nullcontext
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase

from backend.apps.builds.models import BuildJob, BuildQueue
from backend.apps.builds.tasks import build_package_task, create_build_job_task
from backend.apps.packages.models import Package, PackageDependency
from backend.apps.projects.models import Project


class GitBuildQueueTests(TestCase):
    def setUp(self):
        owner = get_user_model().objects.create_user(
            username='git-queue-test', email='git-queue-test@example.com',
        )
        self.project = Project.objects.create(name='git-queue-test', owner=owner, git_url='https://example.com/a')
        self.package = Package.objects.create(
            project=self.project, name='demo', version='1.0',
            git_requirement='git+https://example.com/demo.git@devel',
            git_commit='a' * 40, git_archive_sha256='b' * 64, git_python_version='1.0',
        )

    def test_project_job_refreshes_and_pins_git_sources(self):
        with patch('backend.apps.packages.git_sources.refresh_git_source', return_value=(False, [])) as refresh, \
             patch('backend.apps.builds.tasks.process_build_queue.delay'):
            create_build_job_task.run(self.project.id, ['9'])
        refresh.assert_called_once()
        item = BuildQueue.objects.get(package=self.package)
        self.assertEqual(item.git_commit, self.package.git_commit)
        self.assertEqual(item.git_archive_sha256, self.package.git_archive_sha256)

    def test_queued_build_rejects_changed_git_snapshot(self):
        job = BuildJob.objects.create(project=self.project, rhel_versions=['9'])
        item = BuildQueue.objects.create(
            build_job=job, package=self.package, rhel_version='9', status='queued',
            git_commit='c' * 40, git_archive_sha256='d' * 64,
        )
        with patch('backend.apps.builds.tasks.limiter.acquire', return_value=nullcontext()), \
             patch('backend.apps.builds.tasks.send_queue_item_update'), \
             patch('backend.apps.builds.tasks.send_build_job_update'), \
             patch('backend.apps.builds.tasks.get_builder') as builder:
            build_package_task.run(item.id)
        item.refresh_from_db()
        self.assertEqual(item.status, 'failed')
        self.assertIn('Git source changed', item.error_message)
        builder.assert_not_called()

    def test_queued_build_rejects_stale_distribution_dependency(self):
        dependency = Package.objects.create(
            project=self.project, name='external', build_status='not_required',
            distribution_selection={'provider': {'name': 'external'}},
        )
        PackageDependency.objects.create(package=self.package, depends_on=dependency)
        job = BuildJob.objects.create(project=self.project, rhel_versions=['9'])
        item = BuildQueue.objects.create(
            build_job=job, package=self.package, rhel_version='9', status='queued',
            git_commit=self.package.git_commit, git_archive_sha256=self.package.git_archive_sha256,
        )
        with patch('backend.apps.builds.tasks.limiter.acquire', return_value=nullcontext()), \
             patch('backend.apps.builds.tasks.send_queue_item_update'), \
             patch('backend.apps.builds.tasks.send_build_job_update'), \
             patch('backend.apps.builds.tasks.get_builder') as builder:
            build_package_task.run(item.id)
        item.refresh_from_db()
        self.assertEqual(item.status, 'failed')
        self.assertIn('Distribution providers require review', item.error_message)
        builder.assert_not_called()
