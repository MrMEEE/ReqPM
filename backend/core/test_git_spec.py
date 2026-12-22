import subprocess

from django.test import SimpleTestCase

from backend.core.git_spec import generate_git_spec, rpm_version_for_python, validate_git_source_spec


class GitSpecTests(SimpleTestCase):
    def test_rpm_versions_preserve_prerelease_and_postrelease_order(self):
        self.assertEqual(rpm_version_for_python('0.2.0a1.dev14+gabcdef'), '0.2.0~a1~dev14+gabcdef')
        self.assertEqual(rpm_version_for_python('1.0.post2'), '1.0^post2')
        for older, newer in [('1.0~dev1', '1.0'), ('1.0', '1.0^post2')]:
            result = subprocess.check_output(
                ['rpm', '--eval', f"%{{lua:print(rpm.vercmp('{older}','{newer}'))}}"],
                text=True,
            )
            self.assertLess(int(result), 0)

    def test_git_spec_uses_commit_archive_and_enabled_extras(self):
        commit = 'a' * 40
        spec = generate_git_spec(
            'demo', commit, {'version': '2.4.1.dev2+gabcdef', 'summary': 'Demo'},
            ['feature-flags'],
        )
        self.assertIn(f'Source0:        demo-{commit}.tar.gz', spec)
        self.assertIn(f'%autosetup -n demo-{commit}', spec)
        self.assertIn("SETUPTOOLS_SCM_PRETEND_VERSION='2.4.1.dev2+gabcdef'", spec)
        self.assertIn('%pyproject_extras_subpkg -n python3-demo feature-flags', spec)
        self.assertNotIn('pypi_source', spec)
        validate_git_source_spec(spec, 'demo', commit)
        with self.assertRaises(ValueError):
            validate_git_source_spec(spec.replace(f'demo-{commit}.tar.gz', '%{pypi_source demo}'), 'demo', commit)
