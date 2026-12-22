import io
import re
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import PropertyMock, patch

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase
from rest_framework.test import APIRequestFactory, force_authenticate

from backend.apps.packages.models import Package, SpecFileRevision
from backend.apps.packages.tasks import (
    _collapse_version_union,
    _detect_and_fix_missing_distinfo_glob,
    _detect_and_fix_poetry_union_requirement,
    _detect_and_fix_standard_rpath,
    _detect_and_fix_wrong_module_glob,
)
from backend.apps.packages.views import PackageViewSet
from backend.apps.packages.version_relax import (
    add_ignore_version_requirement, remove_ignore_version_requirement,
    add_distribution_version_override, remove_distribution_version_override,
    validate_distribution_version_override,
)
from backend.apps.projects.models import Project
from backend.core.spec_generator import source_declares_no_modules


class _Store:
    def __init__(self, content):
        self.revisions = [SimpleNamespace(content=content, commit_message='')]
        self.objects = self

    def filter(self, **kwargs):
        return self

    def order_by(self, *args):
        return self

    def first(self):
        return self.revisions[-1]

    def create(self, package, content, commit_message):
        self.revisions.append(SimpleNamespace(content=content, commit_message=commit_message))


def _run_fixer(fixer, spec, log, archives=()):
    store = _Store(spec)
    package = SimpleNamespace(id=1, name='pkg', python_name='pkg')
    with patch('backend.apps.packages.models.SpecFileRevision', store), \
            patch('backend.apps.packages.models.Package.objects.get', return_value=package), \
            patch('backend.apps.packages.tasks._find_package_source_archives', return_value=list(archives)), \
            patch('backend.apps.packages.tasks.log_package'):
        applied = fixer(1, log)
    return applied, store.revisions[-1].content


POETRY_LOG = (
    "ValueError: Requirement 'django (>=4.0,<5.0 || >=5.0,<6.0) ; python_version >= \"3.10\"' "
    "from hook generated metadata: Requires-Dist (django-guid) is invalid.\n"
    "error: Bad exit status from /var/tmp/rpm-tmp.x (%generate_buildrequires)\n"
)

PYPROJECT = '''[tool.poetry.dependencies]
python = "^3.8"
django = [
    { version = "^4.0", python = ">=3.8,<3.10" },
    { version = "^4.0 | ^5.0", python = ">=3.10" }
]
packaging = "*"

[tool.poetry.group.dev.dependencies]
other = "^1.0 || ^2.0"
'''

SPEC = '''Name: python3-pkg
Version: 1.0

%prep
%setup -q -n pkg-%{version}

%generate_buildrequires
%pyproject_buildrequires

%build
%pyproject_wheel

%install
%pyproject_install
%pyproject_save_files pkg

%files -f %{pyproject_files}
'''


