"""Public automatic ticket synchronization contract."""
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'scripts'))
from run_history import ticket_sync as sync
from run_history.tickets import get_ticket_cache_path


try:
    from .helpers import slow
except ImportError:
    from helpers import slow


class TestPanelTicketSync(unittest.TestCase):
    @slow
    def test_auto_sync_repeats_records_errors_and_missing_gh(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cache = get_ticket_cache_path('owner/repo', root)
            cache.parent.mkdir()
            cache.write_text('{}')
            log = root / 'calls'
            fake = root / 'gh.py'
            fake.write_text("import json, sys\nfrom pathlib import Path\np=Path(__file__).with_name('calls')\np.write_text(p.read_text()+'x' if p.exists() else 'x')\nif Path(__file__).with_name('error').exists():\n print('offline', file=sys.stderr); sys.exit(1)\nprint(json.dumps({'data':{'repository':{'issues':{'nodes':[], 'pageInfo':{}}}}}))\n")
            with patch.dict(os.environ, {'RUN_HISTORY_GH':str(fake), 'AGY_TASK_GH':'', 'FAKE_GH':''}):
                thread = sync.start_auto_sync(root, .05)
                try:
                    self.assertIs(thread, sync.start_auto_sync(root, .05))
                    deadline = time.monotonic() + 3
                    while time.monotonic() < deadline and (not log.exists() or len(log.read_text()) < 2):
                        time.sleep(.01)
                    self.assertGreaterEqual(len(log.read_text()), 2)
                    (root / 'error').touch()
                    status = sync.sync_repo_and_record('owner/repo', root)
                    self.assertIn('offline', status['last_error'])
                    self.assertFalse(status['gh_missing'])
                    self.assertEqual(status['repos'], ['owner/repo'])
                    with patch.dict(os.environ, {'RUN_HISTORY_GH': str(root / 'missing.exe')}):
                        status = sync.sync_repo_and_record('owner/repo', root)
                        self.assertTrue(status['gh_missing'])
                finally:
                    thread.stop_event.set()
                    thread.wake_event.set()
                    thread.join(3)
                    self.assertFalse(thread.is_alive())
            self.assertTrue(sync.read_sync_status(root)['last_sync'])
            self.assertEqual(list((root / '_panel').glob('*.tmp')), [])


    @slow
    def test_request_without_worker_runs_once_and_returns_immediately(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cache = get_ticket_cache_path('owner/repo', root)
            cache.parent.mkdir()
            cache.write_text('{}')
            fake = root / 'gh.py'
            fake.write_text("import json, time\ntime.sleep(.2)\nprint(json.dumps({'data':{'repository':{'issues':{'nodes':[], 'pageInfo':{}}}}}))\n")
            threads = []
            original = threading.Thread
            def thread(*args, **kwargs):
                worker = original(*args, **kwargs)
                threads.append(worker)
                return worker
            with patch.dict(os.environ, {'RUN_HISTORY_GH':str(fake), 'AGY_TASK_GH':'', 'FAKE_GH':''}), patch('threading.Thread', thread):
                started = time.monotonic()
                sync.request_sync(root)
                self.assertLess(time.monotonic() - started, .15)
                try:
                    threads[0].join(2)
                    self.assertFalse(threads[0].is_alive())
                    self.assertIsNone(sync.read_sync_status(root)['last_error'])
                    self.assertTrue(sync.read_sync_status(root)['last_sync'])
                finally:
                    if threads[0].is_alive():
                        threads[0].stop_event.set()
                        threads[0].wake_event.set()
                        threads[0].join(2)


    def test_one_off_refresh_contains_status_write_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / '_panel').write_text('A file blocks the status directory')
            threads, failures = [], []
            original = threading.Thread
            def thread(*args, **kwargs):
                worker = original(*args, **kwargs)
                threads.append(worker)
                return worker
            with patch('threading.Thread', thread), patch('threading.excepthook', failures.append):
                sync.request_sync(root)
                threads[0].join(2)
                self.assertFalse(threads[0].is_alive())
            self.assertEqual(failures, [])
            self.assertEqual(sync.read_sync_status(root), {'last_sync':None, 'last_error':None, 'gh_missing':False, 'repos':[]})


if __name__ == '__main__':
    unittest.main()
