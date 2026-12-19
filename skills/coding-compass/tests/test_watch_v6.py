"""Tests for coding-compass v6 watch/wait reliability, stop command, budget extend, and hint injection.
Refs #74.
"""

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
TESTS_DIR = Path(__file__).resolve().parent
for _p in (str(SCRIPTS_DIR), str(TESTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

try:
    from .helpers import create_fake_agy, create_finished_run, create_running_run, slow
except ImportError:
    from helpers import create_fake_agy, create_finished_run, create_running_run, slow

AGY_TASK_PY = SCRIPTS_DIR / "agy-task.py"


class TestWatchStallActiveCommand(unittest.TestCase):
    """Test: silent ACTIVE command < 10 min -> no stall; > 10 min -> stall."""

    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_watch_stall_"))
        self.runs_dir = self.temp_dir / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_active_run_command_under_10_min_does_not_stall(self):
        from agy_task.watch import check_stalled
        tdir = create_running_run(self.runs_dir, "w-active-cmd")
        (tdir / "pid").write_text(str(os.getpid()), encoding="utf-8")
        sf = tdir / "stream.ndjson"
        sf.write_text(json.dumps({"event": "step_update", "step_update": {"step_index": 1, "step_type": "tool", "tool_name": "run_command", "state": "ACTIVE", "tool_info": {"parameters": {"CommandLine": "python -m unittest discover"}}}}) + "\n", encoding="utf-8")
        now = time.time()
        past = now - 300.0  # 5 minutes idle
        os.utime(sf, (past, past))

        # stall_sec is 180s, but active run_command has 600s limit -> no stall
        finding = check_stalled("w-active-cmd", self.runs_dir / "w-active-cmd", stall_sec=180.0, now=now)
        self.assertIsNone(finding)

    def test_active_run_command_over_10_min_stalls(self):
        from agy_task.watch import check_stalled
        tdir = create_running_run(self.runs_dir, "w-active-cmd-stalled")
        (tdir / "pid").write_text(str(os.getpid()), encoding="utf-8")
        sf = tdir / "stream.ndjson"
        sf.write_text(json.dumps({"event": "step_update", "step_update": {"step_index": 1, "step_type": "tool", "tool_name": "run_command", "state": "ACTIVE", "tool_info": {"parameters": {"CommandLine": "python -m unittest discover"}}}}) + "\n", encoding="utf-8")
        now = time.time()
        past = now - 605.0  # 10 min 5 sec idle (> 600s)
        os.utime(sf, (past, past))

        finding = check_stalled("w-active-cmd-stalled", self.runs_dir / "w-active-cmd-stalled", stall_sec=180.0, now=now)
        self.assertIsNotNone(finding)
        self.assertEqual(finding.kind, "stalled")


class TestBudgetPerTurn(unittest.TestCase):
    """Test: per-turn budget after resume (resume restarts it)."""

    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_watch_budget_"))
        self.runs_dir = self.temp_dir / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_per_turn_budget_after_resume_does_not_count_prior_turns(self):
        from agy_task.watch import calculate_run_elapsed_seconds, check_over_budget
        run_id = "w-budget-turn"
        run_dir = self.runs_dir / run_id
        run_dir.mkdir(parents=True, exist_ok=True)

        # Turn 1 took 1000s (finished)
        t1 = run_dir / "turns" / "001"
        t1.mkdir(parents=True, exist_ok=True)
        (t1 / "brief.md").write_text("Turn 1 brief", encoding="utf-8")
        t1_res = {
            "status": "SUCCESS", "started_at": "2026-10-18T10:00:00Z",
            "ended_at": "2026-10-18T10:16:40Z", "duration": 1000.0,
        }
        (t1 / "result.json").write_text(json.dumps(t1_res), encoding="utf-8")

        # Turn 2 has run for only 10s (current turn)
        t2 = run_dir / "turns" / "002"
        t2.mkdir(parents=True, exist_ok=True)
        bf2 = t2 / "brief.md"
        bf2.write_text("Turn 2 brief", encoding="utf-8")
        now = time.time()
        os.utime(bf2, (now - 10.0, now - 10.0))

        run_data = {
            "run_id": run_id, "turn_count": 2, "latest_status": "RUNNING", "budget_sec": 600.0,
        }
        (run_dir / "run.json").write_text(json.dumps(run_data), encoding="utf-8")

        # Budget is 600s. Under old code, 1000 + 10 = 1010s > 600s (instant over budget).
        # Under per-turn budget, only turn 2 (10s) counts.
        elapsed = calculate_run_elapsed_seconds(run_dir, now)
        self.assertLess(elapsed, 30.0)
        finding = check_over_budget(run_id, run_dir, now)
        self.assertIsNone(finding)


@slow
class TestWaitAfterResume(unittest.TestCase):
    """Test: wait after resume ignores previous turn's SUCCESS."""

    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_wait_resume_"))
        self.runs_dir = self.temp_dir / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_wait_ignores_previous_turn_success_when_resumed(self):
        from agy_task.wait import wait_for_runs
        run_id = "w-resumed"
        # Turn 1 is finished with SUCCESS
        create_finished_run(self.runs_dir, run_id, status="SUCCESS", turn_count=1)

        # Resume has initiated turn 2: run.json has turn_count=2, latest_status=RUNNING, no turns/002/result.json
        rj_path = self.runs_dir / run_id / "run.json"
        rj_data = json.loads(rj_path.read_text(encoding="utf-8"))
        rj_data["turn_count"] = 2
        rj_data["latest_status"] = "RUNNING"
        rj_path.write_text(json.dumps(rj_data), encoding="utf-8")

        t2_dir = self.runs_dir / run_id / "turns" / "002"
        t2_dir.mkdir(parents=True, exist_ok=True)
        (t2_dir / "brief.md").write_text("Turn 2 working", encoding="utf-8")

        # Wait with short timeout should timeout because turn 2 is not done, ignoring turn 1 SUCCESS
        rc = wait_for_runs([run_id], runs_dir=self.runs_dir, timeout_sec=0.15, poll_interval=0.05, watch=False)
        self.assertEqual(rc, 2)  # timeout exit code


@slow
class TestWatchExitCode5(unittest.TestCase):
    """Test: wait exits 5 when watch reports a finding."""

    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_watch_exit5_"))
        self.runs_dir = self.temp_dir / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_wait_exits_5_on_stalled_finding(self):
        from agy_task.wait import wait_for_runs
        run_id = "w-stall5"
        tdir = create_running_run(self.runs_dir, run_id)
        sf = tdir / "stream.ndjson"
        sf.write_text(json.dumps({"event": "step_update", "step_update": {"step_type": "text"}}) + "\n", encoding="utf-8")
        past = time.time() - 30.0
        os.utime(sf, (past, past))

        rc = wait_for_runs([run_id], runs_dir=self.runs_dir, watch=True, stall_sec=5.0, poll_interval=0.05)
        self.assertEqual(rc, 5)


@slow
class TestStopCommand(unittest.TestCase):
    """Test: stop kills a fake long-running worker and records the result."""

    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_stop_"))
        self.runs_dir = self.temp_dir / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_stop_kills_running_worker_and_records_result(self):
        from agy_task.commands import stop_cmd
        from agy_task.run_folders import is_pid_alive
        run_id = "w-to-stop"
        tdir = create_running_run(self.runs_dir, run_id)

        # Spawn a long-running subprocess
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        try:
            (tdir / "pid").write_text(f"{proc.pid}\n", encoding="utf-8")
            self.assertTrue(is_pid_alive(proc.pid))

            cmd = [
                sys.executable, str(AGY_TASK_PY), "stop",
                "--id", run_id, "--runs-dir", str(self.runs_dir), "--why", "supervisor stopped worker",
            ]
            res = subprocess.run(cmd, capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, f"stop failed: {res.stderr}")
            self.assertIn("STOPPED", res.stdout)

            # Process should be killed
            time.sleep(0.1)
            self.assertFalse(is_pid_alive(proc.pid))

            # Result should be recorded
            rj = json.loads((self.runs_dir / run_id / "run.json").read_text(encoding="utf-8"))
            self.assertEqual(rj.get("latest_status"), "STOPPED")

            res_data = json.loads((tdir / "result.json").read_text(encoding="utf-8"))
            self.assertEqual(res_data.get("status"), "STOPPED")
            self.assertIn("supervisor stopped worker", res_data.get("error", ""))
        finally:
            if proc.poll() is None:
                proc.kill()


@slow
class TestBudgetExtend(unittest.TestCase):
    """Test: extend raises the budget."""

    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_extend_"))
        self.runs_dir = self.temp_dir / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_extend_raises_budget_via_cli(self):
        run_id = "w-extend"
        create_finished_run(self.runs_dir, run_id, status="SUCCESS")
        rj_path = self.runs_dir / run_id / "run.json"
        rj_data = json.loads(rj_path.read_text(encoding="utf-8"))
        rj_data["budget_sec"] = 600.0
        rj_path.write_text(json.dumps(rj_data), encoding="utf-8")

        cmd = [
            sys.executable, str(AGY_TASK_PY), "wait",
            "--id", run_id, "--extend", "10m", "--runs-dir", str(self.runs_dir), "--poll", "0.05",
        ]
        res = subprocess.run(cmd, capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, f"wait --extend failed: {res.stderr}")

        updated = json.loads(rj_path.read_text(encoding="utf-8"))
        self.assertEqual(updated.get("budget_sec"), 1200.0)

    def test_extend_raises_budget_via_watch_cli(self):
        run_id = "w-ext-watch"
        create_finished_run(self.runs_dir, run_id, status="SUCCESS")
        rj_path = self.runs_dir / run_id / "run.json"
        rj_data = json.loads(rj_path.read_text(encoding="utf-8"))
        rj_data["budget_sec"] = 600.0
        rj_path.write_text(json.dumps(rj_data), encoding="utf-8")

        cmd = [
            sys.executable, str(AGY_TASK_PY), "watch",
            "--id", run_id, "--extend", "10m", "--runs-dir", str(self.runs_dir), "--poll", "0.05",
        ]
        res = subprocess.run(cmd, capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, f"watch --extend failed: {res.stderr}")

        updated = json.loads(rj_path.read_text(encoding="utf-8"))
        self.assertEqual(updated.get("budget_sec"), 1200.0)


class TestHintInjection(unittest.TestCase):
    """Test: hint injected once after a finding; nothing injected without a finding."""

    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_hint_"))
        self.runs_dir = self.temp_dir / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.orig_env = os.environ.copy()

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.orig_env)
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_hint_injected_once_after_finding_and_not_without(self):
        from agy_task.watch import WatchFinding, record_and_notify_finding
        run_id = "w-hint"
        run_dir = self.runs_dir / run_id
        run_dir.mkdir(parents=True, exist_ok=True)

        os.environ["AGY_TASK_RUN_ID"] = run_id
        os.environ["AGY_TASK_RUNS_DIR"] = str(self.runs_dir)

        # Import agy-guard-hook module
        import importlib.util
        hook_path = SCRIPTS_DIR / "agy-guard-hook.py"
        spec = importlib.util.spec_from_file_location("agy_guard_hook", hook_path)
        guard_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(guard_mod)

        payload = {
            "toolCall": {"name": "run_command", "args": {"CommandLine": "dir"}},
            "workspacePaths": [str(self.temp_dir)],
        }

        # 1. No finding -> nothing injected
        res1 = guard_mod.evaluate_pre_tool_use(payload)
        self.assertNotIn("injectSteps", res1)

        # 2. Watch finding recorded -> hint file created
        finding = WatchFinding(
            run_id=run_id, kind="looping", message="worker 原地打转: w-hint",
            line="[w-hint] looping", details={"repeat": 3, "command": "python test.py"},
        )
        record_and_notify_finding(finding, self.runs_dir, set())

        # 3. Next PreToolUse delivers the hint once via reason
        res2 = guard_mod.evaluate_pre_tool_use(payload)
        self.assertIn("reason", res2)
        self.assertIn("search the exact error", res2["reason"])

        # 4. Subsequent PreToolUse does NOT inject again (marked delivered)
        res3 = guard_mod.evaluate_pre_tool_use(payload)
        self.assertNotIn("reason", res3)


if __name__ == "__main__":
    unittest.main()
