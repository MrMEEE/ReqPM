import hashlib
import io
import subprocess
import tarfile
import tempfile
from pathlib import Path
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from backend.apps.packages.models import Package, PackageDependency, SpecFileRevision
from backend.apps.projects.dependency_cycles import _components, _patched_spec
from backend.apps.projects.models import Project


class DependencyCycleGraphTests(TestCase):
    def test_components_include_self_and_overlapping_cycles(self):
        edges = [(1, 2), (2, 1), (2, 3), (3, 2), (4, 4), (5, 6)]
        components = {frozenset(c) for c in _components(range(1, 7), edges)}
        self.assertEqual(components, {frozenset({1, 2, 3}), frozenset({4})})

    def test_deep_graph_does_not_depend_on_python_recursion_limit(self):
        nodes = range(2500)
        edges = [(i, i + 1) for i in range(2499)] + [(2499, 0)]
        self.assertEqual(len(_components(nodes, edges)[0]), 2500)


class DependencyCycleApiTests(TestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_user(username='cycle-owner', email='cycle-owner@example.com')
        self.other_user = get_user_model().objects.create_user(username='cycle-other', email='cycle-other@example.com')
        self.project = Project.objects.create(name='cycles', owner=self.owner, rhel_version='10')
        self.other_project = Project.objects.create(name='other', owner=self.other_user)
        self.sbom = Package.objects.create(
            project=self.project, name='python-sbom-backend', version='0.1.1',
            build_status='dep_build_pending',
        )
        self.uv = Package.objects.create(
            project=self.project, name='uv-build', version='0.13.17', build_status='dep_build_pending',
        )
        self.flit = Package.objects.create(
            project=self.project, name='flit-core', version='3.12.0', build_status='completed',
        )
        self.outside = Package.objects.create(project=self.other_project, name='outside')
        PackageDependency.objects.create(package=self.sbom, depends_on=self.uv, dependency_type='build')
        PackageDependency.objects.create(package=self.uv, depends_on=self.sbom, dependency_type='build')
        PackageDependency.objects.create(package=self.uv, depends_on=self.outside, dependency_type='build')
        PackageDependency.objects.create(package=self.outside, depends_on=self.uv, dependency_type='build')
        self.spec = SpecFileRevision.objects.create(
            package=self.sbom, content='Name: python3-sbom-backend\n%prep\n%setup -q\n%build\necho build\n',
            created_by=self.owner,
        )
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.settings_override = self.settings(REQPM={**settings.REQPM, 'BUILD_DIR': self.temp.name})
        self.settings_override.enable()
        self.addCleanup(self.settings_override.disable)
        archive = Path(self.temp.name) / 'sources/python-sbom-backend/python_sbom_backend-0.1.1.tar.gz'
        archive.parent.mkdir(parents=True)
        with tarfile.open(archive, 'w:gz') as tar:
            for name, content in {
                'pyproject.toml': '[build-system]\nbuild-backend = "uv_build"\nrequires = ["uv-build>=0.13,<0.14"]\n',
                'src/python_sbom_backend/__init__.py': '',
                'src/python_sbom_backend/_backend.py': '',
            }.items():
                data = content.encode()
                info = tarfile.TarInfo('python_sbom_backend-0.1.1/' + name)
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
        digest = hashlib.sha256(archive.read_bytes()).hexdigest()
        self.hash_patch = patch('backend.apps.projects.dependency_cycles._SBOM_SOURCE_SHA256', digest)
        self.hash_patch.start()
        self.addCleanup(self.hash_patch.stop)
        self.client = APIClient()
        self.client.force_authenticate(self.owner)
        self.url = f'/api/projects/{self.project.pk}/dependency-cycles/'
        self.apply_url = f'/api/projects/{self.project.pk}/apply-dependency-cycle-fix/'

    def get_suggestion(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data['cycles']), 1)
        cycle = response.data['cycles'][0]
        self.assertEqual({p['id'] for p in cycle['packages']}, {self.sbom.pk, self.uv.pk})
        self.assertEqual(len(cycle['edges']), 2)
        return cycle['suggestions'][0]

    def test_cycle_is_project_scoped_and_fix_includes_reviewable_diff(self):
        suggestion = self.get_suggestion()
        self.assertEqual(suggestion['revision_id'], self.spec.pk)
        self.assertIn('flit_core.buildapi', suggestion['diff'])
        self.assertIn('SBOM generation remains enabled', suggestion['description'])
        self.client.force_authenticate(self.other_user)
        self.assertEqual(self.client.get(self.url).status_code, 404)

    def test_fix_applies_reviewed_spec_replaces_edge_and_queues_build(self):
        suggestion = self.get_suggestion()
        with (
            patch('backend.apps.packages.tasks.log_package'),
            patch('backend.apps.packages.tasks.send_package_update'),
            patch('backend.apps.packages.tasks.mark_dependents_waiting_for_rebuild'),
            patch('backend.apps.packages.tasks.build_single_package_task.delay') as queue,
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = self.client.post(self.apply_url, {
                'package_id': self.sbom.pk, 'revision_id': suggestion['revision_id'],
                'fix_id': suggestion['id'],
            }, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.sbom.refresh_from_db()
        self.assertEqual(self.sbom.build_status, 'pending')
        self.assertIn('flit_core.buildapi', self.sbom.spec_revisions.order_by('-pk').first().content)
        self.assertFalse(PackageDependency.objects.filter(package=self.sbom, depends_on=self.uv).exists())
        self.assertTrue(PackageDependency.objects.filter(
            package=self.sbom, depends_on=self.flit, dependency_type='build',
        ).exists())
        queue.assert_called_once_with(self.sbom.pk)
        self.assertEqual(self.client.get(self.url).data['cycles'], [])

    def test_stale_spec_or_changed_source_cannot_be_applied(self):
        suggestion = self.get_suggestion()
        SpecFileRevision.objects.create(package=self.sbom, content=self.spec.content + '\n# edited\n')
        payload = {'package_id': self.sbom.pk, 'revision_id': suggestion['revision_id'], 'fix_id': suggestion['id']}
        self.assertEqual(self.client.post(self.apply_url, payload, format='json').status_code, 409)
        self.assertTrue(PackageDependency.objects.filter(package=self.sbom, depends_on=self.uv).exists())
        archive = Path(self.temp.name) / 'sources/python-sbom-backend/python_sbom_backend-0.1.1.tar.gz'
        archive.write_bytes(b'changed source')
        self.assertEqual(self.client.get(self.url).data['cycles'][0]['suggestions'], [])

    def test_no_fix_for_runtime_edge_or_unbuilt_flit(self):
        PackageDependency.objects.filter(package=self.sbom, depends_on=self.uv).update(dependency_type='both')
        self.assertEqual(self.client.get(self.url).data['cycles'][0]['suggestions'], [])
        PackageDependency.objects.filter(package=self.sbom, depends_on=self.uv).update(dependency_type='build')
        self.flit.build_status = 'failed'
        self.flit.save()
        self.assertEqual(self.client.get(self.url).data['cycles'][0]['suggestions'], [])

    def test_fix_is_not_offered_if_it_would_create_another_cycle(self):
        PackageDependency.objects.create(package=self.flit, depends_on=self.sbom, dependency_type='build')
        self.assertEqual(self.client.get(self.url).data['cycles'][0]['suggestions'], [])

    def test_fix_is_rejected_if_package_started_building(self):
        suggestion = self.get_suggestion()
        self.sbom.build_status = 'building'
        self.sbom.save()
        response = self.client.post(self.apply_url, {
            'package_id': self.sbom.pk, 'revision_id': suggestion['revision_id'],
            'fix_id': suggestion['id'],
        }, format='json')
        self.assertEqual(response.status_code, 409)
        self.assertTrue(PackageDependency.objects.filter(package=self.sbom, depends_on=self.uv).exists())
        self.assertEqual(self.sbom.spec_revisions.count(), 1)

    def test_patch_commands_change_only_expected_pyproject_lines(self):
        updated = _patched_spec(self.spec.content)
        self.assertIsNotNone(updated)
        if updated is None:
            self.fail('Expected a spec patch')
        patch_script = updated.split('# ReqPM: bootstrap', 1)[1].split('\n%build', 1)[0]
        project_dir = Path(self.temp.name) / 'python_sbom_backend-0.1.1'
        project_dir.mkdir()
        pyproject = project_dir / 'pyproject.toml'
        pyproject.write_text('[build-system]\nbuild-backend = "uv_build"\nrequires = ["uv-build>=0.13,<0.14"]\n')
        script = '# ReqPM: bootstrap' + patch_script
        script = script.replace('%{_builddir}', self.temp.name).replace('%{version}', '0.1.1')
        subprocess.run(['bash', '-e', '-c', script], check=True)
        self.assertEqual(
            pyproject.read_text(),
            '[build-system]\nbuild-backend = "flit_core.buildapi"\nrequires = ["flit_core>=3.12,<4"]\n',
        )
        self.assertNotEqual(subprocess.run(['bash', '-e', '-c', script], capture_output=True).returncode, 0)
