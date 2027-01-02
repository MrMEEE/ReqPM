import json
import re
import shutil
import subprocess
import tarfile
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from backend.apps.packages.models import Package, SpecFileRevision
from backend.apps.projects.models import Project
from backend.apps.releases import resource_templates, spec_templates, tasks
from backend.apps.releases.models import Release, ReleaseBuild, rpm_version_from_ref
from backend.apps.releases.resource_templates import TemplateError

PYPROJECT = """[project]
name = "demoapp"
version = "0.0.0"
license = "Apache-2.0"
"""


def _git(cwd, *args):
    subprocess.run(['git', *args], cwd=cwd, check=True, capture_output=True,
                   env={'GIT_AUTHOR_NAME': 't', 'GIT_AUTHOR_EMAIL': 't@x', 'GIT_COMMITTER_NAME': 't',
                        'GIT_COMMITTER_EMAIL': 't@x', 'HOME': str(cwd), 'PATH': '/usr/bin:/bin'})


class ReleaseTestBase(TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='reqpm-release-test-'))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        override = override_settings(REQPM={**settings.REQPM, 'BUILD_DIR': str(self.tmp / 'build')})
        override.enable()
        self.addCleanup(override.disable)

        self.user = get_user_model().objects.create_user(username='rel-owner', email='rel@example.com',
                                                         password='pw')
        self.project = Project.objects.create(name='rel-deps', owner=self.user,
                                              git_url='https://example.com/deps.git', rhel_version='9')

        self.source = self.tmp / 'demoapp'
        self.source.mkdir()
        (self.source / 'pyproject.toml').write_text(PYPROJECT)
        (self.source / 'demoapp.py').write_text('print("hi")\n')
        _git(self.source, 'init', '-q', '-b', 'main')
        _git(self.source, 'add', '.')
        _git(self.source, 'commit', '-q', '-m', 'init')
        _git(self.source, 'tag', '1.0.0')

    def make_release(self, **kwargs):
        values = dict(name='demoapp', project=self.project, owner=self.user,
                      git_url=str(self.source), version='1.0.0')
        values.update(kwargs)
        release = Release.objects.create(**values)
        tasks.ensure_release_package(release)
        return release


class SpecHelpersTests(TestCase):
    def test_rpm_version_from_ref(self):
        self.assertEqual(rpm_version_from_ref('v24.6.1'), '24.6.1')
        self.assertEqual(rpm_version_from_ref('release/1.2-rc1'), 'release_1.2_rc1')

    def test_set_spec_version_resets_release_and_adds_changelog(self):
        spec = 'Name: x\nVersion:        1.0\nRelease:        3%{?dist}\n\n%changelog\n* old entry\n'
        result = tasks.set_spec_version(spec, '2.0', 'Update to 2.0')
        self.assertIn('Version:        2.0\n', result)
        self.assertIn('Release:        1%{?dist}\n', result)
        self.assertRegex(result, r'%changelog\n\* .* - 2\.0-1\n- Update to 2\.0\n\n\* old entry')
        self.assertEqual(tasks.set_spec_version(result, '2.0', 'again'), result)


