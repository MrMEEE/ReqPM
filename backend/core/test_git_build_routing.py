from contextlib import ExitStack, nullcontext
import io
from pathlib import Path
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

    def test_spec_regeneration_does_not_query_pypi(self):
        with patch('backend.apps.builds.concurrency.task_limiter.try_acquire', return_value=nullcontext()), \
             patch('backend.apps.packages.tasks.PyPIClient') as pypi:
            generate_spec_file_task.run(self.package.id, force=True, auto_fetch=False)
        pypi.assert_not_called()
        latest = self.package.spec_revisions.latest('created_at')
        self.assertIn(self.package.git_commit, latest.content)
        self.assertNotIn('pypi_source', latest.content)
