import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from django.test import SimpleTestCase

from backend.core.gpg_key_manager import GPGKeyManager


class GPGKeyManagerTests(SimpleTestCase):
    def test_concurrent_updates_refresh_only_once(self):
        with tempfile.TemporaryDirectory() as directory:
            managers = [GPGKeyManager(directory), GPGKeyManager(directory)]
            started = threading.Event()
            release = threading.Event()

            def update():
                started.set()
                if not release.wait(5):
                    raise TimeoutError('Concurrent update was not released')
                return True

            def copy_keys():
                keys = Path(directory) / 'keys'
                keys.mkdir()
                (keys / 'example').write_text('key')
                return True

            with patch.object(GPGKeyManager, '_update_repository', side_effect=update) as clone, \
                    patch.object(GPGKeyManager, '_copy_keys_to_cache', side_effect=copy_keys):
                with ThreadPoolExecutor(max_workers=2) as pool:
                    first = pool.submit(managers[0].update_keys)
                    self.assertTrue(started.wait(5))
                    second = pool.submit(managers[1].update_keys)
                    release.set()
                    self.assertTrue(first.result(timeout=5)[0])
                    self.assertTrue(second.result(timeout=5)[0])
                self.assertEqual(clone.call_count, 1)