class PrepareReleaseSourcesTests(ReleaseTestBase):
    def test_generates_spec_and_tarball(self):
        release = self.make_release()
        revision, commit = tasks.prepare_release_sources(release)

        self.assertEqual(len(commit), 40)
        self.assertIn('Name:           demoapp', revision.content)
        self.assertIn('License:        Apache-2.0', revision.content)
        self.assertIn('%package -n python3-demoapp', revision.content)
        tarball = self.tmp / 'build' / 'sources' / 'demoapp' / 'demoapp-1.0.0.tar.gz'
        self.assertTrue(tarball.is_file())
        with tarfile.open(tarball) as tar:
            self.assertIn('demoapp-1.0.0/pyproject.toml', tar.getnames())
        release.package.refresh_from_db()
        self.assertTrue(release.package.source_fetched)

    def test_keeps_fixed_spec_on_new_version(self):
        release = self.make_release()
        revision, _ = tasks.prepare_release_sources(release)
        fixed = SpecFileRevision.objects.create(
            package=release.package, content=revision.content.replace('BuildArch:', '# fixed\nBuildArch:'),
            commit_message='manual fix',
        )
        (self.source / 'demoapp.py').write_text('print("v2")\n')
        _git(self.source, 'commit', '-qam', 'v2')
        _git(self.source, 'tag', 'v1.1.0')

        release.version = '1.1.0'
        release.git_ref = 'v1.1.0'
        release.save()
        new_revision, _ = tasks.prepare_release_sources(release, changelog_note='Update to 1.1.0')

        self.assertNotEqual(new_revision.id, fixed.id)
        self.assertIn('# fixed', new_revision.content)
        self.assertIn('Version:        1.1.0', new_revision.content)
        self.assertIn('- Update to 1.1.0', new_revision.content)
        self.assertTrue((self.tmp / 'build' / 'sources' / 'demoapp' / 'demoapp-1.1.0.tar.gz').is_file())
        self.assertFalse((self.tmp / 'build' / 'sources' / 'demoapp' / 'demoapp-1.0.0.tar.gz').exists())

        reseeded, _ = tasks.prepare_release_sources(release, reseed=True)
        self.assertNotIn('# fixed', reseeded.content)

    def test_branch_ref_builds_snapshot_version(self):
        (self.source / 'demoapp.py').write_text('print("next")\n')
        _git(self.source, 'commit', '-qam', 'next')
        release = self.make_release(version='main', git_ref='main')
        revision, commit = tasks.prepare_release_sources(release)

        release.package.refresh_from_db()
        version = release.package.version
        self.assertRegex(version, rf'^1\.0\.0\^\d{{8}}git{commit[:7]}$')
        self.assertIn(f'Version:        {version}\n', revision.content)
        self.assertIn('%global pyversion 1.0.0.post1\n', revision.content)
        self.assertIn('SETUPTOOLS_SCM_PRETEND_VERSION=%{pyversion}', revision.content)
        self.assertTrue((self.tmp / 'build' / 'sources' / 'demoapp' / f'demoapp-{version}.tar.gz').is_file())

        # ensure_release_package must not reset the snapshot version back to the branch name
        tasks.ensure_release_package(release)
        release.package.refresh_from_db()
        self.assertEqual(release.package.version, version)

    def test_python_version_for(self):
        self.assertEqual(tasks.python_version_for('24.6.1'), '24.6.1')
        self.assertEqual(tasks.python_version_for('1.2_rc1'), '1.2rc1')
        self.assertEqual(tasks.python_version_for('1.2^20260101gitabc1234'), '1.2')

    def test_unknown_ref_fails(self):
        release = self.make_release(version='9.9.9')
        with self.assertRaisesRegex(tasks.ReleaseError, "Git ref '9.9.9' not found"):
            tasks.prepare_release_sources(release)

    def test_spec_repo_is_used(self):
        spec_repo = self.tmp / 'specs'
        spec_repo.mkdir()
        (spec_repo / 'demoapp.spec').write_text('Name: demoapp\nVersion: 0.1\nRelease: 5\n%description\nx\n')
        (spec_repo / 'demoapp.service').write_text('[Unit]\n')
        (spec_repo / 'branding').mkdir()
        (spec_repo / 'branding' / 'logo.png').write_bytes(b'logo')
        _git(spec_repo, 'init', '-q', '-b', 'main')
        _git(spec_repo, 'add', '.')
        _git(spec_repo, 'commit', '-q', '-m', 'spec')

        release = self.make_release(spec_repo_url=str(spec_repo))
        revision, _ = tasks.prepare_release_sources(release)
        self.assertIn('Version: 1.0.0', revision.content)
        self.assertIn('Release: 1%{?dist}', revision.content)
        self.assertTrue((self.tmp / 'build' / 'sources' / 'demoapp' / 'demoapp.service').is_file())
        archive = self.tmp / 'build' / 'sources' / 'demoapp' / 'release-resources.tar.gz'
        with tarfile.open(archive) as resources:
            self.assertEqual(resources.extractfile('release-resources/branding/logo.png').read(), b'logo')
            self.assertIn('release-resources/demoapp.spec', resources.getnames())
            self.assertFalse(any('.git' in Path(name).parts for name in resources.getnames()))
            self.assertEqual({(member.uid, member.gid, member.uname, member.gname)
                              for member in resources.getmembers()}, {(0, 0, '', '')})

    def test_release_resources_reject_symlinks(self):
        resources = self.tmp / 'resources'
        resources.mkdir()
        (resources / 'outside').symlink_to(self.source / 'demoapp.py')
        with self.assertRaisesRegex(tasks.ReleaseError, 'Unsupported release resource'):
            tasks._archive_release_resources(resources, self.tmp / 'resources.tar.gz')

    def _add_dep_packages(self):
        Package.objects.create(project=self.project, name='Django_Ansible.Base', version='1.0',
                               build_status='completed')
        Package.objects.create(project=self.project, name='uwsgi', version='2.0', build_status='completed')
        Package.objects.create(project=self.project, name='broken', version='1.0', build_status='failed')

    def test_managed_requires_cover_packages_provided_by_the_distribution(self):
        self._add_dep_packages()
        Package.objects.create(project=self.project, name='psycopg', version='3.2', build_status='not_required',
                               distribution_selection={'provider': {'name': 'python3-psycopg3'}})
        spec = spec_templates.apply_managed_blocks(
            '# ReqPM:project-requires-begin\n# ReqPM:project-requires-end\n', self.make_release())
        self.assertIn('Requires:       python3dist(psycopg)\n', spec)
        self.assertIn('Requires:       python3dist(uwsgi)\n', spec)
        self.assertNotIn('python3dist(broken)', spec)

    def _resources_repo(self, manifest=True, spec=None):
        repo = self.tmp / 'resources-repo'
        (repo / 'reqpm').mkdir(parents=True)
        (repo / 'demo.spec').write_text(spec or (
            '%global component_version 1\n'
            'Name: demoapp\nVersion: 0.1\nRelease: 1\n'
            '# ReqPM:project-requires-begin\n# ReqPM:project-requires-end\n'
            '%description\nx\n'
        ))
        (repo / 'reqpm' / 'prepare.sh').write_text('echo prepare\n')
        (repo / 'reqpm' / 'test.sh').write_text('echo test\n')
        if manifest:
            (repo / 'reqpm.yaml').write_text(
                'templates:\n'
                '  demo:\n'
                '    label: Demo app\n'
                '    spec: demo.spec\n'
                '    parameters:\n'
                "      component_ref: {label: Component ref, default: main}\n"
                '    prepare: {script: reqpm/prepare.sh, packages: [git-core]}\n'
                '    test: {script: reqpm/test.sh, web: {port: 8443, health_path: /ping, username: root}}\n'
            )
        _git(repo, 'init', '-q', '-b', 'main')
        _git(repo, 'add', '.')
        _git(repo, 'commit', '-qm', 'resources')
        return repo

    def test_resource_template_is_loaded_and_queues_prepare(self):
        self._add_dep_packages()
        release = self.make_release(spec_repo_url=str(self._resources_repo()))
        build = ReleaseBuild.objects.create(release=release, version=release.version)
        revision, _ = tasks.prepare_release_sources(release, build=build)
        self.assertIn('Requires:       python3dist(django-ansible-base)\n', revision.content)
        self.assertNotIn('python3dist(broken)', revision.content)
        build.refresh_from_db()
        self.assertEqual(build.template['label'], 'Demo app')
        self.assertEqual(build.template['test']['script'], 'echo test\n')
        prepare = json.loads((self.tmp / 'build' / 'sources' / 'demoapp' / tasks.PREPARE_FILE).read_text())
        self.assertEqual(prepare['script'], 'echo prepare\n')
        self.assertEqual(prepare['environment'],
                         {'REQPM_VERSION': '1.0.0', 'REQPM_PARAM_COMPONENT_REF': 'main'})

        release.template_parameters = {'component_ref': 'v2'}
        release.save()
        tasks.prepare_release_sources(release)
        prepare = json.loads((self.tmp / 'build' / 'sources' / 'demoapp' / tasks.PREPARE_FILE).read_text())
        self.assertEqual(prepare['environment']['REQPM_PARAM_COMPONENT_REF'], 'v2')

    def test_unknown_resource_template_fails(self):
        release = self.make_release(spec_repo_url=str(self._resources_repo()), spec_template='other')
        with self.assertRaisesRegex(TemplateError, 'not defined'):
            tasks.prepare_release_sources(release)

    def test_renders_resources_before_archiving_and_preserves_spec_fixes(self):
        repo = self._resources_repo(manifest=False)
        (repo / 'demo.spec').unlink()
        (repo / 'demo.spec.in').write_text(
            'Name: @REQPM_NAME@\nVersion: @REQPM_VERSION@\nRelease: 1\n'
            '%global pyversion @REQPM_PYTHON_VERSION@\nRequires: podman\n'
            '# ReqPM:project-requires-begin\n# ReqPM:project-requires-end\n'
            '%description\nx\n%install\nmake install\n')
        (repo / 'demo.service.in').write_text('User=@REQPM_VALUE_ACCOUNT@\nRef=@REQPM_PARAM_REF@\n')
        (repo / 'reqpm.yaml').write_text(
            'templates:\n  demo:\n    spec: demo.spec\n'
            '    render: {demo.spec.in: demo.spec, demo.service.in: demo.service}\n'
            '    values: {account: demo}\n'
            '    parameters:\n      ref: {default: main, pattern: "[a-z0-9]+"}\n')
        _git(repo, 'add', '-A')
        _git(repo, 'commit', '-qm', 'templates')
        self._add_dep_packages()
        release = self.make_release(spec_repo_url=str(repo), template_parameters={'ref': 'v2'})
        revision, _ = tasks.prepare_release_sources(release)
        self.assertIn('Requires: podman', revision.content)
        self.assertIn('Requires:       python3dist(django-ansible-base)', revision.content)
        self.assertIn('%global pyversion 1.0.0', revision.content)
        self.assertNotIn('@REQPM_', revision.content)
        sources = self.tmp / 'build' / 'sources' / 'demoapp'
        self.assertEqual((sources / 'demo.service').read_text(), 'User=demo\nRef=v2\n')
        self.assertFalse((sources / 'demo.service.in').exists())
        with tarfile.open(sources / 'release-resources.tar.gz') as archive:
            self.assertEqual(archive.extractfile('release-resources/demo.service').read(),
                             b'User=demo\nRef=v2\n')
        SpecFileRevision.objects.create(
            package=release.package, content=revision.content.replace('make install', 'make install FIXED=1'))
        latest, _ = tasks.prepare_release_sources(release)
        self.assertIn('make install FIXED=1', latest.content)

    def test_invalid_resource_placeholders_and_parameter_values_fail(self):
        repo = self.tmp / 'render'
        repo.mkdir()
        (repo / 'spec.in').write_text('Version: @REQPM_MISSING@\n')
        (repo / 'reqpm.yaml').write_text(
            'templates:\n  demo:\n    spec: demo.spec\n'
            '    render: {spec.in: demo.spec}\n'
            '    parameters:\n      ref: {default: main, pattern: "[a-z]+"}\n')
        template = resource_templates.load_templates(repo)['demo']
        with self.assertRaisesRegex(TemplateError, 'undefined template value'):
            resource_templates.render_resources(repo, template, {})
        self.assertFalse((repo / 'demo.spec').exists())
        with self.assertRaisesRegex(TemplateError, 'Invalid value'):
            resource_templates.snapshot(repo, template, {'ref': 'main;bad'})
        (repo / 'spec.in').write_text('Version: @REQPM_version@\n')
        with self.assertRaisesRegex(TemplateError, 'malformed'):
            resource_templates.render_resources(repo, template, {})
        for destination in ('../outside.spec', '/outside.spec', 'spec.in'):
            with self.subTest(destination=destination):
                (repo / 'reqpm.yaml').write_text(
                    f'templates:\n  demo:\n    render: {{spec.in: {destination}}}\n')
                with self.assertRaises(TemplateError):
                    resource_templates.load_templates(repo)

    def test_update_dependencies_keeps_the_rest_of_the_saved_spec(self):
        repo = self._resources_repo(manifest=False, spec=(
            'Name: demoapp\nVersion: 0.1\nRelease: 1\nRequires: first\n'
            '%description\nx\n%install\nmake install\n'
        ))
        release = self.make_release(spec_repo_url=str(repo))
        revision, _ = tasks.prepare_release_sources(release)
        SpecFileRevision.objects.create(
            package=release.package, commit_message='Manual fix',
            content=revision.content.replace('make install', 'make install FIXED=1'),
        )
        (repo / 'demo.spec').write_text(
            (repo / 'demo.spec').read_text().replace('Requires: first', 'Requires: second')
            .replace('make install', 'make all'))
        _git(repo, 'commit', '-qam', 'change')

        kept, _ = tasks.prepare_release_sources(release)
        self.assertIn('Requires: first\n', kept.content)

        updated, _ = tasks.prepare_release_sources(release, update_dependencies=True)
        self.assertIn('Requires: second\n', updated.content)
        self.assertNotIn('Requires: first', updated.content)
        self.assertIn('make install FIXED=1', updated.content)
        self.assertIn('Version: 1.0.0', updated.content)
        self.assertTrue(updated.commit_message.startswith('Update dependencies: Release resources from'))

    def test_resources_without_manifest_only_use_the_spec(self):
        release = self.make_release(spec_repo_url=str(self._resources_repo(manifest=False)))
        build = ReleaseBuild.objects.create(release=release, version=release.version)
        tasks.prepare_release_sources(release, build=build)
        self.assertIsNone(build.template)
        self.assertFalse((self.tmp / 'build' / 'sources' / 'demoapp' / tasks.PREPARE_FILE).exists())

    def _run_prepare(self, outputs, success=True):
        release = self.make_release(spec_repo_url=str(self._resources_repo()))
        build = ReleaseBuild.objects.create(release=release, version=release.version)
        revision, _ = tasks.prepare_release_sources(release, build=build)

        def prepare(output_dir, **kwargs):
            if success:
                Path(output_dir).mkdir()
                for name, content in outputs.items():
                    (Path(output_dir) / name).write_text(content)
            return success, 'script log\nboom'

        builder = MagicMock()
        builder.prepare.side_effect = prepare
        sources = self.tmp / 'build' / 'sources' / 'demoapp'
        return release.package, revision, sources, builder

    def test_prepare_outputs_become_sources_macros_and_details(self):
        package, revision, sources, builder = self._run_prepare({
            'vendored.tar.gz': 'data', 'reqpm-macros': 'component_version 2.5\n',
            'reqpm-info': 'Component: 2.5 (v2.5)\n',
        })
        updated = tasks.run_release_prepare(package, revision, sources, builder, 'centos-stream-10-x86_64')
        self.assertIn('%global component_version 2.5\n', updated.content)
        self.assertEqual((sources / 'vendored.tar.gz').read_text(), 'data')
        self.assertFalse((sources / 'reqpm-macros').exists())
        self.assertFalse((sources / tasks.PREPARE_FILE).exists())
        build = package.owning_release.latest_build
        self.assertEqual(build.details, {'Component': '2.5 (v2.5)'})
        self.assertEqual(build.spec_revision, updated)
        # Prepared sources are not prepared again.
        tasks.run_release_prepare(package, updated, sources, builder, 'centos-stream-10-x86_64')
        builder.prepare.assert_called_once()

    def test_prepare_failure_is_reported_and_retried(self):
        package, revision, sources, builder = self._run_prepare({}, success=False)
        with self.assertRaisesRegex(tasks.ReleaseError, 'boom'):
            tasks.run_release_prepare(package, revision, sources, builder, 'centos-stream-10-x86_64')
        self.assertTrue((sources / tasks.PREPARE_FILE).exists())

    def test_prepare_cannot_replace_release_sources(self):
        package, revision, sources, builder = self._run_prepare({'demoapp-1.0.0.tar.gz': 'evil'})
        with self.assertRaisesRegex(tasks.ReleaseError, 'overwrite'):
            tasks.run_release_prepare(package, revision, sources, builder, 'centos-stream-10-x86_64')


