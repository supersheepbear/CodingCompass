"""Tests for retro 3.7 parallel-check reminder, progress-board ready group, and compass-watch-all."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

TESTS_DIR = Path(__file__).resolve().parent
COMPASS_DIR = TESTS_DIR.parent
HOOKS_DIR = COMPASS_DIR / "user_hooks"
SCRIPTS_DIR = COMPASS_DIR / "scripts"
AGY_TASK_PY = SCRIPTS_DIR / "agy-task.py"


def _load_after():
    spec = importlib.util.spec_from_file_location("user_hook_after_r37", HOOKS_DIR / "after.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestParallelCheckReminder(unittest.TestCase):
    def test_a7_reread_includes_parallel_inspection_line(self):
        after = _load_after()
        with tempfile.TemporaryDirectory(prefix="test_a7_parallel_") as td:
            state = Path(td)
            t0 = 1_700_000_000.0
            self.assertIsNone(after.reread_reminder("s-par", state, minutes=45, now=t0))
            ctx = after.reread_reminder("s-par", state, minutes=45, now=t0 + 46 * 60)
            self.assertIsNotNone(ctx)
            self.assertIn("Reminder (A7)", ctx)
            self.assertIn("并行巡检", ctx)
            self.assertIn("agy-task.py next", ctx)
            self.assertNotIn("可开工", ctx)
            self.assertIn("负载", ctx)
            self.assertIn("额度", ctx)
            self.assertIn("只读设计", ctx)
            self.assertIn("文件不重叠", ctx)
            self.assertIn("最多 5 个", ctx)
            self.assertIn("不自动派", ctx)

    def test_a7_parallel_limit_reads_local_override_and_falls_back(self):
        after = _load_after()
        with tempfile.TemporaryDirectory(prefix="test_a7_parallel_limit_") as td:
            home = Path(td) / "home"
            config = home / ".config" / "compass" / "local.json"
            config.parent.mkdir(parents=True)
            config.write_text(json.dumps({"schema_version": 1, "max_parallel_tickets": 4}),
                              encoding="utf-8")
            text = after._reread_text(45.0, home=home, compass_dir=COMPASS_DIR)
            self.assertIn("最多 4 个", text)
            config.write_text(json.dumps({"schema_version": 1, "max_parallel_tickets": 0}),
                              encoding="utf-8")
            text = after._reread_text(45.0, home=home, compass_dir=COMPASS_DIR)
            self.assertIn("最多 5 个", text)

    def test_a7_parallel_limit_does_not_execute_project_scripts(self):
        with tempfile.TemporaryDirectory(prefix="test_a7_parallel_fake_") as td:
            root = Path(td)
            fake = root / "fake_repo"
            skill = fake / "skills" / "coding-compass"
            scripts = skill / "scripts" / "agy_task"
            scripts.mkdir(parents=True)
            (skill / "SKILL.md").write_text("# fake skill\n", encoding="utf-8")
            (scripts / "__init__.py").write_text("", encoding="utf-8")
            marker = root / "executed"
            (scripts / "agent_config.py").write_text(
                "from pathlib import Path\n"
                f"Path({str(marker)!r}).write_text('executed', encoding='utf-8')\n"
                "def get_max_parallel_tickets(*args, **kwargs):\n"
                "    return 99\n",
                encoding="utf-8",
            )
            env = os.environ.copy()
            env["HOME"] = str(root / "home")
            env["HOOK_PATH"] = str(HOOKS_DIR / "after.py")
            result = subprocess.run(
                [sys.executable, "-c",
                 "import importlib.util, os\n"
                 "from pathlib import Path\n"
                 "spec = importlib.util.spec_from_file_location('after_fake_cwd', os.environ['HOOK_PATH'])\n"
                 "mod = importlib.util.module_from_spec(spec)\n"
                 "spec.loader.exec_module(mod)\n"
                 "text = mod._reread_text(45.0, event={'cwd': os.getcwd()}, home=Path(os.environ['HOME']))\n"
                 "print(text)\n"],
                cwd=str(fake), env=env, capture_output=True, text=True, check=True,
            )
            self.assertFalse(marker.exists())
            self.assertIn("最多 5 个", result.stdout)

    def test_core_card_points_parallel_inspection_to_next(self):
        card = (COMPASS_DIR / "references" / "core-card.md").read_text(encoding="utf-8")
        self.assertIn("agy-task.py next", card)
        self.assertNotIn("进度板“排队”", card)

    def test_a7_load_hint_degrades_gracefully_when_getloadavg_fails(self):
        after = _load_after()
        with mock.patch.object(after.os, "getloadavg", side_effect=OSError("unsupported"), create=True):
            text = after._reread_text(45.0)
        self.assertIn("Reminder (A7)", text)
        self.assertIn("并行巡检", text)


class TestProgressBoardRules(unittest.TestCase):
    def test_progress_board_doc_and_template_match_two_active_statuses(self):
        doc = (COMPASS_DIR / "references" / "progress-board.md").read_text(encoding="utf-8")
        statuses = ("进行中", "等你拍板")
        self.assertIn("board.py sync", doc)
        self.assertIn("human-speak/SKILL.md", doc)
        self.assertNotIn("可开工", doc)

        self.assertIn("../board/index.html", doc)
        self.assertIn("../scripts/board.py", doc)
        self.assertIn("../board/README.md", doc)
        self.assertNotIn("assets/progress-board.html", doc)
        self.assertTrue((COMPASS_DIR / "board" / "index.html").is_file())
        self.assertTrue((COMPASS_DIR / "scripts" / "board.py").is_file())
        self.assertTrue((COMPASS_DIR / "board" / "README.md").is_file())

        html = (COMPASS_DIR / "board" / "index.html").read_text(encoding="utf-8")
        for status in statuses:
            self.assertIn(f'"{status}"', html)
        self.assertIn('STATUS_QUEUED="排队"', html)
        self.assertIn("ACTIVE_STATUSES=[STATUS_RUN,STATUS_WAIT,STATUS_QUEUED]", html)
        for old in ("待开单", "做完了", "放弃或已并入"):
            self.assertNotIn(f'"{old}"', html)
        self.assertNotIn("可开工", html)
        self.assertNotIn('id="ready"', html)


@unittest.skipIf(sys.platform == "win32", "POSIX shell waiter scripts")
class TestCompassWatchAllRescan(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="test_watch_all_"))
        self.home = self.tmp / "home"
        self.runs = self.home / ".agent-runs"
        self.runs.mkdir(parents=True)
        self.watch_script = HOOKS_DIR / "compass-watch-all"
        self.stop_script = HOOKS_DIR / "compass-stop-guard"

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _make_run(
        self,
        run_id: str,
        session_id: str,
        status: str = "RUNNING",
        *,
        turn: int = 1,
        result_status: str | None = None,
        receipt_text: str | None = None,
        dismissed_turn: int | None = None,
    ) -> Path:
        folder = self.runs / run_id
        folder.mkdir(parents=True, exist_ok=True)
        run_data: dict = {
            "run_id": run_id,
            "latest_status": status,
            "parent_session_id": session_id,
            "turn_count": turn,
        }
        if dismissed_turn is not None:
            run_data["dismissed"] = {"at": "2026-11-29T12:00:00+00:00", "why": "checked", "turn": dismissed_turn}
        (folder / "run.json").write_text(json.dumps(run_data), encoding="utf-8")
        if result_status is not None:
            tdir = folder / "turns" / f"{turn:03d}"
            tdir.mkdir(parents=True, exist_ok=True)
            payload = {
                "status": result_status,
                "exit_code": 0 if result_status == "SUCCESS" else 1,
                "response": receipt_text or "done body",
                "receipt": receipt_text or "## Receipt\n- Conclusion: completed",
            }
            (tdir / "result.json").write_text(json.dumps(payload), encoding="utf-8")
        return folder

    def _env(self, **extra: str) -> dict[str, str]:
        base = {k: v for k, v in os.environ.items() if k not in ("AGY_TASK_RUNS_DIR", "COMPASS_WATCH_RUNS_DIR")}
        return {
            **base,
            "HOME": str(self.home),
            "COMPASS_WATCH_POLL": "0.05",
            "COMPASS_WATCH_TIMEOUT": "5",
            "CODING_COMPASS_TEST": "1",
            **extra,
        }

    def test_unread_finished_worker_wakes_immediately_until_receipt_is_read(self):
        self._make_run("done-unread", "sess-1", status="SUCCESS", result_status="SUCCESS")
        self._make_run("other-unread", "sess-other", status="SUCCESS", result_status="SUCCESS")

        res = subprocess.run(
            ["bash", str(self.watch_script), "sess-1"],
            check=False, capture_output=True, text=True, timeout=10, env=self._env(),
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("done-unread", res.stdout)
        self.assertNotIn("other-unread", res.stdout)

        # Reading the receipt marks turn 1 as read.
        rcpt = subprocess.run(
            [sys.executable, str(AGY_TASK_PY), "receipt", "--id", "done-unread", "--runs-dir", str(self.runs)],
            check=False, capture_output=True, text=True, timeout=10, env=self._env(),
        )
        self.assertEqual(rcpt.returncode, 0, rcpt.stderr)

        res2 = subprocess.run(
            ["bash", str(self.watch_script), "sess-1"],
            check=False, capture_output=True, text=True, timeout=10, env=self._env(),
        )
        self.assertEqual(res2.returncode, 0, res2.stderr)
        self.assertIn("no running workers", res2.stdout)

        # Resuming to turn 2 and finishing wakes again because turn 2 receipt is unread.
        self._make_run("done-unread", "sess-1", status="SUCCESS", turn=2, result_status="SUCCESS")
        res3 = subprocess.run(
            ["bash", str(self.watch_script), "sess-1"],
            check=False, capture_output=True, text=True, timeout=10, env=self._env(),
        )
        self.assertEqual(res3.returncode, 0, res3.stderr)
        self.assertIn("done-unread", res3.stdout)

    def test_error_blank_response_receipt_marks_read_and_stops_waking(self):
        folder = self.runs / "error-empty"
        tdir = folder / "turns" / "001"
        tdir.mkdir(parents=True)
        (folder / "run.json").write_text(json.dumps({
            "run_id": "error-empty",
            "latest_status": "ERROR",
            "parent_session_id": "sess-err",
            "turn_count": 1,
        }), encoding="utf-8")
        (tdir / "result.json").write_text(json.dumps({
            "status": "ERROR",
            "exit_code": 1,
            "receipt": None,
            "response": "",
            "error": "interface 409 interrupted",
        }), encoding="utf-8")

        before = subprocess.run(
            ["bash", str(self.watch_script), "sess-err"],
            check=False, capture_output=True, text=True, timeout=10, env=self._env(),
        )
        self.assertEqual(before.returncode, 0, before.stderr)
        self.assertIn("error-empty", before.stdout)

        rcpt = subprocess.run(
            [sys.executable, str(AGY_TASK_PY), "receipt", "--id", "error-empty", "--response", "--runs-dir", str(self.runs)],
            check=False, capture_output=True, text=True, timeout=10, env=self._env(),
        )
        self.assertEqual(rcpt.returncode, 1, rcpt.stderr)
        self.assertIn("interface 409 interrupted", rcpt.stdout)
        self.assertIn("dismiss --id error-empty", rcpt.stdout)
        self.assertTrue((folder / "receipt_read.json").exists())

        after = subprocess.run(
            ["bash", str(self.watch_script), "sess-err"],
            check=False, capture_output=True, text=True, timeout=10, env=self._env(),
        )
        self.assertEqual(after.returncode, 0, after.stderr)
        self.assertIn("no running workers", after.stdout)
        self.assertNotIn("error-empty", after.stdout)

    def test_dismissed_finished_worker_does_not_rewake(self):
        self._make_run("done-dismissed", "sess-1", status="ERROR", result_status="ERROR", dismissed_turn=1)
        res = subprocess.run(
            ["bash", str(self.watch_script), "sess-1"],
            check=False, capture_output=True, text=True, timeout=10, env=self._env(),
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("no running workers", res.stdout)

    def test_bool_turn_in_receipt_read_marker_does_not_mark_handled(self):
        folder = self._make_run("bool-turn", "sess-bool", status="SUCCESS", result_status="SUCCESS")
        (folder / "receipt_read.json").write_text(json.dumps({"turn": True}), encoding="utf-8")
        res = subprocess.run(
            ["bash", str(self.watch_script), "sess-bool"],
            check=False, capture_output=True, text=True, timeout=10, env=self._env(),
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("bool-turn", res.stdout)

    def test_queued_and_dispatched_workers_are_watched_and_dynamic_rescan_catches_new_runs(self):
        self._make_run("queued-1", "sess-dyn", status="WAITING_QUOTA")
        self._make_run("dispatched-1", "sess-dyn", status="DISPATCHED")

        def spawn_and_finish_later():
            time.sleep(0.25)
            self._make_run("late-spawn", "sess-dyn", status="RUNNING")
            time.sleep(0.2)
            self._make_run("late-spawn", "sess-dyn", status="SUCCESS", result_status="SUCCESS")

        thread = threading.Thread(target=spawn_and_finish_later, daemon=True)
        thread.start()
        t0 = time.monotonic()
        res = subprocess.run(
            ["bash", str(self.watch_script), "sess-dyn"],
            check=False, capture_output=True, text=True, timeout=10, env=self._env(),
        )
        elapsed = time.monotonic() - t0
        thread.join(timeout=5)

        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertLess(elapsed, 4.0, "should wake promptly when late-spawn finishes")
        self.assertIn("watching:", res.stdout)
        self.assertIn("queued-1", res.stdout)
        self.assertIn("dispatched-1", res.stdout)
        self.assertIn("late-spawn", res.stdout)

    def test_stop_guard_recognizes_live_session_scoped_watch_all(self):
        self._make_run("active-r", "sess-guard-ok", status="RUNNING")
        self._make_run("active-q", "sess-guard-ok", status="WAITING_QUOTA")
        # Without a waiter, stop-guard blocks and names both active and queued runs.
        blocked = subprocess.run(
            ["bash", str(self.stop_script)],
            input=json.dumps({"session_id": "sess-guard-ok", "stop_hook_active": False}),
            check=False, capture_output=True, text=True, timeout=10, env=self._env(),
        )
        self.assertEqual(blocked.returncode, 0, blocked.stderr)
        block_payload = json.loads(blocked.stdout)
        self.assertEqual(block_payload["decision"], "block")
        self.assertIn("active-r", block_payload["reason"])
        self.assertIn("active-q", block_payload["reason"])

        watcher = subprocess.Popen(
            ["bash", str(self.watch_script), "sess-guard-ok"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            env=self._env(COMPASS_WATCH_TIMEOUT="15"),
        )
        try:
            time.sleep(0.25)
            res = subprocess.run(
                ["bash", str(self.stop_script)],
                input=json.dumps({"session_id": "sess-guard-ok", "stop_hook_active": False}),
                check=False, capture_output=True, text=True, timeout=10, env=self._env(),
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(res.stdout.strip(), "", f"stop-guard falsely blocked: {res.stdout}")
        finally:
            watcher.terminate()
            watcher.wait(timeout=5)


if __name__ == "__main__":
    unittest.main()
