import os
from unittest.mock import patch

from django.test import SimpleTestCase

from backend.plugins.builders.mock import mock_target


class MockTargetTests(SimpleTestCase):
    def test_default_and_centos_stream_targets(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(mock_target('10', True), 'rhel+epel-10-x86_64')
        with patch.dict(os.environ, {'MOCK_TARGET_DISTRO': 'centos-stream'}):
            self.assertEqual(mock_target('10'), 'centos-stream-10-x86_64')
            self.assertEqual(mock_target('10', True), 'centos-stream+epel-10-x86_64')

    def test_rejects_unknown_distributions(self):
        with patch.dict(os.environ, {'MOCK_TARGET_DISTRO': 'unknown'}):
            with self.assertRaisesRegex(ValueError, 'Unsupported MOCK_TARGET_DISTRO'):
                mock_target('10')
