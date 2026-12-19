"""Command Code guard ownership, recovery and runner lifetime regression tests."""
import json
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from agy_task.backends import commandcode_guard as guard_module

try:
    from . import helpers
except ImportError:
    import helpers

class CommandCodeGuardTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='commandcode-guard-tests-')
        self.addCleanup(self.tmp.cleanup)
        self.temp = Path(self.tmp.name).resolve()
        self.root = self.temp / 'workspace'
        self.root.mkdir()
        self.runs = self.temp / 'runs'
        self.runs.mkdir()
        subprocess.run(['git', 'init', str(self.root)], check=True, capture_output=True)
        self.settings = self.root / '.commandcode/settings.local.json'
        self.exclude = self.root / '.git/info/exclude'
        # Keep both lock files and journals local to this test, including children.
        patch = mock.patch.object(guard_module.tempfile, 'gettempdir', return_value=str(self.temp))
        patch.start()
        self.addCleanup(patch.stop)

    def guard(self, cwd=None):
        guard = guard_module.CommandCodeGuard(cwd or self.root, self.runs)
        self.addCleanup(guard.cleanup)
        return guard

    def originals(self):
        self.settings.parent.mkdir(exist_ok=True)
        self.settings.write_bytes(b'{"original":true}\r\n')
        self.exclude.write_bytes(b'# original\r\n')

    def child(self, cwd=None, crash=False, commit=False):
        script = '''
import os, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from agy_task.backends import commandcode_guard as module
module.tempfile.gettempdir = lambda: sys.argv[2]
print('START', flush=True)
guard = module.CommandCodeGuard(Path(sys.argv[3]), Path(sys.argv[4]))
print('READY', flush=True)
sys.stdin.readline()
if sys.argv[5] == 'crash':
    if sys.argv[6] == 'commit':
        with guard.original_settings_for_commit():
            os._exit(23)
    os._exit(23)
guard.cleanup()
'''
        proc = subprocess.Popen([sys.executable, '-c', script,
                                 str(Path(__file__).resolve().parents[1] / 'scripts'),
                                 str(self.temp), str(cwd or self.root), str(self.runs),
                                 'crash' if crash else 'clean', 'commit' if commit else 'worker'],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, encoding='utf-8')
        def close():
            if proc.poll() is None:
                proc.kill()
            proc.communicate(timeout=10)
        self.addCleanup(close)
        self.assertEqual(proc.stdout.readline().strip(), 'START')
        return proc

    def test_overlapping_processes_queue_before_snapshot_and_through_commit(self):
        for existing in (False, True):
            with self.subTest(existing=existing):
                if existing:
                    self.originals()
                else:
                    self.exclude.unlink()
                cwd = self.root
                first = self.guard()
                proc = self.child(cwd)
                ready = threading.Event()
                lines = []
                def read_ready():
                    lines.append(proc.stdout.readline().strip())
                    ready.set()
                reader = threading.Thread(target=read_ready)
                reader.start()
                try:
                    with first.original_settings_for_commit():
                        self.assertFalse(ready.wait(0.2), lines)
                    self.assertFalse(ready.is_set(), lines)
                    first.cleanup()
                    self.assertTrue(ready.wait(10))
                    self.assertEqual(lines, ['READY'])
                    output, error = proc.communicate('\n', timeout=10)
                    self.assertEqual(proc.returncode, 0, error)
                finally:
                    if proc.poll() is None:
                        proc.kill()
                    reader.join(timeout=10)
                self.assertEqual(guard_module._read(self.settings),
                                 b'{"original":true}\r\n' if existing else None)
                self.assertEqual(self.exclude.read_bytes(),
                                 (b'# original\r\n' if existing else b'') + b'.commandcode/\n')

    def test_cleanup_missing_directory_and_twice(self):
        for existing in (False, True):
            with self.subTest(existing=existing):
                if existing:
                    self.originals()
                guard = self.guard()
                self.settings.unlink()
                self.settings.parent.rmdir()
                guard.cleanup()
                if existing:
                    self.assertEqual(self.settings.read_bytes(), b'{"original":true}\r\n')
                else:
                    self.assertFalse(self.settings.parent.exists())
                guard.cleanup()

    def test_mid_install_failure_and_interrupt_restore_and_release(self):
        self.originals()
        write = guard_module._write
        for target, failure in ((self.settings, OSError('disk failed')),
                                (self.exclude, OSError('disk failed')),
                                (self.exclude, KeyboardInterrupt())):
            with self.subTest(target=target, failure=type(failure).__name__):
                self.originals()
                def fail_after_write(path, content):
                    write(path, content)
                    if path == target and content not in (b'{"original":true}\r\n', b'# original\r\n'):
                        raise failure
                with mock.patch.object(guard_module, '_write', side_effect=fail_after_write):
                    with self.assertRaises(type(failure)):
                        self.guard()
                self.assertEqual(self.settings.read_bytes(), b'{"original":true}\r\n')
                self.assertEqual(self.exclude.read_bytes(), b'# original\r\n.commandcode/\n')
                self.originals()
                self.guard().cleanup()

    def test_crash_journal_recovers_worker_and_commit_states(self):
        for existing, commit in ((False, False), (True, False), (True, True)):
            with self.subTest(existing=existing, commit=commit):
                if existing:
                    self.originals()
                else:
                    self.exclude.unlink()
                proc = self.child(crash=True, commit=commit)
                self.assertEqual(proc.stdout.readline().strip(), 'READY')
                proc.communicate('\n', timeout=10)
                self.assertEqual(proc.returncode, 23)
                guard = self.guard()
                self.assertEqual(guard.originals[self.settings],
                                 b'{"original":true}\r\n' if existing else None)
                guard.cleanup()
                self.assertEqual(self.exclude.read_bytes(),
                                 (b'# original\r\n' if existing else b'') + b'.commandcode/\n')
                self.assertEqual(guard_module._read(self.settings),
                                 b'{"original":true}\r\n' if existing else None)

    def test_crash_recovery_preserves_external_edit_and_journal(self):
        self.originals()
        proc = self.child(crash=True)
        self.assertEqual(proc.stdout.readline().strip(), 'READY')
        proc.communicate('\n', timeout=10)
        self.settings.write_bytes(b'external edit')
        with self.assertRaisesRegex(RuntimeError, 'preserved unexpected edit'):
            self.guard()
        self.assertEqual(self.settings.read_bytes(), b'external edit')
        journals = list((self.temp / 'agy-commandcode-guard').glob('*.json'))
        self.assertTrue(any(json.loads(p.read_bytes()).get('original') == b'{"original":true}\r\n'.hex()
                            for p in journals))
        # A rejected recovery releases ownership and remains recoverable.
        self.settings.write_bytes(b'{"original":true}\r\n')
        self.guard().cleanup()

    def test_commit_exception_and_cleanup_preserve_external_changes(self):
        self.originals()
        guard = self.guard()
        temporary = self.settings.read_bytes()
        with self.assertRaisesRegex(ValueError, 'commit failed'):
            with guard.original_settings_for_commit():
                raise ValueError('commit failed')
        self.assertEqual(self.settings.read_bytes(), temporary)
        self.exclude.write_bytes(b'external exclude')
        guard.cleanup()
        self.assertEqual(self.settings.read_bytes(), b'{"original":true}\r\n')
        self.assertEqual(self.exclude.read_bytes(), b'external exclude')
        guard.cleanup()

    def test_interrupt_while_waiting_releases_partial_ownership(self):
        self.originals()
        owner_type = guard_module._Ownership
        acquired = []
        def acquire(path, run_id='unknown'):
            if acquired:
                raise KeyboardInterrupt()
            owner = owner_type(path)
            acquired.append(owner)
            return owner
        with mock.patch.object(guard_module, '_Ownership', side_effect=acquire):
            with self.assertRaises(KeyboardInterrupt):
                self.guard()
        self.assertTrue(acquired[0].stream.closed)
        self.guard().cleanup()

    def test_interrupt_during_os_lock_wait(self):
        guard = self.guard()
        with mock.patch.object(guard_module.time, 'sleep', side_effect=KeyboardInterrupt()):
            with self.assertRaises(KeyboardInterrupt):
                guard_module._Ownership(self.settings)
        guard.cleanup()
        self.guard().cleanup()

    def test_write_verification_failure_preserves_unknown_content(self):
        self.originals()
        replace = guard_module.os.replace
        def corrupt(source, target):
            replace(source, target)
            if target == self.settings:
                target.write_bytes(b'corrupted')
        with mock.patch.object(guard_module.os, 'replace', side_effect=corrupt):
            with self.assertRaisesRegex(RuntimeError, 'preserved unexpected edit') as caught:
                self.guard()
        self.assertIsInstance(caught.exception.__context__, OSError)
        self.assertIn('write verification failed', str(caught.exception.__context__))
        self.assertEqual(self.settings.read_bytes(), b'corrupted')
        self.assertTrue([p for p in (self.temp / 'agy-commandcode-guard').glob('*.json')
                         if not p.name.endswith('.holder.json')])

    def test_runner_guard_cleanup_on_interrupt_exception_and_partial_result(self):
        from agy_task.runner import run_headless_agy
        from agy_task.stop import record_host_interrupted
        self.originals()
        for outcome in ('interrupt', 'exception', 'partial'):
            def execute(**kwargs):
                if outcome == 'interrupt':
                    raise KeyboardInterrupt()
                if outcome == 'exception':
                    raise OSError('launch failed')
                kwargs['processor'].last_response_text = 'partial output'
                return 1, False, 'execution stopped', ''
            with self.subTest(outcome=outcome), \
                 mock.patch('agy_task.runner._execute_turn_proc', side_effect=execute), \
                 mock.patch('agy_task.runner.get_git_info', return_value=(None, None, None)), \
                 mock.patch('agy_task.backends.commandcode.auto_commit'):
                kwargs = dict(runs_dir=self.runs, agent='commandcode',
                              model='deepseek/deepseek-v4.1-flash',
                              tier='轻', effort='high', guard=True, no_account_check=True)
                if outcome == 'interrupt':
                    with self.assertRaises(KeyboardInterrupt):
                        run_headless_agy(outcome, 'prompt', self.root, **kwargs)
                    record_host_interrupted(self.runs / outcome)
                else:
                    self.assertEqual(run_headless_agy(outcome, 'prompt', self.root, **kwargs), 1)
                self.assertEqual(self.settings.read_bytes(), b'{"original":true}\r\n')
                self.assertEqual(self.exclude.read_bytes(), b'# original\r\n.commandcode/\n')

    def test_linked_worktree_starts_while_first_guard_is_held(self):
        self.originals()
        other = self.temp / 'linked'
        subprocess.run(['git', '-C', str(self.root), 'worktree', 'add', '--orphan', str(other)],
                       check=True, capture_output=True)
        self.guard()
        with mock.patch.dict(os.environ, AGY_COMMANDCODE_GUARD_WAIT_SEC='0.1'):
            second = self.guard(other)
        self.assertEqual(second.exclude, self.exclude.resolve())
        second.cleanup()
        self.assertFalse((other / '.commandcode').exists())
        self.assertEqual(self.exclude.read_bytes(), b'# original\r\n.commandcode/\n')

    def test_guard_waits_name_holder_and_timeout_becomes_failed_run(self):
        from agy_task.runner import run_headless_agy
        first = self.guard()
        for lease in (False, True):
            with self.subTest(lease=lease):
                if lease:
                    # Keep the inherited-worker lease, but release runner ownership.
                    first.owners[self.settings].stream.close()
                error = io.StringIO()
                with mock.patch.dict(os.environ, AGY_COMMANDCODE_GUARD_WAIT_SEC='0.01'), \
                     mock.patch('sys.stderr', error):
                    rc = run_headless_agy('waiting', 'prompt', self.root, runs_dir=self.runs,
                                          agent='commandcode', no_account_check=True)
                self.assertEqual(rc, 1)
                message = error.getvalue()
                for expected in (str(self.settings), self.runs.name, str(os.getpid()),
                                 '已等待', '等待超时', 'worktree'):
                    self.assertIn(expected, message)
                self.assertNotIn('Traceback', message)
                data = json.loads((self.runs / 'waiting/run.json').read_text(encoding='utf-8'))
                self.assertEqual(data['latest_status'], 'ERROR')
        first.cleanup()
        self.guard().cleanup()

    def test_guard_wait_reports_every_thirty_seconds(self):
        owner = self.guard().owners[self.settings]
        owner.wait_sec = 61
        error = io.StringIO()
        with mock.patch.object(guard_module.time, 'monotonic', side_effect=[0, 29, 30, 61]), \
             mock.patch.object(guard_module.time, 'sleep'), mock.patch('sys.stderr', error):
            report = owner._waiting(owner.holder, 0, 0)
            report = owner._waiting(owner.holder, 0, report)
            report = owner._waiting(owner.holder, 0, report)
            with self.assertRaises(TimeoutError):
                owner._waiting(owner.holder, 0, report)
        self.assertEqual(error.getvalue().count('已等待'), 3)
        self.assertIn('30.0 秒', error.getvalue())


if __name__ == '__main__':
    unittest.main()
