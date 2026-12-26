from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import git
from django.test import SimpleTestCase
from git.exc import GitCommandError
from rest_framework.test import APIRequestFactory, force_authenticate
from types import SimpleNamespace

from backend.apps.projects.views import ProjectViewSet
from backend.core.git_manager import GitManager


class RequirementsDiscoveryTests(SimpleTestCase):
    def test_scans_selected_branch_without_modifying_shared_checkout(self):
        with TemporaryDirectory(prefix='.reqpm-test-') as directory:
            root = Path(directory)
            source = root / 'source'
            source.mkdir()
            repo = git.Repo.init(source, initial_branch='main')
            with repo.config_writer() as config:
                config.set_value('user', 'name', 'Test')
                config.set_value('user', 'email', 'test@example.invalid')
            (source / 'requirements.txt').write_text('main\n')
            repo.index.add(['requirements.txt'])
            repo.index.commit('main')
            repo.git.checkout('-b', 'other')
            (source / 'requirements.txt').unlink()
            (source / 'requirements').mkdir()
            (source / 'requirements' / 'base.txt').write_text('other\n')
            repo.index.remove(['requirements.txt'])
            repo.index.add(['requirements/base.txt'])
            repo.index.commit('other')

            manager = GitManager(str(root / 'cache'))
            files = manager.discover_requirements_files(source.as_uri(), 'other')
            self.assertEqual(files, ['requirements/base.txt'])
            self.assertEqual(list((root / 'cache').iterdir()), [])
            self.assertEqual(repo.active_branch.name, 'other')
            with self.assertRaises(GitCommandError):
                manager.discover_requirements_files(source.as_uri(), 'missing')

    def test_discovery_errors_are_not_reported_as_empty_results(self):
        request = APIRequestFactory().post(
            '/api/projects/fetch_requirements_files/',
            {'repository_url': 'https://example.invalid/repo.git', 'branch': 'missing'},
            format='json',
        )
        force_authenticate(request, user=SimpleNamespace(is_authenticated=True))
        with patch.object(GitManager, 'discover_requirements_files', side_effect=GitCommandError('git', 1)):
            response = ProjectViewSet.as_view({'post': 'fetch_requirements_files'})(request)
        self.assertEqual(response.status_code, 502)
        self.assertIn('branch', response.data['detail'])

    def test_prefers_primary_nested_requirements_file(self):
        request = APIRequestFactory().post(
            '/api/projects/fetch_requirements_files/',
            {'repository_url': 'https://example.invalid/repo.git', 'branch': 'devel'},
            format='json',
        )
        force_authenticate(request, user=SimpleNamespace(is_authenticated=True))
        with patch.object(GitManager, 'discover_requirements_files', return_value=[
            'awxkit/requirements.txt', 'requirements/requirements.txt',
        ]):
            response = ProjectViewSet.as_view({'post': 'fetch_requirements_files'})(request)
        self.assertEqual(response.data['default'], 'requirements/requirements.txt')
