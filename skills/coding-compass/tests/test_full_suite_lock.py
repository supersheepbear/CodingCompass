#!/usr/bin/env python3
"""Tests for machine-wide full-suite lock."""

import concurrent.futures
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

TESTS_DIR = Path(__file__).resolve().parent
SCRIPTS_DIR = TESTS_DIR.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from helpers import slow


class TestFullSuiteLock(unittest.TestCase):
    """Tests for machine-wide full-suite lock."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.lock_path = Path(self.temp_dir.name) / "test-full-suite.lock"

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_acquire_and_release_lock(self):
        from suite_guard import FullSuiteLock
        self.assertFalse(self.lock_path.exists())
        with FullSuiteLock(lock_path=self.lock_path):
            self.assertTrue(self.lock_path.exists())
            data = json.loads(self.lock_path.read_text(encoding="utf-8"))
            self.assertEqual(data.get("pid"), os.getpid())
            self.assertIn("started_at", data)
        self.assertFalse(self.lock_path.exists())

    def test_second_runner_refuses_when_no_wait(self):
        from suite_guard import FullSuiteLock, LockHeldError
        with FullSuiteLock(lock_path=self.lock_path):
            with self.assertRaises(LockHeldError) as ctx:
                with FullSuiteLock(lock_path=self.lock_path, no_wait=True):
                    pass
            self.assertIn(str(os.getpid()), str(ctx.exception))

    def test_stale_lock_dead_pid_is_taken_over(self):
        from suite_guard import FullSuiteLock
        dead_pid = 99999999
        self.lock_path.write_text(
            json.dumps({"pid": dead_pid, "started_at": "2026-01-01T00:00:00Z"}),
            encoding="utf-8",
        )
        self.assertTrue(self.lock_path.exists())
        with FullSuiteLock(lock_path=self.lock_path, no_wait=True):
            self.assertTrue(self.lock_path.exists())
            data = json.loads(self.lock_path.read_text(encoding="utf-8"))
            self.assertEqual(data.get("pid"), os.getpid())
        self.assertFalse(self.lock_path.exists())

    @slow
    def test_second_runner_waits_until_lock_released(self):
        from suite_guard import FullSuiteLock
        acquired = []
        code = f"""
import json, os, sys, time
from pathlib import Path
sys.path.insert(0, {repr(str(TESTS_DIR))})
from suite_guard import FullSuiteLock
with FullSuiteLock(lock_path=Path({repr(str(self.lock_path))})):
    sys.stdout.write("locked\\n")
    sys.stdout.flush()
    time.sleep(1.0)
"""
        proc = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
        try:
            line = proc.stdout.readline()
            self.assertIn("locked", line)
            start = time.monotonic()
            with FullSuiteLock(lock_path=self.lock_path, no_wait=False, poll_interval=0.1):
                elapsed = time.monotonic() - start
                acquired.append(elapsed)
                self.assertGreaterEqual(elapsed, 0.4)
            proc.wait(timeout=5.0)
        finally:
            if proc.stdout:
                proc.stdout.close()
            if proc.poll() is None:
                proc.kill()
        self.assertEqual(len(acquired), 1)

    @slow
    def test_lock_exclusive_concurrent_acquires(self):
        from suite_guard import FullSuiteLock, LockHeldError
        results = []
        start = threading.Barrier(2)  # line both threads up so a loaded host cannot serialize them

        def try_acquire():
            start.wait(timeout=10)
            try:
                with FullSuiteLock(lock_path=self.lock_path, no_wait=True):
                    time.sleep(1.0)
                    return "acquired"
            except LockHeldError:
                return "held"
            except Exception as e:
                return f"err: {e}"

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
            f1 = ex.submit(try_acquire)
            f2 = ex.submit(try_acquire)
            results = [f1.result(), f2.result()]
        self.assertIn("acquired", results)
        self.assertIn("held", results)
        self.assertEqual(results.count("acquired"), 1)

    def test_waiter_retries_after_holder_releases(self):
        from suite_guard import FullSuiteLock
        holder = FullSuiteLock(lock_path=self.lock_path)
        holder.acquire()
        with mock.patch("suite_guard.time.sleep", side_effect=lambda _: holder.release()) as sleep:
            with FullSuiteLock(lock_path=self.lock_path, poll_interval=0.1):
                self.assertTrue(self.lock_path.exists())
            sleep.assert_called_once_with(0.1)
        self.assertFalse(self.lock_path.exists())


if __name__ == "__main__":
    unittest.main()