class IgnoreVersionRequirementTests(SimpleTestCase):
    def test_distribution_override_reverses_static_and_generated_constraints(self):
        source = SPEC.replace(
            '%prep', 'BuildRequires: python3dist(idna) >= 3\nRequires: python3.12dist(idna) = 3.2 # pin\n%prep',
        )
        changed, record = add_distribution_version_override(source, 'idna', 42)
        self.assertIn('BuildRequires: python3dist(idna)\n', changed)
        self.assertIn('Requires: python3.12dist(idna) # pin\n', changed)
        validate_distribution_version_override(changed, 'idna', record)
        edited = changed.replace('%build', '# unrelated change\n%build')
        self.assertEqual(
            remove_distribution_version_override(edited, 'idna', record),
            source.replace('%build', '# unrelated change\n%build'),
        )

    def test_distribution_override_preserves_existing_user_override(self):
        existing, _ = add_ignore_version_requirement(SPEC, 'idna')
        changed, record = add_distribution_version_override(existing, 'idna', 42)
        self.assertFalse(record['created_metadata_override'])
        self.assertEqual(remove_distribution_version_override(changed, 'idna', record), existing)

    def test_distribution_override_refuses_complex_or_edited_requirements(self):
        source = SPEC.replace('%prep', 'Requires: (python3dist(idna) >= 3 or other)\n%prep')
        with self.assertRaisesRegex(ValueError, 'complex'):
            add_distribution_version_override(source, 'idna', 42)
        changed, record = add_distribution_version_override(
            SPEC.replace('%prep', 'Requires: python3dist(idna) >= 3\n%prep'), 'idna', 42,
        )
        modified = changed.replace('Requires: python3dist(idna)\n', 'Requires: python3dist(idna) >= 2\n')
        with self.assertRaisesRegex(ValueError, 'modified'):
            remove_distribution_version_override(modified, 'idna', record)
        with self.assertRaisesRegex(ValueError, 'new versioned requirement'):
            validate_distribution_version_override(
                changed.replace('%prep', 'Requires: python3-idna >= 4\n%prep'), 'idna', record,
            )

    def test_override_updates_pyproject_and_pkg_info_headers_only(self):
        spec, changed = add_ignore_version_requirement(SPEC, 'idna')
        self.assertTrue(changed)
        commands = [line for line in spec.splitlines() if line.startswith('find %{_builddir}')]
        with tempfile.TemporaryDirectory() as temp_dir:
            source = Path(temp_dir) / 'source'
            source.mkdir()
            pyproject = source / 'pyproject.toml'
            pkg_info = source / 'PKG-INFO'
            pyproject.write_text('[project]\ndependencies = ["idna>=3.18", "idna-extra>=1"]\n')
            pkg_info.write_text(
                'Metadata-Version: 2.5\n'
                'Requires-Dist: idna>=3.18; python_version < "3.13"\n'
                'Requires-Dist: idna[extra] (>=3.18,<4); extra == "http"\n'
                'Requires-Dist: idna-extra>=1\n'
                '\nExample:\nRequires-Dist: idna>=99\n'
            )
            for command in commands:
                subprocess.run(command.replace('%{_builddir}', temp_dir), shell=True, check=True)
            self.assertIn('"idna"', pyproject.read_text())
            self.assertIn('"idna-extra>=1"', pyproject.read_text())
            self.assertEqual(
                pkg_info.read_text(),
                'Metadata-Version: 2.5\n'
                'Requires-Dist: idna; python_version < "3.13"\n'
                'Requires-Dist: idna[extra]; extra == "http"\n'
                'Requires-Dist: idna-extra>=1\n'
                '\nExample:\nRequires-Dist: idna>=99\n',
            )

    def test_existing_override_is_upgraded_idempotently_and_can_be_restored(self):
        new_spec, _ = add_ignore_version_requirement(SPEC, 'idna')
        lines = new_spec.splitlines(keepends=True)
        old_spec = ''.join(line for line in lines if not (line.startswith('find ') and 'PKG-INFO' in line))
        upgraded, changed = add_ignore_version_requirement(old_spec, 'idna')
        self.assertTrue(changed)
        self.assertEqual(upgraded, new_spec)
        self.assertEqual(add_ignore_version_requirement(upgraded, 'idna'), (upgraded, False))
        self.assertEqual(remove_ignore_version_requirement(upgraded, 'idna'), (SPEC, True))
        self.assertEqual(remove_ignore_version_requirement(old_spec, 'idna'), (SPEC, True))

    def test_customized_override_is_not_silently_replaced(self):
        spec, _ = add_ignore_version_requirement(SPEC, 'idna')
        modified = spec.replace('find %{_builddir}', 'find /custom/path', 1)
        with self.assertRaisesRegex(ValueError, 'customized'):
            add_ignore_version_requirement(modified, 'idna')


class IgnoreVersionRequirementEndpointTests(TestCase):
    @patch.object(Package, 'source_fetched', new_callable=PropertyMock, return_value=True)
    @patch('backend.apps.packages.tasks.build_single_package_task.delay')
    @patch('backend.apps.packages.tasks.send_package_update')
    @patch('backend.apps.packages.tasks.mark_dependents_waiting_for_rebuild')
    @patch('backend.apps.packages.tasks.log_package')
    @patch('backend.apps.packages.views.reset_package_build_state')
    @patch('backend.apps.packages.views.wipe_package_build_artifacts_for_rebuild')
    def test_reapplying_legacy_override_saves_revision_and_queues_rebuild(
        self, _wipe, _reset, _log, _mark_dependents, _send, queue, _source_fetched,
    ):
        user = get_user_model().objects.create_user(username='override', email='override@example.com')
        project = Project.objects.create(name='override', owner=user, git_url='https://example.com/project.git')
        package = Package.objects.create(
            project=project, name='pkg', version='1.0', build_status='dep_build_pending',
        )
        current, _ = add_ignore_version_requirement(SPEC, 'idna')
        legacy = '\n'.join(line for line in current.splitlines() if not (line.startswith('find ') and 'PKG-INFO' in line)) + '\n'
        SpecFileRevision.objects.create(package=package, content=legacy, commit_message='Old override')
        request = APIRequestFactory().post(
            f'/api/packages/{package.pk}/ignore-version-requirement/', {'dependency': 'idna'}, format='json',
        )
        force_authenticate(request, user=user)

        response = PackageViewSet.as_view({'post': 'ignore_version_requirement'})(request, pk=package.pk)

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.data['changed'])
        self.assertTrue(response.data['rebuilding'])
        self.assertEqual(package.spec_revisions.order_by('-id').first().content, current)
        queue.assert_called_once_with(package.pk)


