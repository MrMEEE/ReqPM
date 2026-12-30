import tarfile
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase

from backend.apps.packages.tasks import (
    _AI_FIXER_NAME,
    _MAX_APPLICATIONS_PER_FIXER,
    _detect_and_fix_unpackaged_files,
    _detect_and_fix_wrong_module_glob,
    _run_autofix_round,
    _spec_fingerprint,
)
from backend.apps.packages.models import Package, SpecFileRevision
from backend.apps.projects.models import Project
from backend.core.spec_generator import get_source_top_level_modules


class _FakeRevisionStore:
    """Minimal stand-in for SpecFileRevision used by _run_autofix_round."""

    def __init__(self, contents):
        self.revisions = []
        for content in contents:
            self.add(content)
        self.objects = self

    def add(self, content):
        rev = SimpleNamespace(id=len(self.revisions) + 1, content=content)
        rev.ai_attempts = SimpleNamespace(filter=lambda **kwargs: SimpleNamespace(update=lambda **fields: None))
        rev.delete = lambda r=rev: self.revisions.remove(r)
        self.revisions.append(rev)
        return rev

    def filter(self, **kwargs):
        return self

    def order_by(self, *args):
        return self

    def first(self):
        return self.revisions[-1] if self.revisions else None


class AutofixRepeatGuardTests(SimpleTestCase):
    def _state(self, *contents):
        return {
            'tried_specs': {_spec_fingerprint(c) for c in contents},
            'fixer_counts': {},
            'exhausted': set(),
        }

    def _run(self, store, fixers, state):
        package = SimpleNamespace(id=1, name='pkg')
        with patch('backend.apps.packages.models.SpecFileRevision', store), \
                patch('backend.apps.packages.tasks.log_package'):
            return _run_autofix_round(package, fixers, state)

    def test_fixer_recreating_tried_spec_is_discarded_and_next_fixer_runs(self):
        store = _FakeRevisionStore(['glob A', 'glob B'])
        state = self._state('glob A', 'glob B')
        ai_calls = []

        fixers = [
            ('wrong_module_glob', lambda: bool(store.add('glob A'))),
            (_AI_FIXER_NAME, lambda: ai_calls.append(1) or bool(store.add('ai spec'))),
        ]
        applied = self._run(store, fixers, state)

        self.assertEqual(applied, _AI_FIXER_NAME)
        self.assertEqual(ai_calls, [1])
        self.assertEqual([r.content for r in store.revisions], ['glob A', 'glob B', 'ai spec'])
        self.assertIn('wrong_module_glob', state['exhausted'])

    def test_exhausted_fixer_is_not_called_again(self):
        store = _FakeRevisionStore(['base'])
        state = self._state('base')
        state['exhausted'].add('wrong_module_glob')
        calls = []
        fixers = [('wrong_module_glob', lambda: calls.append(1) or True)]

        self.assertIsNone(self._run(store, fixers, state))
        self.assertEqual(calls, [])

    def test_rule_fixer_is_capped_per_run(self):
        store = _FakeRevisionStore(['base'])
        state = self._state('base')
        counter = iter(range(100))
        fixers = [('unpackaged_files', lambda: bool(store.add(f'spec {next(counter)}')))]

        results = [self._run(store, fixers, state) for _ in range(_MAX_APPLICATIONS_PER_FIXER + 1)]

        self.assertEqual(results[:-1], ['unpackaged_files'] * _MAX_APPLICATIONS_PER_FIXER)
        self.assertIsNone(results[-1])

    def test_new_spec_is_accepted_and_remembered(self):
        store = _FakeRevisionStore(['base'])
        state = self._state('base')
        fixers = [('wrong_module_glob', lambda: bool(store.add('google glob')))]

        self.assertEqual(self._run(store, fixers, state), 'wrong_module_glob')
        self.assertIn(_spec_fingerprint('google glob'), state['tried_specs'])


