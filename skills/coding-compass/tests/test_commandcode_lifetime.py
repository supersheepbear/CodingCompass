"""Regressions for orphaned workers and account locks during guard acquisition."""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from agy_task.backends import commandcode_guard as guard_module
from agy_task.accounts import AccountLock
from agy_task.runner import run_headless_agy
from agy_task import runner
from agy_task.backends import get_backend

try:
    from . import helpers
except ImportError:
    import helpers


class CommandCodeLifetimeTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix='commandcode-lifetime-')
        self.addCleanup(self.tmp.cleanup)
        self.temp = Path(self.tmp.name).resolve()
        self.root = self.temp / 'workspace'
        self.root.mkdir()
        self.runs = self.temp / 'runs'
        self.runs.mkdir()
        subprocess.run(['git', 'init', str(self.root)], check=True, capture_output=True)
        self.settings = self.root / '.commandcode/settings.local.json'
        self.settings.parent.mkdir()
        self.settings.write_bytes(b'{"original":true}\r\n')
        self.exclude = self.root / '.git/info/exclude'
        self.exclude.write_bytes(b'# original\r\n')
        patch = mock.patch.object(guard_module.tempfile, 'gettempdir', return_value=str(self.temp))
        patch.start()
        self.addCleanup(patch.stop)

    def wait_for(self, path: Path) -> None:
        deadline = time.monotonic() + 10
        while not path.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue(path.exists(), str(path))

    def test_recovery_waits_for_worker_after_runner_crashes(self) -> None:
        worker = self.temp / 'worker.py'
        worker.write_text('''import sys, time
from pathlib import Path
root = Path(sys.argv[1])
(root / 'ready').touch()
while not (root / 'release').exists():
    time.sleep(0.02)
(root / 'done').touch()
''', encoding='utf-8')
        parent = self.temp / 'parent.py'
        parent.write_text('''import os, sys, threading, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from agy_task.backends import commandcode_guard as module
from agy_task.runner import _execute_turn_proc
from agy_task.stream import StreamProcessor
from agy_task.backends import get_backend
root = Path(sys.argv[2])
module.tempfile.gettempdir = lambda: str(root)
backend = get_backend('commandcode')
backend.setup_guard(root / 'workspace', root / 'runs', True)
def crash():
    while not (root / 'ready').exists():
        time.sleep(0.02)
    os._exit(23)
threading.Thread(target=crash, daemon=True).start()
processor = StreamProcessor('orphan', root / 'runs', backend=backend)
_execute_turn_proc([sys.executable, str(root / 'worker.py'), str(root)],
                   root / 'workspace', dict(os.environ), processor,
                   root / 'stderr.txt', None, pid_file=root / 'worker.pid')
''', encoding='utf-8')
        proc = subprocess.Popen([sys.executable, str(parent),
                                 str(Path(__file__).resolve().parents[1] / 'scripts'), str(self.temp)],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding='utf-8')
        def stop_worker() -> None:
            (self.temp / 'release').touch()
            if proc.poll() is None:
                proc.kill()
            proc.communicate(timeout=10)
            if (self.temp / 'worker.pid').exists() and not (self.temp / 'done').exists():
                try:
                    os.kill(int((self.temp / 'worker.pid').read_text()), signal.SIGTERM)
                except ProcessLookupError:
                    pass
        self.addCleanup(stop_worker)
        self.wait_for(self.temp / 'ready')
        _, error = proc.communicate(timeout=10)
        self.assertEqual(proc.returncode, 23, error)
        temporary = self.settings.read_bytes()
        guarded_exclude = self.exclude.read_bytes()
        recovery_script = '''import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from agy_task.backends import commandcode_guard as module
root = Path(sys.argv[2])
module.tempfile.gettempdir = lambda: str(root)
(root / 'recovering').touch()
guard = module.CommandCodeGuard(root / 'workspace', root / 'runs')
(root / 'recovered').touch()
guard.cleanup()
'''
        recovery = subprocess.Popen([sys.executable, '-c', recovery_script,
                                     str(Path(__file__).resolve().parents[1] / 'scripts'), str(self.temp)],
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding='utf-8')
        def stop_recovery() -> None:
            (self.temp / 'release').touch()
            recovery.communicate(timeout=10)
        self.addCleanup(stop_recovery)
        self.wait_for(self.temp / 'recovering')
        with self.assertRaises(subprocess.TimeoutExpired):
            recovery.wait(timeout=0.3)
        self.assertFalse((self.temp / 'recovered').exists())
        self.assertEqual(self.settings.read_bytes(), temporary)
        self.assertEqual(self.exclude.read_bytes(), guarded_exclude)
        self.assertIn('permissions', json.loads(temporary))
        self.assertFalse((self.temp / 'done').exists())
        (self.temp / 'release').touch()
        _, error = recovery.communicate(timeout=10)
        self.assertEqual(recovery.returncode, 0, error)
        self.assertTrue((self.temp / 'done').exists())
        self.assertEqual(self.settings.read_bytes(), b'{"original":true}\r\n')
        self.assertEqual(self.exclude.read_bytes(), b'# original\r\n.commandcode/\n')

    def test_guard_wait_interrupt_and_install_error_release_account_lock(self) -> None:
        first = guard_module.CommandCodeGuard(self.root, self.runs)
        self.addCleanup(first.cleanup)
        lock_file = self.runs / '_locks/account.lock'
        for error in (KeyboardInterrupt(), OSError('install failed')):
            with self.subTest(error=type(error).__name__):
                def interrupt(_delay: float) -> None:
                    self.assertFalse(lock_file.exists())
                    raise error
                with mock.patch.object(guard_module.time, 'sleep', side_effect=interrupt):
                    with self.assertRaises(type(error)):
                        run_headless_agy('waiting', 'prompt', self.root, runs_dir=self.runs,
                                         agent='commandcode', guard=True)
                self.assertFalse(lock_file.exists())
                next_account = AccountLock(self.runs, 'next')
                self.assertTrue(next_account.acquire(timeout=0))
                next_account.release()
        first.cleanup()
        guard_module.CommandCodeGuard(self.root, self.runs).cleanup()

    def test_process_interrupt_waits_for_worker_and_spawn_error_releases_handles(self) -> None:
        backend = get_backend('commandcode')
        guard = backend.setup_guard(self.root, self.runs, True)
        self.addCleanup(guard.cleanup)
        processor = runner.StreamProcessor('interrupt', self.runs, backend=backend)
        def interrupt() -> None:
            raise KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):
            runner._execute_turn_proc([sys.executable, '-c', 'import time; time.sleep(60)'],
                                      self.root, dict(os.environ), processor,
                                      self.temp / 'stderr.txt', None, on_started=interrupt)
        with mock.patch.object(guard_module.subprocess, 'Popen', side_effect=OSError('spawn failed')):
            with self.assertRaisesRegex(OSError, 'spawn failed'):
                runner._execute_turn_proc(['missing'], self.root, dict(os.environ), processor,
                                          self.temp / 'stderr.txt', None)
        guard.cleanup()
        self.assertEqual(self.settings.read_bytes(), b'{"original":true}\r\n')
        self.assertEqual(self.exclude.read_bytes(), b'# original\r\n.commandcode/\n')


if __name__ == '__main__':
    unittest.main()
