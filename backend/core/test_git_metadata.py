import subprocess
import tempfile
from pathlib import Path

from django.test import SimpleTestCase

from backend.core.git_metadata import GitMetadataError, read_git_metadata


class GitMetadataTests(SimpleTestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def test_reads_dynamic_dependency_files_and_normalizes_extras(self):
        (self.root / 'requirements').mkdir()
        (self.root / 'requirements' / 'base.txt').write_text('Django>=5,<6  # supported range\n')
        (self.root / 'requirements' / 'flags.txt').write_text('django-flags\n')
        (self.root / 'pyproject.toml').write_text('''
[project]
name = "demo"
version = "1.2"
dynamic = ["dependencies", "optional-dependencies"]
[tool.setuptools.dynamic]
dependencies = {file = ["requirements/base.txt"]}
optional-dependencies.feature_flags = {file = ["requirements/flags.txt"]}
''')
        metadata = read_git_metadata(self.root)
        self.assertEqual(metadata['dependencies'], ['Django>=5,<6'])
        self.assertEqual(metadata['extras'], {'feature-flags': ['django-flags']})

    def test_reads_setup_py_without_executing_it(self):
        (self.root / 'setup.py').write_text(
            'from setuptools import setup\n'
            'raise RuntimeError("must not execute")\n'
            'setup(name="demo", version="2038.12.31", install_requires=["requests>=2"])\n'
        )
        metadata = read_git_metadata(self.root)
        self.assertEqual(metadata['version'], '2038.12.31')
        self.assertEqual(metadata['dependencies'], ['requests>=2'])

    def test_scm_version_uses_checked_out_revision(self):
        (self.root / 'pyproject.toml').write_text('''
[project]
name = "demo"
dynamic = ["version"]
[tool.setuptools_scm]
''')
        for args in (
            ['init', '-q'],
            ['config', 'user.email', 'test@example.com'],
            ['config', 'user.name', 'Test'],
            ['add', 'pyproject.toml'],
            ['commit', '-qm', 'initial'],
            ['tag', 'v1.2.3'],
        ):
            subprocess.run(['git', *args], cwd=self.root, check=True, capture_output=True)
        self.assertEqual(read_git_metadata(self.root)['version'], '1.2.3')

    def test_rejects_dependency_files_outside_source(self):
        (self.root / 'pyproject.toml').write_text('''
[project]
name = "demo"
version = "1.0"
dynamic = ["dependencies"]
[tool.setuptools.dynamic]
dependencies = {file = ["../outside.txt"]}
''')
        with self.assertRaises(GitMetadataError):
            read_git_metadata(self.root)

    def test_rejects_dynamic_setup_expressions(self):
        (self.root / 'setup.py').write_text(
            'setup(name="demo", version=get_version())\n'
        )
        with self.assertRaises(GitMetadataError):
            read_git_metadata(self.root)
