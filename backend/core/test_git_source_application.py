import io
from pathlib import Path
import tarfile
import tempfile
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import TestCase

from backend.apps.packages.git_sources import GitSourceConflict, apply_git_source
from backend.apps.packages.models import Package, PackageDependency, PackageExtra
from backend.apps.projects.models import Project
from backend.core.git_sources import GitSource


class GitSourceApplicationTests(TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.settings_override = self.settings(REQPM={**settings.REQPM, 'BUILD_DIR': str(self.root)})
        self.settings_override.enable()
        self.addCleanup(self.settings_override.disable)
        owner = get_user_model().objects.create_user(
            username='git-source-test', email='git-source-test@example.com',
        )
        self.project = Project.objects.create(name='git-source-test', owner=owner, git_url='https://example.com/a')
        self.package = Package.objects.create(project=self.project, name='demo', version='1.0', build_status='completed')
        self.dependent = Package.objects.create(project=self.project, name='consumer', version='1.0', build_status='completed')
        PackageDependency.objects.create(package=self.dependent, depends_on=self.package, dependency_type='runtime')
        for item in (self.package, self.dependent):
            artifact = self.root / 'package_builds' / str(item.pk) / 'built.rpm'
            artifact.parent.mkdir(parents=True)
            artifact.write_bytes(b'old rpm')
            item.rpm_path = str(artifact)
            item.save(update_fields=['rpm_path'])
        archive = self.root / 'snapshot.tar.gz'
        commit = 'a' * 40
        with tarfile.open(archive, 'w:gz') as tar:
            contents = b'[project]\nname="demo"\nversion="2.0"\n'
            entry = tarfile.TarInfo(f'demo-{commit}/pyproject.toml')
            entry.size = len(contents)
            tar.addfile(entry, io.BytesIO(contents))
        self.source = GitSource(commit, archive, f'demo-{commit}', {
            'name': 'demo', 'version': '2.0', 'dependencies': [],
            'extras': {'feature-flags': ['Django>=5,<6'], 'other': []},
        })

    def test_source_change_invalidates_dependents_and_preserves_enabled_extras(self):
        PackageExtra.objects.create(package=self.package, name='other', enabled=True)
        apply_git_source(
            self.package, 'git+https://example.com/demo.git@devel',
            self.source, ['feature_flags'],
        )
        self.dependent.refresh_from_db()
        self.assertEqual(self.package.git_commit, self.source.commit)
        self.assertEqual(self.package.version, '2.0')
        self.assertEqual(self.package.build_status, 'not_built')
        self.assertEqual(self.dependent.build_status, 'not_built')
        self.assertFalse((self.root / 'package_builds' / str(self.dependent.pk) / 'built.rpm').exists())
        self.assertEqual(set(self.package.enabled_extras), {'feature-flags', 'other'})
        self.assertTrue(self.package.source_fetched)
        self.assertIn(self.source.commit, self.package.spec_revisions.latest('created_at').content)

    def test_busy_dependent_blocks_source_change(self):
        self.dependent.build_status = 'building'
        self.dependent.save(update_fields=['build_status'])
        with self.assertRaises(GitSourceConflict):
            apply_git_source(self.package, 'git+https://example.com/demo.git@devel', self.source, [])
        self.package.refresh_from_db()
        self.assertEqual(self.package.git_requirement, '')
        self.assertEqual(self.package.build_status, 'completed')
        self.assertTrue(Path(self.package.rpm_path).exists())

    def test_unknown_requested_extra_does_not_change_package(self):
        with self.assertRaises(GitSourceConflict):
            apply_git_source(self.package, 'git+https://example.com/demo.git@devel', self.source, ['unknown'])
        self.package.refresh_from_db()
        self.assertEqual(self.package.git_requirement, '')
        self.assertTrue(Path(self.package.rpm_path).exists())

    def test_partial_cleanup_failure_does_not_leave_dependents_marked_built(self):
        from backend.apps.packages.artifact_cleanup import wipe_package_build_artifacts_for_rebuild

        def cleanup(package, **kwargs):
            if package.pk == self.package.pk:
                raise OSError('cleanup failed')
            return wipe_package_build_artifacts_for_rebuild(package, **kwargs)

        with patch('backend.apps.packages.git_sources.wipe_package_build_artifacts_for_rebuild', side_effect=cleanup):
            with self.assertRaisesRegex(OSError, 'cleanup failed'):
                apply_git_source(self.package, 'git+https://example.com/demo.git@devel', self.source, [])

        self.package.refresh_from_db()
        self.dependent.refresh_from_db()
        self.assertEqual(self.package.git_requirement, '')
        self.assertEqual(self.package.build_status, 'failed')
        self.assertEqual(self.dependent.build_status, 'failed')
        self.assertIn('cleanup failed', self.dependent.build_error_message)
        self.assertFalse((self.root / 'package_builds' / str(self.dependent.pk) / 'built.rpm').exists())
