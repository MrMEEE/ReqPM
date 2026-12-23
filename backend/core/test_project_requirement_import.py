import io
from pathlib import Path
import tarfile
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import TestCase

from backend.apps.packages.models import Package, PackageExtra
from backend.apps.projects.models import Project
from backend.apps.projects.tasks import analyze_requirements_task, resolve_dependencies_task
from backend.core.git_sources import GitSource, GitSourceError


class ProjectRequirementImportTests(TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        override = self.settings(REQPM={**settings.REQPM, 'BUILD_DIR': str(self.root)})
        override.enable()
        self.addCleanup(override.disable)
        owner = get_user_model().objects.create_user(
            username='git-import', email='git-import@example.com',
        )
        self.project = Project.objects.create(
            name='git-import', owner=owner, git_url='https://example.com/project.git',
            status='ready', requirements_files=['requirements.txt'],
        )
        archive = self.root / 'demo.tar.gz'
        commit = 'a' * 40
        with tarfile.open(archive, 'w:gz') as tar:
            data = b'[project]\nname="demo"\nversion="1.0"\n'
            member = tarfile.TarInfo(f'demo-{commit}/pyproject.toml')
            member.size = len(data)
            tar.addfile(member, io.BytesIO(data))
        self.source = GitSource(commit, archive, f'demo-{commit}', {
            'name': 'demo', 'version': '1.0', 'dependencies': [],
            'extras': {'feature': ['Django>=5,<6']},
        })

    def test_import_persists_git_source_and_enables_requested_extras(self):
        with patch('backend.apps.projects.tasks.GitManager') as manager, \
             patch('backend.core.git_sources.prepare_git_source', return_value=self.source), \
             patch('backend.apps.packages.tasks.generate_all_spec_files_task.delay'), \
             patch('backend.apps.packages.tasks.refresh_missing_packages_state_task.delay'), \
             patch('backend.apps.projects.tasks.resolve_dependencies_task.delay'):
            manager.return_value.read_file.return_value = (
                'demo[feature] @ git+https://example.com/demo.git@devel\n'
            )
            analyze_requirements_task.run(self.project.id)
        package = Package.objects.get(project=self.project, name='demo')
        self.assertEqual(package.git_commit, self.source.commit)
        self.assertEqual(package.git_requirement, 'git+https://example.com/demo.git@devel')
        self.assertEqual(package.direct_requirements, [
            'demo[feature] @ git+https://example.com/demo.git@devel',
        ])
        self.assertEqual(package.enabled_extras, ['feature'])
        self.assertTrue(package.source_fetched)

    def test_failed_git_fetch_does_not_create_pypi_package(self):
        with patch('backend.apps.projects.tasks.GitManager') as manager, \
             patch('backend.core.git_sources.prepare_git_source', side_effect=GitSourceError('missing ref')), \
             patch('backend.apps.packages.tasks.generate_all_spec_files_task.delay') as generate, \
             patch('backend.apps.projects.tasks.resolve_dependencies_task.delay') as resolve:
            manager.return_value.read_file.return_value = (
                'requests==2.31.0\n'
                'demo[feature] @ git+https://example.com/demo.git@missing\n'
            )
            analyze_requirements_task.run(self.project.id)
        self.project.refresh_from_db()
        self.assertEqual(self.project.status, 'failed')
        self.assertIn('missing ref', self.project.status_message)
        self.assertFalse(Package.objects.filter(project=self.project).exists())
        generate.assert_not_called()
        resolve.assert_not_called()

    def test_git_extra_dependencies_come_from_git_metadata(self):
        dependency = Package.objects.create(
            project=self.project, name='django', python_name='Django', version='5.1',
            is_direct_dependency=True,
        )
        with patch('backend.apps.projects.tasks.GitManager') as manager, \
             patch('backend.core.git_sources.prepare_git_source', return_value=self.source), \
             patch('backend.apps.packages.tasks.generate_all_spec_files_task.delay'), \
             patch('backend.apps.packages.tasks.refresh_missing_packages_state_task.delay'), \
             patch('backend.apps.projects.tasks.resolve_dependencies_task.delay'):
            manager.return_value.read_file.return_value = (
                'demo[feature] @ git+https://example.com/demo.git@devel\n'
            )
            analyze_requirements_task.run(self.project.id)
        with patch('backend.core.pypi_client.PyPIClient') as client, \
             patch('backend.apps.projects.tasks.send_project_update'):
            from packaging.requirements import Requirement
            client.return_value.get_package_info.return_value = None
            client.return_value._parse_package_name.side_effect = lambda raw: Requirement(raw).name
            resolve_dependencies_task.run(self.project.id)
        demo = Package.objects.get(project=self.project, name='demo')
        relation = demo.dependencies.get(depends_on=dependency)
        self.assertEqual(relation.version_constraint, 'Django>=5,<6')
        self.assertNotIn(
            'demo', [call.args[0] for call in client.return_value.get_package_info.call_args_list],
        )

    def test_pypi_extra_dependencies_resolve_before_extras_sync(self):
        demo = Package.objects.create(project=self.project, name='demo', version='1.0', is_direct_dependency=True)
        dependency = Package.objects.create(
            project=self.project, name='django', python_name='Django', version='5.1', is_direct_dependency=True,
        )
        PackageExtra.objects.create(package=demo, name='feature', enabled=True)
        info = SimpleNamespace(
            runtime_dependencies=[],
            requires_dist=['Django>=5,<6; extra == "feature"'],
        )
        with patch('backend.core.pypi_client.PyPIClient') as client, \
             patch('backend.apps.projects.tasks.send_project_update'):
            from packaging.requirements import Requirement
            client.return_value.get_package_info.side_effect = lambda name, *args: info if name == 'demo' else None
            client.return_value._parse_package_name.side_effect = lambda raw: Requirement(raw).name
            resolve_dependencies_task.run(self.project.id)
        self.assertEqual(demo.dependencies.get(depends_on=dependency).version_constraint, 'Django>=5,<6')

    def test_dependency_resolution_preserves_orphans_for_review(self):
        orphan = Package.objects.create(
            project=self.project, name='old-dependency', version='1.0',
            is_direct_dependency=False,
        )
        with patch('backend.core.pypi_client.PyPIClient') as client, \
             patch('backend.apps.projects.tasks.send_project_update'):
            client.return_value.get_package_info.return_value = None
            resolve_dependencies_task.run(self.project.id)
        self.assertTrue(Package.objects.filter(pk=orphan.pk).exists())

    def test_dependency_resolution_skips_nonmatching_python_version_marker(self):
        self.project.rhel_version = '10'
        self.project.python_version = 'default'
        self.project.save(update_fields=['rhel_version', 'python_version'])
        package = Package.objects.create(project=self.project, name='typing-inspect', version='0.9.0')
        typing = Package.objects.create(project=self.project, name='typing', version='3.10.0.0')
        from backend.apps.packages.models import PackageDependency
        PackageDependency.objects.create(
            package=package, depends_on=typing, dependency_type='runtime',
            version_constraint='typing>=3.7.4; python_version < "3.5"',
        )
        info = SimpleNamespace(
            runtime_dependencies=['typing>=3.7.4; python_version < "3.5"'],
            requires_dist=['typing>=3.7.4; python_version < "3.5"'],
        )
        with patch('backend.core.pypi_client.PyPIClient') as client, \
             patch('backend.apps.projects.tasks.send_project_update'), \
             patch('backend.apps.projects.tasks.scan_unused_dependencies_task.delay'), \
             patch('backend.apps.projects.tasks.refresh_distribution_availability_task.delay'):
            client.return_value.get_package_info.side_effect = lambda name, *args: info if name == 'typing-inspect' else None
            client.return_value._parse_package_name.return_value = 'typing'
            resolve_dependencies_task.run(self.project.id)
        self.assertFalse(package.dependencies.filter(depends_on=typing).exists())
        self.assertTrue(Package.objects.filter(pk=typing.pk).exists())
