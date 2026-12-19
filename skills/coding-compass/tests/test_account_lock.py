"""Exercise account locking on real files, including Windows empty-file races."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
from agy_task.accounts import AccountLock


class AccountLockTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="account-lock-")
        self.addCleanup(self.temp.cleanup)
        self.runs = Path(self.temp.name)

    def test_concurrent_changes_from_fresh_directory(self):
        for round_number in range(20):
            with self.subTest(round=round_number):
                self.assertFalse((self.runs / "_locks").exists())
                start = threading.Barrier(8)
                guard = threading.Lock()
                active = completed = entries = 0

                def contend(worker):
                    nonlocal active, completed, entries
                    lock = AccountLock(self.runs, f"worker-{worker}")
                    start.wait(timeout=10)
                    for _ in range(50):
                        with lock._changes(blocking=False) as acquired:
                            if acquired:
                                with guard:
                                    active += 1
                                try:
                                    self.assertEqual(active, 1, "overlapping mutex owners")
                                    time.sleep(0.001)  # Let contenders try the held mutex.
                                finally:
                                    with guard:
                                        active -= 1
                                        entries += 1
                        with guard:
                            completed += 1
                        time.sleep(0)  # Let another contender make progress.

                with ThreadPoolExecutor(max_workers=8) as pool:
                    futures = [pool.submit(contend, worker) for worker in range(8)]
                    for future in futures:
                        future.result()  # Propagate every worker exception to unittest.
                self.assertEqual((active, completed), (0, 400))
                self.assertGreater(entries, 0)
                with AccountLock(self.runs, "after-workers")._changes(blocking=False) as acquired:
                    self.assertTrue(acquired, "mutex leaked after workers exited")
                shutil.rmtree(self.runs / "_locks")  # Next round races first creation again.

    @unittest.skipUnless(os.name == "nt", "Windows byte-range locking regression")
    def test_empty_handle_opened_before_another_owner_locks(self):
        import msvcrt

        contender = AccountLock(self.runs, "contender")
        contender.lock_dir.mkdir()
        mutex = contender.lock_dir / "account.mutex"
        with mutex.open("a+b") as stale, mutex.open("a+b") as owner:
            # Windows permits an owner to lock byte zero of an empty file.
            msvcrt.locking(owner.fileno(), msvcrt.LK_NBLCK, 1)
            try:
                with mock.patch.object(Path, "open", return_value=stale):
                    with contender._changes(blocking=False) as acquired:
                        self.assertFalse(acquired)
            finally:
                msvcrt.locking(owner.fileno(), msvcrt.LK_UNLCK, 1)
        with contender._changes(blocking=False) as acquired:
            self.assertTrue(acquired)

    def test_exception_and_interrupt_release_mutex(self):
        owner = AccountLock(self.runs, "owner")
        contender = AccountLock(self.runs, "contender")
        for error in (RuntimeError, KeyboardInterrupt):
            with self.subTest(error=error.__name__):
                with self.assertRaises(error):
                    with owner._changes():
                        raise error("leave protected metadata changes")
                with contender._changes(blocking=False) as acquired:
                    self.assertTrue(acquired)

    def test_lock_left_by_dead_process_does_not_block(self):
        owner = AccountLock(self.runs, "dead-owner")
        owner.lock_dir.mkdir(parents=True)
        owner.lock_file.write_text(json.dumps(
            {"pid": 999999999, "task_id": "dead-owner", "acquired_at": 0, "token": "stale"}),
            encoding="utf-8")
        contender = AccountLock(self.runs, "contender")
        with mock.patch("agy_task.accounts.is_pid_alive", return_value=False):
            self.assertTrue(contender.acquire(timeout=1.0))
        contender.release()
        self.assertFalse(owner.lock_file.exists())

    def test_lock_held_by_live_process_times_out(self):
        owner = AccountLock(self.runs, "owner")
        self.assertTrue(owner.acquire(timeout=1.0))
        try:
            contender = AccountLock(self.runs, "contender")
            self.assertFalse(contender.acquire(timeout=0.1))
            self.assertIn("等待账号锁", contender.last_error)
        finally:
            owner.release()


if __name__ == "__main__":
    unittest.main()
