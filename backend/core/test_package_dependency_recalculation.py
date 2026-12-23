from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase
from packaging.requirements import Requirement
from rest_framework.test import APIRequestFactory, force_authenticate

from backend.apps.packages.models import Package, PackageDependency, PackageExtra
from backend.apps.packages.views import PackageViewSet
from backend.apps.projects.models import Project
from backend.core.requirement_markers import requirement_applies_to_project


class RequirementMarkerTests(SimpleTestCase):
    def test_only_excludes_markers_known_false_for_every_target(self):
        project = SimpleNamespace(python_version='default', rhel_version='10', rhel_versions=['8', '10'])
        def applies(marker):
            return requirement_applies_to_project(Requirement(f'dep; {marker}'), project)

        self.assertFalse(applies('python_version < "3.5"'))
        self.assertTrue(applies('python_version < "3.9"'))
        self.assertTrue(applies('python_version < "3.5" or sys_platform == "win32"'))
        self.assertTrue(applies('python_full_version < "3.5.0"'))
        project.python_version = '3.11'
        self.assertFalse(applies('python_version >= "3.12"'))
        project.python_version = 'default'
        project.rhel_versions = ['future']
        self.assertTrue(applies('python_version < "3.5"'))


class PackageDependencyRecalculationTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username='recalculate', email='recalculate@example.com',
        )
        self.project = Project.objects.create(
            name='recalculate', owner=self.user, git_url='https://example.com/project.git',
        )
        self.package = Package.objects.create(
            project=self.project, name='virtualenv', version='21.15.6',
            build_status='waiting_for_deps',
        )
        self.discovery = Package.objects.create(
            project=self.project, name='discovery', version='0.0.4',
        )
        self.runtime = Package.objects.create(
            project=self.project, name='distlib', version='0.4.4',
        )
        self.old_link = PackageDependency.objects.create(
            package=self.package, depends_on=self.discovery, dependency_type='build',
        )
        PackageDependency.objects.create(
            package=self.package, depends_on=self.runtime, dependency_type='both',
        )
        self.info = SimpleNamespace(
            runtime_dependencies=['distlib>=0.4', 'new-dep>=1'],
            requires_dist=['distlib>=0.4', 'new-dep>=1', 'extra-dep>=2,<3; extra == "test"'],
        )
        PackageExtra.objects.create(package=self.package, name='test', enabled=True)
        self.factory = APIRequestFactory()

    def request(self, user=None):
        request = self.factory.post(f'/api/packages/{self.package.pk}/recalculate_dependencies/')
        force_authenticate(request, user=user or self.user)
        return PackageViewSet.as_view({'post': 'recalculate_dependencies'})(request, pk=self.package.pk)

    @patch('backend.apps.packages.tasks.send_package_update')
    @patch('backend.apps.packages.tasks.log_package')
    @patch('backend.apps.packages.tasks.prepare_discovered_dependency_task.delay')
    @patch('backend.apps.packages.dependency_resolution.PyPIClient')
    def test_recalculates_outgoing_links_and_retains_packages(self, client, generate, _log, _send):
        client.return_value.get_package_info.side_effect = [
            self.info, SimpleNamespace(version='1.2'), SimpleNamespace(version='2.5'),
        ]
        dependent = Package.objects.create(project=self.project, name='dependent')
        PackageDependency.objects.create(package=dependent, depends_on=self.package)

        response = self.request()

        self.assertEqual(response.status_code, 200)
        links = {
            dep.depends_on.name: (dep.dependency_type, dep.version_constraint)
            for dep in self.package.dependencies.select_related('depends_on')
        }
        self.assertEqual(links, {
            'discovery': ('build', ''),
            'distlib': ('both', 'distlib>=0.4'),
            'new-dep': ('runtime', 'new-dep>=1'),
            'extra-dep': ('runtime', 'extra-dep>=2,<3'),
        })
        self.assertTrue(Package.objects.filter(pk=self.discovery.pk).exists())
        self.assertTrue(PackageDependency.objects.filter(
            package=dependent, depends_on=self.package,
        ).exists())
        self.package.refresh_from_db()
        self.assertEqual(self.package.build_status, 'not_built')
        self.assertEqual(generate.call_count, 2)
        self.assertEqual(Package.objects.filter(
            project=self.project, name__in=['new-dep', 'extra-dep'],
            distribution_auto_select_pending=True,
        ).count(), 2)

    @patch('backend.apps.packages.tasks.send_package_update')
    @patch('backend.apps.packages.tasks.log_package')
    @patch('backend.apps.packages.dependency_resolution.PyPIClient')
    def test_excludes_old_python_only_dependency_without_using_host_version(self, client, _log, _send):
        self.project.rhel_version = '10'
        self.project.python_version = 'default'
        self.project.save(update_fields=['rhel_version', 'python_version'])
        typing = Package.objects.create(project=self.project, name='typing', version='3.10.0.0')
        PackageDependency.objects.create(
            package=self.package, depends_on=typing, dependency_type='runtime',
            version_constraint='typing>=3.7.4; python_version < "3.5"',
        )
        self.info.runtime_dependencies = ['typing>=3.7.4; python_version < "3.5"']
        self.info.requires_dist = self.info.runtime_dependencies
        client.return_value.get_package_info.return_value = self.info

        response = self.request()

        self.assertEqual(response.status_code, 200, response.data)
        self.assertFalse(self.package.dependencies.filter(depends_on=typing).exists())
        self.assertTrue(Package.objects.filter(pk=typing.pk).exists())
        self.assertTrue(self.package.dependencies.filter(depends_on=self.discovery).exists())

    @patch('backend.apps.packages.dependency_resolution.PyPIClient')
    def test_metadata_failure_does_not_change_dependencies(self, client):
        client.return_value.get_package_info.return_value = None
        response = self.request()
        self.assertEqual(response.status_code, 502)
        self.assertTrue(PackageDependency.objects.filter(pk=self.old_link.pk).exists())
        self.package.refresh_from_db()
        self.assertEqual(self.package.build_status, 'waiting_for_deps')

    @patch('backend.apps.packages.dependency_resolution.PyPIClient')
    def test_target_change_during_resolution_preserves_existing_links(self, client):
        def metadata(*_args):
            Project.objects.filter(pk=self.project.pk).update(python_version='3.11')
            return self.info

        self.info.runtime_dependencies = []
        self.info.requires_dist = []
        client.return_value.get_package_info.side_effect = metadata
        response = self.request()
        self.assertEqual(response.status_code, 409)
        self.assertTrue(PackageDependency.objects.filter(pk=self.old_link.pk).exists())

    @patch('backend.apps.packages.dependency_resolution.PyPIClient')
    def test_missing_dependency_metadata_does_not_change_links(self, client):
        client.return_value.get_package_info.side_effect = [self.info, None]
        response = self.request()
        self.assertEqual(response.status_code, 502)
        self.assertTrue(PackageDependency.objects.filter(pk=self.old_link.pk).exists())
        self.assertFalse(Package.objects.filter(project=self.project, name='new-dep').exists())

    @patch('backend.apps.packages.dependency_resolution.PyPIClient')
    def test_direct_dependency_never_falls_back_to_pypi(self, client):
        self.info.runtime_dependencies = ['new-dep @ git+https://example.com/new-dep.git@main']
        self.info.requires_dist = self.info.runtime_dependencies
        client.return_value.get_package_info.return_value = self.info
        response = self.request()
        self.assertEqual(response.status_code, 502)
        self.assertEqual(client.return_value.get_package_info.call_count, 1)
        self.assertTrue(PackageDependency.objects.filter(pk=self.old_link.pk).exists())
        self.assertFalse(Package.objects.filter(project=self.project, name='new-dep').exists())

    @patch('backend.apps.packages.dependency_resolution.PyPIClient')
    def test_active_build_is_rejected(self, client):
        self.package.build_status = 'building'
        self.package.save(update_fields=['build_status'])
        response = self.request()
        self.assertEqual(response.status_code, 409)
        client.assert_not_called()
        self.assertTrue(PackageDependency.objects.filter(pk=self.old_link.pk).exists())

    @patch('backend.apps.packages.dependency_resolution.PyPIClient')
    def test_other_user_cannot_recalculate(self, client):
        other = get_user_model().objects.create_user(username='other', email='other@example.com')
        response = self.request(user=other)
        self.assertEqual(response.status_code, 404)
        client.assert_not_called()