class UnpackagedFileFixTests(TestCase):
    def setUp(self):
        user = get_user_model().objects.create_user(username='unpackaged-fix', email='unpackaged-fix@example.com')
        project = Project.objects.create(name='unpackaged-fix', owner=user)
        self.package = Package.objects.create(project=project, name='demo', version='1')

    def test_discarded_repeated_ai_spec_is_not_reported_as_applied(self):
        from backend.apps.packages.models import AIFixAttempt

        SpecFileRevision.objects.create(package=self.package, content='previously tried')
        current = SpecFileRevision.objects.create(package=self.package, content='current spec')
        state = {
            'tried_specs': {_spec_fingerprint('previously tried'), _spec_fingerprint('current spec')},
            'fixer_counts': {}, 'exhausted': set(),
        }
        attempt = AIFixAttempt.objects.create(package=self.package, status='running')

        def repeat():
            revision = SpecFileRevision.objects.create(package=self.package, content='previously tried')
            attempt.status = 'applied'
            attempt.revision = revision
            attempt.save()
            return True

        with patch('backend.apps.packages.tasks.log_package'):
            self.assertIsNone(_run_autofix_round(self.package, [(_AI_FIXER_NAME, repeat)], state))
        attempt.refresh_from_db()
        self.assertEqual(attempt.status, 'unchanged')
        self.assertIn('already tried', attempt.error_message)
        self.assertIsNone(attempt.revision_id)
        self.assertEqual(self.package.spec_revisions.order_by('-id').first(), current)

    def test_sitearch_paths_use_named_save_files_and_keep_other_entries(self):
        spec = '%install\n%pyproject_save_files demo\n\n%files -f %{pyproject_files}\n'
        SpecFileRevision.objects.create(package=self.package, content=spec)
        log = (
            'build.log - error: Installed (but unpackaged) file(s) found:\n'
            'build.log -   /usr/lib64/python3.12/site-packages/tests/test_demo.py\n'
            'build.log -   /usr/lib64/python3.12/site-packages/docs/__pycache__/file.cpython-312.\n'
            'build.log -   /usr/bin/demo\n'
            'build.log - RPM build errors:\n'
        )
        self.assertTrue(_detect_and_fix_unpackaged_files(self.package.pk, log))
        content = self.package.spec_revisions.order_by('-id').first().content
        self.assertIn('%pyproject_save_files demo tests', content)
        self.assertIn('%{_bindir}/demo', content)
        self.assertNotIn('cpython-312.', content)

    def test_auto_namespace_uses_correct_sitearch_macro(self):
        spec = '%install\n%pyproject_save_files +auto\n\n%files -f %{pyproject_files}\n'
        SpecFileRevision.objects.create(package=self.package, content=spec)
        log = (
            'Installed (but unpackaged) file(s) found:\n'
            '/usr/lib64/python3.12/site-packages/namespace/module/a.py\n'
            '/usr/lib/python3.12/site-packages/other/module/a.py\n'
        )
        self.assertTrue(_detect_and_fix_unpackaged_files(self.package.pk, log))
        content = self.package.spec_revisions.order_by('-id').first().content
        self.assertIn('%{python3_sitearch}/namespace/module/', content)
        self.assertIn('%{python3_sitelib}/other/module/', content)

    def test_incomplete_bytecode_path_alone_does_not_create_revision(self):
        SpecFileRevision.objects.create(
            package=self.package, content='%install\n%pyproject_save_files demo\n%files -f %{pyproject_files}\n',
        )
        log = ('Installed (but unpackaged) file(s) found:\n'
               '/usr/lib64/python3.12/site-packages/docs/__pycache__/file.cpython-312.\n')
        self.assertFalse(_detect_and_fix_unpackaged_files(self.package.pk, log))
        self.assertEqual(self.package.spec_revisions.count(), 1)

    def test_loose_wheel_data_uses_auto_instead_of_invalid_module_globs(self):
        SpecFileRevision.objects.create(
            package=self.package,
            content='%install\n%pyproject_save_files demo\n\n%files -f %{pyproject_files}\n',
        )
        log = (
            'Installed (but unpackaged) file(s) found:\n'
            '/usr/lib64/python3.12/site-packages/CHANGELOG.rst\n'
            '/usr/lib64/python3.12/site-packages/docs/example.py\n'
            '/usr/lib64/python3.12/site-packages/tests/test_demo.py\n'
            '/usr/bin/demo\n'
        )
        self.assertTrue(_detect_and_fix_unpackaged_files(self.package.pk, log))
        content = self.package.spec_revisions.order_by('-id').first().content
        self.assertIn('%pyproject_save_files demo +auto\n', content)
        self.assertNotIn('demo CHANGELOG.rst', content)
        self.assertIn('%{_bindir}/demo', content)

    def test_remove_multiple_failed_globs_without_discarding_valid_modules(self):
        SpecFileRevision.objects.create(
            package=self.package,
            content='%install\n%pyproject_save_files release _cffi_src demo +auto\n%files -f %{pyproject_files}\n',
        )
        log = 'ValueError: Globs did not match any module: _cffi_src, release\n'
        self.assertTrue(_detect_and_fix_wrong_module_glob(self.package.pk, log))
        content = self.package.spec_revisions.order_by('-id').first().content
        self.assertIn('%pyproject_save_files demo +auto\n', content)
        self.assertNotIn('_cffi_src', content)
        self.assertNotIn('release', content)


class SourceTopLevelModulesTests(SimpleTestCase):
    def _archive(self, temp_dir, files):
        path = Path(temp_dir) / 'pkg-1.0.tar.gz'
        with tarfile.open(path, 'w:gz') as archive:
            for name, data in files.items():
                info = tarfile.TarInfo(name)
                info.size = len(data)
                import io
                archive.addfile(info, io.BytesIO(data))
        return path

    def test_prefers_top_level_txt(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = self._archive(temp_dir, {
                'googleapis_common_protos-1.70.0/googleapis_common_protos.egg-info/top_level.txt': b'google\n',
                'googleapis_common_protos-1.70.0/google/api/__init__.py': b'',
                'googleapis_common_protos-1.70.0/setup.py': b'',
            })
            self.assertEqual(get_source_top_level_modules(path), ['google'])

    def test_falls_back_to_python_files(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = self._archive(temp_dir, {
                'pkg-1.0/src/realmod/__init__.py': b'',
                'pkg-1.0/tests/test_x.py': b'',
                'pkg-1.0/setup.py': b'',
                'pkg-1.0/single.py': b'',
            })
            self.assertEqual(get_source_top_level_modules(path), ['realmod', 'single'])

    def test_real_googleapis_common_protos_archive(self):
        archive = (Path(settings.BASE_DIR) / 'build_artifacts' / 'package_builds' / '3886'
                   / 'googleapis_common_protos-1.70.0.tar.gz')
        if not archive.exists():
            self.skipTest('package 3886 archive not available')
        self.assertEqual(get_source_top_level_modules(archive), ['google'])
