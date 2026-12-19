import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

os.environ["CODING_COMPASS_TEST"] = "1"

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from unittest import mock

import platform_process
from agy_task.run_folders import is_pid_alive, sync_run_json_turn_start
from agy_task.stop import record_host_interrupted

try:
    from .helpers import spawn_cmd, slow
except ImportError:
    from helpers import spawn_cmd, slow

AGY_TASK_PY = SCRIPTS_DIR / "agy-task.py"


@slow
class TestHostInterruptLifecycle(unittest.TestCase):
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_host_int_"))
        self.runs_dir = self.temp_dir / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.workspace = self.temp_dir / "workspace"
        self.workspace.mkdir(parents=True, exist_ok=True)
        self.fake_agy = self.temp_dir / "fake_agy.py"
        self.fake_agy.write_text(
            'import json, sys\n'
            'print(json.dumps({"event": "init", "conversation_id": "conv-ok"}), flush=True)\n'
            'print(json.dumps({"event": "result", "result": {'
            '"conversation_id": "conv-ok", "status": "SUCCESS", "response": "Done", '
            '"duration_seconds": 0.1, "num_turns": 1, "usage": {"total_tokens": 5}'
            '}}), flush=True)\n',
            encoding="utf-8",
        )

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def _dead_pid(self) -> int:
        proc = subprocess.Popen([sys.executable, "-c", "pass"])
        proc.wait()
        return proc.pid

    def test_slow_finishing_host_not_marked_stopped_and_ends_success(self):
        finishing_marker = self.temp_dir / "finishing.marker"
        release_marker = self.temp_dir / "release.marker"
        slow_finish_agy = self.temp_dir / "slow_finish_agy.py"
        slow_finish_agy.write_text(
            "import json, subprocess, sys, time\n"
            "from pathlib import Path\n"
            f"FINISH = Path({str(finishing_marker)!r})\n"
            f"RELEASE = Path({str(release_marker)!r})\n"
            'print(json.dumps({"event": "init", "conversation_id": "conv-ok"}), flush=True)\n'
            'print(json.dumps({"event": "result", "result": {'
            '"conversation_id": "conv-ok", "status": "SUCCESS", "response": "Done", '
            '"duration_seconds": 0.1, "num_turns": 1, "usage": {"total_tokens": 5}'
            '}}), flush=True)\n'
            "subprocess.Popen(\n"
            "    [sys.executable, '-c',\n"
            "     'import time; from pathlib import Path; '\n"
            "     f'r = Path({str(RELEASE)!r}); '\n"
            "     'dl = time.monotonic() + 5.0; '\n"
            "     'exec(\"while not r.is_file() and time.monotonic() < dl: time.sleep(0.02)\")'],\n"
            "    stdin=subprocess.DEVNULL,\n"
            ")\n"
            "FINISH.write_text('1', encoding='utf-8')\n",
            encoding="utf-8",
        )

        brief = self.workspace / "brief.md"
        brief.write_text(
            "## Goal\nSlow finish test\n## Why\nEnsure live host is not backfilled\n"
            "## Current state\nStarting from commit 87ce7ed\n"
            "## Completion criteria\n- Ends SUCCESS\n## Validation\nbreadth: smallest\n",
            encoding="utf-8",
        )
        env = os.environ.copy()
        env.update(
            AGY_BIN=str(slow_finish_agy),
            AGY_TASK_BRIEF_CHECK="0",
            AGY_TASK_ACCOUNT_SETTLE="0",
            AGY_TASK_STALE_STREAM_SEC="0.05",
            PYTHONIOENCODING="utf-8",
        )
        pid_file = self.runs_dir / "slow-finish" / "turns" / "001" / "pid"
        spawn_proc = subprocess.Popen(
            spawn_cmd(
                id="slow-finish", brief=brief, cwd=self.workspace, runs_dir=self.runs_dir,
                why="slow finish test", group="smoke", no_account_check=True, no_guard=True,
            ),
            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        wait_proc = None
        try:
            deadline = time.monotonic() + 10
            while not finishing_marker.is_file() and time.monotonic() < deadline:
                if spawn_proc.poll() is not None:
                    break
                time.sleep(0.02)
            self.assertTrue(finishing_marker.is_file(), "worker did not reach finishing stage")

            worker_pid = int(pid_file.read_text(encoding="utf-8").strip())
            wait_dead = time.monotonic() + 5
            while is_pid_alive(worker_pid) and time.monotonic() < wait_dead:
                time.sleep(0.02)
            self.assertFalse(is_pid_alive(worker_pid))
            time.sleep(0.08)

            status_res = subprocess.run(
                [sys.executable, str(AGY_TASK_PY), "status", "--id", "slow-finish", "--runs-dir", str(self.runs_dir)],
                env=env, capture_output=True, text=True, timeout=10,
            )
            self.assertEqual(status_res.returncode, 0, status_res.stderr)
            self.assertIn("status: RUNNING", status_res.stdout)
            self.assertNotIn("INTERRUPTED", status_res.stdout)
            self.assertNotIn("STOPPED", status_res.stdout)
            run_dir = self.runs_dir / "slow-finish"
            self.assertFalse((run_dir / "turns" / "001" / "result.json").exists())
            self.assertFalse((run_dir / "result.json").exists())

            wait_proc = subprocess.Popen(
                [
                    sys.executable, str(AGY_TASK_PY), "wait", "--id", "slow-finish",
                    "--runs-dir", str(self.runs_dir), "--poll", "0.05", "--timeout", "5s", "--no-watch",
                ],
                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            time.sleep(0.15)
            self.assertIsNone(wait_proc.poll(), "wait exited early while host was alive")
            self.assertFalse((run_dir / "turns" / "001" / "result.json").exists())

            release_marker.write_text("go", encoding="utf-8")
            wait_out, wait_err = wait_proc.communicate(timeout=10)
            spawn_out, spawn_err = spawn_proc.communicate(timeout=10)
            self.assertEqual(wait_proc.returncode, 0, wait_err)
            self.assertIn("SUCCESS", wait_out)
            self.assertNotIn("STOPPED", wait_out)
            self.assertEqual(spawn_proc.returncode, 0, spawn_err)
            self.assertIn("status: SUCCESS", spawn_out)
        finally:
            release_marker.write_text("go", encoding="utf-8")
            for proc in (wait_proc, spawn_proc):
                if proc is not None and proc.poll() is None:
                    proc.kill()
                    proc.communicate()

        run_dir = self.runs_dir / "slow-finish"
        self.assertEqual(json.loads((run_dir / "result.json").read_text(encoding="utf-8"))["status"], "SUCCESS")
        self.assertEqual(json.loads((run_dir / "turns" / "001" / "result.json").read_text(encoding="utf-8"))["status"], "SUCCESS")
        self.assertEqual(json.loads((run_dir / "run.json").read_text(encoding="utf-8"))["latest_status"], "SUCCESS")

    def test_confirmed_exited_host_backfills_stopped_and_preserves_existing_result(self):
        dead_host = self._dead_pid()
        reused_proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(10)"])
        try:
            cases = [
                ("dead-host", dead_host, 12345.0, True),
                ("reused-host", reused_proc.pid, platform_process.process_create_time(reused_proc.pid) - 60.0, True),
                ("unknown-host", None, None, False),
            ]
            for run_id, host_pid, host_ctime, expect_backfill in cases:
                with self.subTest(run_id=run_id):
                    run_dir = self.runs_dir / run_id
                    turn_dir = run_dir / "turns" / "001"
                    turn_dir.mkdir(parents=True)
                    (turn_dir / "pid").write_text(f"{self._dead_pid()}\n", encoding="utf-8")
                    stream = turn_dir / "stream.ndjson"
                    stream.write_text('{"event": "init"}\n', encoding="utf-8")
                    old = time.time() - 200.0
                    os.utime(stream, (old, old))
                    run_data = {"run_id": run_id, "turn_count": 1, "latest_status": "RUNNING"}
                    if host_pid is not None:
                        run_data["host_pid"] = host_pid
                        run_data["host_create_time"] = host_ctime
                    (run_dir / "run.json").write_text(json.dumps(run_data), encoding="utf-8")

                    res = subprocess.run(
                        [sys.executable, str(AGY_TASK_PY), "status", "--id", run_id, "--runs-dir", str(self.runs_dir)],
                        capture_output=True, text=True, timeout=10,
                    )
                    self.assertEqual(res.returncode, 0, res.stderr)
                    turn_res = turn_dir / "result.json"
                    self.assertEqual(turn_res.is_file(), expect_backfill)
                    if expect_backfill:
                        self.assertEqual(json.loads(turn_res.read_text(encoding="utf-8"))["status"], "STOPPED")
                        record_host_interrupted(run_dir)
                        # Write a custom SUCCESS result and ensure backfill never overwrites it.
                        turn_res.write_text(json.dumps({"status": "SUCCESS", "exit_code": 0}), encoding="utf-8")
                        (run_dir / "result.json").write_text(json.dumps({"status": "SUCCESS", "exit_code": 0}), encoding="utf-8")
                        record_host_interrupted(run_dir)
                        self.assertEqual(json.loads(turn_res.read_text(encoding="utf-8"))["status"], "SUCCESS")
                        self.assertEqual(json.loads((run_dir / "result.json").read_text(encoding="utf-8"))["status"], "SUCCESS")
        finally:
            reused_proc.kill()
            reused_proc.wait()

    def test_previous_signal_handlers_called_after_backfill_and_restored(self):
        script = (
            "import json, os, signal, sys\n"
            "from pathlib import Path\n"
            f"sys.path.insert(0, {str(SCRIPTS_DIR)!r})\n"
            "from agy_task import runner\n"
            "run_dir = Path(sys.argv[1])\n"
            "sig = getattr(signal, sys.argv[2])\n"
            "raise_ki = sys.argv[3] == '1'\n"
            "events = []\n"
            "def old_handler(signum, frame):\n"
            "    res = json.loads((run_dir / 'turns' / '001' / 'result.json').read_text(encoding='utf-8'))\n"
            "    events.append(('called', signum, res['status']))\n"
            "    if raise_ki:\n"
            "        raise KeyboardInterrupt\n"
            "signal.signal(sig, old_handler)\n"
            "def fake_exec(**kw):\n"
            "    kw['on_started']()\n"
            "    os.kill(os.getpid(), sig)\n"
            "    kw['processor'].conversation_id = 'c1'\n"
            "    kw['processor'].last_response_text = 'ok'\n"
            "    from types import SimpleNamespace\n"
            "    return SimpleNamespace(exit_code=0, timed_out=False, error=None, stderr='', "
            "error_details=None, recovered_errors=(), account=None)\n"
            "runner.codex_failover.execute_turn = fake_exec\n"
            "raised = False\n"
            "try:\n"
            "    rc = runner.run_headless_agy(run_dir.name, 'task', run_dir.parent, "
            "runs_dir=run_dir.parent, guard=False, no_account_check=True, "
            "agent='agy', model='model-a')\n"
            "except KeyboardInterrupt:\n"
            "    raised = True\n"
            "    rc = -1\n"
            "restored = signal.getsignal(sig) is old_handler\n"
            "print(json.dumps({'events': events, 'raised': raised, 'rc': rc, 'restored': restored}))\n"
        )
        for signame, raise_ki in (("SIGTERM", "1"), ("SIGINT", "1"), ("SIGTERM", "0")):
            with self.subTest(signame=signame, raise_ki=raise_ki):
                run_id = f"sig-{signame.lower()}-{raise_ki}"
                run_dir = self.runs_dir / run_id
                proc = subprocess.run(
                    [sys.executable, "-c", script, str(run_dir), signame, raise_ki],
                    capture_output=True, text=True, timeout=10,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                payload = json.loads(proc.stdout.strip().splitlines()[-1])
                expected_sig = getattr(signal, signame)
                self.assertEqual(payload["events"], [["called", expected_sig, "STOPPED"]])
                self.assertTrue(payload["restored"])
                self.assertEqual(payload["raised"], raise_ki == "1")
                self.assertEqual(payload["rc"], -1 if raise_ki == "1" else 130)

    def test_sigterm_default_handler_preserves_signal_exit_and_cleans_up(self):
        slow_agy = self.temp_dir / "slow_agy.py"
        slow_agy.write_text(
            'import json, sys, time\n'
            'print(json.dumps({"event": "init", "conversation_id": "conv-dfl"}), flush=True)\n'
            'time.sleep(30)\n',
            encoding="utf-8",
        )
        brief = self.workspace / "brief.md"
        brief.write_text(
            "## Goal\nDefault SIGTERM\n## Why\nVerify SIG_DFL exit and cleanup\n"
            "## Current state\nStarting from commit 87ce7ed\n"
            "## Completion criteria\n- Signal exit preserved\n## Validation\nbreadth: smallest\n",
            encoding="utf-8",
        )
        env = os.environ.copy()
        env.update(AGY_BIN=str(slow_agy), AGY_TASK_BRIEF_CHECK="0", AGY_TASK_ACCOUNT_SETTLE="0")
        proc = subprocess.Popen(
            spawn_cmd(
                id="sigdfl-run", brief=brief, cwd=self.workspace, runs_dir=self.runs_dir,
                why="sigdfl test", group="smoke", no_account_check=True, no_guard=True,
            ),
            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        run_dir = self.runs_dir / "sigdfl-run"
        worker_pid = None
        try:
            pid_file = run_dir / "turns" / "001" / "pid"
            deadline = time.monotonic() + 10
            worker_pid = None
            while time.monotonic() < deadline:
                if pid_file.is_file():
                    text = pid_file.read_text(encoding="utf-8").strip()
                    if text:
                        worker_pid = int(text)
                        break
                time.sleep(0.02)
            self.assertIsNotNone(worker_pid, "pid file remained empty until timeout")
            os.kill(proc.pid, signal.SIGTERM)
            proc.communicate(timeout=10)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate()

        self.assertEqual(proc.returncode, -signal.SIGTERM)
        self.assertFalse(is_pid_alive(worker_pid))
        self.assertEqual(json.loads((run_dir / "result.json").read_text(encoding="utf-8"))["status"], "STOPPED")

    def test_sync_run_json_turn_start_records_host_only_for_matching_cli_host(self):
        run_dir = self.runs_dir / "host-filter"
        run_dir.mkdir(parents=True)
        rj = run_dir / "run.json"
        call = dict(
            run_json_path=rj, task_id="host-filter", title="host-filter",
            parent_id=None, cwd=self.workspace, worktree=None, branch=None,
            current_account="unknown", ticket_links=None,
        )
        with mock.patch.object(sys, "argv", ["python3", "-m", "unittest"]):
            data = sync_run_json_turn_start(current_turn=1, **call)
        self.assertNotIn("host_pid", data)
        self.assertNotIn("host_create_time", data)

        with mock.patch.object(sys, "argv", ["agy-task.py", "resume", "--id", "host-filter"]):
            resumed = sync_run_json_turn_start(current_turn=2, **call)
        self.assertEqual(resumed["host_pid"], os.getpid())
        self.assertIn("host_create_time", resumed)

        with mock.patch.object(sys, "argv", ["agy-task.py", "roundtable", "--id", "rt"]):
            direct_t3 = sync_run_json_turn_start(current_turn=3, **call)
        self.assertNotIn("host_pid", direct_t3)
        self.assertNotIn("host_create_time", direct_t3)


if __name__ == "__main__":
    unittest.main()