class ReleaseExclusionTests(ReleaseTestBase):
    def test_release_package_excluded_from_project_queries(self):
        Package.objects.create(project=self.project, name='six', version='1.0')
        release = self.make_release()
        self.assertTrue(release.package.is_release)
        names = set(self.project.packages.exclude_releases().values_list('name', flat=True))
        self.assertEqual(names, {'six'})

        from backend.apps.projects.serializers import ProjectListSerializer
        self.assertEqual(ProjectListSerializer().get_package_count(self.project), 1)


class AssembleRepoTests(ReleaseTestBase):
    def _fake_rpm(self, directory: Path, name: str) -> Path:
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / name
        path.write_bytes(b'not really an rpm')
        return path

    @patch('backend.apps.releases.tasks.find_unmet_python_requires', return_value=['python3dist(missing)'])
    @patch('backend.apps.releases.tasks.subprocess.run')
    def test_repo_contains_release_and_project_rpms(self, run, _unmet):
        run.return_value = subprocess.CompletedProcess([], 0, '', '')
        dep_dir = self.tmp / 'results' / 'six'
        dep_rpm = self._fake_rpm(dep_dir, 'python3-six-1.0-1.el9.noarch.rpm')
        self._fake_rpm(dep_dir, 'python3-six-1.0-1.el9.src.rpm')
        self._fake_rpm(dep_dir, 'python3-six-debuginfo-1.0-1.el9.x86_64.rpm')
        self._fake_rpm(dep_dir, 'python3-six-1.0-1.el8.noarch.rpm')
        Package.objects.create(project=self.project, name='six', version='1.0',
                               build_status='completed', rpm_path=str(dep_rpm))
        Package.objects.create(project=self.project, name='psycopg', version='3.2', build_status='not_required',
                               distribution_selection={'provider': {'name': 'python3-psycopg3'}})

        release = self.make_release()
        rel_rpm = self._fake_rpm(self.tmp / 'results' / 'demoapp', 'demoapp-1.0.0-1.el9.noarch.rpm')
        build = ReleaseBuild.objects.create(release=release, version='1.0.0', rhel_version='9',
                                            status=ReleaseBuild.Status.BUILDING)
        tasks.on_release_package_built(release.package.id, [str(rel_rpm)], None, '9')

        build.refresh_from_db()
        release.refresh_from_db()
        self.assertEqual(build.status, ReleaseBuild.Status.COMPLETED)
        self.assertEqual(release.status, Release.Status.COMPLETED)
        packages = sorted(p.name for p in (Path(build.repo_path) / 'Packages').iterdir())
        self.assertEqual(packages, ['demoapp-1.0.0-1.el9.noarch.rpm', 'python3-six-1.0-1.el9.noarch.rpm'])
        self.assertEqual(build.repo_package_count, 2)
        self.assertEqual(build.unmet_requires, ['python3dist(missing)'])
        self.assertEqual(_unmet.call_args.args[2], {'psycopg'})
        latest = self.tmp / 'build' / 'releases' / str(release.id) / 'repo' / 'latest'
        self.assertEqual(latest.resolve(), (self.tmp / 'build' / 'releases' / str(release.id) / 'repo' / '1.0.0').resolve())
        self.assertTrue(self.project.repositories.filter(name='release-demoapp').exists())

    @patch('backend.apps.releases.tasks._rpm_query')
    def test_requirements_provided_by_the_distribution_are_not_unmet(self, query):
        query.side_effect = [
            ['python3dist(psycopg) >= 3', 'python3dist(six)', 'python3dist(missing)'],
            ['python3dist(six) = 1.0'],
        ]
        unmet = tasks.find_unmet_python_requires([Path('demoapp.rpm')], [Path('six.rpm')], frozenset({'psycopg'}))
        self.assertEqual(unmet, ['python3dist(missing)'])

    def test_collect_project_rpms_uses_project_local_repo(self):
        local = self.tmp / 'build' / 'projects' / str(self.project.id) / 'el9'
        self._fake_rpm(local, 'python3-attrs-23.1-1.el9.noarch.rpm')
        self._fake_rpm(local, 'python3-attrs-23.1-1.el9.src.rpm')
        self._fake_rpm(local, 'python3-attrs-debugsource-23.1-1.el9.x86_64.rpm')
        # Scratch build dir that no longer exists must not hide the repo copy
        Package.objects.create(project=self.project, name='attrs', version='23.1', build_status='completed',
                               rpm_path=str(self.tmp / 'gone' / 'python3-attrs-23.1-1.el9.noarch.rpm'))
        names = [p.name for p in tasks.collect_project_rpms(self.project.id, '9')]
        self.assertEqual(names, ['python3-attrs-23.1-1.el9.noarch.rpm'])

    @patch('backend.apps.releases.tasks.find_unmet_python_requires', return_value=[])
    @patch('backend.apps.releases.tasks.subprocess.run')
    def test_reassembly_updates_latest_completed_release_status(self, run, _unmet):
        run.return_value = subprocess.CompletedProcess([], 0, '', '')
        release = self.make_release(status=Release.Status.COMPLETED,
                                    status_message='Repository ready with 10 package(s); 240 unmet')
        rpm = self._fake_rpm(self.tmp / 'rpms', 'demoapp-1.0.0-1.el9.noarch.rpm')
        build = ReleaseBuild.objects.create(
            release=release, version='1.0.0', rhel_version='9',
            status=ReleaseBuild.Status.COMPLETED, rpm_files=[str(rpm)],
        )
        tasks.assemble_release_repo(release, build)
        release.refresh_from_db()
        self.assertEqual(release.status_message, 'Repository ready with 1 package(s)')

    @patch('backend.apps.releases.tasks.find_unmet_python_requires', return_value=[])
    @patch('backend.apps.releases.tasks.subprocess.run')
    def test_reassembling_old_build_does_not_change_current_status(self, run, _unmet):
        run.return_value = subprocess.CompletedProcess([], 0, '', '')
        release = self.make_release(status=Release.Status.BUILDING, status_message='Building')
        rpm = self._fake_rpm(self.tmp / 'rpms', 'demoapp-1.0.0-1.el9.noarch.rpm')
        old = ReleaseBuild.objects.create(
            release=release, version='1.0.0', rhel_version='9',
            status=ReleaseBuild.Status.COMPLETED, rpm_files=[str(rpm)],
        )
        ReleaseBuild.objects.create(release=release, version='2.0.0', rhel_version='9',
                                    status=ReleaseBuild.Status.BUILDING)
        tasks.assemble_release_repo(release, old)
        release.refresh_from_db()
        self.assertEqual(release.status, Release.Status.BUILDING)
        self.assertEqual(release.status_message, 'Building')

    def _completed_build(self, release):
        rpm = self._fake_rpm(self.tmp / 'rpms', 'demoapp-1.0.0-1.el9.noarch.rpm')
        return ReleaseBuild.objects.create(
            release=release, version='1.0.0', rhel_version='9',
            status=ReleaseBuild.Status.COMPLETED, rpm_files=[str(rpm)],
        )

    @patch('backend.apps.releases.tasks.subprocess.run')
    def test_built_requirement_is_added_to_the_release_repository_lacking_it(self, run):
        run.return_value = subprocess.CompletedProcess([], 0, '', '')
        release = self.make_release(status=Release.Status.COMPLETED)
        build = self._completed_build(release)
        with patch('backend.apps.releases.tasks.find_unmet_python_requires', return_value=['python3dist(six)']):
            tasks.assemble_release_repo(release, build)
        local = self.tmp / 'build' / 'projects' / str(self.project.id) / 'el9'
        self._fake_rpm(local, 'python3-six-1.0-1.el9.noarch.rpm')
        added = Path(build.repo_path) / 'Packages' / 'python3-six-1.0-1.el9.noarch.rpm'

        # The repository stays a snapshot for packages it is not waiting for.
        tasks.refresh_release_repositories(
            Package.objects.create(project=self.project, name='attrs', version='23.1', build_status='completed'))
        self.assertFalse(added.exists())

        with patch('backend.apps.releases.tasks.find_unmet_python_requires', return_value=[]):
            tasks.refresh_release_repositories(
                Package.objects.create(project=self.project, name='Six', version='1.0', build_status='completed'))
        build.refresh_from_db()
        release.refresh_from_db()
        self.assertTrue(added.is_file())
        self.assertEqual(build.unmet_requires, [])
        self.assertEqual(release.status_message, 'Repository ready with 2 package(s)')

    @patch('backend.apps.releases.tasks.find_unmet_python_requires', return_value=[])
    @patch('backend.apps.releases.tasks.subprocess.run')
    def test_earlier_builds_kept_for_the_version_stay_in_the_repository(self, run, _unmet):
        run.return_value = subprocess.CompletedProcess([], 0, '', '')
        release = self.make_release(status=Release.Status.COMPLETED)
        first = self._completed_build(release)
        tasks.assemble_release_repo(release, first)

        # A rebuild removes the first build's results; its RPMs only remain in the repository.
        Path(first.rpm_files[0]).unlink()
        rpm = self._fake_rpm(self.tmp / 'rpms', 'demoapp-1.0.0-2.el9.noarch.rpm')
        Package.objects.filter(pk=release.package_id).update(retained_builds=[
            {'number': 2, 'version': '1.0.0', 'files': [rpm.name]},
            {'number': 1, 'version': '1.0.0', 'files': ['demoapp-1.0.0-1.el9.noarch.rpm']},
            {'number': 0, 'version': '1.0.0', 'files': ['demoapp-1.0.0-0.el9.noarch.rpm']},
        ])
        second = ReleaseBuild.objects.create(
            release=release, version='1.0.0', rhel_version='9',
            status=ReleaseBuild.Status.COMPLETED, rpm_files=[str(rpm)],
        )
        tasks.assemble_release_repo(Release.objects.select_related('package').get(pk=release.pk), second)

        second.refresh_from_db()
        self.assertEqual(sorted(path.name for path in (Path(second.repo_path) / 'Packages').iterdir()),
                         ['demoapp-1.0.0-1.el9.noarch.rpm', 'demoapp-1.0.0-2.el9.noarch.rpm'])
        self.assertEqual(second.repo_package_count, 2)

    @patch('backend.apps.releases.tasks.find_unmet_python_requires', return_value=[])
    @patch('backend.apps.releases.tasks.subprocess.run')
    def test_failed_reassembly_keeps_the_existing_repository(self, run, _unmet):
        run.return_value = subprocess.CompletedProcess([], 0, '', '')
        release = self.make_release(status=Release.Status.COMPLETED)
        build = self._completed_build(release)
        tasks.assemble_release_repo(release, build)

        run.return_value = subprocess.CompletedProcess([], 1, '', 'boom')
        with self.assertRaisesRegex(tasks.ReleaseError, 'boom'):
            tasks.assemble_release_repo(release, build)
        self.assertTrue((Path(build.repo_path) / 'Packages' / 'demoapp-1.0.0-1.el9.noarch.rpm').is_file())


