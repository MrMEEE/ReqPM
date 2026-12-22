import subprocess
import tarfile
import tempfile
from pathlib import Path
from unittest.mock import patch

from django.test import SimpleTestCase

from backend.core.git_sources import (
    GitSourceError, _git, parse_git_reference, prepare_git_source,
)


class GitSourceTests(SimpleTestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.repository = self.root / 'upstream'
        self.repository.mkdir()
        for args in (
            ['init', '-q', '-b', 'devel'],
            ['config', 'user.email', 'test@example.com'],
            ['config', 'user.name', 'Test'],
        ):
            subprocess.run(['git', *args], cwd=self.repository, check=True, capture_output=True)
        (self.repository / 'pyproject.toml').write_text('[project]\nname="demo"\nversion="1.0"\n')
        self.commit('initial')

    def commit(self, message):
        subprocess.run(['git', 'add', '.'], cwd=self.repository, check=True, capture_output=True)
        subprocess.run(['git', 'commit', '-qm', message], cwd=self.repository, check=True, capture_output=True)
        return subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=self.repository, text=True).strip()

    def clone_local(self, args, cwd=None, *, check=True):
        if args[0] == 'clone':
            return subprocess.run(
                ['git', '-c', 'protocol.file.allow=always', 'clone', '--quiet', '--no-checkout',
                 str(self.repository), args[-1]],
                cwd=cwd, check=check, text=True, capture_output=True,
            )
        return _git(args, cwd, check=check)

    def test_ref_default_branch_and_commit_addressed_archive(self):
        url = 'git+https://example.com/demo.git'
        with patch('backend.core.git_sources._git', side_effect=self.clone_local):
            first = prepare_git_source(url, 'demo', self.root / 'sources')
            self.assertEqual(first.metadata['version'], '1.0')
            with tarfile.open(first.archive_path) as archive:
                self.assertIn(f'{first.archive_root}/pyproject.toml', archive.getnames())
            (self.repository / 'pyproject.toml').write_text('[project]\nname="demo"\nversion="1.1"\n')
            expected = self.commit('new version')
            second = prepare_git_source(url + '@devel', 'demo', self.root / 'sources')
            self.assertEqual(second.commit, expected)
            self.assertNotEqual(first.commit, second.commit)
            self.assertEqual(second.metadata['version'], '1.1')

    def test_missing_ref_fails_instead_of_using_default(self):
        with patch('backend.core.git_sources._git', side_effect=self.clone_local):
            with self.assertRaisesRegex(GitSourceError, 'missing or ambiguous'):
                prepare_git_source('git+https://example.com/demo.git@missing', 'demo', self.root / 'sources')

    def test_explicit_commit_remains_pinned_after_branch_moves(self):
        first_commit = subprocess.check_output(
            ['git', 'rev-parse', 'HEAD'], cwd=self.repository, text=True,
        ).strip()
        (self.repository / 'pyproject.toml').write_text('[project]\nname="demo"\nversion="1.1"\n')
        self.commit('new version')
        with patch('backend.core.git_sources._git', side_effect=self.clone_local):
            source = prepare_git_source(
                f'git+https://example.com/demo.git@{first_commit}', 'demo', self.root / 'sources',
            )
        self.assertEqual(source.commit, first_commit)
        self.assertEqual(source.metadata['version'], '1.0')

    def test_subdirectory_archives_the_requested_tree(self):
        package = self.repository / 'python' / 'package'
        package.mkdir(parents=True)
        (package / 'pyproject.toml').write_text('[project]\nname="subdemo"\nversion="2.0"\n')
        self.commit('add subdirectory')
        with patch('backend.core.git_sources._git', side_effect=self.clone_local):
            source = prepare_git_source(
                'git+https://example.com/demo.git@devel#subdirectory=python/package',
                'subdemo', self.root / 'sources',
            )
        with tarfile.open(source.archive_path) as archive:
            self.assertIn(f'{source.archive_root}/pyproject.toml', archive.getnames())
        self.assertEqual(source.metadata['version'], '2.0')

    def test_subdirectory_and_invalid_fragments(self):
        reference = parse_git_reference(
            'git+https://example.com/group/demo.git@devel#subdirectory=python/pkg'
        )
        self.assertEqual(reference.ref, 'devel')
        self.assertEqual(reference.subdirectory, 'python/pkg')
        for url in (
            'git+https://example.com/demo.git#subdirectory=../outside',
            'git+https://user:password@example.com/demo.git',
            'git+https://example.com/demo.git#egg=demo',
        ):
            with self.subTest(url=url), self.assertRaises(GitSourceError):
                parse_git_reference(url)
