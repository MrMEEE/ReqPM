from django.test import SimpleTestCase

from backend.apps.packages.models import Package


class BuildLogHistoryTests(SimpleTestCase):
    def test_archive_moves_current_build_and_root_logs_to_last_attempt(self):
        package = Package(
            build_log='current build output',
            build_root_log='current root output',
            last_build_log='older build output',
            last_build_root_log='older root output',
        )

        package.archive_build_logs()

        self.assertEqual(package.build_log, '')
        self.assertEqual(package.build_root_log, '')
        self.assertEqual(package.last_build_log, 'current build output')
        self.assertEqual(package.last_build_root_log, 'current root output')

    def test_archive_keeps_last_attempt_when_current_attempt_is_empty(self):
        package = Package(
            last_build_log='last build output',
            last_build_root_log='last root output',
        )

        package.archive_build_logs()

        self.assertEqual(package.last_build_log, 'last build output')
        self.assertEqual(package.last_build_root_log, 'last root output')

    def test_archive_includes_state_log(self):
        package = Package(
            build_log='build out',
            build_root_log='root out',
            build_state_log='state out',
            last_build_state_log='older state',
        )

        package.archive_build_logs()

        self.assertEqual(package.build_state_log, '')
        self.assertEqual(package.last_build_log, 'build out')
        self.assertEqual(package.last_build_root_log, 'root out')
        self.assertEqual(package.last_build_state_log, 'state out')


class MockBuilderStateLogTests(SimpleTestCase):
    def test_build_rpm_returns_build_root_and_state_logs(self):
        import tempfile
        from pathlib import Path
        from unittest import mock

        from backend.plugins.builders.mock import MockBuilder

        with tempfile.TemporaryDirectory() as out:
            def fake_run(args, timeout=None, memory_limit=None):
                if '--rebuild' in args:
                    Path(out, 'build.log').write_text('compiling\n')
                    Path(out, 'root.log').write_text('installing deps\n')
                    Path(out, 'state.log').write_text('Start: build phase\n')
                    return 1, '', 'failed'
                return 0, '', ''

            builder = MockBuilder.__new__(MockBuilder)
            builder.memory_limit = None
            with mock.patch.object(builder, '_run_mock_command', side_effect=fake_run, create=True), \
                    mock.patch.object(builder, '_ensure_gpg_keys_updated', create=True):
                result = builder.build_rpm('pkg.src.rpm', 'rhel-10-x86_64', 'x86_64', out)

        self.assertIn('compiling', result.log_output)
        self.assertIn('installing deps', result.root_log_output)
        self.assertIn('Start: build phase', result.state_log_output)


class MockBuilderLocalRepoTests(SimpleTestCase):
    def _run(self, **kwargs):
        import tempfile
        from pathlib import Path
        from unittest import mock

        from backend.plugins.builders.mock import MockBuilder

        calls = []
        wrappers = []
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp, 'projects', '19', 'el10')
            repo.mkdir(parents=True)
            out = Path(tmp, 'RPMS')
            out.mkdir()

            def fake_run(args, timeout=None, memory_limit=None):
                calls.append(list(args))
                if '--rebuild' in args and args[args.index('-r') + 1].endswith('.cfg'):
                    wrappers.append(Path(args[args.index('-r') + 1]).read_text())
                return 1, '', 'failed'

            builder = MockBuilder.__new__(MockBuilder)
            builder.memory_limit = None
            with mock.patch.object(builder, '_run_mock_command', side_effect=fake_run, create=True), \
                    mock.patch.object(builder, '_ensure_gpg_keys_updated', create=True):
                builder.build_rpm('pkg.src.rpm', 'rhel-10-x86_64', 'x86_64', str(out),
                                  local_repo_dir=str(repo), project_id=19, **kwargs)
        rebuild = next(c for c in calls if '--rebuild' in c)
        return rebuild, (wrappers[0] if wrappers else None), repo

    def test_local_repo_added_with_addrepo_by_default(self):
        args, wrapper, repo = self._run()
        self.assertIsNone(wrapper)
        self.assertEqual(args[args.index('-r') + 1], 'rhel-10-x86_64')
        self.assertEqual(args[args.index('--addrepo') + 1], f'file://{repo.resolve()}')

    def test_preferred_local_repo_uses_priority_wrapper_config(self):
        args, wrapper, repo = self._run(prefer_local_repo=True)
        self.assertNotIn('--addrepo', args)
        self.assertTrue(args[args.index('-r') + 1].endswith('reqpm-mock.cfg'))
        self.assertIn("include('rhel-10-x86_64.cfg')", wrapper)
        self.assertIn(f'baseurl=file://{repo.resolve()}', wrapper)
        self.assertIn('priority=1', wrapper)

    def test_external_repo_uses_same_signed_wrapper_as_preferred_local_repo(self):
        args, wrapper, repo = self._run(
            prefer_local_repo=True,
            external_repositories='vendor|https://example.com/repo|https://example.com/key',
        )
        self.assertNotIn('--addrepo', args)
        self.assertIn(f'baseurl=file://{repo.resolve()}', wrapper)
        self.assertIn('[reqpm-extra-vendor]', wrapper)
        self.assertIn('gpgkey=https://example.com/key', wrapper)
        self.assertIn('gpgcheck=1', wrapper)
