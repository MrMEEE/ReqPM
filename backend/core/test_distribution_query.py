from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from django.conf import settings
from django.test import override_settings
from backend.apps.packages.distribution import (
    DistributionQueryError, evaluate_providers, parse_mock_repoquery, query_distribution,
)
from backend.plugins.builders.repositories import parse_external_repositories


LOG = """
DEBUG package_manager.py:296:  ['repoquery', 'REQPM|%{name}|...']
DEBUG util.py:462:  REQPM|python3-requests|noarch|2.32.4-1.el10|baseos|python3-requests = 2.32.4-1.el10
DEBUG util.py:462:  python3.12dist(requests) = 2.32.4
DEBUG util.py:462:  python3dist(requests) = 2.32.4
DEBUG util.py:462:  REQPM|python3-demo|x86_64|1.2-1.el10|appstream|python3-demo = 1.2-1.el10
DEBUG util.py:462:  python3dist(demo[feature]) = 1.2
DEBUG util.py:462:  python3dist(other) = not-a-version
DEBUG util.py:609:  Child return code was: 0
"""


class DistributionQueryTests(TestCase):
    def test_external_repository_configuration_rejects_unsafe_entries(self):
        valid = 'vendor|https://example.com/$releasever/$basearch|https://example.com/RPM-GPG-KEY'
        self.assertEqual(len(parse_external_repositories(valid)), 1)
        for invalid in (
            'vendor|http://example.com/repo|https://example.com/key',
            'vendor|https://example.com/repo|file:///tmp/key',
            'vendor|https://example.com/repo|https://example.com/key?token=secret',
            'vendor\nother|https://example.com/repo|https://example.com/key',
            valid + '\n' + valid,
            "vendor|https://example.com/repo']|https://example.com/key",
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                parse_external_repositories(invalid)

    def test_extracts_versioned_capabilities_not_rpm_names(self):
        providers = parse_mock_repoquery(LOG)
        self.assertEqual(len(providers['requests']), 2)
        self.assertEqual(
            {(p['python'], p['version'], p['repository']) for p in providers['requests']},
            {('3', '2.32.4', 'baseos'), ('3.12', '2.32.4', 'baseos')},
        )
        self.assertEqual(providers['demo'][0]['extras'], ['feature'])
        self.assertNotIn('other', providers)

    def test_incomplete_or_unrecognized_log_is_an_error(self):
        for log in ('', 'DEBUG util.py:462:  nothing', 'DEBUG util.py:462:  REQPM|bad'):
            with self.subTest(log=log), self.assertRaises(DistributionQueryError):
                parse_mock_repoquery(log)

    def test_evaluates_constraints_python_and_extras_without_guessing(self):
        providers = parse_mock_repoquery(LOG)
        def evaluate(requirements, **kwargs):
            return evaluate_providers(
                providers['requests'], package_name='requests', python_version='3.12',
                requirements=requirements, **kwargs,
            )
        self.assertTrue(evaluate(['requests>=2,<3'])[0]['compatible'])
        self.assertTrue(evaluate(['>=2,<3'])[0]['compatible'])
        self.assertIsNone(evaluate([''])[0]['compatible'])
        self.assertFalse(evaluate(['requests==2.32.3'])[0]['compatible'])
        self.assertTrue(evaluate(['requests==2.32.3'])[0]['can_force_version'])
        self.assertIsNone(evaluate([])[0]['compatible'])
        self.assertIsNone(evaluate(['python3dist(requests) >= 2'])[0]['compatible'])
        self.assertIsNone(evaluate(['requests>=2; python_version < "3.13"'])[0]['compatible'])
        self.assertIsNone(evaluate(['requests>=2'], git=True)[0]['compatible'])
        self.assertFalse(evaluate(['requests==2.32.3'], git=True)[0]['can_force_version'])
        self.assertFalse(evaluate(['requests>=2'], extras=['security'])[0]['compatible'])
        self.assertTrue(evaluate(['requests==2.32.3'], extras=['security'])[0]['can_force_version'])
        self.assertTrue(evaluate(['requests>=2; sys_platform == "linux"'])[0]['can_force_version'])
        self.assertFalse(evaluate(['requests @ https://example.com/requests.whl'])[0]['can_force_version'])
        self.assertEqual(evaluate_providers(
            providers['requests'], package_name='requests', python_version='3.11', requirements=['requests'],
        ), [])

    def test_explains_mismatches_and_limits_missing_direct_override(self):
        providers = parse_mock_repoquery(LOG)['requests']
        def evaluate(requirements, **kwargs):
            return evaluate_providers(
                providers, package_name='requests', python_version='3.12',
                requirements=requirements, missing_direct=True, **kwargs,
            )[0]

        result = evaluate(['requests>=3'])
        self.assertFalse(result['compatible'])
        self.assertTrue(result['can_force_version'])
        self.assertIn('Version 2.32.4 does not satisfy requests>=3.', result['compatibility_reasons'])
        self.assertIn('The direct project requirement is not recorded; its version and extras are unknown.', result['compatibility_reasons'])
        self.assertTrue(evaluate([])['can_force_version'])
        self.assertTrue(evaluate(['requests>=3'], extras=['security'])['can_force_version'])
        self.assertIn('Missing RPM extras: security.', evaluate(['requests>=3'], extras=['security'])['compatibility_reasons'])
        self.assertTrue(evaluate(['requests>=3; python_version < "3.13"'])['can_force_version'])
        self.assertFalse(evaluate(['other>=3'])['can_force_version'])
        self.assertFalse(evaluate([''], git=True)['can_force_version'])

    @patch('backend.apps.packages.distribution.cache')
    @patch('backend.apps.packages.distribution.MockBuilder')
    def test_query_uses_isolated_available_repositories(self, builder_class, cache):
        builder = builder_class.return_value
        builder.validate_target.return_value = True
        cache.get.return_value = None

        def run(args, timeout):
            if '--dnf-cmd' in args:
                Path(args[args.index('--resultdir') + 1], 'root.log').write_text(LOG)
            return 0, '', ''

        builder._run_mock_command.side_effect = run
        with TemporaryDirectory() as root, override_settings(REQPM={**settings.REQPM, 'BUILD_DIR': root}):
            self.assertIn('requests', query_distribution('10'))
        query_args = builder._run_mock_command.call_args_list[0].args[0]
        self.assertEqual(query_args[query_args.index('--uniqueext') + 1], 'reqpm-providers')
        self.assertIn('--available', query_args)
        builder._run_mock_command.assert_called_once()
        cache.set.assert_called_once()

    @patch('backend.apps.packages.distribution.cache')
    @patch('backend.apps.packages.distribution.MockBuilder')
    def test_epel_uses_a_separate_mock_target_and_cache(self, builder_class, cache):
        builder = builder_class.return_value
        builder.validate_target.return_value = True
        cache.get.return_value = None

        def run(args, timeout):
            Path(args[args.index('--resultdir') + 1], 'root.log').write_text(LOG)
            return 0, '', ''

        builder._run_mock_command.side_effect = run
        with TemporaryDirectory() as root, override_settings(REQPM={**settings.REQPM, 'BUILD_DIR': root}):
            query_distribution('10', enable_epel=True)
        builder.validate_target.assert_called_once_with('rhel+epel-10-x86_64')
        args = builder._run_mock_command.call_args.args[0]
        self.assertEqual(args[args.index('-r') + 1], 'rhel+epel-10-x86_64')
        self.assertIn('rhel+epel-10-x86_64', cache.set.call_args.args[0])

    @patch('backend.apps.packages.distribution.cache')
    @patch('backend.apps.packages.distribution.MockBuilder')
    def test_external_repository_query_uses_signed_isolated_wrapper(self, builder_class, cache):
        builder = builder_class.return_value
        builder.validate_target.return_value = True
        cache.get.return_value = None
        wrappers = []

        def run(args, timeout):
            wrappers.append(Path(args[args.index('-r') + 1]).read_text())
            Path(args[args.index('--resultdir') + 1], 'root.log').write_text(LOG)
            return 0, '', ''

        builder._run_mock_command.side_effect = run
        repositories = 'vendor|https://example.com/repo|https://example.com/key'
        with TemporaryDirectory() as root, override_settings(REQPM={**settings.REQPM, 'BUILD_DIR': root}):
            query_distribution('10', repositories=repositories)
        args = builder._run_mock_command.call_args.args[0]
        self.assertTrue(args[args.index('--uniqueext') + 1].startswith('reqpm-providers-'))
        self.assertIn('[reqpm-extra-vendor]', wrappers[0])
        self.assertIn('gpgcheck=1', wrappers[0])
        self.assertIn('gpgkey=https://example.com/key', wrappers[0])
        self.assertIn('skip_if_unavailable=0', wrappers[0])

    @patch('backend.apps.packages.distribution.cache')
    @patch('backend.apps.packages.distribution.MockBuilder')
    def test_query_failure_is_reported(self, builder_class, cache):
        builder = builder_class.return_value
        builder.validate_target.return_value = True
        cache.get.return_value = None
        builder._run_mock_command.return_value = (1, '', 'repository failure')
        with TemporaryDirectory() as root, override_settings(REQPM={**settings.REQPM, 'BUILD_DIR': root}):
            with self.assertRaisesRegex(DistributionQueryError, 'repository failure'):
                query_distribution('10')
        builder._run_mock_command.assert_called_once()
        cache.set.assert_not_called()
