import base64
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from backend.apps.core.models import Credential
from backend.apps.projects.models import Project
from backend.apps.releases.models import Release
from backend.core import git_auth

SSH_URL = 'git@github.com:org/private.git'


class CredentialTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.owner = User.objects.create_user(username='owner', email='owner@example.com', password='x')
        self.other = User.objects.create_user(username='other', email='other@example.com', password='x')
        self.client = APIClient()
        self.client.force_authenticate(self.owner)

    def create(self, **data):
        response = self.client.post('/api/credentials/', data, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        return Credential.objects.get(pk=response.data['id']), response.data

    def test_generated_ssh_key_is_encrypted_and_used_without_leaking(self):
        credential, data = self.create(name='deploy key', type='ssh')
        self.assertTrue(data['public_key'].startswith('ssh-ed25519 '))
        self.assertNotIn('secret', data)
        self.assertNotIn('PRIVATE KEY', credential.secret)
        with git_auth.git_auth_env(credential, SSH_URL) as env:
            command = env['GIT_SSH_COMMAND']
            self.assertIn('StrictHostKeyChecking=accept-new', command)
            key_file = command.split(' -i ')[1].split()[0]
            known_hosts = command.split('UserKnownHostsFile=')[1].split()[0]
            with open(key_file) as handle:
                self.assertIn('PRIVATE KEY', handle.read())
            with open(known_hosts, 'w') as handle:
                handle.write('github.com ssh-ed25519 AAAA\n')
        credential.refresh_from_db()
        self.assertEqual(credential.known_hosts, 'github.com ssh-ed25519 AAAA\n')

    def test_token_is_only_sent_to_its_host(self):
        credential, _ = self.create(name='pat', type='token', secret='s3cret', host='GitHub.com')
        with git_auth.git_auth_env(credential, 'https://github.com/org/private.git') as env:
            self.assertEqual(env['GIT_CONFIG_KEY_0'], 'http.https://github.com/.extraHeader')
            self.assertEqual(
                base64.b64decode(env['GIT_CONFIG_VALUE_0'].split()[-1]), b'x-access-token:s3cret')
        for url in ('https://evil.example/org/private.git', 'http://github.com/org/private.git',
                    'https://github.com.evil.example/x.git', SSH_URL):
            with self.assertRaises(ValueError):
                with git_auth.git_auth_env(credential, url):
                    pass

    def test_invalid_input_is_rejected(self):
        for data in ({'name': 'a', 'type': 'ssh', 'secret': 'nonsense'},
                     {'name': 'b', 'type': 'token', 'secret': 't'}):
            self.assertEqual(self.client.post('/api/credentials/', data, format='json').status_code, 400)

    def test_credentials_are_private(self):
        credential, _ = self.create(name='mine', type='ssh')
        self.client.force_authenticate(self.other)
        self.assertEqual(self.client.get('/api/credentials/').data, [])
        self.assertEqual(self.client.delete(f'/api/credentials/{credential.pk}/').status_code, 404)

    def test_collaborator_cannot_redirect_the_owners_key(self):
        credential, _ = self.create(name='mine', type='ssh')
        project = Project.objects.create(name='p', git_url='https://example.invalid/p.git', owner=self.owner)
        project.collaborators.create(user=self.other)
        release = Release.objects.create(
            name='app', project=project, owner=self.owner, git_url='https://example.invalid/app.git',
            version='1', spec_repo_url=SSH_URL, spec_repo_credential=credential)
        url = f'/api/releases/{release.pk}/'
        self.client.force_authenticate(self.other)
        response = self.client.patch(url, {'spec_repo_url': 'git@github.com:org/secret.git'}, format='json')
        self.assertEqual(response.status_code, 400, response.data)
        self.assertEqual(self.client.patch(url, {'description': 'ok'}, format='json').status_code, 200)

    def test_project_with_ssh_url_and_credential(self):
        credential, _ = self.create(name='mine', type='ssh')
        with patch('backend.apps.projects.tasks.clone_project_task.delay'):
            response = self.client.post('/api/projects/', {
                'name': 'ssh project', 'git_url': SSH_URL, 'git_credential': credential.pk,
            }, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(Project.objects.get(name='ssh project').access_credential(), credential)
