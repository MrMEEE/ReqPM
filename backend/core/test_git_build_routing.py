from contextlib import ExitStack, nullcontext
import io
from pathlib import Path
import re
import tarfile
import tempfile
from unittest.mock import Mock, patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import TestCase

from backend.apps.packages.git_sources import apply_git_source
from backend.apps.packages.models import GitBuildSource, Package
from backend.apps.packages.tasks import build_single_package_task, generate_spec_file_task
from backend.apps.projects.models import Project
from backend.core.git_sources import GitSource
from backend.plugins.builders.base import BuildResult


class GitBuildRoutingTests(TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.stack.enter_context(self.settings(REQPM={**settings.REQPM, 'BUILD_DIR': str(root)}))
        owner = get_user_model().objects.create_user(
            username='git-build-test', email='git-build-test@example.com',
        )
        project = Project.objects.create(name='git-build-test', owner=owner, git_url='https://example.com/a')
        self.package = Package.objects.create(
            project=project, name='demo', version='1.0', autofix_enabled=False,
        )
        archive = root / 'git-input.tar.gz'
        commit = 'a' * 40
        with tarfile.open(archive, 'w:gz') as tar:
            data = b'[project]\nname="demo"\nversion="1.0"\n'
            member = tarfile.TarInfo(f'demo-{commit}/pyproject.toml')
            member.size = len(data)
            tar.addfile(member, io.BytesIO(data))
        source = GitSource(commit, archive, f'demo-{commit}', {
            'name': 'demo', 'version': '1.0', 'dependencies': [], 'extras': {},
        })
        apply_git_source(self.package, 'git+https://example.com/demo.git@devel', source, [])
        self.builder = Mock()
        self.stack.enter_context(patch('backend.plugins.builders.get_builder', return_value=self.builder))
        self.stack.enter_context(patch(
            'backend.apps.builds.concurrency.limiter.try_acquire', return_value=nullcontext(),
        ))
        self.stack.enter_context(patch('backend.apps.packages.tasks._defer_known_dependency_blockers', return_value=False))
        self.stack.enter_context(patch('backend.apps.packages.tasks.send_package_update'))
        self.stack.enter_context(patch('backend.apps.projects.tasks.log_project'))

    def test_build_uses_git_archive_and_records_exact_commit(self):
        self.builder.build_srpm.return_value = BuildResult(
            success=False, error_message='deliberate test failure',
        )
        self.package.build_status = 'pending'
        self.package.save(update_fields=['build_status'])
        with patch(
            'backend.apps.packages.git_sources.refresh_git_source',
            return_value=(False, []),
        ) as refresh:
            build_single_package_task.run(self.package.id)
        refresh.assert_called_once()
        record = GitBuildSource.objects.get(package=self.package)
        self.assertEqual(record.commit, self.package.git_commit)
        self.assertEqual(record.archive_sha256, self.package.git_archive_sha256)
        arguments = self.builder.build_srpm.call_args.kwargs
        self.assertTrue((Path(arguments['sources_dir']) / f'demo-{record.commit}.tar.gz').exists())
        self.builder.fetch_sources.assert_not_called()

    def test_build_rejects_modified_git_archive(self):
        Path(self.package.source_path).write_bytes(b'tampered')
        self.package.build_status = 'pending'
        self.package.save(update_fields=['build_status'])
        with patch('backend.apps.packages.git_sources.refresh_git_source', return_value=(False, [])):
            build_single_package_task.run(self.package.id)
        self.package.refresh_from_db()
        self.assertEqual(self.package.build_status, 'failed')
        self.assertIn('checksum mismatch', self.package.build_error_message)
        self.builder.build_srpm.assert_not_called()
        self.builder.fetch_sources.assert_not_called()

    def test_build_rejects_spec_that_points_to_pypi(self):
        latest = self.package.spec_revisions.latest('created_at')
        latest.content = latest.content.replace(
            f'demo-{self.package.git_commit}.tar.gz', '%{pypi_source demo}',
        )
        latest.save(update_fields=['content'])
        self.package.build_status = 'pending'
        self.package.save(update_fields=['build_status'])
        with patch('backend.apps.packages.git_sources.refresh_git_source', return_value=(False, [])):
            build_single_package_task.run(self.package.id)
        self.package.refresh_from_db()
        self.assertEqual(self.package.build_status, 'failed')
        self.assertIn('Spec Source0', self.package.build_error_message)
        self.builder.fetch_sources.assert_not_called()

    def _build(self, succeed=True):
        """Build the package like the pipeline; the results are named after the stamped release."""
        def build_srpm(spec_file, sources_dir, output_dir, target):
            release = re.search(r'^Release:\s*(\S+)', Path(spec_file).read_text(), re.MULTILINE).group(1)
            self.releases.append(release)
            if not succeed:
                return BuildResult(success=False, error_message='deliberate test failure')
            Path(output_dir).mkdir(parents=True, exist_ok=True)
            srpm = Path(output_dir) / f"python3-demo-1.0-{release.split('%')[0]}.el10.src.rpm"
            srpm.write_text('srpm')
            return BuildResult(success=True, srpm_path=str(srpm))

        def build_rpm(srpm_path, output_dir, **kwargs):
            Path(output_dir).mkdir(parents=True, exist_ok=True)
            rpm = Path(output_dir) / Path(srpm_path).name.replace('.src.rpm', '.noarch.rpm')
            rpm.write_text('rpm')
            return BuildResult(success=True, rpm_paths=[str(path) for path in Path(output_dir).glob('*.rpm')])

        self.builder.build_srpm.side_effect = build_srpm
        self.builder.build_rpm.side_effect = build_rpm
        self.package.refresh_from_db()
        self.package.build_status = 'pending'
        self.package.save(update_fields=['build_status'])
        with patch('backend.apps.packages.git_sources.refresh_git_source', return_value=(False, [])), \
                patch('backend.apps.packages.rpm_metadata.update_rpm_metadata'), \
                patch('backend.apps.packages.project_repository.refresh_project_repository'), \
                patch('backend.apps.packages.artifact_cleanup.refresh_project_repository'), \
                patch('backend.apps.packages.tasks.trigger_waiting_builds'):
            build_single_package_task.run(self.package.id)
        self.package.refresh_from_db()

    def _repository(self):
        repository = Path(settings.REQPM['BUILD_DIR']) / 'projects' / str(self.package.project_id)
        return sorted(path.name for path in repository.glob('*/*.rpm'))

    def _rebuild(self, **wipe):
        from backend.apps.packages.artifact_cleanup import (
            reset_package_build_state, wipe_package_build_artifacts_for_rebuild,
        )
        with patch('backend.apps.packages.artifact_cleanup.refresh_project_repository'):
            wipe_package_build_artifacts_for_rebuild(self.package, **wipe)
        reset_package_build_state(self.package)

    def test_successful_builds_are_numbered_and_the_last_three_stay_in_the_repository(self):
        self.releases = []
        self._build()
        self.assertEqual(self.package.build_status, 'completed')
        for _ in range(3):
            self._rebuild(keep_builds=True)
            self._build()
        self.assertEqual(self.releases, ['1%{?dist}', '2%{?dist}', '3%{?dist}', '4%{?dist}'])
        self.assertEqual(self.package.build_number, 4)
        self.assertEqual(self.package.release, '4')
        self.assertEqual([build['number'] for build in self.package.retained_builds], [4, 3, 2])
        self.assertEqual(self._repository(), [
            f'python3-demo-1.0-{number}.el10.noarch.rpm' for number in (2, 3, 4)
        ])
        self.assertEqual(Path(self.package.rpm_path).name, 'python3-demo-1.0-4.el10.noarch.rpm')

        # A failed build does not use up its number.
        self._rebuild(keep_builds=True)
        self._build(succeed=False)
        self.assertEqual(self.package.build_number, 4)
        self.assertEqual(len(self._repository()), 3)
        self._build()
        self.assertEqual(self.releases[-2:], ['5%{?dist}', '5%{?dist}'])
        self.assertEqual([build['number'] for build in self.package.retained_builds], [5, 4, 3])

        # Builds that became invalid leave the repository; the numbering goes on.
        self._rebuild()
        self.assertEqual(self._repository(), [])
        self.assertEqual(self.package.retained_builds, [])
        self._build()
        self.assertEqual(self._repository(), ['python3-demo-1.0-6.el10.noarch.rpm'])

    def test_builds_of_an_earlier_version_are_not_kept(self):
        from backend.apps.packages.build_retention import record_build

        self.package.retained_builds = [
            {'number': 2, 'version': '1.0', 'files': ['python3-demo-1.0-2.el10.noarch.rpm']},
            {'number': 1, 'version': '0.9', 'files': ['python3-demo-0.9-1.el10.noarch.rpm']},
        ]
        dropped = record_build(self.package, 3, ['/out/python3-demo-1.0-3.el10.noarch.rpm'])
        self.assertEqual(dropped, {'python3-demo-0.9-1.el10.noarch.rpm'})
        self.assertEqual([build['number'] for build in self.package.retained_builds], [3, 2])

    def test_package_built_before_numbering_continues_from_its_release(self):
        from backend.apps.packages.build_retention import adopt_existing_build

        results = Path(settings.REQPM['BUILD_DIR']) / 'package_builds' / str(self.package.pk) / 'RPMS'
        results.mkdir(parents=True)
        for name in ('python3-demo-1.0-3.el10.noarch.rpm', 'python3-demo+extra-1.0-3.el10.noarch.rpm'):
            (results / name).write_text('rpm')
        self.package.rpm_path = str(results / 'python3-demo-1.0-3.el10.noarch.rpm')
        adopt_existing_build(self.package)
        self.assertEqual(self.package.build_number, 3)
        self.assertEqual(self.package.retained_builds, [{'number': 3, 'version': '1.0', 'files': [
            'python3-demo+extra-1.0-3.el10.noarch.rpm', 'python3-demo-1.0-3.el10.noarch.rpm',
        ]}])

    def test_spec_regeneration_does_not_query_pypi(self):
        with patch('backend.apps.builds.concurrency.task_limiter.try_acquire', return_value=nullcontext()), \
             patch('backend.apps.packages.tasks.PyPIClient') as pypi:
            generate_spec_file_task.run(self.package.id, force=True, auto_fetch=False)
        pypi.assert_not_called()
        latest = self.package.spec_revisions.latest('created_at')
        self.assertIn(self.package.git_commit, latest.content)
        self.assertNotIn('pypi_source', latest.content)