class CollapseVersionUnionTests(SimpleTestCase):
    def test_contiguous_union(self):
        self.assertEqual(_collapse_version_union('>=4.0,<5.0 || >=5.0,<6.0'), '>=4.0,<6.0')

    def test_unbounded_alternative_drops_bound(self):
        self.assertEqual(_collapse_version_union('>=1.0,<2.0 || >=3.0'), '>=1.0')

    def test_unparseable_clause(self):
        self.assertIsNone(_collapse_version_union('~=1.0 || >=2'))


class PoetryUnionFixerTests(SimpleTestCase):
    def test_rewrites_only_failing_dependency_in_prep(self):
        applied, spec = _run_fixer(_detect_and_fix_poetry_union_requirement, SPEC, POETRY_LOG)
        self.assertTrue(applied)
        self.assertLess(spec.index('REQPM_POETRY_UNION'), spec.index('%generate_buildrequires'))

        body = re.search(r"<<'REQPM_POETRY_UNION'\n(.*?)\nREQPM_POETRY_UNION", spec, re.S).group(1)
        with tempfile.TemporaryDirectory() as temp_dir:
            (Path(temp_dir) / 'pyproject.toml').write_text(PYPROJECT)
            subprocess.run([sys.executable, '-c', body], cwd=temp_dir, check=True)
            result = (Path(temp_dir) / 'pyproject.toml').read_text()
        self.assertIn('{ version = ">=4.0,<6.0", python = ">=3.10" }', result)
        self.assertIn('{ version = "^4.0", python = ">=3.8,<3.10" }', result)
        self.assertIn('other = "^1.0 || ^2.0"', result)

    def test_does_not_reapply(self):
        _, spec = _run_fixer(_detect_and_fix_poetry_union_requirement, SPEC, POETRY_LOG)
        applied, _ = _run_fixer(_detect_and_fix_poetry_union_requirement, spec, POETRY_LOG)
        self.assertFalse(applied)


class MissingDistinfoGlobFixerTests(SimpleTestCase):
    LOG = "sed: can't read /builddir/build/BUILDROOT/x/usr/lib/python3.12/site-packages/*.dist-info/INSTALLER"

    def test_wraps_pyproject_install_with_nullglob_once(self):
        applied, spec = _run_fixer(_detect_and_fix_missing_distinfo_glob, SPEC, self.LOG)
        self.assertTrue(applied)
        self.assertIn('shopt -s nullglob\n%pyproject_install\nshopt -u nullglob\n%pyproject_save_files pkg', spec)

        applied, _ = _run_fixer(_detect_and_fix_missing_distinfo_glob, spec, self.LOG)
        self.assertFalse(applied)


class ScriptOnlySourceTests(SimpleTestCase):
    def _archive(self, temp_dir, top_level):
        path = Path(temp_dir) / 'pkg-1.0.tar.gz'
        with tarfile.open(path, 'w:gz') as archive:
            for name, data in {
                'pkg-1.0/pkg.egg-info/top_level.txt': top_level,
                'pkg-1.0/setup.py': b'',
                'pkg-1.0/pkg': b'#!/usr/bin/python3\n',
            }.items():
                info = tarfile.TarInfo(name)
                info.size = len(data)
                archive.addfile(info, io.BytesIO(data))
        return path

    def test_detects_empty_top_level(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            self.assertTrue(source_declares_no_modules(self._archive(temp_dir, b'\n')))
        with tempfile.TemporaryDirectory() as temp_dir:
            self.assertFalse(source_declares_no_modules(self._archive(temp_dir, b'pkg\n')))

    def test_wrong_glob_uses_star_auto_for_script_only_source(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            archive = self._archive(temp_dir, b'')
            applied, spec = _run_fixer(
                _detect_and_fix_wrong_module_glob, SPEC,
                'ValueError: Globs did not match any module: pkg', [archive],
            )
        self.assertTrue(applied)
        self.assertIn("%pyproject_save_files '*' +auto", spec)


class StandardRpathFixerTests(SimpleTestCase):
    LOG = (
        "+ /usr/lib/rpm/check-rpaths\n"
        "ERROR   0001: file '/usr/bin/uwsgi' contains a standard rpath '/usr/lib64' in [/usr/lib64]\n"
        "error: Bad exit status from /var/tmp/rpm-tmp.x (%install)\n"
    )

    def test_allows_standard_rpath_once(self):
        applied, spec = _run_fixer(_detect_and_fix_standard_rpath, SPEC, self.LOG)
        self.assertTrue(applied)
        self.assertIn('%install\nexport QA_RPATHS=$(( 0x0001|0x0010 ))\n%pyproject_install', spec)
        applied, _ = _run_fixer(_detect_and_fix_standard_rpath, spec, self.LOG)
        self.assertFalse(applied)

    def test_ignores_insecure_rpath(self):
        log = self.LOG.replace('0001: file', '0004: file')
        applied, _ = _run_fixer(_detect_and_fix_standard_rpath, SPEC, log)
        self.assertFalse(applied)
