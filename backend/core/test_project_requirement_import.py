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
from backend.apps.projects.tasks import analyze_requirements_task, clone_project_task, resolve_dependencies_task
from backend.core.git_sources import GitSource, GitSourceError


class ProjectRequirementImportTests(TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        override = self.settings(REQPM={
            **settings.REQPM, 'BUILD_DIR': str(self.root), 'GIT_CACHE_DIR': str(self.root / 'git-cache'),
        })
        override.enable()
        self.addCleanup(override.disable)
        owner = get_user_model().objects.create_user(
            username='git-import', email='git-import@example.com',
        )
        self.project = Project.objects.create(
            name='git-import', owner=owner, git_url='https://example.com/project.git',
            status='ready', requirements_files=['requirements.txt'], git_commit='a' * 40,
        )
        from backend.core.git_manager import project_cache_name
        (self.root / 'git-cache' / project_cache_name(self.project.pk, self.project.git_url)).mkdir(parents=True)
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

    def test_auto_sync_preserves_skipped_requirements_when_upstream_changes(self):
        self.project.source_update_skipped = ['demo', 'new-package']
        self.project.save(update_fields=['source_update_skipped'])
        package = Package.objects.create(
            project=self.project, name='demo', version='1', is_direct_dependency=True,
            direct_requirements=['demo==1'],
        )
        with patch('backend.apps.projects.tasks.GitManager') as manager, \
             patch('backend.core.git_sources.prepare_git_source') as prepare, \
             patch('backend.apps.packages.tasks.generate_all_spec_files_task.delay') as generate, \
             patch('backend.apps.packages.tasks.refresh_missing_packages_state_task.delay'), \
             patch('backend.apps.projects.tasks.resolve_dependencies_task.delay') as resolve:
            manager.return_value.read_file.return_value = (
                'demo @ git+https://example.com/demo.git@changed\n'
                'new_package>=3\n'
                'other>=1\n'
            )
            analyze_requirements_task.run(self.project.id, sync=True)
        package.refresh_from_db()
        self.assertEqual(package.version, '1')
        self.assertEqual(package.direct_requirements, ['demo==1'])
        self.assertFalse(package.git_requirement)
        self.assertFalse(Package.objects.filter(project=self.project, name='new-package').exists())
        self.assertTrue(Package.objects.filter(project=self.project, name='other').exists())
        prepare.assert_not_called()
        generate.assert_called_once_with(
            self.project.pk, only_missing=True, respect_source_skips=True,
        )
        resolve.assert_called_once_with(self.project.pk)

    def test_skipped_names_are_not_regenerated_by_an_import(self):
        from backend.apps.packages.tasks import generate_all_spec_files_task
        skipped = Package.objects.create(project=self.project, name='My_Package', version='1')
        other = Package.objects.create(project=self.project, name='other', version='1')
        with patch('backend.apps.packages.tasks.generate_spec_file_task.delay') as generate:
            generate_all_spec_files_task.run(self.project.pk, exclude_names=['my-package'])
        generate.assert_called_once_with(other.pk, force=True, auto_fetch=False)
        self.assertNotEqual(skipped.pk, other.pk)

    def test_queued_import_spec_generation_uses_current_skipped_decisions(self):
        from backend.apps.packages.tasks import generate_all_spec_files_task
        Package.objects.create(project=self.project, name='demo', version='1')
        other = Package.objects.create(project=self.project, name='other', version='1')
        self.project.source_update_skipped = ['Demo']
        self.project.save(update_fields=['source_update_skipped'])
        with patch('backend.apps.packages.tasks.generate_spec_file_task.delay') as generate:
            generate_all_spec_files_task.run(self.project.pk, respect_source_skips=True)
        generate.assert_called_once_with(other.pk, force=True, auto_fetch=False, respect_source_skips=True)

    def test_queued_automatic_extras_sync_skips_deferred_packages(self):
        from backend.apps.packages.tasks import sync_package_extras_task
        self.project.source_update_skipped = ['demo']
        self.project.save(update_fields=['source_update_skipped'])
        demo = Package.objects.create(project=self.project, name='demo', version='1')
        with patch('requests.get') as fetch:
            sync_package_extras_task.run(demo.pk, respect_source_skips=True)
        fetch.assert_not_called()

    def test_inflight_automatic_extras_sync_respects_new_skip(self):
        from backend.apps.packages.tasks import sync_package_extras_task
        demo = Package.objects.create(project=self.project, name='demo', version='1')
        extra = PackageExtra.objects.create(package=demo, name='old', dependencies='old-dependency')
        response = SimpleNamespace(
            raise_for_status=lambda: None,
            json=lambda: {'info': {'provides_extra': ['new'], 'requires_dist': []}},
        )

        def fetch(*args, **kwargs):
            Project.objects.filter(pk=self.project.pk).update(source_update_skipped=['demo'])
            return response

        with patch('requests.get', side_effect=fetch), \
             patch('backend.apps.packages.tasks.generate_spec_file_task.delay') as generate:
            sync_package_extras_task.run(demo.pk, respect_source_skips=True)
        self.assertEqual(list(demo.extras.values_list('name', flat=True)), ['old'])
        extra.refresh_from_db()
        self.assertEqual(extra.dependencies, 'old-dependency')
        generate.assert_not_called()

    def test_explicit_extras_sync_remains_available_for_skipped_packages(self):
        from backend.apps.packages.tasks import sync_package_extras_task
        self.project.source_update_skipped = ['demo']
        self.project.save(update_fields=['source_update_skipped'])
        demo = Package.objects.create(project=self.project, name='demo', version='1')
        extra = PackageExtra.objects.create(package=demo, name='feature', dependencies='old')
        response = SimpleNamespace(
            raise_for_status=lambda: None,
            json=lambda: {'info': {
                'provides_extra': ['feature'],
                'requires_dist': ['new>=2; extra == "feature"'],
            }},
        )
        with patch('requests.get', return_value=response):
            sync_package_extras_task.run(demo.pk)
        extra.refresh_from_db()
        self.assertEqual(extra.dependencies, 'new>=2')

    def test_all_requirements_skipped_still_completes_and_can_be_imported_after_clear(self):
        self.project.source_update_skipped = ['demo']
        self.project.save(update_fields=['source_update_skipped'])
        package = Package.objects.create(
            project=self.project, name='demo', version='1', is_direct_dependency=True,
            direct_requirements=['demo==1'],
        )
        with patch('backend.apps.projects.tasks.GitManager') as manager, \
             patch('backend.apps.packages.tasks.generate_all_spec_files_task.delay'), \
             patch('backend.apps.projects.tasks.resolve_dependencies_task.delay'):
            manager.return_value.read_file.return_value = 'demo>=2\n'
            analyze_requirements_task.run(self.project.id, sync=True)
            self.project.refresh_from_db()
            package.refresh_from_db()
            self.assertEqual(self.project.status, 'ready')
            self.assertEqual(package.direct_requirements, ['demo==1'])

            self.project.source_update_skipped = []
            self.project.save(update_fields=['source_update_skipped'])
            analyze_requirements_task.run(self.project.id, sync=True)
        package.refresh_from_db()
        self.assertEqual(package.direct_requirements, ['demo>=2'])

    def test_analysis_does_not_overwrite_newer_skipped_decisions(self):
        def read_file(*args, **kwargs):
            Project.objects.filter(pk=self.project.pk).update(source_update_skipped=['other'])
            return 'demo>=1\n'

        with patch('backend.apps.projects.tasks.GitManager') as manager, \
             patch('backend.apps.packages.tasks.generate_all_spec_files_task.delay'), \
             patch('backend.apps.packages.tasks.refresh_missing_packages_state_task.delay'), \
             patch('backend.apps.projects.tasks.resolve_dependencies_task.delay'):
            manager.return_value.read_file.side_effect = read_file
            analyze_requirements_task.run(self.project.id, sync=True)
        self.project.refresh_from_db()
        self.assertEqual(self.project.source_update_skipped, ['other'])

    def test_clone_does_not_overwrite_newer_skipped_decisions(self):
        def clone(**kwargs):
            Project.objects.filter(pk=self.project.pk).update(source_update_skipped=['demo'])
            return True, '/tmp/example-repo', ''

        with patch('backend.apps.projects.tasks.GitManager') as manager, \
             patch('backend.apps.projects.tasks.analyze_requirements_task.delay'):
            manager.return_value.clone_or_update.side_effect = clone
            manager.return_value.get_commit_hash.return_value = 'a' * 40
            manager.return_value.get_branches_and_tags.return_value = ([], [])
            clone_project_task.run(self.project.id, sync=True)
        self.project.refresh_from_db()
        self.assertEqual(self.project.source_update_skipped, ['demo'])

    def test_clone_does_not_interrupt_project_analysis(self):
        self.project.status = 'analyzing'
        self.project.save(update_fields=['status'])
        with patch('backend.apps.projects.tasks.GitManager') as manager:
            clone_project_task.run(self.project.id, sync=True)
        manager.assert_not_called()
        self.project.refresh_from_db()
        self.assertEqual(self.project.status, 'analyzing')

    def test_stuck_clone_can_still_be_resumed(self):
        from datetime import timedelta
        from django.utils import timezone

        Project.objects.filter(pk=self.project.pk).update(
            status='cloning', updated_at=timezone.now() - timedelta(minutes=31),
        )
        with patch('backend.apps.projects.tasks.GitManager') as manager, \
             patch('backend.apps.projects.tasks.analyze_requirements_task.delay'):
            manager.return_value.clone_or_update.return_value = (True, '/tmp/example-repo', '')
            manager.return_value.get_commit_hash.return_value = 'a' * 40
            manager.return_value.get_branches_and_tags.return_value = ([], [])
            clone_project_task.run(self.project.id, resume_stuck=True)
        self.project.refresh_from_db()
        self.assertEqual(self.project.status, 'ready')
        manager.return_value.clone_or_update.assert_called_once()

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

    def test_dependency_resolution_preserves_skipped_package_version(self):
        self.project.source_update_skipped = ['demo']
        self.project.save(update_fields=['source_update_skipped'])
        consumer = Package.objects.create(project=self.project, name='consumer', version='1')
        demo = Package.objects.create(project=self.project, name='demo', version='')
        info = SimpleNamespace(runtime_dependencies=['demo>=2'], requires_dist=['demo>=2'])
        demo_info = SimpleNamespace(version='3', runtime_dependencies=[], requires_dist=[])
        with patch('backend.core.pypi_client.PyPIClient') as client, \
             patch('backend.apps.projects.tasks.send_project_update'), \
             patch('backend.apps.projects.tasks.scan_unused_dependencies_task.delay'), \
             patch('backend.apps.projects.tasks.refresh_distribution_availability_task.delay'):
            client.return_value.get_package_info.side_effect = (
                lambda name, *args: info if name == 'consumer' else demo_info
            )
            client.return_value._parse_package_name.return_value = 'demo'
            resolve_dependencies_task.run(self.project.id)
        demo.refresh_from_db()
        self.assertEqual(demo.version, '')
        self.assertFalse(demo.python_name)
        self.assertTrue(consumer.dependencies.filter(depends_on=demo).exists())

    def test_dependency_resolution_keeps_skipped_package_runtime_links(self):
        from backend.apps.packages.models import PackageDependency

        self.project.source_update_skipped = ['demo']
        self.project.save(update_fields=['source_update_skipped'])
        demo = Package.objects.create(project=self.project, name='demo', version='1', build_order=7)
        old = Package.objects.create(project=self.project, name='old', version='1')
        PackageDependency.objects.create(package=demo, depends_on=old, version_constraint='old>=1')
        with patch('backend.core.pypi_client.PyPIClient') as client, \
             patch('backend.apps.projects.tasks.send_project_update'), \
             patch('backend.apps.projects.tasks.scan_unused_dependencies_task.delay'), \
             patch('backend.apps.projects.tasks.refresh_distribution_availability_task.delay'):
            client.return_value.get_package_info.return_value = None
            resolve_dependencies_task.run(self.project.pk)
        demo.refresh_from_db()
        self.assertEqual(demo.build_order, 7)
        self.assertEqual(demo.dependencies.get().version_constraint, 'old>=1')
        self.assertNotIn('demo', [call.args[0] for call in client.return_value.get_package_info.call_args_list])

    def test_dependency_resolution_does_not_create_a_skipped_new_package(self):
        self.project.source_update_skipped = ['demo']
        self.project.save(update_fields=['source_update_skipped'])
        Package.objects.create(project=self.project, name='consumer', version='1')
        info = SimpleNamespace(runtime_dependencies=['demo>=2'], requires_dist=['demo>=2'])
        with patch('backend.core.pypi_client.PyPIClient') as client, \
             patch.object(resolve_dependencies_task, 'retry', side_effect=ValueError('retry required')), \
             patch('backend.apps.projects.tasks.send_project_update'):
            client.return_value.get_package_info.side_effect = (
                lambda name, *args: info if name == 'consumer' else SimpleNamespace(version='2')
            )
            client.return_value._parse_package_name.return_value = 'demo'
            with self.assertRaisesRegex(ValueError, 'retry required'):
                resolve_dependencies_task.run(self.project.pk)
        self.assertFalse(Package.objects.filter(project=self.project, name='demo').exists())

    def test_dependency_resolution_rechecks_skips_after_metadata_fetch(self):
        from backend.apps.packages.models import PackageDependency

        demo = Package.objects.create(project=self.project, name='demo', version='1')
        old = Package.objects.create(project=self.project, name='old', version='1')
        PackageDependency.objects.create(package=demo, depends_on=old, version_constraint='old>=1')

        def metadata(name, *args):
            Project.objects.filter(pk=self.project.pk).update(source_update_skipped=['demo'])
            return SimpleNamespace(runtime_dependencies=[], requires_dist=[])

        with patch('backend.core.pypi_client.PyPIClient') as client, \
             patch.object(resolve_dependencies_task, 'retry', side_effect=ValueError('retry required')), \
             patch('backend.apps.projects.tasks.send_project_update'):
            client.return_value.get_package_info.side_effect = metadata
            with self.assertRaisesRegex(ValueError, 'retry required'):
                resolve_dependencies_task.run(self.project.pk)
        self.assertEqual(demo.dependencies.get().version_constraint, 'old>=1')

    def test_recursive_dependency_resolution_discovers_multiple_levels(self):
        from packaging.requirements import Requirement

        Package.objects.create(project=self.project, name='root', version='1', is_direct_dependency=True)
        metadata = {
            'root': SimpleNamespace(version='1.0', runtime_dependencies=['middle>=1'], requires_dist=['middle>=1']),
            'middle': SimpleNamespace(version='1', runtime_dependencies=['leaf>=1'], requires_dist=['leaf>=1']),
            'leaf': SimpleNamespace(version='1', runtime_dependencies=[], requires_dist=[]),
        }
        with patch('backend.core.pypi_client.PyPIClient') as client, \
             patch('backend.apps.projects.tasks.resolve_dependencies_task.delay') as resolve, \
             patch('backend.apps.packages.tasks.generate_spec_file_task.delay') as generate, \
             patch('backend.apps.packages.tasks.refresh_missing_packages_state_task.delay'), \
             patch('backend.apps.projects.tasks.scan_unused_dependencies_task.delay') as scan, \
             patch('backend.apps.projects.tasks.refresh_distribution_availability_task.delay') as refresh, \
             patch('backend.apps.projects.tasks.send_project_update'):
            client.return_value.get_package_info.side_effect = lambda name, *args: metadata[name]
            client.return_value.get_all_versions.return_value = ['1']
            client.return_value._parse_package_name.side_effect = lambda raw: Requirement(raw).name
            for expected_new in ('middle', 'leaf'):
                with self.captureOnCommitCallbacks(execute=True):
                    resolve_dependencies_task.run(self.project.pk, recursive=True)
                self.assertTrue(Package.objects.filter(project=self.project, name=expected_new).exists())
            self.assertEqual(resolve.call_count, 2)
            scan.assert_not_called()
            refresh.assert_not_called()
            with self.captureOnCommitCallbacks(execute=True):
                resolve_dependencies_task.run(self.project.pk, recursive=True)
            self.assertEqual(resolve.call_count, 2)
            self.assertEqual(generate.call_count, 2)
            scan.assert_called_once_with(self.project.pk)
            refresh.assert_called_once_with(self.project.pk)
        root = Package.objects.get(project=self.project, name='root')
        middle = root.dependencies.get().depends_on
        self.assertEqual(middle.name, 'middle')
        leaf = middle.dependencies.get().depends_on
        self.assertEqual(leaf.name, 'leaf')
        root.refresh_from_db()
        middle.refresh_from_db()
        leaf.refresh_from_db()
        self.assertLess(leaf.build_order, middle.build_order)
        self.assertLess(middle.build_order, root.build_order)

    def test_build_order_counts_unique_dependencies_before_consumers(self):
        from backend.core.requirements_parser import DependencyResolver

        levels = DependencyResolver().calculate_build_order({
            'root': ['middle', 'middle'], 'middle': ['leaf', 'outside'], 'leaf': [], 'independent': [],
        })
        self.assertEqual([set(level) for level in levels], [
            {'leaf', 'independent'}, {'middle'}, {'root'},
        ])

    def test_recursive_dependency_resolution_chooses_version_satisfying_all_new_constraints(self):
        from packaging.requirements import Requirement

        Package.objects.create(project=self.project, name='root', version='1')
        Package.objects.create(project=self.project, name='other', version='1')
        metadata = {
            'root': SimpleNamespace(version='1', runtime_dependencies=['middle>=1,<3'], requires_dist=[]),
            'other': SimpleNamespace(version='1', runtime_dependencies=['middle<=2'], requires_dist=[]),
            'middle': SimpleNamespace(version='3', runtime_dependencies=[], requires_dist=[]),
        }
        with patch('backend.core.pypi_client.PyPIClient') as client, \
             patch('backend.apps.projects.tasks.resolve_dependencies_task.delay'), \
             patch('backend.apps.packages.tasks.generate_spec_file_task.delay'), \
             patch('backend.apps.packages.tasks.refresh_missing_packages_state_task.delay'), \
             patch('backend.apps.projects.tasks.send_project_update'):
            client.return_value.get_package_info.side_effect = lambda name, *args: metadata[name]
            client.return_value.get_all_versions.return_value = ['1', '2', '3']
            client.return_value._parse_package_name.side_effect = lambda raw: Requirement(raw).name
            with self.captureOnCommitCallbacks(execute=True):
                resolve_dependencies_task.run(self.project.pk, recursive=True)
        middle = Package.objects.get(project=self.project, name='middle')
        self.assertEqual(middle.version, '2')
        self.assertEqual(middle.dependents.count(), 2)

    def test_recursive_dependency_resolution_reuses_existing_python_name(self):
        from packaging.requirements import Requirement

        root = Package.objects.create(project=self.project, name='root', version='1')
        dependency = Package.objects.create(project=self.project, name='rpm-name', python_name='python-name', version='1')
        metadata = {
            'root': SimpleNamespace(version='1', runtime_dependencies=['python-name>=1'], requires_dist=[]),
            'python-name': SimpleNamespace(version='1', runtime_dependencies=[], requires_dist=[]),
        }
        with patch('backend.core.pypi_client.PyPIClient') as client, \
             patch('backend.apps.projects.tasks.scan_unused_dependencies_task.delay'), \
             patch('backend.apps.projects.tasks.refresh_distribution_availability_task.delay'), \
             patch('backend.apps.projects.tasks.send_project_update'):
            client.return_value.get_package_info.side_effect = lambda name, *args: metadata[name]
            client.return_value._parse_package_name.side_effect = lambda raw: Requirement(raw).name
            with self.captureOnCommitCallbacks(execute=True):
                resolve_dependencies_task.run(self.project.pk, recursive=True)
        self.assertEqual(root.dependencies.get().depends_on, dependency)
        self.assertFalse(Package.objects.filter(project=self.project, name='python-name').exists())

    def test_reviewed_resolution_returns_new_packages_without_scheduling(self):
        from packaging.requirements import Requirement
        from backend.apps.projects.source_update import source_review_fingerprint

        root = Package.objects.create(project=self.project, name='root', version='1')
        metadata = {
            'root': SimpleNamespace(version='1', runtime_dependencies=['child>=1'], requires_dist=[]),
            'child': SimpleNamespace(version='1', runtime_dependencies=[], requires_dist=[]),
        }
        with patch('backend.core.pypi_client.PyPIClient') as client, \
             patch('backend.apps.projects.tasks.resolve_dependencies_task.delay') as resolve, \
             patch('backend.apps.packages.tasks.generate_spec_file_task.delay') as generate, \
             patch('backend.apps.projects.tasks.scan_unused_dependencies_task.delay') as scan, \
             patch('backend.apps.projects.tasks.refresh_distribution_availability_task.delay') as refresh:
            client.return_value.get_package_info.side_effect = lambda name, *args: metadata[name]
            client.return_value.get_all_versions.return_value = ['1']
            client.return_value._parse_package_name.side_effect = lambda raw: Requirement(raw).name
            result = resolve_dependencies_task.run(
                self.project.pk, recursive=True, schedule_followups=False,
                expected_fingerprint=source_review_fingerprint(self.project),
            )
        child = root.dependencies.get().depends_on
        self.assertEqual(result['new_package_ids'], [child.pk])
        self.assertEqual(result['fingerprint'], source_review_fingerprint(self.project))
        resolve.assert_not_called()
        generate.assert_not_called()
        scan.assert_not_called()
        refresh.assert_not_called()

    def test_reviewed_resolution_rejects_concurrent_changes_before_mutating_links(self):
        from backend.apps.packages.models import PackageDependency
        from backend.apps.projects.source_update import source_review_fingerprint

        root = Package.objects.create(project=self.project, name='root', version='1')
        old = Package.objects.create(project=self.project, name='old', version='1')
        PackageDependency.objects.create(package=root, depends_on=old, version_constraint='old>=1')
        fingerprint = source_review_fingerprint(self.project)

        def metadata(name, *args):
            Package.objects.filter(pk=root.pk).update(version='2')
            return SimpleNamespace(version='1', runtime_dependencies=[], requires_dist=[])

        with patch('backend.core.pypi_client.PyPIClient') as client:
            client.return_value.get_package_info.side_effect = metadata
            with self.assertRaisesRegex(ValueError, 'project changed during reviewed dependency resolution'):
                resolve_dependencies_task.run(
                    self.project.pk, recursive=True, schedule_followups=False, expected_fingerprint=fingerprint,
                )
        self.assertEqual(root.dependencies.get().version_constraint, 'old>=1')

    def test_recursive_dependency_resolution_surfaces_missing_metadata(self):
        Package.objects.create(project=self.project, name='root', version='1', is_direct_dependency=True)
        with patch('backend.core.pypi_client.PyPIClient') as client, \
             patch.object(resolve_dependencies_task, 'retry', side_effect=ValueError('retry required')), \
             patch('backend.apps.projects.tasks.send_project_update'):
            client.return_value.get_package_info.return_value = None
            with self.assertRaisesRegex(ValueError, 'retry required'):
                resolve_dependencies_task.run(self.project.pk, recursive=True)
        self.assertEqual(Package.objects.filter(project=self.project).count(), 1)

    def test_recursive_dependency_resolution_reports_conflicting_skipped_version(self):
        from packaging.requirements import Requirement

        self.project.source_update_skipped = ['dependency']
        self.project.save(update_fields=['source_update_skipped'])
        Package.objects.create(project=self.project, name='root', version='1')
        dependency = Package.objects.create(project=self.project, name='dependency', version='1')
        info = SimpleNamespace(version='1', runtime_dependencies=['dependency>=2'], requires_dist=[])
        with patch('backend.core.pypi_client.PyPIClient') as client, \
             patch.object(resolve_dependencies_task, 'retry', side_effect=ValueError('retry required')) as retry, \
             patch('backend.apps.projects.tasks.send_project_update'):
            client.return_value.get_package_info.return_value = info
            client.return_value._parse_package_name.side_effect = lambda raw: Requirement(raw).name
            with self.assertRaisesRegex(ValueError, 'retry required'):
                resolve_dependencies_task.run(self.project.pk, recursive=True)
        self.assertIn('incompatible with dependency 1', str(retry.call_args.kwargs['exc']))
        dependency.refresh_from_db()
        self.assertEqual(dependency.version, '1')
        self.assertFalse(dependency.dependents.exists())

    def test_recursive_dependency_resolution_rejects_unsatisfiable_new_constraints(self):
        from packaging.requirements import Requirement

        Package.objects.create(project=self.project, name='root', version='1')
        Package.objects.create(project=self.project, name='other', version='1')
        metadata = {
            'root': SimpleNamespace(version='1', runtime_dependencies=['middle>=3'], requires_dist=[]),
            'other': SimpleNamespace(version='1', runtime_dependencies=['middle<2'], requires_dist=[]),
            'middle': SimpleNamespace(version='3', runtime_dependencies=[], requires_dist=[]),
        }
        with patch('backend.core.pypi_client.PyPIClient') as client, \
             patch.object(resolve_dependencies_task, 'retry', side_effect=ValueError('retry required')) as retry, \
             patch('backend.apps.projects.tasks.send_project_update'):
            client.return_value.get_package_info.side_effect = lambda name, *args: metadata[name]
            client.return_value.get_all_versions.return_value = ['1', '2', '3']
            client.return_value._parse_package_name.side_effect = lambda raw: Requirement(raw).name
            with self.assertRaisesRegex(ValueError, 'retry required'):
                resolve_dependencies_task.run(self.project.pk, recursive=True)
        self.assertIn('No available version of middle', str(retry.call_args.kwargs['exc']))
        self.assertFalse(Package.objects.filter(project=self.project, name='middle').exists())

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