class ReleaseStatusSyncTests(ReleaseTestBase):
    def test_package_failure_marks_release_failed(self):
        release = self.make_release(status=Release.Status.BUILDING)
        build = ReleaseBuild.objects.create(release=release, version='1.0.0', rhel_version='9',
                                            status=ReleaseBuild.Status.BUILDING)
        Package.objects.filter(id=release.package_id).update(build_status='failed', build_error_message='boom')
        release.refresh_from_db()
        tasks.sync_release_status(release)
        build.refresh_from_db()
        self.assertEqual(build.status, ReleaseBuild.Status.FAILED)
        self.assertEqual(release.status, Release.Status.FAILED)

        Package.objects.filter(id=release.package_id).update(build_status='building')
        release.refresh_from_db()
        tasks.sync_release_status(release)
        build.refresh_from_db()
        self.assertEqual(build.status, ReleaseBuild.Status.FAILED)

    @patch('backend.apps.packages.tasks.build_single_package_task.delay')
    def test_new_build_supersedes_unfinished_builds(self, _delay):
        release = self.make_release()
        stale = ReleaseBuild.objects.create(release=release, version='1.0.0', rhel_version='9',
                                            status=ReleaseBuild.Status.BUILDING)
        new_id = tasks.start_release_build_task(release.id)
        stale.refresh_from_db()
        self.assertEqual(stale.status, ReleaseBuild.Status.CANCELLED)
        self.assertIsNotNone(stale.finished_at)
        self.assertEqual(ReleaseBuild.objects.get(id=new_id).status, ReleaseBuild.Status.BUILDING)

    @patch('backend.apps.releases.tasks.prepare_release_sources')
    def test_spec_update_does_not_build_and_restores_the_release_state(self, prepare):
        release = self.make_release(status=Release.Status.PREPARING)
        state = (Release.Status.COMPLETED, 'Repository ready')

        tasks.update_release_spec_task(release.id, False, *state)
        self.assertEqual(prepare.call_args.kwargs, {'reseed': False, 'update_dependencies': True})
        release.refresh_from_db()
        self.assertEqual((release.status, release.status_message), state)
        self.assertFalse(release.builds.exists())

        prepare.side_effect = tasks.ReleaseError('boom')
        tasks.update_release_spec_task(release.id, True, *state)
        self.assertEqual(prepare.call_args.kwargs, {'reseed': True, 'update_dependencies': False})
        release.refresh_from_db()
        self.assertEqual((release.status, release.status_message),
                         (Release.Status.COMPLETED, 'Spec update failed: boom'))

    @patch('backend.apps.packages.tasks.build_single_package_task.delay')
    def test_release_preparation_preserves_selected_builder(self, enqueue):
        release = self.make_release()
        build_id = tasks.start_release_build_task(release.id, build_target='builder:42')
        self.assertIsNotNone(build_id)
        release.package.refresh_from_db()
        self.assertEqual(release.package.build_target, 'builder:42')
        enqueue.assert_called_once_with(release.package.pk)


