import shutil
import tempfile
from pathlib import Path

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from backend.apps.projects.models import Project
from backend.apps.releases.models import Release
from backend.apps.repositories.models import Repository


class RepositoryOverviewTests(TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix='reqpm-repositories-test-'))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        override = override_settings(REQPM={
            **settings.REQPM, 'BUILD_DIR': str(self.root),
            'PROJECT_REPOSITORY_DIR': '', 'RELEASE_REPOSITORY_DIR': '',
        })
        override.enable()
        self.addCleanup(override.disable)
        users = get_user_model().objects
        self.owner = users.create_user(username='repo-owner', email='owner@example.com')
        self.project = Project.objects.create(
            name='deps', owner=self.owner, git_url='https://example.com/deps.git', rhel_version='9',
            build_repositories='extra|https://example.com/extra/|https://example.com/extra.key\n',
        )
        self.release = Release.objects.create(
            name='demoapp', project=self.project, owner=self.owner,
            git_url='https://example.com/demoapp.git', version='1.0.0', public_repo=True,
        )
        self.client = APIClient()
        self.client.force_authenticate(self.owner)

    def _rpms(self, directory, *names):
        directory.mkdir(parents=True)
        for name in names:
            (directory / name).write_bytes(b'rpm')

    def test_overview_lists_what_is_stored_for_the_users_projects(self):
        packages = self.root / 'projects' / str(self.project.id) / 'el9'
        self._rpms(packages, 'python3-six-1.0-1.el9.noarch.rpm', 'python3-six-1.0-2.el9.noarch.rpm',
                   'python3-attrs-23.1-1.el9.noarch.rpm', 'python3-attrs-23.1-1.el9.src.rpm')
        repository = self.root / 'releases' / str(self.release.id) / 'repo'
        self._rpms(repository / '1.0.0' / 'el9' / 'Packages', 'demoapp-1.0.0-1.el9.noarch.rpm')
        self._rpms(repository / '0.9.0' / 'el9' / 'Packages', 'demoapp-0.9.0-1.el9.noarch.rpm')
        # Left behind while a repository is replaced.
        self._rpms(repository / '1.0.0' / '.el9.old' / 'Packages', 'demoapp-1.0.0-0.el9.noarch.rpm')
        (repository / 'latest').symlink_to('1.0.0', target_is_directory=True)

        project, = self.client.get('/api/repositories/overview/').data['projects']
        stored, = project['package_repositories']
        self.assertEqual((stored['target'], stored['package_count'], stored['rpm_count'], stored['size']),
                         ('el9', 2, 3, 9))
        release, = project['releases']
        self.assertTrue(release['public'])
        self.assertEqual(release['latest_url'], f'http://testserver/api/releases/{self.release.id}/repo/latest/el9/')
        self.assertEqual({(item['version'], item['latest'], item['rpm_count']) for item in release['repositories']},
                         {('1.0.0', True, 1), ('0.9.0', False, 1)})
        self.assertIn(f'/api/releases/{self.release.id}/repo/0.9.0/el9/',
                      [item['url'][len('http://testserver'):] for item in release['repositories']])
        self.assertEqual(project['builds_against']['external'],
                         [{'name': 'extra', 'url': 'https://example.com/extra/'}])

        other = APIClient()
        other.force_authenticate(get_user_model().objects.create_user(username='other', email='other@example.com'))
        self.assertEqual(other.get('/api/repositories/overview/').data, {'projects': []})

    def test_registered_repositories_can_be_read(self):
        repository = Repository.objects.create(
            project=self.project, name='release-demoapp', rhel_version='9',
            repo_path='/srv/repo', baseurl='file:///srv/repo', package_count=3,
        )
        repository.packages.create(name='demoapp', version='1.0.0', release='1.el9', arch='noarch',
                                   file_path='/srv/repo/demoapp.rpm', file_size=3, checksum='abc')
        repository.metadata.create(metadata_type='repomd', file_path='/srv/repo/repodata/repomd.xml', checksum='def')

        listed, = self.client.get('/api/repositories/?ordering=-created_at').data['results']
        self.assertEqual((listed['name'], listed['package_count']), ('release-demoapp', 3))
        detail = self.client.get(f'/api/repositories/{repository.id}/').data
        self.assertEqual([item['name'] for item in detail['packages']], ['demoapp'])
        self.assertEqual(self.client.get(f'/api/repositories/{repository.id}/packages/').status_code, 200)
        self.assertEqual(self.client.get(f'/api/repositories/{repository.id}/metadata/').status_code, 200)
        self.assertEqual(self.client.get('/api/repository-packages/').status_code, 200)
