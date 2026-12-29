import io
import json
import shutil
import subprocess
import tarfile
import tempfile
import threading
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import skipUnless
from unittest.mock import patch
from urllib.error import HTTPError

import requests
from django.test import SimpleTestCase

from backend.core.source_archives import valid_source_archive
from backend.core.spec_generator import SpecFileGenerator
from backend.apps.packages.tasks import _normalize_source0_to_pypi_macro
from backend.plugins.builders.mock import MockBuilder


def _source_tar():
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode='w:gz') as archive:
        content = b'build metadata'
        member = tarfile.TarInfo('demo-1.0/pyproject.toml')
        member.size = len(content)
        archive.addfile(member, io.BytesIO(content))
    return buffer.getvalue()


class SourceFetchingTests(SimpleTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.spec = self.directory / 'demo.spec'
        self.spec.write_text('Name: python3-demo\nVersion: 1.0\nSource0: https://example.com/demo-1.0.tar.gz\n')
        self.archive = self.directory / 'demo-1.0.tar.gz'
        self.builder = MockBuilder.__new__(MockBuilder)

    def fetch(self):
        return self.builder.fetch_sources(str(self.spec), str(self.directory))

    def test_simultaneous_fetches_wait_for_complete_atomic_download(self):
        started = threading.Event()
        second_started = threading.Event()
        finish = threading.Event()
        payload = _source_tar()

        class Response:
            def raise_for_status(self):
                pass

            def close(self):
                pass

            def iter_content(self, chunk_size):
                yield payload[:len(payload) // 2]
                started.set()
                if not finish.wait(5):
                    raise TimeoutError('test did not release download')
                yield payload[len(payload) // 2:]

        with patch('requests.get', return_value=Response()) as get:
            with ThreadPoolExecutor(max_workers=2) as pool:
                first = pool.submit(self.fetch)
                try:
                    self.assertTrue(started.wait(5))
                    def second_fetch():
                        second_started.set()
                        return self.fetch()
                    second = pool.submit(second_fetch)
                    self.assertTrue(second_started.wait(5))
                    self.assertFalse(self.archive.exists())
                    self.assertFalse(second.done())
                finally:
                    finish.set()
                self.assertTrue(first.result(timeout=5).success)
                self.assertTrue(second.result(timeout=5).success)
            get.assert_called_once()
        self.assertEqual(self.archive.read_bytes(), payload)
        self.assertTrue(valid_source_archive(self.archive))

    def test_interrupted_download_preserves_existing_invalid_file_and_cleans_temporary(self):
        self.archive.write_bytes(b'old incomplete data')

        class Response:
            def raise_for_status(self):
                pass

            def close(self):
                pass

            def iter_content(self, chunk_size):
                yield b'partial'
                raise requests.ConnectionError('connection interrupted')

        with patch('requests.get', return_value=Response()):
            result = self.fetch()
        self.assertFalse(result.success)
        self.assertIn('connection interrupted', result.error_message)
        self.assertEqual(self.archive.read_bytes(), b'old incomplete data')
        self.assertEqual(list((self.directory / '.reqpm-downloads').glob('*.part')), [])

    def test_shared_workspace_download_is_group_readable_and_writable(self):
        self.builder.shared_workspace = True

        class Response:
            def raise_for_status(self):
                pass

            def close(self):
                pass

            def iter_content(self, chunk_size):
                yield _source_tar()

        with patch('requests.get', return_value=Response()):
            result = self.fetch()
        self.assertTrue(result.success, result.error_message)
        self.assertEqual(self.archive.stat().st_mode & 0o777, 0o660)

    def test_invalid_download_is_not_published_and_existing_invalid_archive_is_redownloaded(self):
        class Response:
            def __init__(self, content):
                self.content = content

            def raise_for_status(self):
                pass

            def close(self):
                pass

            def iter_content(self, chunk_size):
                yield self.content

        with patch('requests.get', return_value=Response(b'not an archive')):
            result = self.fetch()
        self.assertFalse(result.success)
        self.assertIn('invalid or incomplete', result.error_message)
        self.assertFalse(self.archive.exists())

        self.archive.write_bytes(b'old partial download')
        with patch('requests.get', return_value=Response(_source_tar())):
            result = self.fetch()
        self.assertTrue(result.success)
        self.assertTrue(valid_source_archive(self.archive))
        self.assertIn('Invalid source archive', result.log_output)

    def test_detects_truncated_gzip_even_when_tar_header_was_downloaded(self):
        payload = _source_tar()
        self.archive.write_bytes(payload[:-4])
        self.assertFalse(valid_source_archive(self.archive))

    def test_supported_archive_formats_are_verified(self):
        for suffix, mode in (('.tar.gz', 'w:gz'), ('.tgz', 'w:gz'), ('.tar.bz2', 'w:bz2'), ('.tar.xz', 'w:xz')):
            with self.subTest(suffix=suffix):
                path = self.directory / f'source{suffix}'
                with tarfile.open(path, mode) as archive:
                    member = tarfile.TarInfo('file')
                    member.size = 3
                    archive.addfile(member, io.BytesIO(b'abc'))
                self.assertTrue(valid_source_archive(path))
                path.write_bytes(path.read_bytes()[:-4])
                self.assertFalse(valid_source_archive(path))
        for suffix in ('.zip', '.whl'):
            with self.subTest(suffix=suffix):
                path = self.directory / f'source{suffix}'
                with zipfile.ZipFile(path, 'w') as archive:
                    archive.writestr('file', 'content')
                self.assertTrue(valid_source_archive(path))
                path.write_bytes(path.read_bytes()[:-4])
                self.assertFalse(valid_source_archive(path))

    def test_explicit_zip_pypi_source_is_fetched_using_its_package_and_version(self):
        self.spec.write_text(
            'Name: python3-demo\nVersion: 1.0\n'
            'Source0: %{pypi_source different-name %{version} zip}\n'
        )
        self.archive = self.directory / 'different-name-1.0.zip'
        with zipfile.ZipFile(self.archive, 'w') as archive:
            archive.writestr('different-name-1.0/setup.py', 'pass')
        url = 'https://files.pythonhosted.org/different-name-1.0.zip'
        with patch.object(self.builder, '_resolve_pypi_source_url', return_value=url) as resolve:
            result = self.fetch()
        self.assertTrue(result.success, result.error_message)
        self.assertEqual(resolve.call_args.args[:2], ('different-name', '1.0'))
        self.assertEqual(resolve.call_args.kwargs['extension'], 'zip')

    def test_pypi_fallback_does_not_select_another_release(self):
        data = {
            'urls': [{'filename': 'demo-2.0.zip', 'url': 'https://example.com/demo-2.0.zip', 'packagetype': 'sdist'}],
            'releases': {'1.0': [{'filename': 'demo-1.0.zip', 'url': 'https://example.com/demo-1.0.zip', 'packagetype': 'sdist'}]},
        }
        error = HTTPError('https://pypi.org/pypi/demo/1.0/json', 404, 'not found', {}, None)
        with patch('urllib.request.urlopen', side_effect=[error, io.BytesIO(json.dumps(data).encode())]):
            url = self.builder._resolve_pypi_source_url('demo', '1.0', [], extension='zip')
        self.assertEqual(url, 'https://example.com/demo-1.0.zip')

    def test_spec_generation_uses_the_published_source_format(self):
        generator = SpecFileGenerator.__new__(SpecFileGenerator)
        generator.packager_name = 'ReqPM'
        generator.packager_email = 'reqpm@localhost'
        with patch('backend.core.spec_generator.subprocess.run', side_effect=FileNotFoundError), \
                patch('backend.core.pypi_client.PyPIClient.get_package_info', return_value=None):
            spec = generator.generate_spec(
                'azure-keyvault', '4.2.0',
                pypi_metadata={'info': {'source_url': 'https://example.com/azure-keyvault-4.2.0.zip'}},
            )
        self.assertIn('%{pypi_source azure-keyvault %{version} zip}', spec)
        self.assertIn('unzip -q %{SOURCE0}', spec)
        self.assertIn('BuildRequires:  unzip', spec)

    @skipUnless(shutil.which('rpmbuild'), 'rpmbuild is not installed')
    def test_generated_zip_spec_unpacks_the_actual_zip_during_rpm_prep(self):
        generator = SpecFileGenerator.__new__(SpecFileGenerator)
        generator.packager_name = 'ReqPM'
        generator.packager_email = 'reqpm@localhost'
        source_url = 'https://example.com/azure-keyvault-4.2.0.zip'
        with patch('backend.core.pypi_client.PyPIClient.get_package_info', return_value=None):
            spec = generator._generate_fallback_spec('azure-keyvault', '4.2.0', 'default', source_url=source_url)
        spec = generator._post_process_spec(spec, 'azure-keyvault', '4.2.0', pypi_name='azure-keyvault')
        self.assertIn('Source0:        %{pypi_source azure-keyvault %{version} zip}', spec)
        self.assertIn('BuildRequires:  unzip', spec)
        self.assertIn('unzip -q %{SOURCE0}', spec)
        package = type('Package', (), {'name': 'azure-keyvault', 'python_name': ''})()
        self.assertEqual(_normalize_source0_to_pypi_macro(spec, package), (spec, False))

        (self.directory / 'SOURCES').mkdir()
        with zipfile.ZipFile(self.directory / 'SOURCES' / 'azure-keyvault-4.2.0.zip', 'w') as archive:
            archive.writestr('azure-keyvault-4.2.0/setup.py', 'pass\n')
        self.spec.write_text(spec)
        subprocess.run(
            ['rpmbuild', '-bp', '--nodeps', '--define', f'_topdir {self.directory}', str(self.spec)],
            check=True, capture_output=True, text=True,
        )
        self.assertEqual(len(list((self.directory / 'BUILD').rglob('setup.py'))), 1)
        subprocess.run(
            ['rpmbuild', '-bs', '--nodeps', '--define', f'_topdir {self.directory}', str(self.spec)],
            check=True, capture_output=True, text=True,
        )
        self.assertEqual(len(list((self.directory / 'SRPMS').glob('*.src.rpm'))), 1)
