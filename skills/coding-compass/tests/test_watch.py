"""Tests for agy-task watch and worker time budgets."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))
TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

try:
    from .helpers import spawn_cmd, create_fake_agy, create_finished_run, create_running_run, slow
except ImportError:
    from helpers import spawn_cmd, create_fake_agy, create_finished_run, create_running_run, slow

AGY_TASK_PY = SCRIPTS_DIR / "agy-task.py"


class TestBudgetUnit(unittest.TestCase):
    def test_resolve_budget(self):
        from agy_task.budget import resolve_budget
        self.assertEqual(resolve_budget("30m", None), 1800)
        self.assertEqual(resolve_budget(None, "small"), 600)
        self.assertEqual(resolve_budget(None, "medium"), 1200)
        self.assertEqual(resolve_budget(None, "large"), 1800)
        self.assertEqual(resolve_budget(None, None), 1200)


class BaseWatchTest(unittest.TestCase):
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_watch_"))
        self.runs_dir = self.temp_dir / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.orig_env = os.environ.copy()

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.orig_env)
        shutil.rmtree(self.temp_dir, ignore_errors=True)


@slow
class TestSpawnBudget(BaseWatchTest):
    def setUp(self):
        super().setUp()
        self.workspace = self.temp_dir / "workspace"
        self.workspace.mkdir(parents=True, exist_ok=True)
        self.brief_file = self.temp_dir / "brief.md"
        self.brief_file.write_text(
            "## Goal\ntest goal\n\n## Why\ntest why\n\n## Current state\ntest state\n\n"
            "## Completion criteria\n- [ ] done\n\n## Validation\nbreadth: smallest - test\n",
            encoding="utf-8",
        )
        self.fake_agy = create_fake_agy(self.temp_dir / "fake_agy.py")
        os.environ["AGY_BIN"] = str(self.fake_agy)
        os.environ.pop("AGY_TASK_RUN_ID", None)

    def _run_spawn(self, extra_args: list[str], task_id: str = "w1") -> subprocess.CompletedProcess:
        cmd = spawn_cmd(
            id=task_id,
            brief=self.brief_file,
            cwd=self.workspace,
            why='test spawn budget',
            runs_dir=self.runs_dir,
            group='smoke',
            agent='agy',
            no_account_check=True,
        ) + extra_args
        return subprocess.run(cmd, capture_output=True, text=True)

    def test_spawn_budget_explicit(self):
        res = self._run_spawn(["--budget", "30m"], task_id="w-explicit")
        self.assertEqual(res.returncode, 0, f"spawn failed: {res.stderr}")
        data = json.loads((self.runs_dir / "w-explicit" / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(data.get("budget_sec"), 1800)

    def test_spawn_size_small_medium_large(self):
        for size, expected in [("small", 600), ("medium", 1200), ("large", 1800)]:
            t_id = f"w-size-{size}"
            res = self._run_spawn(["--size", size], task_id=t_id)
            self.assertEqual(res.returncode, 0, f"spawn with size {size} failed: {res.stderr}")
            data = json.loads((self.runs_dir / t_id / "run.json").read_text(encoding="utf-8"))
            self.assertEqual(data.get("budget_sec"), expected)

    def test_run_started_by_a_worker_is_a_smoke_run(self):
        env = dict(os.environ, AGY_TASK_RUN_ID="parent-worker")
        cmd = spawn_cmd(
            id='w-nested',
            brief=self.brief_file,
            cwd=self.workspace,
            why='trial run',
            runs_dir=self.runs_dir,
            agent='agy',
            no_account_check=True,
        )
        res = subprocess.run(cmd, capture_output=True, text=True, env=env)
        self.assertEqual(res.returncode, 0, res.stderr)
        data = json.loads((self.runs_dir / "w-nested" / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(data.get("group"), "smoke")

    def test_spawn_default_budget(self):
        res = self._run_spawn([], task_id="w-default")
        self.assertEqual(res.returncode, 0, f"spawn failed: {res.stderr}")
        data = json.loads((self.runs_dir / "w-default" / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(data.get("budget_sec"), 1200)


@slow
class TestWatchFinishedAndFindings(BaseWatchTest):
    def test_watch_finished_success_exits_0(self):
        create_finished_run(self.runs_dir, "w-fin", status="SUCCESS")
        cmd = [sys.executable, str(AGY_TASK_PY), "watch", "--id", "w-fin", "--runs-dir", str(self.runs_dir), "--poll", "0.05"]
        res = subprocess.run(cmd, capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, f"watch failed: {res.stderr}")
        self.assertIn("[w-fin] SUCCESS", res.stdout)

    def test_over_budget_exits_5_and_writes_finding(self):
        tdir = create_running_run(self.runs_dir, "w-ob")
        rj = self.runs_dir / "w-ob" / "run.json"
        data = json.loads(rj.read_text(encoding="utf-8"))
        data["budget_sec"] = 5
        rj.write_text(json.dumps(data), encoding="utf-8")
        bf = tdir / "brief.md"
        bf.write_text("brief", encoding="utf-8")
        past = time.time() - 20.0
        os.utime(bf, (past, past))

        cmd = [sys.executable, str(AGY_TASK_PY), "watch", "--id", "w-ob", "--runs-dir", str(self.runs_dir), "--poll", "0.05"]
        res = subprocess.run(cmd, capture_output=True, text=True)
        self.assertEqual(res.returncode, 5)
        self.assertIn("[w-ob] over_budget:", res.stdout)

        findings_file = self.runs_dir / "w-ob" / "watch_findings.jsonl"
        self.assertTrue(findings_file.is_file())
        lines = [json.loads(l) for l in findings_file.read_text(encoding="utf-8").splitlines() if l.strip()]
        self.assertEqual(lines[0]["kind"], "over_budget")
        self.assertEqual(lines[0]["message"], "worker 超时: w-ob")

    def test_over_budget_notifier_called_once_per_kind(self):
        from agy_task.watch import watch_iteration
        tdir = create_running_run(self.runs_dir, "w-notif")
        rj = self.runs_dir / "w-notif" / "run.json"
        data = json.loads(rj.read_text(encoding="utf-8"))
        data["budget_sec"] = 5
        rj.write_text(json.dumps(data), encoding="utf-8")
        bf = tdir / "brief.md"
        bf.write_text("brief", encoding="utf-8")
        past = time.time() - 20.0
        os.utime(bf, (past, past))

        os.environ.pop("CODING_COMPASS_TEST", None)
        os.environ["AGY_TASK_NOTIFY"] = "1"
        notified = set()
        with mock.patch("notify.send_notification") as mock_send:
            findings1, _ = watch_iteration(["w-notif"], self.runs_dir, 300.0, 3, notified)
            self.assertEqual(len(findings1), 1)
            mock_send.assert_called_once_with("worker 超时: w-notif", "worker 超时: w-notif")
            findings2, _ = watch_iteration(["w-notif"], self.runs_dir, 300.0, 3, notified)
            self.assertEqual(len(findings2), 1)
            self.assertEqual(mock_send.call_count, 1)

    def test_nested_run_over_budget(self):
        create_running_run(self.runs_dir, "w-p")
        t_child = create_running_run(self.runs_dir, "w-c", parent_run_id="w-p")
        rj_child = self.runs_dir / "w-c" / "run.json"
        data = json.loads(rj_child.read_text(encoding="utf-8"))
        data["budget_sec"] = 5
        rj_child.write_text(json.dumps(data), encoding="utf-8")
        bf = t_child / "brief.md"
        bf.write_text("child brief", encoding="utf-8")
        past = time.time() - 20.0
        os.utime(bf, (past, past))

        cmd = [sys.executable, str(AGY_TASK_PY), "watch", "--id", "w-p", "--runs-dir", str(self.runs_dir), "--poll", "0.05"]
        res = subprocess.run(cmd, capture_output=True, text=True)
        self.assertEqual(res.returncode, 5)
        self.assertIn("[w-c] over_budget:", res.stdout)
        self.assertTrue((self.runs_dir / "w-c" / "watch_findings.jsonl").is_file())
        self.assertTrue((self.runs_dir / "w-p" / "watch_findings.jsonl").is_file())

    def test_stalled_exits_5_and_writes_finding(self):
        tdir = create_running_run(self.runs_dir, "w-stall")
        rj = self.runs_dir / "w-stall" / "run.json"
        data = json.loads(rj.read_text(encoding="utf-8"))
        data["budget_sec"] = 10000
        rj.write_text(json.dumps(data), encoding="utf-8")

        sf = tdir / "stream.ndjson"
        sf.write_text(json.dumps({"event": "step_update", "step_update": {"step_type": "text"}}) + "\n", encoding="utf-8")
        past = time.time() - 30.0
        os.utime(sf, (past, past))

        cmd = [sys.executable, str(AGY_TASK_PY), "watch", "--id", "w-stall", "--stall", "5s", "--runs-dir", str(self.runs_dir), "--poll", "0.05"]
        res = subprocess.run(cmd, capture_output=True, text=True)
        self.assertEqual(res.returncode, 5)
        self.assertIn("[w-stall] stalled:", res.stdout)
        findings_file = self.runs_dir / "w-stall" / "watch_findings.jsonl"
        lines = [json.loads(l) for l in findings_file.read_text(encoding="utf-8").splitlines() if l.strip()]
        self.assertEqual(lines[0]["kind"], "stalled")
        self.assertEqual(lines[0]["message"], "worker 卡住: w-stall")


@slow
class TestWatchLoopingAndWait(BaseWatchTest):
    def test_repeated_command_exits_5(self):
        tdir = create_running_run(self.runs_dir, "w-cmdloop")
        rj = self.runs_dir / "w-cmdloop" / "run.json"
        data = json.loads(rj.read_text(encoding="utf-8"))
        data["budget_sec"] = 10000
        rj.write_text(json.dumps(data), encoding="utf-8")

        sf = tdir / "stream.ndjson"
        steps = [
            {"event": "step_update", "step_update": {"step_index": 1, "step_type": "tool", "tool_info": {"parameters": {"CommandLine": "git status"}}}},
            {"event": "step_update", "step_update": {"step_index": 2, "step_type": "tool", "tool_info": {"parameters": {"CommandLine": "git   status  "}}}},
            {"event": "step_update", "step_update": {"step_index": 3, "step_type": "tool", "tool_info": {"parameters": {"CommandLine": "git\nstatus"}}}},
        ]
        sf.write_text("\n".join(json.dumps(s) for s in steps) + "\n", encoding="utf-8")

        cmd = [sys.executable, str(AGY_TASK_PY), "watch", "--id", "w-cmdloop", "--repeat", "3", "--runs-dir", str(self.runs_dir), "--poll", "0.05"]
        res = subprocess.run(cmd, capture_output=True, text=True)
        self.assertEqual(res.returncode, 5)
        self.assertIn("[w-cmdloop] looping: command repeated 3 times in a row with the same result: git status", res.stdout)
        findings_file = self.runs_dir / "w-cmdloop" / "watch_findings.jsonl"
        lines = [json.loads(l) for l in findings_file.read_text(encoding="utf-8").splitlines() if l.strip()]
        self.assertEqual(lines[0]["kind"], "looping")
        self.assertEqual(lines[0]["message"], "worker 原地打转: w-cmdloop")

    def test_repeated_error_exits_5(self):
        tdir = create_running_run(self.runs_dir, "w-errloop")
        rj = self.runs_dir / "w-errloop" / "run.json"
        data = json.loads(rj.read_text(encoding="utf-8"))
        data["budget_sec"] = 10000
        rj.write_text(json.dumps(data), encoding="utf-8")

        sf = tdir / "stream.ndjson"
        steps = [
            {"event": "step_update", "step_update": {"step_index": 1, "step_type": "tool", "tool_info": {"error": {"message": "Connection refused"}}}},
            {"event": "step_update", "step_update": {"step_index": 2, "step_type": "tool", "tool_info": {"error": {"message": "Connection refused"}}}},
            {"event": "step_update", "step_update": {"step_index": 3, "step_type": "tool", "tool_info": {"error": {"message": "Connection refused"}}}},
        ]
        sf.write_text("\n".join(json.dumps(s) for s in steps) + "\n", encoding="utf-8")

        cmd = [sys.executable, str(AGY_TASK_PY), "watch", "--id", "w-errloop", "--repeat", "3", "--runs-dir", str(self.runs_dir), "--poll", "0.05"]
        res = subprocess.run(cmd, capture_output=True, text=True)
        self.assertEqual(res.returncode, 5)
        self.assertIn("[w-errloop] looping: error repeated 3 times in a row with the same result: Connection refused", res.stdout)

    def test_repeated_nested_spawn_exits_5(self):
        create_running_run(self.runs_dir, "w-nestparent")
        brief_content = "Run codex smoke test on backend"
        for i in range(1, 4):
            t_child = create_running_run(self.runs_dir, f"w-nest-{i}", parent_run_id="w-nestparent")
            (t_child / "brief.md").write_text(brief_content, encoding="utf-8")

        cmd = [sys.executable, str(AGY_TASK_PY), "watch", "--id", "w-nestparent", "--repeat", "3", "--runs-dir", str(self.runs_dir), "--poll", "0.05"]
        res = subprocess.run(cmd, capture_output=True, text=True)
        self.assertEqual(res.returncode, 5)
        self.assertIn("[w-nestparent] looping: nested run started 3 times with the same brief", res.stdout)

    def test_wait_with_watch_exits_5_on_finding(self):
        tdir = create_running_run(self.runs_dir, "w-waitwatch")
        rj = self.runs_dir / "w-waitwatch" / "run.json"
        data = json.loads(rj.read_text(encoding="utf-8"))
        data["budget_sec"] = 5
        rj.write_text(json.dumps(data), encoding="utf-8")
        bf = tdir / "brief.md"
        bf.write_text("brief", encoding="utf-8")
        past = time.time() - 20.0
        os.utime(bf, (past, past))

        cmd = [sys.executable, str(AGY_TASK_PY), "wait", "--id", "w-waitwatch", "--watch", "--runs-dir", str(self.runs_dir), "--poll", "0.05"]
        res = subprocess.run(cmd, capture_output=True, text=True)
        self.assertEqual(res.returncode, 5)
        self.assertIn("[w-waitwatch] over_budget:", res.stdout)

    def test_wait_with_watch_exits_0_when_finished(self):
        create_finished_run(self.runs_dir, "w-waitfin", status="SUCCESS")
        cmd = [sys.executable, str(AGY_TASK_PY), "wait", "--id", "w-waitfin", "--watch", "--runs-dir", str(self.runs_dir), "--poll", "0.05"]
        res = subprocess.run(cmd, capture_output=True, text=True)
        self.assertEqual(res.returncode, 0)
        self.assertIn("[w-waitfin] SUCCESS", res.stdout)


if __name__ == "__main__":
    unittest.main()


class TestLoopNeedsSameResult(unittest.TestCase):
    """TDD reruns of one test command with changing output are progress, not a loop."""

    def test_same_command_different_output_is_not_a_loop(self):
        from agy_task.watch import check_looping
        with tempfile.TemporaryDirectory() as td:
            runs = Path(td)
            tdir = create_running_run(runs, "w-tdd")
            steps = [{"event": "step_update", "step_update": {"step_index": i, "state": "DONE", "tool_info": {
                "parameters": {"CommandLine": "python -m unittest t.py"}, "output": f"FAILED (failures={3 - i})"}}}
                for i in range(3)]
            (tdir / "stream.ndjson").write_text("\n".join(json.dumps(s) for s in steps) + "\n", encoding="utf-8")
            self.assertIsNone(check_looping("w-tdd", runs / "w-tdd", runs, 3))
            same = [{"event": "step_update", "step_update": {"step_index": 10 + i, "state": "DONE", "tool_info": {
                "parameters": {"CommandLine": "python -m unittest t.py"}, "output": "FAILED (failures=1)"}}}
                for i in range(3)]
            with open(tdir / "stream.ndjson", "a", encoding="utf-8") as f:
                f.write("\n".join(json.dumps(s) for s in same) + "\n")
            self.assertIsNotNone(check_looping("w-tdd", runs / "w-tdd", runs, 3))


class TestBudgetSurvivesTurnStart(unittest.TestCase):
    """The watcher reads budget_sec while the run is still going, so the turn-1 rebuild must keep it."""

    def test_turn_one_rebuild_keeps_budget(self):
        from agy_task.run_folders import sync_run_json_turn_start
        with tempfile.TemporaryDirectory() as td:
            rj = Path(td) / "run.json"
            rj.write_text(json.dumps({"budget_sec": 600}), encoding="utf-8")
            data = sync_run_json_turn_start(rj, "r1", "t", 1, None, Path(td), None, None, "acct", [])
            self.assertEqual(data["budget_sec"], 600)
            self.assertEqual(json.loads(rj.read_text(encoding="utf-8"))["budget_sec"], 600)


class TestWaitWatchesByDefault(unittest.TestCase):
    def test_wait_parser_watch_default_on(self):
        from agy_task.cli import build_parser
        self.assertTrue(build_parser().parse_args(["wait", "--id", "x"]).watch)
        self.assertFalse(build_parser().parse_args(["wait", "--id", "x", "--no-watch"]).watch)

