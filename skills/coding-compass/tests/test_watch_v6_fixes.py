"""Unit tests covering watch/wait v6 review fixes and edge cases.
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

from agy_task.budget import ensure_budget, extend_budget
from agy_task.run_folders import is_pid_alive
from agy_task.stop import kill_process_tree, stop_worker
from agy_task.wait import check_run_done, wait_for_runs
from agy_task.watch import check_stalled, get_active_tool_info, WatchFinding, record_and_notify_finding
from agy_task.watch_loop import check_looping


class TestWatchFixes(unittest.TestCase):
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_watch_fixes_"))
        self.runs_dir = self.temp_dir / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.orig_env = os.environ.copy()

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.orig_env)
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_concurrent_tools_with_one_active_does_not_stall(self):
        run_id = "w-concurrent"
        tdir = create_running_run(self.runs_dir, run_id)
        sf = tdir / "stream.ndjson"
        now = time.time()
        # Tool 1: run_command ACTIVE (idle 300s, under 600s limit)
        ev1 = {"event": "step_update", "step_update": {
            "step_index": 1, "step_type": "tool", "tool_name": "run_command", "state": "ACTIVE",
            "tool_info": {"parameters": {"CommandLine": "python long_job.py"}},
        }}
        # Tool 2: other tool finished (state DONE)
        ev2 = {"event": "step_update", "step_update": {
            "step_index": 2, "step_type": "tool", "tool_name": "read_file", "state": "DONE",
            "tool_info": {"parameters": {"path": "foo.txt"}},
        }}
        sf.write_text(json.dumps(ev1) + "\n" + json.dumps(ev2) + "\n", encoding="utf-8")
        past = now - 300.0
        os.utime(sf, (past, past))

        tool_info = get_active_tool_info(sf)
        self.assertIsNotNone(tool_info)
        self.assertEqual(tool_info.get("tool_name"), "run_command")

        finding = check_stalled(run_id, self.runs_dir / run_id, stall_sec=180.0, now=now)
        self.assertIsNone(finding)

    def test_stalled_hint_message_phrasing(self):
        run_id = "w-stall-msg"
        run_dir = self.runs_dir / run_id
        run_dir.mkdir(parents=True, exist_ok=True)
        finding = WatchFinding(
            run_id=run_id, kind="stalled", message=f"worker 卡住: {run_id}",
            line=f"[{run_id}] stalled", details={"idle_sec": 200, "stall_sec": 180},
        )
        record_and_notify_finding(finding, self.runs_dir, set())
        hint_file = run_dir / "hint.txt"
        self.assertTrue(hint_file.is_file())
        text = hint_file.read_text(encoding="utf-8")
        self.assertIn("Run stalled", text)
        self.assertNotIn("failed 3 times", text)

    @slow
    def test_wait_ignores_stale_success_during_resume_window(self):
        run_id = "w-resume-window"
        # Turn 1 finished with SUCCESS
        create_finished_run(self.runs_dir, run_id, status="SUCCESS", turn_count=1)
        rj_path = self.runs_dir / run_id / "run.json"
        rj_data = json.loads(rj_path.read_text(encoding="utf-8"))
        # Resume started: turn_count is 2, status is RUNNING
        rj_data["turn_count"] = 2
        rj_data["latest_status"] = "RUNNING"
        rj_path.write_text(json.dumps(rj_data), encoding="utf-8")
        (self.runs_dir / run_id / "turns" / "002").mkdir(parents=True, exist_ok=True)

        # wait_for_runs should detect that turn 1 is stale, waiting for turn 2
        rc = wait_for_runs([run_id], runs_dir=self.runs_dir, timeout_sec=0.15, poll_interval=0.05, watch=False)
        self.assertEqual(rc, 2)  # timeout exit code, didn't falsely succeed on turn 1

    def test_stop_rejects_reserved_runs_entry(self):
        reserved_dir = self.runs_dir / "_tickets"
        reserved_dir.mkdir(parents=True, exist_ok=True)
        ok = stop_worker("_tickets", self.runs_dir)
        self.assertFalse(ok)
        self.assertFalse((reserved_dir / "result.json").exists())

    def test_ensure_budget_preserves_extended_budget(self):
        run_id = "w-budget-ext"
        r_dir = self.runs_dir / run_id
        r_dir.mkdir(parents=True, exist_ok=True)
        rj = r_dir / "run.json"
        rj.write_text(json.dumps({"budget_sec": 600.0}), encoding="utf-8")

        # Worker budget extended to 1200s during run
        extend_budget(r_dir, "10m")
        self.assertEqual(json.loads(rj.read_text(encoding="utf-8"))["budget_sec"], 1200.0)

        # Post-run finalize calls ensure_budget with original 600s
        ensure_budget(rj, 600)
        # Must retain 1200.0, not be clobbered back to 600.0
        self.assertEqual(json.loads(rj.read_text(encoding="utf-8"))["budget_sec"], 1200.0)

    def test_stop_reports_failure_if_kill_fails(self):
        run_id = "w-fail-kill"
        tdir = create_running_run(self.runs_dir, run_id)
        # Use a non-existent or unkillable mock
        (tdir / "pid").write_text("999999\n", encoding="utf-8")
        from unittest.mock import patch
        with patch("agy_task.stop.is_pid_alive", return_value=True), \
             patch("agy_task.stop.kill_process_tree", return_value=False):
            ok = stop_worker(run_id, self.runs_dir)
            self.assertFalse(ok)

    def test_kill_process_tree_checks_termination(self):
        from unittest.mock import patch
        for dead, expected in ((True, True), (False, False)):
            with self.subTest(dead=dead), patch("agy_task.stop.sys.platform", "win32"), \
                 patch("agy_task.stop.subprocess.run") as command, \
                 patch("agy_task.stop.is_pid_alive", return_value=not dead), \
                 patch("agy_task.stop.time.sleep"):
                self.assertEqual(kill_process_tree(12345), expected)
                command.assert_called_once_with(["taskkill", "/F", "/T", "/PID", "12345"], capture_output=True)

    @slow
    def test_kill_process_tree_cross_platform(self):
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        try:
            self.assertTrue(is_pid_alive(proc.pid))
            killed = kill_process_tree(proc.pid)
            self.assertTrue(killed)
            self.assertFalse(is_pid_alive(proc.pid))
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=5)

    def test_resume_validation_failure_does_not_mutate_run_json(self):
        import argparse
        from agy_task.spawn import cmd_resume
        run_id = "w-maxturns"
        r_dir = self.runs_dir / run_id
        r_dir.mkdir(parents=True, exist_ok=True)
        rj = r_dir / "run.json"
        init_data = {"turn_count": 5, "latest_status": "SUCCESS", "conversation_id": "cid-123", "agent": "agy"}
        rj.write_text(json.dumps(init_data), encoding="utf-8")
        (r_dir / "turns" / "005").mkdir(parents=True, exist_ok=True)

        args = argparse.Namespace(
            id=run_id, runs_dir=str(self.runs_dir), why="test max turns", cwd=str(self.temp_dir),
            brief=None, prompt=None, timeout="10m", guard="none",
        )
        with self.assertRaises(SystemExit) as cm:
            cmd_resume(args)
        self.assertEqual(cm.exception.code, 2)  # brief missing exits 2 (legacy run skips role check, ruling 21)
        self.assertFalse((r_dir / "turns" / "006").exists())
        # run.json must NOT have been updated to turn 6 or RUNNING
        data_after = json.loads(rj.read_text(encoding="utf-8"))
        self.assertEqual(data_after["turn_count"], 5)
        self.assertEqual(data_after["latest_status"], "SUCCESS")
        self.assertFalse((r_dir / "turns" / "006").exists())

    def test_check_looping_codex_stream(self):
        run_id = "w-codex-loop"
        r_dir = self.runs_dir / run_id
        t1 = r_dir / "turns" / "001"
        t1.mkdir(parents=True, exist_ok=True)
        (r_dir / "run.json").write_text(json.dumps({"agent": "codex"}), encoding="utf-8")
        sf = t1 / "stream.ndjson"
        # 3 identical command executions
        lines = [
            json.dumps({"type": "item.completed", "item": {
                "id": f"c_{i}", "type": "command_execution", "command": "python test.py",
                "status": "failed", "exit_code": 1, "aggregated_output": "AssertionError",
            }})
            for i in range(3)
        ]
        sf.write_text("\n".join(lines) + "\n", encoding="utf-8")

        finding = check_looping(run_id, r_dir, self.runs_dir, repeat=3)
        self.assertIsNotNone(finding)
        self.assertEqual(finding.kind, "looping")
        self.assertIn("python test.py", finding.line)

    def test_check_looping_pi_stream(self):
        run_id = "w-pi-loop"
        r_dir = self.runs_dir / run_id
        t1 = r_dir / "turns" / "001"
        t1.mkdir(parents=True, exist_ok=True)
        (r_dir / "run.json").write_text(json.dumps({"agent": "pi"}), encoding="utf-8")
        sf = t1 / "stream.ndjson"
        # 3 identical tool errors
        lines = []
        for i in range(3):
            lines.append(json.dumps({"type": "tool_execution_start", "toolCallId": f"call_{i}", "toolName": "bash", "args": {"cmd": "pytest"}}))
            lines.append(json.dumps({"type": "tool_execution_end", "toolCallId": f"call_{i}", "toolName": "bash", "isError": True, "result": "Failed: test error"}))
        sf.write_text("\n".join(lines) + "\n", encoding="utf-8")

        finding = check_looping(run_id, r_dir, self.runs_dir, repeat=3)
        self.assertIsNotNone(finding)
        self.assertEqual(finding.kind, "looping")

    def test_runner_preserves_stopped_status_when_stopped(self):
        from unittest.mock import MagicMock
        from agy_task.runner import run_headless_agy
        run_id = "w-runner-stopped"
        r_dir = self.runs_dir / run_id
        t1 = r_dir / "turns" / "001"
        t1.mkdir(parents=True, exist_ok=True)
        # Write STOPPED result into turn_dir
        stopped_res = {"status": "STOPPED", "exit_code": 130, "error": "Supervisor stopped"}
        (t1 / "result.json").write_text(json.dumps(stopped_res), encoding="utf-8")
        (r_dir / "result.json").write_text(json.dumps(stopped_res), encoding="utf-8")
        (r_dir / "run.json").write_text(json.dumps({"latest_status": "STOPPED"}), encoding="utf-8")

        from unittest.mock import patch
        with patch("agy_task.runner._execute_turn_proc", return_value=(0, False, None, "")), \
             patch("agy_task.runner.get_git_info", return_value=("wt", "branch", None)):
            rc = run_headless_agy(
                task_id=run_id, prompt="test prompt", cwd=self.temp_dir, runs_dir=self.runs_dir,
                no_account_check=True, agent="agy", model="gemini-3.8-flash-high", tier="标准",
                guard=False,
            )
            self.assertEqual(rc, 130)

        # Ensure STOPPED status was preserved and not overwritten with ERROR
        res_after = json.loads((t1 / "result.json").read_text(encoding="utf-8"))
        self.assertEqual(res_after.get("status"), "STOPPED")


if __name__ == "__main__":
    unittest.main()
