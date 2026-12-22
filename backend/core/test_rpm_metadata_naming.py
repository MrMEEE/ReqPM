import subprocess
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase

from backend.apps.packages.models import Package, SpecFileRevision
from backend.apps.packages.rpm_metadata import collect_rpm_metadata, update_rpm_metadata
from backend.apps.packages.serializers import PackageDetailSerializer
from backend.apps.packages.tasks import _ensure_dependency_spec_rules
from backend.apps.projects.models import Project
from backend.core.rpm_naming import normalize_python_rpm_names, python_rpm_name
from backend.core.setuptools_scm_compat import fix_setuptools_scm_compat
from backend.core.spec_generator import SpecFileGenerator


class RpmNamingTests(SimpleTestCase):
    def test_prefix_is_removed_only_at_start(self):
        for value, expected in (
            ('python-yaml', 'python3-yaml'),
            ('python3-python-dateutil', 'python3-dateutil'),
            ('gitpython', 'python3-gitpython'),
            ('python3-gitpython', 'python3-gitpython'),
        ):
            self.assertEqual(python_rpm_name(value), expected)

    def test_spec_names_change_but_python_distribution_names_do_not(self):
        spec = ('Name: python3-python-dateutil\n'
                'BuildRequires: python3-python-yaml >= 1\n'
                'Requires: python3dist(python-dateutil)\n'
                'Source0: %{pypi_source python-dateutil}\n'
                '%files -n python3-python-dateutil\n')
        result = normalize_python_rpm_names(spec)
        self.assertIn('Name: python3-dateutil\n', result)
        self.assertIn('BuildRequires: python3-yaml >= 1\n', result)
        self.assertIn('Requires: python3dist(python-dateutil)\n', result)
        self.assertIn('Source0: %{pypi_source python-dateutil}\n', result)
        self.assertIn('%files -n python3-dateutil\n', result)
        self.assertEqual(normalize_python_rpm_names(result), result)

    def test_generated_spec_uses_naming_rule(self):
        generator = SpecFileGenerator.__new__(SpecFileGenerator)
        generator.packager_name = 'ReqPM'
        generator.packager_email = 'reqpm@example.invalid'
        spec = generator._post_process_spec(
            'Name: python3-python-yaml\nVersion: 1\n%description\nx\n%files\n',
            'python-yaml', '1',
        )
        self.assertIn('Name: python3-yaml\n', spec)
        self.assertEqual(generator._normalize_package_name('gitpython'), 'python3-gitpython')

    def test_verified_setuptools_rule_is_scoped_and_idempotent(self):
        spec = 'Name: python3-setuptools-scm\nVersion: 9.2.2\n%description\nx\n'
        result = fix_setuptools_scm_compat(spec, 'setuptools-scm', '9.2.2', 10)
        self.assertIn('Provides: python3-setuptools_scm+toml = %{version}-%{release}', result)
        self.assertIn('Obsoletes: python3-setuptools_scm < %{version}-%{release}', result)
        self.assertIn('Provides: python3dist(setuptools-scm[toml]) = %{version}', result)
        self.assertEqual(fix_setuptools_scm_compat(result, 'setuptools-scm', '9.2.2', 10), result)
        self.assertEqual(fix_setuptools_scm_compat(spec, 'setuptools-scm', '9.2.3', 10), spec)
        self.assertEqual(fix_setuptools_scm_compat(spec, 'setuptools-scm', '9.2.2', 9), spec)


class RpmMetadataTests(SimpleTestCase):
    @patch('backend.apps.packages.rpm_metadata.subprocess.run')
    def test_queries_every_binary_rpm_and_skips_source(self, run):
        run.side_effect = [
            subprocess.CompletedProcess([], 0, 'a-1-1.noarch', ''),
            subprocess.CompletedProcess([], 0, '/usr/lib/a\n/usr/bin/a\n', ''),
            subprocess.CompletedProcess([], 0, 'python3dist(x) >= 1\n', ''),
            subprocess.CompletedProcess([], 0, 'a = 1-1\n', ''),
            subprocess.CompletedProcess([], 0, 'b-1-1.noarch', ''),
            subprocess.CompletedProcess([], 0, '/usr/lib/b\n', ''),
            subprocess.CompletedProcess([], 0, '', ''),
            subprocess.CompletedProcess([], 0, 'b = 1-1\n', ''),
        ]
        result = collect_rpm_metadata(['/tmp/a.rpm', '/tmp/b.rpm', '/tmp/a.src.rpm'])
        self.assertEqual(len(result), 2)
        self.assertEqual(result[0]['files'], ['/usr/lib/a', '/usr/bin/a'])
        self.assertEqual(result[0]['requires'], ['python3dist(x) >= 1'])
        self.assertEqual(result[0]['provides'], ['a = 1-1'])
        self.assertEqual(result[1]['requires'], [])
        self.assertEqual(run.call_count, 8)

    @patch('backend.apps.packages.rpm_metadata.subprocess.run')
    def test_query_errors_are_not_silenced(self, run):
        run.side_effect = subprocess.CalledProcessError(1, ['rpm'])
        with self.assertRaises(subprocess.CalledProcessError):
            collect_rpm_metadata(['/tmp/a.rpm'])

    @patch('backend.apps.packages.rpm_metadata.collect_rpm_metadata')
    def test_metadata_failure_is_visible(self, collect):
        collect.side_effect = subprocess.CalledProcessError(1, ['rpm'], stderr='bad rpm')
        package = Package(name='example')
        update_rpm_metadata(package, ['/tmp/a.rpm'])
        self.assertEqual(package.rpm_metadata, [])
        self.assertIn('bad rpm', package.rpm_metadata_error)


class ExistingSpecNamingTests(TestCase):
    def test_build_rule_preserves_history_and_skips_releases(self):
        user = get_user_model().objects.create_user(
            username='rpm-naming', email='rpm-naming@example.invalid',
        )
        project = Project.objects.create(name='rpm-naming', owner=user, rhel_version=10)
        package = Package.objects.create(project=project, name='python-dateutil', version='1')
        original = SpecFileRevision.objects.create(
            package=package, content='Name: python3-python-dateutil\n',
            commit_message='Original',
        )
        with patch('backend.apps.packages.tasks.log_package'):
            updated = _ensure_dependency_spec_rules(package, original)
        self.assertEqual(updated.content, 'Name: python3-dateutil\n')
        self.assertEqual(original.content, 'Name: python3-python-dateutil\n')
        self.assertEqual(_ensure_dependency_spec_rules(package, updated).pk, updated.pk)
        package.package_type = Package.PackageType.RELEASE
        self.assertEqual(_ensure_dependency_spec_rules(package, original).pk, original.pk)

    def test_package_detail_exposes_read_only_rpm_metadata(self):
        user = get_user_model().objects.create_user(
            username='rpm-details', email='rpm-details@example.invalid',
        )
        project = Project.objects.create(name='rpm-details', owner=user, rhel_version=10)
        metadata = [{'filename': 'demo.rpm', 'name': 'demo-1-1.noarch',
                     'files': ['/usr/bin/demo'], 'requires': ['python3'], 'provides': ['demo']}]
        package = Package.objects.create(project=project, name='demo', version='1', rpm_metadata=metadata)
        serializer = PackageDetailSerializer(package)
        self.assertEqual(serializer.data['rpm_metadata'], metadata)
        self.assertTrue(serializer.fields['rpm_metadata'].read_only)
        self.assertTrue(serializer.fields['rpm_metadata_error'].read_only)
