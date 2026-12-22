import os
import re
import shutil
import subprocess
import tarfile
import tempfile
from pathlib import Path
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from backend.apps.packages.models import Package, SpecFileRevision
from backend.apps.projects.models import Project
from backend.apps.releases import spec_templates, tasks
from backend.apps.releases.models import Release, ReleaseBuild, rpm_version_from_ref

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

    def test_release_resources_reject_symlinks(self):
        resources = self.tmp / 'resources'
        resources.mkdir()
        (resources / 'outside').symlink_to(self.source / 'demoapp.py')
        with self.assertRaisesRegex(tasks.ReleaseError, 'Unsupported release resource'):
            tasks._archive_release_resources(resources, self.tmp / 'resources.tar.gz')

    @patch('backend.apps.releases.tasks.prepare_receptor_source')
    def test_release_resources_can_opt_into_managed_receptor(self, prepare_receptor):
        archive = self.tmp / 'receptor-src.tar.gz'
        archive.write_bytes(b'vendored receptor')
        prepare_receptor.return_value = ('v1.6.10', 'a' * 40, '1.6.10', '1.25.0', archive)
        release = self.make_release(spec_template='awx')
        spec = spec_templates.generate_awx_spec(release, 'Apache-2.0', '1.0.0', '1.0.0')
        spec = spec_templates.apply_receptor_spec(spec, '1.6.9', '1.25.0')
        resources = self.tmp / 'resources'
        resources.mkdir()
        (resources / 'demoapp.spec').write_text(spec)
        _git(resources, 'init', '-q', '-b', 'main')
        _git(resources, 'add', '.')
        _git(resources, 'commit', '-qm', 'resources')
        release.spec_repo_url = str(resources)
        release.save()
        revision, _ = tasks.prepare_release_sources(release)
        prepare_receptor.assert_called_once()
        self.assertIn('%global receptor_version 1.6.10', revision.content)
        self.assertEqual((self.tmp / 'build' / 'sources' / 'demoapp' /
                          'receptor-src.tar.gz').read_bytes(), b'vendored receptor')

    def _add_dep_packages(self):
        Package.objects.create(project=self.project, name='Django_Ansible.Base', version='1.0',
                               build_status='completed')
        Package.objects.create(project=self.project, name='uwsgi', version='2.0', build_status='completed')
        Package.objects.create(project=self.project, name='broken', version='1.0', build_status='failed')

    @patch('backend.apps.releases.tasks.prepare_receptor_source')
    def test_awx_template(self, prepare_receptor):
        archive = self.tmp / 'receptor-src.tar.gz'
        archive.write_bytes(b'archive')
        prepare_receptor.return_value = ('v1.6.10', 'a' * 40, '1.6.10', '1.25.0', archive)
        self._add_dep_packages()
        release = self.make_release(spec_template=Release.SpecTemplate.AWX, enable_network=True)
        build = ReleaseBuild.objects.create(release=release, version=release.version)
        revision, _ = tasks.prepare_release_sources(release, build=build)
        build.refresh_from_db()
        self.assertEqual((build.receptor_ref, build.receptor_commit, build.receptor_version),
                         ('v1.6.10', 'a' * 40, '1.6.10'))
        spec = revision.content
        sources = self.tmp / 'build' / 'sources' / 'demoapp'

        self.assertIn('%package -n awx-core', spec)
        self.assertIn('%package -n awx-ui', spec)
        self.assertIn('%package -n receptor', spec)
        self.assertIn('%global receptor_version 1.6.10', spec)
        self.assertIn('%global with_ui 1\n', spec)
        self.assertIn('Requires:       python3dist(django-ansible-base)\n', spec)
        self.assertIn('Requires:       python3dist(logutils)\n', spec)
        self.assertIn('BuildRequires:  python3dist(logutils)\n', spec)
        self.assertIn('rm -f awx/devonly.py\n', spec)
        self.assertIn('%dir %attr(0751,awx,awx) %{awx_home}\n', spec)
        self.assertIn('BuildRequires:  python3dist(uwsgi)\n', spec)
        self.assertNotIn('python3dist(broken)', spec)
        self.assertNotIn('python3dist(demoapp)', spec)
        for name in spec_templates.awx_extra_sources():
            self.assertTrue((sources / name).is_file(), name)
            self.assertRegex(spec, rf'(?m)^Source\d+:\s+{name}$')
        self.assertTrue((sources / 'demoapp-1.0.0.tar.gz').is_file())
        self.assertTrue((sources / 'receptor-src.tar.gz').is_file())

        # Fixes are kept; managed blocks and with_ui follow the project and release settings.
        SpecFileRevision.objects.create(package=release.package, content=spec.replace(
            '%autosetup', '# fixed\n%autosetup').replace(
                '%attr(0751,awx,awx) %{awx_home}\n',
                '%attr(0750,awx,awx) %{awx_home}\n'), commit_message='fix')
        Package.objects.create(project=self.project, name='daphne', version='4', build_status='completed')
        release.enable_network = False
        release.save()
        refreshed, _ = tasks.prepare_release_sources(release)
        self.assertIn('# fixed', refreshed.content)
        self.assertIn('%dir %attr(0751,awx,awx) %{awx_home}\n', refreshed.content)
        self.assertIn('%dir %attr(0750,awx,awx) %{awx_home}/projects\n', refreshed.content)
        self.assertIn('%global with_ui 0\n', refreshed.content)
        self.assertIn('Requires:       python3dist(daphne)\n', refreshed.content)
        self.assertEqual(refreshed.content.count('%package -n receptor'), 1)
        self.assertIn('Requires:       python3dist(logutils)\n', refreshed.content)
        receptor = (sources / 'awx-receptor.conf').read_text()
        self.assertIn('- tcp-listener:\n    bindaddr: 127.0.0.1\n    port: 27199\n', receptor)
        self.assertIn("open('/etc/tower/SECRET_KEY'", (sources / 'awx-settings.py').read_text())

    def test_awx_spec_parses(self):
        if not shutil.which('rpmspec'):
            self.skipTest('rpmspec not available')
        release = self.make_release(spec_template=Release.SpecTemplate.AWX)
        spec = spec_templates.apply_receptor_spec(
            spec_templates.generate_awx_spec(release, 'Apache-2.0', '1.0.0', '1.0.0'),
            '1.6.10', '1.25.0',
        )
        spec_file = self.tmp / 'awx.spec'
        defines = []
        for macro in ('pyproject_buildrequires', 'pyproject_wheel', 'pyproject_install', 'pyproject_save_files',
                      'py3_shebang_fix', 'systemd_post', 'systemd_preun', 'systemd_postun_with_restart',
                      'pyproject_files', '_unitdir', 'python3_sitelib', 'python3'):
            defines += ['--define', f'{macro} /bin/true']
        for with_ui in ('0', '1'):
            spec_file.write_text(re.sub(r'(?m)^%global with_ui \d', f'%global with_ui {with_ui}', spec))
            result = subprocess.run(['rpmspec', '-q', *defines, '--qf', '%{NAME}\\n', str(spec_file)],
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            expected = {'demoapp', 'awx-core', 'receptor'} | ({'awx-ui'} if with_ui == '1' else set())
            self.assertEqual(set(result.stdout.split()), expected)
            expanded = subprocess.run(['rpmspec', '-P', *defines, str(spec_file)],
                                      capture_output=True, text=True)
            self.assertEqual(expanded.returncode, 0, expanded.stderr)
            self.assertIn('demoapp-1.0.0', expanded.stdout)
            self.assertNotIn('demoapp-1.6.10', expanded.stdout)
            self.assertIn('receptor-src/receptor', expanded.stdout)
            versions = subprocess.run(
                ['rpmspec', '-q', *defines, '--qf', '%{NAME} %{VERSION}\\n', str(spec_file)],
                capture_output=True, text=True,
            )
            self.assertEqual(versions.returncode, 0, versions.stderr)
            self.assertIn('demoapp 1.0.0', versions.stdout.splitlines())
            self.assertIn('receptor 1.6.10', versions.stdout.splitlines())

    def test_receptor_spec_rejects_unrecognized_layout(self):
        with self.assertRaisesRegex(ValueError, 'Cannot safely integrate Receptor'):
            spec_templates.apply_receptor_spec('Name: custom\n', '1.6.10', '1.25.0')

    def test_receptor_source_resolves_stable_tag_and_explicit_ref(self):
        (self.source / 'go.mod').write_text('module example.com/receptor\n\ngo 1.25.0\n')
        _git(self.source, 'add', 'go.mod')
        _git(self.source, 'commit', '-q', '-m', 'go module')
        _git(self.source, 'tag', 'v1.6.9')
        _git(self.source, 'tag', 'v1.6.10')
        _git(self.source, 'tag', 'v2.0.0-rc1')
        release = self.make_release()
        original_run = subprocess.run

        def run(args, **kwargs):
            if args[:3] == ['go', 'mod', 'vendor']:
                (Path(kwargs['cwd']) / 'vendor').mkdir()
                (Path(kwargs['cwd']) / 'vendor' / 'modules.txt').write_text('vendored')
                return subprocess.CompletedProcess(args, 0, '', '')
            return original_run(args, **kwargs)

        with patch('backend.apps.releases.tasks.RECEPTOR_GIT_URL', str(self.source)), \
                patch('backend.apps.releases.tasks.subprocess.run', side_effect=run):
            ref, commit, version, go_version, archive = tasks.prepare_receptor_source(release, self.tmp)
            self.assertEqual((ref, version, go_version), ('v1.6.10', '1.6.10', '1.25.0'))
            with tarfile.open(archive) as tar:
                self.assertIn('receptor-src/vendor/modules.txt', tar.getnames())
                self.assertNotIn('receptor-src/.git', tar.getnames())
            shutil.rmtree(self.tmp / 'receptor-src')
            release.receptor_ref = 'main'
            ref, branch_commit, version, _, _ = tasks.prepare_receptor_source(release, self.tmp)
            self.assertEqual((ref, branch_commit, version), ('main', commit, f'0^git{commit[:12]}'))
            release.receptor_ref = 'missing'
            with self.assertRaisesRegex(tasks.ReleaseError, 'was not found'):
                tasks.prepare_receptor_source(release, self.tmp)

    def test_real_receptor_vendor_and_offline_compile(self):
        if os.environ.get('REQPM_TEST_RECEPTOR_NETWORK') != '1':
            self.skipTest('Set REQPM_TEST_RECEPTOR_NETWORK=1 for the upstream integration test')
        release = self.make_release()
        ref, commit, version, _, archive = tasks.prepare_receptor_source(release, self.tmp)
        extracted = self.tmp / 'extracted'
        extracted.mkdir()
        with tarfile.open(archive) as tar:
            tar.extractall(extracted, filter='data')
        checkout = extracted / 'receptor-src'
        binary = self.tmp / 'receptor'
        result = subprocess.run(
            ['go', 'build', '-mod=vendor', '-buildvcs=false',
             '-ldflags', f'-X github.com/ansible/receptor/internal/version.Version={version}',
             '-o', str(binary), './cmd/receptor-cl'],
            cwd=checkout, capture_output=True, text=True, timeout=900,
            env=dict(os.environ, GOTOOLCHAIN='local', GOPROXY='off', CGO_ENABLED='0'),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(archive.is_file())
        self.assertTrue(binary.is_file())
        self.assertTrue(ref)
        self.assertEqual(len(commit), 40)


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
        latest = self.tmp / 'build' / 'releases' / str(release.id) / 'repo' / 'latest'
        self.assertEqual(latest.resolve(), (self.tmp / 'build' / 'releases' / str(release.id) / 'repo' / '1.0.0').resolve())
        self.assertTrue(self.project.repositories.filter(name='release-demoapp').exists())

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


class ReleaseApiTests(ReleaseTestBase):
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

    def test_receptor_ref_can_be_configured_but_not_during_build(self):
        release = self.make_release(spec_template=Release.SpecTemplate.AWX)
        url = f'/api/releases/{release.id}/'
        response = self.client.patch(url, {'receptor_ref': ' v1.6.9 '}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['receptor_ref'], 'v1.6.9')
        release.status = Release.Status.BUILDING
        release.save(update_fields=['status'])
        response = self.client.patch(url, {'receptor_ref': 'main'}, format='json')
        self.assertEqual(response.status_code, 400)
        release.refresh_from_db()
        self.assertEqual(release.receptor_ref, 'v1.6.9')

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

        release.public_repo = False
        release.save()
        response = anon.get(f'/api/releases/{release.id}/repo/1.0.0/el9/repodata/repomd.xml')
        self.assertIn(response.status_code, (401, 403))
