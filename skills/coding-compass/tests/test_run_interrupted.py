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

import importlib.util
spec = importlib.util.spec_from_file_location("agy_task", SCRIPTS_DIR / "agy-task.py")
agy_task = importlib.util.module_from_spec(spec)
spec.loader.exec_module(agy_task)

AGY_TASK_PY = SCRIPTS_DIR / "agy-task.py"

from run_history.index import build_history
from run_history.runs import parse_worker_run

try:
    from .helpers import spawn_cmd, slow
except ImportError:
    from helpers import spawn_cmd, slow


@slow
class TestRunInterrupted(unittest.TestCase):
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_run_interrupted_"))
        self.runs_dir = self.temp_dir / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.workspace = self.temp_dir / "workspace"
        self.workspace.mkdir(parents=True, exist_ok=True)

        self.fake_agy = self.temp_dir / "fake_agy.py"
        self.fake_agy.write_text(
            '''import sys, json, time
conv_id = "conv-fake-interrupted"
print(json.dumps({"event": "init", "conversation_id": conv_id}))
print(json.dumps({
    "event": "result",
    "result": {
        "conversation_id": conv_id,
        "status": "SUCCESS",
        "response": "Done",
        "duration_seconds": 0.1,
        "num_turns": 1,
        "usage": {"total_tokens": 5}
    }
}))
sys.exit(0)
''',
            encoding="utf-8",
        )
        self.orig_env = os.environ.copy()
        os.environ["AGY_BIN"] = str(self.fake_agy)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.orig_env)
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def _get_dead_pid(self) -> int:
        p = subprocess.Popen([sys.executable, "-c", "import sys; sys.exit(0)"])
        p.wait()
        return p.pid

    def test_runner_records_pid_in_turn_folder(self):
        """Turn folder must contain pid file with the process PID when agy runs."""
        brief_file = self.workspace / "brief.md"
        brief_file.write_text(
            "Hello\n\n## Goal\nTest\n## Current state\nClean\n## Completion criteria\n- Done\n## Validation\nbreadth: smallest\n",
            encoding="utf-8",
        )
        res = subprocess.run(
            spawn_cmd(
                id='worker-pid-test',
                brief=brief_file,
                cwd=self.workspace,
                runs_dir=self.runs_dir,
                why='testing runner pid',
                group='smoke',
            ),
            capture_output=True, text=True,
        )
        self.assertEqual(res.returncode, 0, f"spawn failed: {res.stderr}")
        turn_pid_file = self.runs_dir / "worker-pid-test" / "turns" / "001" / "pid"
        self.assertTrue(turn_pid_file.is_file(), f"Expected pid file at {turn_pid_file}")
        pid_text = turn_pid_file.read_text(encoding="utf-8").strip()
        self.assertTrue(pid_text.isdigit())
        self.assertGreater(int(pid_text), 0)

    def test_dead_pid_stale_stream_marks_interrupted_in_run_json(self):
        """Dead PID + no result.json + stale stream (> 2m) updates run.json latest_status to INTERRUPTED."""
        run_id = "interrupted-run-1"
        r_dir = self.runs_dir / run_id
        turn_dir = r_dir / "turns" / "001"
        turn_dir.mkdir(parents=True, exist_ok=True)

        dead_pid = self._get_dead_pid()
        (turn_dir / "pid").write_text(f"{dead_pid}\n", encoding="utf-8")
        stream_file = turn_dir / "stream.ndjson"
        stream_file.write_text('{"event": "init"}\n', encoding="utf-8")
        # Stale stream: modified 3 minutes ago
        past_time = time.time() - 180.0
        os.utime(stream_file, (past_time, past_time))

        run_json = r_dir / "run.json"
        run_data = {
            "run_id": run_id,
            "turn_count": 1,
            "latest_status": "RUNNING",
            "conversation_id": "conv-int-1",
        }
        run_json.write_text(json.dumps(run_data), encoding="utf-8")

        # Calling status or wait should trigger detection and update run.json
        res = subprocess.run(
            [sys.executable, str(AGY_TASK_PY), "status", "--id", run_id, "--runs-dir", str(self.runs_dir)],
            capture_output=True, text=True,
        )
        self.assertEqual(res.returncode, 0, f"status failed: {res.stderr}")
        self.assertIn("status: INTERRUPTED", res.stdout)

        updated_data = json.loads(run_json.read_text(encoding="utf-8"))
        self.assertEqual(updated_data["latest_status"], "INTERRUPTED")
        self.assertFalse((turn_dir / "result.json").exists())

    def test_sigterm_to_host_writes_stopped_result(self):
        slow_agy = self.temp_dir / "slow_agy.py"
        slow_agy.write_text(
            'import json, sys, time\n'
            'print(json.dumps({"event": "init", "conversation_id": "conv-slow"}), flush=True)\n'
            'time.sleep(30)\n',
            encoding="utf-8",
        )
        brief_file = self.workspace / "brief.md"
        brief_file.write_text(
            "## Goal\nSignal test\n## Why\nTest host interruption\n"
            "## Current state\nStarting from commit 463fb7b\n"
            "## Completion criteria\n- Worker is stopped\n"
            "## Validation\nbreadth: smallest\n",
            encoding="utf-8",
        )
        env = os.environ.copy()
        env.update(AGY_BIN=str(slow_agy), AGY_TASK_BRIEF_CHECK="0",
                   AGY_TASK_ACCOUNT_SETTLE="0", PYTHONIOENCODING="utf-8")
        proc = subprocess.Popen(
            spawn_cmd(id="sigterm-run", brief=brief_file, cwd=self.workspace,
                      runs_dir=self.runs_dir, why="signal test", group="smoke",
                      no_account_check=True, no_guard=True),
            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        run_dir = self.runs_dir / "sigterm-run"
        try:
            pid_file = run_dir / "turns" / "001" / "pid"
            deadline = time.monotonic() + 10
            while not pid_file.is_file() and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(pid_file.is_file(), "worker did not start")
            os.kill(proc.pid, signal.SIGTERM)
            proc.communicate(timeout=10)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate()

        result = json.loads((run_dir / "result.json").read_text(encoding="utf-8"))
        self.assertEqual(result["status"], "STOPPED")
        self.assertEqual(result["error"], "host 进程被中断/杀掉")
        run_data = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(run_data["latest_status"], "STOPPED")

    def test_wait_reports_interrupted_and_exits_0(self):
        """agy-task wait reports INTERRUPTED without a result and exits 0 as observation only."""
        for pid_mode in ("dead", "missing"):
            with self.subTest(pid_mode=pid_mode):
                run_id = f"interrupted-run-2-{pid_mode}"
                r_dir = self.runs_dir / run_id
                turn_dir = r_dir / "turns" / "001"
                turn_dir.mkdir(parents=True, exist_ok=True)

                if pid_mode == "dead":
                    dead_pid = self._get_dead_pid()
                    (turn_dir / "pid").write_text(f"{dead_pid}\n", encoding="utf-8")
                stream_file = turn_dir / "stream.ndjson"
                stream_file.write_text('{"event": "init"}\n', encoding="utf-8")
                past_time = time.time() - 200.0
                os.utime(stream_file, (past_time, past_time))

                run_json = r_dir / "run.json"
                run_data = {
                    "run_id": run_id,
                    "turn_count": 1,
                    "latest_status": "RUNNING",
                }
                run_json.write_text(json.dumps(run_data), encoding="utf-8")

                res = subprocess.run(
                    [sys.executable, str(AGY_TASK_PY), "wait", "--id", run_id, "--runs-dir", str(self.runs_dir), "--poll", "0.05", "--timeout", "2s"],
                    capture_output=True, text=True,
                )
                self.assertEqual(res.returncode, 0, f"wait failed: {res.stderr}")
                self.assertIn(f"[{run_id}] INTERRUPTED", res.stdout)
                self.assertIn("result: unavailable", res.stdout)
                self.assertNotIn("Last failure lines", res.stdout)
                self.assertNotIn("SUCCESS", res.stdout)

                # run.json latest_status is INTERRUPTED
                updated_data = json.loads(run_json.read_text(encoding="utf-8"))
                self.assertEqual(updated_data["latest_status"], "INTERRUPTED")

    def test_live_pid_reports_running_not_interrupted(self):
        """Live PID is reported as RUNNING and wait does not treat it as finished."""
        run_id = "running-run"
        r_dir = self.runs_dir / run_id
        turn_dir = r_dir / "turns" / "001"
        turn_dir.mkdir(parents=True, exist_ok=True)

        # Start a live background process
        live_proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(10)"])
        try:
            (turn_dir / "pid").write_text(f"{live_proc.pid}\n", encoding="utf-8")
            stream_file = turn_dir / "stream.ndjson"
            stream_file.write_text('{"event": "init"}\n', encoding="utf-8")
            # Even if stream was stale, live pid must keep it RUNNING
            past_time = time.time() - 200.0
            os.utime(stream_file, (past_time, past_time))

            run_json = r_dir / "run.json"
            run_data = {
                "run_id": run_id,
                "turn_count": 1,
                "latest_status": "RUNNING",
            }
            run_json.write_text(json.dumps(run_data), encoding="utf-8")

            res = subprocess.run(
                [sys.executable, str(AGY_TASK_PY), "status", "--id", run_id, "--runs-dir", str(self.runs_dir)],
                capture_output=True, text=True,
            )
            self.assertEqual(res.returncode, 0)
            self.assertIn("status: RUNNING", res.stdout)
            self.assertNotIn("INTERRUPTED", res.stdout)

            # wait should time out, not treat it as finished
            res_wait = subprocess.run(
                [sys.executable, str(AGY_TASK_PY), "wait", "--id", run_id, "--runs-dir", str(self.runs_dir), "--poll", "0.05", "--timeout", "0.15s", "--no-watch"],
                capture_output=True, text=True,
            )
            self.assertEqual(res_wait.returncode, 2)  # timeout exit code is 2
        finally:
            live_proc.kill()
            live_proc.wait()

    def test_finished_run_unchanged(self):
        """Finished run with dead PID remains SUCCESS and is not marked INTERRUPTED."""
        run_id = "finished-run"
        r_dir = self.runs_dir / run_id
        turn_dir = r_dir / "turns" / "001"
        turn_dir.mkdir(parents=True, exist_ok=True)

        dead_pid = self._get_dead_pid()
        (turn_dir / "pid").write_text(f"{dead_pid}\n", encoding="utf-8")
        stream_file = turn_dir / "stream.ndjson"
        stream_file.write_text('{"event": "init"}\n', encoding="utf-8")
        past_time = time.time() - 500.0
        os.utime(stream_file, (past_time, past_time))

        res_data = {"status": "SUCCESS", "exit_code": 0, "response": "All good"}
        (turn_dir / "result.json").write_text(json.dumps(res_data), encoding="utf-8")
        (r_dir / "result.json").write_text(json.dumps(res_data), encoding="utf-8")

        run_json = r_dir / "run.json"
        run_data = {
            "run_id": run_id,
            "turn_count": 1,
            "latest_status": "SUCCESS",
        }
        run_json.write_text(json.dumps(run_data), encoding="utf-8")

        res_status = subprocess.run(
            [sys.executable, str(AGY_TASK_PY), "status", "--id", run_id, "--runs-dir", str(self.runs_dir)],
            capture_output=True, text=True,
        )
        self.assertEqual(res_status.returncode, 0)
        self.assertIn("status: SUCCESS", res_status.stdout)
        self.assertNotIn("INTERRUPTED", res_status.stdout)

        res_wait = subprocess.run(
            [sys.executable, str(AGY_TASK_PY), "wait", "--id", run_id, "--runs-dir", str(self.runs_dir), "--poll", "0.05"],
            capture_output=True, text=True,
        )
        self.assertEqual(res_wait.returncode, 0)
        self.assertIn("SUCCESS", res_wait.stdout)
        self.assertNotIn("INTERRUPTED", res_wait.stdout)

    def test_stop_with_why_stays_in_history_without_attention(self):
        run_dir = self.runs_dir / "supervisor-stop"
        turn_dir = run_dir / "turns/001"
        turn_dir.mkdir(parents=True)
        (run_dir / "run.json").write_text(json.dumps({
            "run_id": run_dir.name, "latest_status": "RUNNING", "turn_count": 1,
        }), encoding="utf-8")
        (run_dir / "summary.json").write_text(json.dumps({
            "run_id": run_dir.name, "status": "RUNNING", "turns": 1,
        }), encoding="utf-8")
        stopped = subprocess.run([
            sys.executable, str(AGY_TASK_PY), "stop", "--id", run_dir.name,
            "--runs-dir", str(self.runs_dir), "--why", "quota budget reviewed",
        ], capture_output=True, text=True)
        self.assertEqual(stopped.returncode, 0, stopped.stderr)
        result = json.loads((turn_dir / "result.json").read_text(encoding="utf-8"))
        self.assertEqual((result["status"], result["exit_code"]), ("STOPPED", 130))
        self.assertEqual(json.loads((turn_dir / "stop.json").read_text(encoding="utf-8"))["status"], "STOPPED")
        parsed = parse_worker_run(run_dir, include_steps=False)
        self.assertEqual(parsed["raw_status"], "STOPPED")
        model = build_history(self.runs_dir, self.temp_dir / "no-transcripts")
        self.assertIn(run_dir.name, model["runs"], "Stop must preserve history")


if __name__ == "__main__":
    unittest.main()
