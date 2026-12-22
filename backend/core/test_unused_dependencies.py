from unittest.mock import patch
from tempfile import TemporaryDirectory
from pathlib import Path

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from backend.apps.packages.models import Package, PackageDependency
from backend.apps.projects.cleanup_review import unused_dependency_ids
from backend.apps.projects.models import Project
from backend.apps.projects.tasks import scan_unused_dependencies_task


class UnusedDependencyTests(TestCase):
    def setUp(self):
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

    def test_remove_requires_all_recorded_dependents_and_checks_active_builds(self):
        self.package('root', is_direct_dependency=True)
        parent = self.package('unused-parent')
        child = self.package('unused-child')
        self.link(parent, child)
        response = self.client.post(self.review_url, {'decision': 'remove', 'package_ids': [child.pk]}, format='json')
        self.assertEqual(response.status_code, 409)
        parent.build_status = 'building'
        parent.save(update_fields=['build_status'])
        response = self.client.post(self.review_url, {'decision': 'remove', 'package_ids': [parent.pk, child.pk]}, format='json')
        self.assertEqual(response.status_code, 409)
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
             patch('backend.apps.packages.artifact_cleanup.subprocess.run') as update_repo:
            response = self.client.post(self.review_url, {'decision': 'remove', 'package_ids': [parent.pk, child.pk]}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertFalse(Package.objects.filter(pk__in=[parent.pk, child.pk]).exists())
        self.assertFalse(rpm.exists())
        self.assertFalse(repo_rpm.exists())
        self.assertTrue(source.exists())
        update_repo.assert_called_once()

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