class ReleaseApiTests(ReleaseTestBase):
    @override_settings(REQPM={**settings.REQPM, 'BUILD_EXECUTOR': 'kubernetes',
                              'BUILDER_REGISTRY': 'registry.example'})
    @patch('backend.apps.releases.tasks.start_release_build_task.delay')
    def test_release_build_queues_selected_builder(self, enqueue):
        from django.utils import timezone
        from backend.apps.builds.models import RemoteBuilder

        release = self.make_release()
        builder = RemoteBuilder.objects.create(
            name='builder', token_hash='hash', slots=1, last_seen_at=timezone.now(),
        )
        self.client.force_login(self.user)
        response = self.client.post(f'/api/releases/{release.pk}/build/', {
            'build_target': f'builder:{builder.pk}',
        })
        self.assertEqual(response.status_code, 202)
        enqueue.assert_called_once_with(release.pk, reseed=False, build_target=f'builder:{builder.pk}')

    @patch('backend.apps.releases.tasks.update_release_spec_task.delay')
    def test_spec_update_is_queued_and_holds_off_builds(self, enqueue):
        release = self.make_release(status=Release.Status.COMPLETED, status_message='Repository ready')
        self.client.force_login(self.user)
        response = self.client.post(f'/api/releases/{release.pk}/update_spec/', {'fresh': True}, format='json')
        self.assertEqual(response.status_code, 202)
        enqueue.assert_called_once_with(release.pk, True, Release.Status.COMPLETED, 'Repository ready')
        self.assertEqual(self.client.post(f'/api/releases/{release.pk}/build/').status_code, 409)
        self.assertEqual(self.client.post(f'/api/releases/{release.pk}/update_spec/').status_code, 409)

    @override_settings(REQPM={**settings.REQPM, 'BUILD_EXECUTOR': 'kubernetes',
                              'BUILDER_REGISTRY': 'registry.example'})
    @patch('backend.apps.releases.tasks.start_release_build_task.delay')
    def test_new_release_version_queues_selected_builder(self, enqueue):
        from django.utils import timezone
        from backend.apps.builds.models import RemoteBuilder

        release = self.make_release()
        builder = RemoteBuilder.objects.create(
            name='builder', token_hash='hash', slots=1, last_seen_at=timezone.now(),
        )
        self.client.force_login(self.user)
        response = self.client.post(f'/api/releases/{release.pk}/new_version/', {
            'version': '2.0.0', 'git_ref': 'main', 'build_target': f'builder:{builder.pk}',
        })
        self.assertEqual(response.status_code, 202)
        enqueue.assert_called_once_with(
            release.pk, changelog_note='Update to 2.0.0', build_target=f'builder:{builder.pk}',
        )

    def setUp(self):
        super().setUp()
        self.client = APIClient()
        self.client.force_authenticate(self.user)

    def test_create_validates_and_creates_backing_package(self):
        Package.objects.create(project=self.project, name='six', version='1.0')
        response = self.client.post('/api/releases/', {
            'name': 'six', 'project': self.project.id, 'git_url': str(self.source), 'git_ref': 'v1.0.0',
        }, format='json')
        self.assertEqual(response.status_code, 400)
        self.assertIn('name', response.data)

        response = self.client.post('/api/releases/', {
            'name': 'demoapp', 'project': self.project.id, 'git_url': str(self.source), 'git_ref': 'v1.0.0',
        }, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data['version'], '1.0.0')
        release = Release.objects.get(name='demoapp')
        self.assertEqual(release.package.package_type, Package.PackageType.RELEASE)

    def test_other_users_cannot_see_release(self):
        self.make_release()
        other = get_user_model().objects.create_user(username='other', email='o@example.com')
        client = APIClient()
        client.force_authenticate(other)
        data = client.get('/api/releases/').data
        self.assertEqual(data.get('results', data), [])

    def test_templates_are_listed_from_the_resources_repository(self):
        repo = self.tmp / 'listed'
        repo.mkdir()
        (repo / 'app.spec').write_text('Name: app\n')
        (repo / 'reqpm.yaml').write_text('templates:\n  app: {label: My app, spec: app.spec}\n')
        _git(repo, 'init', '-q', '-b', 'main')
        _git(repo, 'add', '.')
        _git(repo, 'commit', '-qm', 'resources')
        response = self.client.post('/api/releases/templates/', {'spec_repo_url': str(repo)}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual([(t['key'], t['label'], t['has_test']) for t in response.data['templates']],
                         [('app', 'My app', False)])
        (repo / 'reqpm.yaml').write_text('templates:\n  app: {spec: ../outside.spec}\n')
        _git(repo, 'commit', '-qam', 'broken')
        response = self.client.post('/api/releases/templates/', {'spec_repo_url': str(repo)}, format='json')
        self.assertEqual(response.status_code, 400)
        self.assertIn('not a file', response.data['detail'])

    def test_template_settings_can_be_configured_but_not_during_build(self):
        release = self.make_release(spec_repo_url=str(self.source))
        url = f'/api/releases/{release.id}/'
        response = self.client.patch(url, {'spec_template': 'demo',
                                           'template_parameters': {'component_ref': ' v2 '}}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['template_parameters'], {'component_ref': 'v2'})
        release.status = Release.Status.BUILDING
        release.save(update_fields=['status'])
        response = self.client.patch(url, {'template_parameters': {}}, format='json')
        self.assertEqual(response.status_code, 400)

    def test_resource_templates_need_a_resources_repository(self):
        release = self.make_release()
        response = self.client.patch(f'/api/releases/{release.id}/', {'spec_template': 'demo'}, format='json')
        self.assertEqual(response.status_code, 400)

    def test_release_resources_can_be_saved_but_not_changed_during_build(self):
        release = self.make_release()
        url = f'/api/releases/{release.pk}/'
        resources = {'spec_repo_url': str(self.source), 'spec_repo_ref': 'main', 'spec_path': 'taap.spec'}
        response = self.client.patch(url, resources, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['spec_repo_url'], str(self.source))
        self.assertEqual(response.data['spec_path'], 'taap.spec')
        for path in ('../outside.spec', '/tmp/outside.spec'):
            response = self.client.patch(url, {'spec_path': path}, format='json')
            self.assertEqual(response.status_code, 400)
        release.status = 'building'
        release.save(update_fields=['status'])
        response = self.client.patch(url, {'spec_repo_ref': 'other'}, format='json')
        self.assertEqual(response.status_code, 400)
        release.refresh_from_db()
        self.assertEqual(release.spec_repo_ref, 'main')

    def test_graphical_spec_edit_creates_revision_and_rejects_stale_changes(self):
        release = self.make_release()
        original = SpecFileRevision.objects.create(
            package=release.package,
            content='Name: demoapp\nVersion: 1.0\nSummary: Original\n%description\nDemo\n',
            commit_message='Original',
        )
        url = f'/api/releases/{release.id}/spec_packages/'
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        field = next(f for f in response.data['packages'][0]['fields'] if f['tag'] == 'Summary')
        data = {'revision_id': original.id, 'changes': [{'line': field['line'], 'value': 'Updated'}]}
        response = self.client.post(url, data, format='json')
        self.assertEqual(response.status_code, 200)
        latest = release.package.spec_revisions.order_by('-created_at', '-id').first()
        self.assertEqual(latest.content, original.content.replace('Summary: Original', 'Summary: Updated'))
        self.assertEqual(latest.created_by, self.user)
        self.assertEqual(self.client.post(url, data, format='json').status_code, 409)

    def test_graphical_spec_edit_rejects_busy_and_unauthorized_requests(self):
        release = self.make_release()
        revision = SpecFileRevision.objects.create(
            package=release.package, content='Name: demo\nSummary: Original\n',
            commit_message='Original',
        )
        url = f'/api/releases/{release.id}/spec_packages/'
        data = {'revision_id': revision.id, 'changes': [{'line': 1, 'value': 'Updated'}]}
        other = get_user_model().objects.create_user(username='other', email='o@example.com')
        client = APIClient()
        client.force_authenticate(other)
        self.assertEqual(client.get(url).status_code, 404)
        self.assertEqual(client.post(url, data, format='json').status_code, 404)
        release.status = Release.Status.BUILDING
        release.save(update_fields=['status'])
        self.assertEqual(self.client.post(url, data, format='json').status_code, 409)
        self.assertEqual(release.package.spec_revisions.count(), 1)

    def test_graphical_spec_add_and_remove_headers(self):
        release = self.make_release()
        original = SpecFileRevision.objects.create(
            package=release.package,
            content='Name: demo\nRequires: old\n%description\nDemo\n%package core\nRequires: core-old\n',
            commit_message='Original',
        )
        url = f'/api/releases/{release.id}/spec_packages/'
        packages = self.client.get(url).data['packages']
        main, core = packages
        response = self.client.post(url, {
            'revision_id': original.id,
            'changes': [
                {'op': 'remove', 'line': main['fields'][1]['line']},
                {'op': 'add', 'package': main['id'], 'tag': 'Requires', 'value': 'new'},
                {'op': 'add', 'package': core['id'], 'tag': 'Recommends', 'value': 'optional'},
            ],
        }, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        latest = release.package.spec_revisions.order_by('-created_at', '-id').first()
        self.assertEqual(latest.content, 'Name: demo\nRequires: new\n%description\nDemo\n'
                         '%package core\nRecommends: optional\nRequires: core-old\n')
        bad = self.client.post(url, {'revision_id': latest.id, 'changes': [
            {'op': 'remove', 'line': 0},
        ]}, format='json')
        self.assertEqual(bad.status_code, 400)
        self.assertEqual(release.package.spec_revisions.count(), 2)

    @patch('backend.apps.releases.views.release_tasks.start_release_build_task.delay')
    def test_new_version_queues_build(self, delay):
        release = self.make_release()
        response = self.client.post(f'/api/releases/{release.id}/new_version/', {'git_ref': 'v2.0.1'},
                                    format='json')
        self.assertEqual(response.status_code, 202, response.data)
        release.refresh_from_db()
        self.assertEqual((release.version, release.git_ref), ('2.0.1', 'v2.0.1'))
        self.assertEqual(release.package.version, '2.0.1')
        delay.assert_called_once_with(release.id, changelog_note='Update to 2.0.1')

        response = self.client.post(f'/api/releases/{release.id}/new_version/', {'version': '3.0'},
                                    format='json')
        self.assertEqual(response.status_code, 409)

    def test_repo_file_serving_guards_paths(self):
        release = self.make_release(public_repo=True)
        repo = self.tmp / 'build' / 'releases' / str(release.id) / 'repo' / '1.0.0' / 'el9' / 'repodata'
        repo.mkdir(parents=True)
        (repo / 'repomd.xml').write_text('<repomd/>')
        (self.tmp / 'build' / 'releases' / str(release.id) / 'secret').write_text('x')

        anon = APIClient()
        response = anon.get(f'/api/releases/{release.id}/repo/1.0.0/el9/repodata/repomd.xml')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(b''.join(response.streaming_content), b'<repomd/>')
        response = anon.get(f'/api/releases/{release.id}/repo/../secret')
        self.assertEqual(response.status_code, 404)

        response = anon.get(f'/api/releases/{release.id}/repo/1.0.0/el9')
        self.assertEqual(response.status_code, 302)
        response = anon.get(response['Location'])
        self.assertIn(b'<a href="repodata/">repodata/</a>', response.content)
        self.assertEqual(anon.get(f'/api/releases/{release.id}/repo/../').status_code, 404)

        release.public_repo = False
        release.save()
        response = anon.get(f'/api/releases/{release.id}/repo/1.0.0/el9/repodata/repomd.xml')
        self.assertIn(response.status_code, (401, 403))
