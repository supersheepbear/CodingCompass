"""Account ownership and safe stopping before the first worker turn."""
import argparse
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from agy_task.accounts import AccountLock
from agy_task import accounts
from agy_task.detach import reserve_run, run_claim_path, write_spawn_state
from agy_task.stop import stop_worker
import platform_process


class StartupLocksTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_live_old_account_owner_waits_with_periodic_reports_and_timeout(self) -> None:
        owner = AccountLock(self.root, 'holder')
        self.assertTrue(owner.acquire())
        self.addCleanup(owner.release)
        data = json.loads(owner.lock_file.read_text())
        data['acquired_at'] = time.time() - 120
        owner.lock_file.write_text(json.dumps(data))
        waiter = AccountLock(self.root, 'waiter')
        error = io.StringIO()
        with mock.patch.object(accounts.time, 'monotonic', side_effect=[0, 0, 30, 60]), \
             mock.patch.object(accounts.time, 'sleep'), mock.patch('sys.stderr', error):
            self.assertFalse(waiter.acquire(timeout=60))
        for expected in ('holder', str(os.getpid()), '0.0 秒', '30.0 秒', '60.0 秒', '等待超时'):
            self.assertIn(expected, error.getvalue())
        waiter.release()
        self.assertTrue(owner.lock_file.exists())

    def test_dead_account_owner_is_reclaimed_and_old_release_preserves_new_owner(self) -> None:
        old = AccountLock(self.root, 'dead')
        self.assertTrue(old.acquire())
        new = AccountLock(self.root, 'replacement')
        with mock.patch.object(accounts, 'is_pid_alive', return_value=False):
            self.assertTrue(new.acquire(timeout=0))
        old.release()
        self.assertEqual(json.loads(new.lock_file.read_text())['task_id'], 'replacement')
        new.release()
        self.assertFalse(new.lock_file.exists())

        lock = AccountLock(self.root, 'recovery')
        for content in ('', '{broken', '[]', '{"pid":0}'):
            with self.subTest(content=content):
                lock.lock_file.write_text(content, encoding='utf-8')
                with mock.patch('sys.stderr', io.StringIO()):
                    self.assertFalse(lock.acquire(timeout=0))
                old = time.time() - 10
                os.utime(lock.lock_file, (old, old))
                link = os.link
                def publish(source, target) -> None:
                    record = json.loads(Path(source).read_text(encoding='utf-8'))
                    self.assertEqual(record['task_id'], 'recovery')
                    self.assertEqual(record['pid'], os.getpid())
                    self.assertFalse(Path(target).exists())
                    link(source, target)
                with mock.patch.object(accounts.os, 'link', side_effect=publish) as linked:
                    self.assertTrue(lock.acquire(timeout=0))
                linked.assert_called_once()
                lock.release()
                self.assertEqual(sorted(p.name for p in lock.lock_dir.iterdir()), ['account.mutex'])

    def host(self, run_id: str, *, equals: bool = False) -> subprocess.Popen:
        script = self.root / 'agy-task.py'
        script.write_text('import time\ntime.sleep(60)\n', encoding='utf-8')
        args = [f'--id={run_id}'] if equals else ['--id', run_id]
        proc = subprocess.Popen([sys.executable, str(script), 'spawn', *args])
        def cleanup() -> None:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=5)
        self.addCleanup(cleanup)
        return proc

    def test_stop_without_live_turn_terminates_verified_foreground_host(self) -> None:
        for turn in ('missing', 'equals', 'dead', 'live'):
            with self.subTest(turn=turn):
                run_dir = self.root / turn
                run_dir.mkdir()
                host = self.host(turn, equals=turn == 'equals')
                token = reserve_run(self.root, turn)
                write_spawn_state(argparse.Namespace(_spawn_token=token), run_dir / 'run.json', {})
                data = json.loads((run_dir / 'run.json').read_text())
                self.assertEqual(data['host_pid'], os.getpid())
                self.assertEqual(data['host_create_time'], platform_process.process_create_time(os.getpid()))
                data.update(host_pid=host.pid, host_create_time=platform_process.process_create_time(host.pid))
                (run_dir / 'run.json').write_text(json.dumps(data))
                if turn not in ('missing', 'equals'):
                    tdir = run_dir / 'turns/001'
                    tdir.mkdir(parents=True)
                    (tdir / 'pid').write_text(str(host.pid if turn == 'live' else 99999999))
                original_run = subprocess.run
                def terminate_fixture(cmd, **kwargs):
                    if cmd[0] == 'taskkill':
                        # The sandbox forbids taskkill process enumeration.
                        self.assertEqual(cmd, ['taskkill', '/F', '/T', '/PID', str(host.pid)])
                        host.kill()
                        return subprocess.CompletedProcess(cmd, 0)
                    return original_run(cmd, **kwargs)
                with mock.patch.object(subprocess, 'run', side_effect=terminate_fixture):
                    self.assertTrue(stop_worker(turn, self.root))
                host.wait(timeout=5)
                self.assertEqual(json.loads((run_dir / 'run.json').read_text())['latest_status'], 'STOPPED')
                self.assertFalse(run_claim_path(self.root, turn).exists())

    def test_stop_refuses_reused_pid_wrong_run_and_unavailable_identity(self) -> None:
        for equals in (False, True):
            host = self.host('correct', equals=equals)
            runs_dir = self.root / str(equals)
            for run_id, birth in (('wrong', platform_process.process_create_time(host.pid)),
                                  ('correct', 0), ('legacy', None)):
                with self.subTest(equals=equals, run_id=run_id):
                    run_dir = runs_dir / run_id
                    run_dir.mkdir(parents=True)
                    (run_dir / 'run.json').write_text(json.dumps({
                        'host_pid': host.pid, 'host_create_time': birth,
                        'latest_status': 'RUNNING',
                    }))
                    with mock.patch('sys.stderr', io.StringIO()):
                        self.assertFalse(stop_worker(run_id, runs_dir))
                    self.assertIsNone(host.poll())
                    self.assertEqual(json.loads((run_dir / 'run.json').read_text())['latest_status'], 'RUNNING')


if __name__ == '__main__':
    unittest.main()
