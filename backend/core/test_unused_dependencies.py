from unittest.mock import patch
from tempfile import TemporaryDirectory
from pathlib import Path

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from backend.apps.packages.models import Package, PackageDependency
from backend.apps.builds.models import BuildJob, BuildQueue
from backend.apps.projects.cleanup_review import cleanup_activity, process_dependency_cleanup, unused_dependency_ids
from backend.apps.projects.models import DependencyCleanupRequest, Project
from backend.apps.projects.tasks import process_pending_dependency_cleanups_task, scan_unused_dependencies_task


class UnusedDependencyTests(TestCase):
    def setUp(self):
        activity = patch('backend.apps.projects.cleanup_review.cleanup_activity', return_value='')
        self.activity = activity.start()
        self.addCleanup(activity.stop)
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        override = self.settings(REQPM={**settings.REQPM, 'BUILD_DIR': temporary.name})
        override.enable()
        self.addCleanup(override.disable)
        user = get_user_model().objects.create_user(username='cleanup-owner', email='cleanup@example.com')
        self.project = Project.objects.create(name='cleanup', owner=user, status='ready')
        self.client = APIClient()
        self.client.force_authenticate(user)
        self.review_url = f'/api/projects/{self.project.pk}/review-unused-dependencies/'

    def package(self, name, **kwargs):
        return Package.objects.create(project=self.project, name=name, version='1', **kwargs)

    def link(self, package, dependency):
        PackageDependency.objects.create(package=package, depends_on=dependency)

    def test_graph_keeps_direct_and_pinned_subtrees_but_finds_unreachable_cycles(self):
        root = self.package('root', is_direct_dependency=True)
        used = self.package('used')
        pinned = self.package('pinned', cleanup_keep=True)
        pinned_dep = self.package('pinned-dep')
        unused = self.package('unused')
        cycle = self.package('cycle')
        self.link(root, used)
        self.link(pinned, pinned_dep)
        self.link(unused, cycle)
        self.link(cycle, unused)

        with patch('backend.apps.projects.tasks.send_project_update'):
            self.assertEqual(scan_unused_dependencies_task.run(self.project.pk), 2)
        self.assertEqual(unused_dependency_ids(self.project), {unused.pk, cycle.pk})
        self.assertEqual(
            set(Package.objects.filter(project=self.project, cleanup_candidate=True).values_list('pk', flat=True)),
            {unused.pk, cycle.pk},
        )

        self.link(used, unused)
        with patch('backend.apps.projects.tasks.send_project_update'):
            self.assertEqual(scan_unused_dependencies_task.run(self.project.pk), 0)
        self.assertFalse(Package.objects.filter(project=self.project, cleanup_candidate=True).exists())

    def test_no_roots_is_not_treated_as_an_empty_project(self):
        self.package('transitive')
        self.assertEqual(unused_dependency_ids(self.project), set())

    def test_scan_skips_project_under_analysis(self):
        self.project.status = 'analyzing'
        self.project.save(update_fields=['status'])
        unused = self.package('candidate', cleanup_candidate=True)
        self.assertIsNone(scan_unused_dependencies_task.run(self.project.pk))
        unused.refresh_from_db()
        self.assertTrue(unused.cleanup_candidate)

    def test_scan_endpoint_is_scoped_to_accessible_projects(self):
        url = f'/api/projects/{self.project.pk}/unused-dependencies/'
        with patch('backend.apps.projects.tasks.scan_unused_dependencies_task.delay') as task:
            response = self.client.post(url)
        self.assertEqual(response.status_code, 202)
        task.assert_called_once_with(self.project.pk)
        other = get_user_model().objects.create_user(username='other-cleanup', email='other-cleanup@example.com')
        self.client.force_authenticate(other)
        with patch('backend.apps.projects.tasks.scan_unused_dependencies_task.delay') as task:
            self.assertEqual(self.client.post(url).status_code, 404)
        task.assert_not_called()

    def test_keep_protects_subtree_and_stale_removal_is_rejected(self):
        root = self.package('root', is_direct_dependency=True)
        parent = self.package('unused-parent')
        child = self.package('unused-child')
        self.link(parent, child)
        with patch('backend.apps.projects.tasks.scan_unused_dependencies_task.delay'):
            response = self.client.post(self.review_url, {'decision': 'keep', 'package_ids': [parent.pk]}, format='json')
        self.assertEqual(response.status_code, 200)
        parent.refresh_from_db()
        self.assertTrue(parent.cleanup_keep)
        self.assertEqual(unused_dependency_ids(self.project), set())
        response = self.client.post(self.review_url, {'decision': 'remove', 'package_ids': [child.pk]}, format='json')
        self.assertEqual(response.status_code, 409)
        self.assertTrue(Package.objects.filter(pk=child.pk).exists())
        self.assertTrue(Package.objects.filter(pk=root.pk).exists())

    def test_remove_includes_unused_dependents_and_checks_active_builds(self):
        self.package('root', is_direct_dependency=True)
        parent = self.package('unused-parent')
        child = self.package('unused-child')
        self.link(parent, child)
        parent.build_status = 'building'
        parent.save(update_fields=['build_status'])
        response = self.client.post(self.review_url, {'decision': 'remove', 'package_ids': [parent.pk, child.pk]}, format='json')
        self.assertEqual(response.status_code, 202)
        parent.build_status = 'not_built'
        parent.save(update_fields=['build_status'])
        build_dir = Path(settings.REQPM['BUILD_DIR']) / 'package_builds' / str(parent.pk)
        build_dir.mkdir(parents=True)
        rpm = build_dir / 'unused-parent-1-1.el10.noarch.rpm'
        rpm.write_bytes(b'rpm')
        repo = Path(settings.REQPM['BUILD_DIR']) / 'projects' / str(self.project.pk) / 'repo'
        repo.mkdir(parents=True)
        repo_rpm = repo / rpm.name
        repo_rpm.write_bytes(b'rpm')
        source = Path(settings.REQPM['BUILD_DIR']) / 'sources' / parent.name / 'source.tar.gz'
        source.parent.mkdir(parents=True)
        source.write_bytes(b'source')
        parent.rpm_path = str(rpm)
        parent.save(update_fields=['rpm_path'])
        with patch('backend.apps.projects.tasks.scan_unused_dependencies_task.delay'), \
             patch('backend.apps.packages.project_repository.subprocess.run') as update_repo:
            response = self.client.post(self.review_url, {'decision': 'remove', 'package_ids': [child.pk]}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['detail'], '2 package(s) removed.')
        self.assertFalse(Package.objects.filter(pk__in=[parent.pk, child.pk]).exists())
        self.assertFalse(rpm.exists())
        self.assertFalse(repo_rpm.exists())
        self.assertTrue(source.exists())
        update_repo.assert_called_once()

    def test_remove_includes_unused_cycle(self):
        self.package('root', is_direct_dependency=True)
        first = self.package('first')
        second = self.package('second')
        self.link(first, second)
        self.link(second, first)
        with patch('backend.apps.projects.tasks.scan_unused_dependencies_task.delay'):
            response = self.client.post(self.review_url, {
                'decision': 'remove', 'package_ids': [first.pk],
            }, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertFalse(Package.objects.filter(pk__in=[first.pk, second.pk]).exists())

    def test_remove_rejects_cross_project_dependent(self):
        self.package('root', is_direct_dependency=True)
        candidate = self.package('candidate')
        other_project = Project.objects.create(name='other', owner=self.project.owner, status='ready')
        other = Package.objects.create(project=other_project, name='other', version='1')
        self.link(other, candidate)
        response = self.client.post(self.review_url, {
            'decision': 'remove', 'package_ids': [candidate.pk],
        }, format='json')
        self.assertEqual(response.status_code, 409)
        self.assertTrue(Package.objects.filter(pk=candidate.pk).exists())
        self.assertTrue(Package.objects.filter(pk=other.pk).exists())

    def test_remove_allows_waiting_candidates_and_unrelated_waiting_packages(self):
        root = self.package('root', is_direct_dependency=True, build_status='waiting_for_deps')
        candidate = self.package('candidate', build_status='waiting_for_deps')
        with patch('backend.apps.projects.tasks.scan_unused_dependencies_task.delay'):
            response = self.client.post(self.review_url, {
                'decision': 'remove', 'package_ids': [candidate.pk],
            }, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(Package.objects.filter(pk=root.pk).exists())
        self.assertFalse(Package.objects.filter(pk=candidate.pk).exists())

    def test_unrelated_active_or_queued_build_does_not_block_cleanup(self):
        root = self.package('root', is_direct_dependency=True, build_status='building')
        candidate = self.package('candidate')
        with patch('backend.apps.projects.tasks.scan_unused_dependencies_task.delay'):
            response = self.client.post(self.review_url, {
                'decision': 'remove', 'package_ids': [candidate.pk],
            }, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        root.build_status = 'completed'
        root.save(update_fields=['build_status'])
        job = BuildJob.objects.create(project=self.project, rhel_versions=['10'])
        BuildQueue.objects.create(build_job=job, package=root, rhel_version='10', status='pending')
        candidate = self.package('second-candidate')
        with patch('backend.apps.projects.tasks.scan_unused_dependencies_task.delay'):
            response = self.client.post(self.review_url, {
                'decision': 'remove', 'package_ids': [candidate.pk],
            }, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertFalse(Package.objects.filter(pk=candidate.pk).exists())
        self.assertTrue(BuildQueue.objects.filter(package=root).exists())

    def test_pending_candidate_removes_queue_and_updates_job_counts(self):
        self.package('root', is_direct_dependency=True)
        candidate = self.package('candidate', build_status='pending')
        job = BuildJob.objects.create(project=self.project, total_packages=1, status='queued')
        queue = BuildQueue.objects.create(build_job=job, package=candidate, rhel_version='10')
        queue_id = queue.pk
        with patch('backend.apps.projects.tasks.scan_unused_dependencies_task.delay'):
            response = self.client.post(self.review_url, {
                'decision': 'remove', 'package_ids': [candidate.pk],
            }, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertFalse(BuildQueue.objects.filter(pk=queue_id).exists())
        job.refresh_from_db()
        self.assertEqual(job.status, 'cancelled')
        self.assertEqual(job.total_packages, 0)
        from backend.apps.builds.tasks import build_package_task
        with patch.object(build_package_task, 'retry') as retry:
            build_package_task.run(queue_id)
        retry.assert_not_called()
        from backend.apps.builds.tasks import check_build_job_completion, process_build_queue
        with patch('backend.apps.builds.tasks.build_package_task.delay') as build:
            process_build_queue.run(job.pk)
            check_build_job_completion.run(job.pk)
        build.assert_not_called()
        job.refresh_from_db()
        self.assertEqual(job.status, 'cancelled')

    def test_active_cleanup_is_persistent_and_rechecks_graph(self):
        root = self.package('root', is_direct_dependency=True)
        candidate = self.package('candidate', build_status='building')
        with patch('backend.apps.projects.tasks.scan_unused_dependencies_task.delay'):
            response = self.client.post(self.review_url, {
                'decision': 'remove', 'package_ids': [candidate.pk],
            }, format='json')
        self.assertEqual(response.status_code, 202)
        cleanup = DependencyCleanupRequest.objects.get(pk=response.data['cleanup_id'])
        self.assertEqual(cleanup.package_ids, [candidate.pk])
        self.assertTrue(Package.objects.filter(pk=candidate.pk).exists())
        candidate.build_status = 'completed'
        candidate.save(update_fields=['build_status'])
        self.link(root, candidate)
        with patch('backend.apps.projects.tasks.scan_unused_dependencies_task.delay'), \
             patch('backend.apps.projects.tasks.send_project_update'):
            process_pending_dependency_cleanups_task.run()
        cleanup.refresh_from_db()
        self.assertEqual(cleanup.status, 'failed')
        self.assertIn('graph changed', cleanup.detail)
        self.assertTrue(Package.objects.filter(pk=candidate.pk).exists())

    def test_periodic_task_completes_request_after_active_build_finishes(self):
        self.package('root', is_direct_dependency=True)
        candidate = self.package('candidate', build_status='building')
        with patch('backend.apps.projects.tasks.scan_unused_dependencies_task.delay'):
            response = self.client.post(self.review_url, {
                'decision': 'remove', 'package_ids': [candidate.pk],
            }, format='json')
        self.assertEqual(response.status_code, 202)
        candidate.build_status = 'completed'
        candidate.save(update_fields=['build_status'])
        with patch('backend.apps.projects.tasks.scan_unused_dependencies_task.delay'), \
             patch('backend.apps.projects.tasks.send_project_update'):
            process_pending_dependency_cleanups_task.run()
        cleanup = DependencyCleanupRequest.objects.get(pk=response.data['cleanup_id'])
        self.assertEqual(cleanup.status, 'completed')
        self.assertFalse(Package.objects.filter(pk=candidate.pk).exists())
        response = self.client.get(f'/api/projects/{self.project.pk}/unused-dependencies/')
        self.assertEqual(response.data['cleanups'][0]['status'], 'completed')

    def test_deferred_cleanup_waits_for_detached_process_then_completes_once(self):
        self.package('root', is_direct_dependency=True)
        candidate = self.package('candidate')
        cleanup = DependencyCleanupRequest.objects.create(project=self.project, package_ids=[candidate.pk])
        self.activity.return_value = 'Waiting for a build subprocess'
        self.assertEqual(process_dependency_cleanup(cleanup.pk).status, 'pending')
        self.activity.return_value = ''
        self.assertEqual(process_dependency_cleanup(cleanup.pk).status, 'completed')
        self.assertEqual(process_dependency_cleanup(cleanup.pk).removed_names, ['candidate'])
        self.assertFalse(Package.objects.filter(pk=candidate.pk).exists())

    def test_worker_still_running_after_status_change_defers_cleanup(self):
        candidate = self.package('candidate', build_status='completed')
        with patch('backend.reqpm.celery.app.control.inspect') as inspect:
            inspect.return_value.active.return_value = {'builds@host': [{
                'name': 'backend.apps.packages.tasks.build_single_package_task',
                'args': repr([candidate.pk]), 'kwargs': '{}',
            }]}
            self.assertIn('active package task', cleanup_activity(self.project.pk, [candidate], []))

    def test_detached_mock_check_matches_exact_package_id(self):
        candidate = self.package('candidate')
        process = Path(settings.REQPM['BUILD_DIR']) / '12345'
        process.mkdir()
        command = process / 'cmdline'
        with patch('backend.reqpm.celery.app.control.inspect') as inspect, \
             patch('backend.apps.projects.cleanup_review.Path.iterdir', side_effect=lambda: iter([process])):
            inspect.return_value.active.return_value = {'builds@host': []}
            command.write_bytes(f'/usr/bin/mock\0--uniqueext\0pkg{candidate.pk}0-123\0'.encode())
            self.assertEqual(cleanup_activity(self.project.pk, [candidate], []), '')
            command.write_bytes(f'/usr/bin/mock\0--uniqueext\0pkg{candidate.pk}-123\0'.encode())
            self.assertIn('subprocess', cleanup_activity(self.project.pk, [candidate], []))

    def test_no_worker_response_defers_removal(self):
        candidate = self.package('candidate')
        with patch('backend.reqpm.celery.app.control.inspect') as inspect:
            inspect.return_value.active.return_value = None
            self.assertIn('workers to respond', cleanup_activity(self.project.pk, [candidate], []))

    def test_partial_artifact_failure_preserves_records_and_invalidates_touched_builds(self):
        self.package('root', is_direct_dependency=True)
        first = self.package('first', build_status='completed')
        second = self.package('second', build_status='failed')
        cleanup = DependencyCleanupRequest.objects.create(project=self.project, package_ids=[first.pk, second.pk])
        with patch('backend.apps.packages.artifact_cleanup.wipe_package_build_artifacts_for_rebuild',
                   side_effect=[{}, OSError('permission denied')]):
            result = process_dependency_cleanup(cleanup.pk)
        self.assertEqual(result.status, 'failed')
        self.assertIn('permission denied', result.detail)
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(first.build_status, 'not_built')
        self.assertEqual(second.build_status, 'not_built')

    def test_deleted_package_is_not_requeued_when_no_slot_is_available(self):
        from backend.apps.packages.tasks import build_single_package_task
        from contextlib import contextmanager

        @contextmanager
        def no_slot(*args):
            raise TimeoutError('no slots')
            yield

        with patch('backend.apps.builds.concurrency.limiter.try_acquire', no_slot), \
             patch.object(build_single_package_task, 'apply_async') as requeue:
            build_single_package_task.run(999999)
        requeue.assert_not_called()

    def test_pending_cleanup_prevents_single_and_legacy_build_start(self):
        from backend.apps.packages.tasks import build_single_package_task
        from backend.apps.builds.tasks import build_package_task
        self.package('root', is_direct_dependency=True)
        candidate = self.package('candidate', build_status='pending')
        DependencyCleanupRequest.objects.create(project=self.project, package_ids=[candidate.pk])
        job = BuildJob.objects.create(project=self.project)
        queue = BuildQueue.objects.create(build_job=job, package=candidate, rhel_version='10')
        from contextlib import nullcontext
        with patch('backend.apps.builds.concurrency.limiter.try_acquire', return_value=nullcontext()), \
             patch('backend.apps.builds.tasks.limiter.acquire', return_value=nullcontext()), \
             patch.object(build_single_package_task, 'apply_async') as single_retry, \
             patch.object(build_package_task, 'apply_async') as queue_retry, \
             patch('backend.plugins.builders.get_builder') as builder:
            build_single_package_task.run(candidate.pk)
            build_package_task.run(queue.pk)
        builder.assert_not_called()
        single_retry.assert_called_once()
        queue_retry.assert_called_once_with(args=[queue.pk], countdown=30)
        candidate.refresh_from_db()
        queue.refresh_from_db()
        self.assertEqual(candidate.build_status, 'pending')
        self.assertEqual(queue.status, 'queued')

    def test_artifact_cleanup_failure_keeps_package_and_reports_error(self):
        self.package('root', is_direct_dependency=True)
        candidate = self.package('candidate', build_status='completed')
        with patch('backend.apps.packages.artifact_cleanup.wipe_package_build_artifacts_for_rebuild',
                   side_effect=OSError('permission denied')):
            response = self.client.post(self.review_url, {
                'decision': 'remove', 'package_ids': [candidate.pk],
            }, format='json')
        self.assertEqual(response.status_code, 500)
        self.assertIn('permission denied', response.data['detail'])
        candidate.refresh_from_db()
        self.assertEqual(candidate.build_status, 'not_built')
