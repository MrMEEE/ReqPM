from pathlib import Path
from tempfile import TemporaryDirectory

from django.conf import settings
from django.test import SimpleTestCase, override_settings

from backend.apps.packages.artifact_paths import (
    project_repository_root, release_repository_root, retain_rpm_results,
)


class RetainedArtifactTests(SimpleTestCase):
    def test_only_rpm_outputs_survive_scratch_removal(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            scratch, results = root / 'scratch', root / 'results'
            build = scratch / 'package_builds' / '12'
            srpm = build / 'SRPMS' / 'sample.src.rpm'
            rpm = build / 'RPMS' / 'sample.noarch.rpm'
            for path in (srpm, rpm):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(path.name.encode())
            (build / 'source.tar.gz').write_bytes(b'source')
            with override_settings(REQPM={
                **settings.REQPM, 'BUILD_DIR': str(scratch),
                'RETAINED_ARTIFACTS_DIR': str(results),
            }):
                saved_srpm, saved_rpms = retain_rpm_results(str(srpm), [str(rpm)])
            self.assertEqual(Path(saved_srpm).read_bytes(), b'sample.src.rpm')
            self.assertEqual(Path(saved_rpms[0]).read_bytes(), b'sample.noarch.rpm')
            self.assertEqual({p.name for p in results.rglob('*') if p.is_file()},
                             {'sample.src.rpm', 'sample.noarch.rpm'})

    def test_rejects_files_outside_scratch_and_non_rpms(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            scratch = root / 'scratch'
            scratch.mkdir()
            outside = root / 'outside.rpm'
            outside.write_bytes(b'rpm')
            source = scratch / 'source.tar.gz'
            source.write_bytes(b'source')
            with override_settings(REQPM={
                **settings.REQPM, 'BUILD_DIR': str(scratch),
                'RETAINED_ARTIFACTS_DIR': str(root / 'results'),
            }):
                with self.assertRaises(ValueError):
                    retain_rpm_results(str(outside), [])
                with self.assertRaises(ValueError):
                    retain_rpm_results(None, [str(source)])

    def test_repository_roots_can_be_separate_from_scratch(self):
        with override_settings(REQPM={
            **settings.REQPM, 'BUILD_DIR': '/tmp/scratch',
            'PROJECT_REPOSITORY_DIR': '/data/projects',
            'RELEASE_REPOSITORY_DIR': '/data/releases',
        }):
            self.assertEqual(project_repository_root(3), Path('/data/projects/3'))
            self.assertEqual(release_repository_root(4), Path('/data/releases/4/repo'))
