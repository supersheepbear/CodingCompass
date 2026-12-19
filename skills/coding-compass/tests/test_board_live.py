"""Public tests for deriving live board state from run folders."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
COMPASS_DIR = TESTS_DIR.parent
BOARD_PY = COMPASS_DIR / "scripts" / "board.py"
AGY_TASK = COMPASS_DIR / "scripts" / "agy-task.py"


@unittest.skipIf(sys.platform == "win32", "board.py keeps POSIX fcntl file locking")
class TestBoardLive(unittest.TestCase):
    def setUp(self):
        self.tmpdir = Path(tempfile.mkdtemp(prefix="board-live-"))
        self.addCleanup(shutil.rmtree, self.tmpdir, ignore_errors=True)
        self.runs_dir = self.tmpdir / "runs"

    def new_board(self, name, repositories=None):
        home = self.tmpdir / name / "home"
        home.mkdir(parents=True)
        root = self.tmpdir / name / "board"
        config_dir = home / ".config" / "compass"
        config_dir.mkdir(parents=True)
        section = {
            "directory": str(root),
            "ticket_repositories": repositories
            if repositories is not None
            else {"#": "owner/repo"},
        }
        (config_dir / "local.json").write_text(
            json.dumps({"schema_version": 1, "board": section}), encoding="utf-8"
        )
        return home, root

    def env(self, home):
        env = os.environ.copy()
        env.update({
            "HOME": str(home),
            "USERPROFILE": str(home),
            "XDG_CONFIG_HOME": str(home / ".config"),
            "AGY_TASK_RUNS_DIR": str(self.runs_dir),
            "CODING_COMPASS_TEST": "1",
        })
        return env

    def run_board(self, home, *args, timeout=60):
        return subprocess.run(
            [sys.executable, str(BOARD_PY), *args],
            check=False,
            env=self.env(home),
            cwd=str(self.tmpdir),
            capture_output=True,
            text=True,
            timeout=timeout,
        )

    def write_row(self, root, row_id, row):
        rows = root / "data" / "rows"
        rows.mkdir(parents=True, exist_ok=True)
        (rows / f"{row_id}.json").write_text(
            json.dumps(row, ensure_ascii=False), encoding="utf-8"
        )

    def board_rows(self, root):
        board = json.loads((root / "data" / "board.json").read_text(encoding="utf-8"))
        return {item["row_id"]: item for item in board["rows"]}

    def test_aggregate_marks_standby_and_derives_waiting_reasons(self):
        home, root = self.new_board("live-status", {"#": "owner/repo"})
        rows = {
            "t1": {"status": "进行中", "ticket": "#1", "stage_key": "写代码",
                   "active_workers": [
                       {"id": "run-stale", "role": "worker", "model": "old"},
                       {"id": "run-1", "role": "worker", "model": "m"},
                   ]},
            "t2": {"status": "进行中", "ticket": "#2", "stage_key": "写代码"},
            "t3": {"status": "进行中", "ticket": "#3", "stage_key": "审查",
                   "review_verdict": "FAIL"},
            "t4": {"status": "进行中", "ticket": "#4", "stage_key": "审查",
                   "review_verdict": "PASS"},
            "t5": {"status": "进行中", "ticket": "#5", "stage_key": "写代码",
                   "blocker": "等主管决定方案"},
            "t6": {"status": "等你拍板", "ticket": "#6", "blocker": "你同意吗？"},
            "t7": {"status": "进行中", "ticket": "#7"},
            "t8": {"status": "进行中", "ticket": "#8", "stage_key": "完整测试",
                   "active_workers": [{"id": "run-2", "role": "supervisor"}]},
            "t9": {"status": "进行中", "ticket": "#9", "stage_key": "写代码",
                   "active_workers": [{"id": "run-9", "role": "worker"}]},
        }
        for row_id, row in rows.items():
            self.write_row(root, row_id, row)
        for run_id in ("run-1", "run-2"):
            run = self.runs_dir / run_id
            run.mkdir(parents=True, exist_ok=True)
            (run / "run.json").write_text(
                json.dumps({"run_id": run_id, "latest_status": "RUNNING", "host_pid": os.getpid()}),
                encoding="utf-8",
            )
        run9 = self.runs_dir / "run-9"
        (run9 / "turns" / "001").mkdir(parents=True)
        (run9 / "run.json").write_text(
            json.dumps({"run_id": "run-9", "latest_status": "RUNNING", "turn_count": 2, "host_pid": os.getpid()}),
            encoding="utf-8",
        )
        (run9 / "turns" / "001" / "result.json").write_text(
            json.dumps({"status": "SUCCESS"}), encoding="utf-8"
        )
        result = self.run_board(home, "build")
        self.assertEqual(result.returncode, 0, result.stderr)
        items = self.board_rows(root)
        self.assertEqual(items["t1"]["live_status"], "进行中")
        self.assertEqual(
            [worker["id"] for worker in items["t1"]["running_workers"]], ["run-1"]
        )
        self.assertEqual(items["t2"]["live_status"], "待命")
        self.assertEqual(items["t2"]["waiting_reason"], "等主管派审查")
        self.assertEqual(items["t3"]["waiting_reason"], "等主管派修复")
        self.assertEqual(items["t4"]["waiting_reason"], "等完整测试或合并")
        self.assertEqual(items["t5"]["waiting_reason"], "等主管决定方案")
        self.assertEqual(items["t6"]["live_status"], "等你拍板")
        self.assertEqual(items["t6"]["waiting_reason"], "你同意吗？")
        self.assertEqual(items["t7"]["waiting_reason"], "等主管派下一步")
        self.assertEqual(items["t8"]["live_status"], "进行中")
        self.assertEqual(items["t8"]["waiting_reason"], "在跑完整测试")
        self.assertEqual(items["t9"]["live_status"], "进行中")
        self.assertEqual(
            [worker["id"] for worker in items["t9"]["running_workers"]], ["run-9"]
        )

    def test_aggregate_finishes_running_rows_after_run_result_appears(self):
        home, root = self.new_board("live-status-done", {"#": "owner/repo"})
        self.write_row(
            root, "t1",
            {"status": "进行中", "ticket": "#1", "stage_key": "写代码",
             "active_workers": [{"id": "run-1", "role": "worker"}]},
        )
        run = self.runs_dir / "run-1"
        (run / "turns" / "001").mkdir(parents=True)
        (run / "run.json").write_text(
            json.dumps({"run_id": "run-1", "latest_status": "RUNNING", "host_pid": os.getpid()}),
            encoding="utf-8",
        )
        built = self.run_board(home, "build")
        self.assertEqual(built.returncode, 0, built.stderr)
        self.assertEqual(self.board_rows(root)["t1"]["live_status"], "进行中")
        (run / "turns" / "001" / "result.json").write_text(
            json.dumps({"status": "SUCCESS"}), encoding="utf-8"
        )
        (run / "run.json").write_text(
            json.dumps({
                "run_id": "run-1", "latest_status": "SUCCESS",
                "host_pid": os.getpid(),
            }),
            encoding="utf-8",
        )
        rebuilt = self.run_board(home, "build")
        self.assertEqual(rebuilt.returncode, 0, rebuilt.stderr)
        item = self.board_rows(root)["t1"]
        self.assertEqual(item["live_status"], "待命")
        self.assertEqual(item["waiting_reason"], "等主管派审查")

    def test_aggregate_backfills_owner_session_from_latest_run(self):
        home, root = self.new_board("owner-backfill", {"#": "owner/repo"})
        self.write_row(
            root, "t1", {"status": "进行中", "ticket": "#1", "stage_key": "审查"}
        )
        for run_id, when, session in (
            ("run-old", "2026-01-01T00:00:00+00:00", "old-session"),
            ("run-new", "2026-01-02T00:00:00+00:00", "new-session"),
        ):
            run = self.runs_dir / run_id
            run.mkdir(parents=True, exist_ok=True)
            (run / "run.json").write_text(
                json.dumps({
                    "run_id": run_id, "parent_session_id": session,
                    "updated_at": when,
                    "ticket_links": [{"repo": "owner/repo", "number": 1}],
                }),
                encoding="utf-8",
            )
        result = self.run_board(home, "build")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.board_rows(root)["t1"]["owner_session_name"], "new-sess")

    def test_queued_rows_show_as_standby_or_running(self):
        home, root = self.new_board("queued", {"#": "owner/repo"})
        self.write_row(root, "t1", {"status": "排队", "ticket": "#1"})
        self.write_row(
            root, "t2", {"status": "排队", "ticket": "#2",
                         "active_workers": [{"id": "run-2", "role": "worker"}]},
        )
        run = self.runs_dir / "run-2"
        run.mkdir(parents=True, exist_ok=True)
        (run / "run.json").write_text(
            json.dumps({"run_id": "run-2", "latest_status": "RUNNING", "host_pid": os.getpid()}),
            encoding="utf-8",
        )
        result = self.run_board(home, "build")
        self.assertEqual(result.returncode, 0, result.stderr)
        items = self.board_rows(root)
        self.assertEqual(items["t1"]["live_status"], "待命")
        self.assertEqual(items["t1"]["waiting_reason"], "排队中")
        self.assertEqual(items["t2"]["live_status"], "进行中")

    def test_review_reason_uses_all_seats_regardless_of_receipt_order(self):
        home, root = self.new_board("review-seats", {"#": "owner/repo"})
        base = {"status": "进行中", "ticket": "#1", "stage_key": "审查",
                "review_active_activity": "act-1", "review_activity_total": 2}
        for row_id, entries in (
            ("fail-first", [
                {"activity": "act-1", "seat": 1, "total": 2, "verdict": "FAIL"},
                {"activity": "act-1", "seat": 2, "total": 2, "verdict": "PASS"},
            ]),
            ("fail-last", [
                {"activity": "act-1", "seat": 2, "total": 2, "verdict": "PASS"},
                {"activity": "act-1", "seat": 1, "total": 2, "verdict": "FAIL"},
            ]),
            ("all-pass", [
                {"activity": "act-1", "seat": 1, "total": 2, "verdict": "PASS"},
                {"activity": "act-1", "seat": 2, "total": 2, "verdict": "PASS"},
            ]),
            ("pending", [
                {"activity": "act-1", "seat": 1, "total": 2, "verdict": "PASS"},
            ]),
        ):
            payload = dict(base, ticket="#1", review_verdicts=entries)
            self.write_row(root, row_id, payload)
        result = self.run_board(home, "build")
        self.assertEqual(result.returncode, 0, result.stderr)
        items = self.board_rows(root)
        self.assertEqual(items["fail-first"]["live_status"], "待命")
        self.assertEqual(items["fail-first"]["waiting_reason"], "等主管派修复")
        self.assertEqual(items["fail-last"]["waiting_reason"], "等主管派修复")
        self.assertEqual(items["all-pass"]["live_status"], "待命")
        self.assertEqual(items["all-pass"]["waiting_reason"], "等完整测试或合并")
        self.assertEqual(items["pending"]["live_status"], "待命")
        self.assertEqual(items["pending"]["waiting_reason"], "有审查席没交结论，等主管处理")
        self.assertFalse(items["pending"]["review_pending"])

    def test_full_suite_queued_and_running_states_are_distinct(self):
        home, root = self.new_board("suite-running", {"#": "owner/repo"})
        self.write_row(
            root, "queued",
            {"status": "进行中", "ticket": "#1", "stage_key": "完整测试",
             "full_suite_state": "queued"},
        )
        self.write_row(
            root, "running",
            {"status": "进行中", "ticket": "#2", "stage_key": "完整测试",
             "full_suite_state": "running", "full_suite_pid": os.getpid()},
        )
        result = self.run_board(home, "build")
        self.assertEqual(result.returncode, 0, result.stderr)
        items = self.board_rows(root)
        self.assertEqual(items["queued"]["live_status"], "待命")
        self.assertEqual(items["queued"]["waiting_reason"], "排队等完整测试")
        self.assertEqual(items["running"]["live_status"], "进行中")
        self.assertEqual(items["running"]["waiting_reason"], "在跑完整测试")
        self.assertEqual(
            items["running"]["running_workers"],
            [{"id": "full-suite", "role": "supervisor"}],
        )

    def test_stopped_or_errored_last_review_seat_falls_back_to_standby(self):
        home, root = self.new_board("review-stop", {"#": "owner/repo"})
        base = {
            "status": "进行中", "stage_key": "审查",
            "review_active_activity": "act-1", "review_activity_total": 2,
            "review_verdicts": [
                {"activity": "act-1", "seat": 1, "total": 2, "verdict": "PASS"},
            ],
        }
        self.write_row(
            root, "stopped",
            dict(base, ticket="#1",
                 active_workers=[{"id": "run-stop", "role": "reviewer"}]),
        )
        self.write_row(
            root, "errored",
            dict(base, ticket="#2",
                 active_workers=[{"id": "run-error", "role": "reviewer"}]),
        )
        for run_id, status in (("run-stop", "STOPPED"), ("run-error", "ERROR")):
            run = self.runs_dir / run_id
            run.mkdir(parents=True, exist_ok=True)
            (run / "run.json").write_text(
                json.dumps({"run_id": run_id, "latest_status": status}),
                encoding="utf-8",
            )
        result = self.run_board(home, "build")
        self.assertEqual(result.returncode, 0, result.stderr)
        items = self.board_rows(root)
        for row_id in ("stopped", "errored"):
            self.assertEqual(items[row_id]["live_status"], "待命")
            self.assertEqual(items[row_id]["waiting_reason"], "有审查席被停，等主管处理")



    def test_row_runs_dir_lets_default_build_see_custom_run(self):
        home, root = self.new_board("custom-runs", {"#": "owner/repo"})
        custom = self.tmpdir / "custom-runs"
        run = custom / "run-custom"
        run.mkdir(parents=True)
        (run / "run.json").write_text(
            json.dumps({"run_id": "run-custom", "latest_status": "RUNNING", "host_pid": os.getpid()}),
            encoding="utf-8",
        )
        self.write_row(
            root, "t1",
            {"status": "进行中", "ticket": "#1", "stage_key": "写代码",
             "runs_dir": str(custom),
             "active_workers": [{"id": "run-custom", "role": "worker"}]},
        )
        result = self.run_board(home, "build")
        self.assertEqual(result.returncode, 0, result.stderr)
        item = self.board_rows(root)["t1"]
        self.assertEqual(item["live_status"], "进行中")
        self.assertEqual(
            [worker["id"] for worker in item["running_workers"]], ["run-custom"]
        )

    def test_running_runs_count_even_without_active_worker_registration(self):
        home, root = self.new_board("run-ticket", {"#": "owner/repo"})
        self.write_row(
            root, "t1", {"status": "进行中", "ticket": "#1", "stage_key": "写代码"}
        )
        self.write_row(
            root, "t2", {"status": "进行中", "ticket": "#2", "stage_key": "写代码"}
        )
        for run_id, number, role, model in (
            ("w605b", 1, "worker", "model-w"),
            ("pre-701-2", 2, "pre_reviewer", "model-pre"),
        ):
            run = self.runs_dir / run_id
            run.mkdir(parents=True, exist_ok=True)
            (run / "run.json").write_text(
                json.dumps({
                    "run_id": run_id, "latest_status": "RUNNING",
                    "host_pid": os.getpid(),
                    "ticket_links": [{"repo": "owner/repo", "number": number}],
                    "task_role": role, "model": model,
                }),
                encoding="utf-8",
            )
        result = self.run_board(home, "build")
        self.assertEqual(result.returncode, 0, result.stderr)
        items = self.board_rows(root)
        self.assertEqual(items["t1"]["live_status"], "进行中")
        self.assertEqual(
            items["t1"]["running_workers"],
            [{"id": "w605b", "role": "worker", "model": "model-w"}],
        )
        self.assertEqual(items["t2"]["live_status"], "进行中")
        self.assertEqual(
            items["t2"]["running_workers"],
            [{"id": "pre-701-2", "role": "pre_reviewer", "model": "model-pre"}],
        )

    def test_timeout_review_seat_is_standby(self):
        home, root = self.new_board("review-timeout", {"#": "owner/repo"})
        self.write_row(
            root, "t1",
            {"status": "进行中", "ticket": "#1", "stage_key": "审查",
             "review_active_activity": "act-1", "review_activity_total": 2,
             "review_verdicts": [
                 {"activity": "act-1", "seat": 1, "total": 2,
                  "verdict": "PASS", "status": "SUCCESS"},
             ],
             "active_workers": [{"id": "seat-timeout", "role": "reviewer"}]},
        )
        run = self.runs_dir / "seat-timeout"
        run.mkdir(parents=True)
        (run / "run.json").write_text(
            json.dumps({
                "run_id": "seat-timeout", "latest_status": "TIMEOUT",
                "host_pid": os.getpid(),
                "review_activity_id": "act-1",
                "review_sequence": {"k": 2, "m": 2},
            }),
            encoding="utf-8",
        )
        result = self.run_board(home, "build")
        self.assertEqual(result.returncode, 0, result.stderr)
        item = self.board_rows(root)["t1"]
        self.assertEqual(item["live_status"], "待命")
        self.assertEqual(item["waiting_reason"], "有审查席没交结论，等主管处理")

    def test_full_suite_stale_pid_is_ignored(self):
        home, root = self.new_board("suite-stale", {"#": "owner/repo"})
        self.write_row(
            root, "t1",
            {"status": "进行中", "ticket": "#1", "stage_key": "完整测试",
             "full_suite_state": "running", "full_suite_pid": 99999999},
        )
        result = self.run_board(home, "build")
        self.assertEqual(result.returncode, 0, result.stderr)
        item = self.board_rows(root)["t1"]
        self.assertEqual(item["live_status"], "待命")
        self.assertEqual(item["full_suite_state"], "")
        self.assertFalse(item["full_suite_running"])

    def test_timeout_receipt_does_not_make_the_seat_running(self):
        home, root = self.new_board("review-timeout-receipt", {"#": "owner/repo"})
        self.write_row(
            root, "t1",
            {"status": "进行中", "ticket": "#1", "stage_key": "审查",
             "review_active_activity": "act-1", "review_activity_total": 2,
             "review_verdicts": [
                 {"activity": "act-1", "seat": 1, "total": 2,
                  "verdict": "PASS", "status": "SUCCESS"},
             ],
             "active_workers": [{"id": "seat-timeout", "role": "reviewer"}]},
        )
        run = self.runs_dir / "seat-timeout"
        (run / "turns" / "001").mkdir(parents=True)
        (run / "run.json").write_text(
            json.dumps({
                "run_id": "seat-timeout", "group": "review", "task_role": "reviewer",
                "latest_status": "TIMEOUT", "host_pid": os.getpid(),
                "review_activity_id": "act-1",
                "review_sequence": {"k": 2, "m": 2},
                "ticket_links": [{"repo": "owner/repo", "number": 1}],
                "review_turns": [],
            }),
            encoding="utf-8",
        )
        (run / "turns" / "001" / "result.json").write_text(
            json.dumps({"status": "TIMEOUT", "response": "timed out"}),
            encoding="utf-8",
        )
        proc = subprocess.run(
            [sys.executable, str(AGY_TASK), "receipt", "--id", "seat-timeout",
             "--runs-dir", str(self.runs_dir)],
            capture_output=True, text=True, check=False,
            env={**self.env(home), "PYTHONIOENCODING": "utf-8"},
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        item = self.board_rows(root)["t1"]
        self.assertEqual(item["active_workers"], [])
        self.assertEqual(item["live_status"], "待命")
        self.assertEqual(item["waiting_reason"], "有审查席没交结论，等主管处理")

    def test_writer_error_without_commit_changes_next_step(self):
        home, root = self.new_board("writer-error", {"#": "owner/repo"})
        self.write_row(
            root, "error",
            {"status": "进行中", "ticket": "#1", "stage_key": "写代码",
             "result": "ERROR", "next_step": "写完后交审查。"},
        )
        self.write_row(
            root, "committed",
            {"status": "进行中", "ticket": "#2", "stage_key": "写代码",
             "result": "ERROR", "commit": "abc123",
             "next_step": "写完后交审查。"},
        )
        result = self.run_board(home, "build")
        self.assertEqual(result.returncode, 0, result.stderr)
        items = self.board_rows(root)
        self.assertEqual(items["error"]["next_step"], "写手停了或出错，等主管处理")
        self.assertEqual(items["committed"]["next_step"], "写完后交审查。")

    def test_writer_error_folded_reason_matches_next_step(self):
        home, root = self.new_board("writer-error-folded", {"#": "owner/repo"})
        self.write_row(
            root, "t1",
            {"status": "进行中", "ticket": "#1", "stage_key": "写代码",
             "result": "TIMEOUT", "next_step": "写完后交审查。"},
        )
        result = self.run_board(home, "build")
        self.assertEqual(result.returncode, 0, result.stderr)
        item = self.board_rows(root)["t1"]
        self.assertEqual(item["waiting_reason"], "写手停了或出错，等主管处理")
        self.assertEqual(item["next_step"], "写手停了或出错，等主管处理")

    def test_error_run_without_receipt_uses_writer_error_in_build(self):
        home, root = self.new_board("writer-error-no-receipt", {"#": "owner/repo"})
        self.write_row(
            root, "t1",
            {"status": "进行中", "ticket": "#1", "stage_key": "写代码",
             "next_step": "写完后交审查。", "result": ""},
        )
        run = self.runs_dir / "run-error"
        (run / "turns" / "001").mkdir(parents=True)
        (run / "run.json").write_text(
            json.dumps({
                "run_id": "run-error", "group": "worker", "task_role": "worker",
                "latest_status": "ERROR", "turn_count": 1,
                "ticket_links": [{"repo": "owner/repo", "number": 1}],
            }),
            encoding="utf-8",
        )
        (run / "turns" / "001" / "result.json").write_text(
            json.dumps({"status": "ERROR", "response": "writer failed"}),
            encoding="utf-8",
        )
        result = self.run_board(home, "build")
        self.assertEqual(result.returncode, 0, result.stderr)
        item = self.board_rows(root)["t1"]
        self.assertEqual(item["result"], "ERROR")
        self.assertEqual(item["waiting_reason"], "写手停了或出错，等主管处理")
        self.assertEqual(item["next_step"], "写手停了或出错，等主管处理")

    def test_manual_next_step_newer_than_writer_run_survives_rebuild(self):
        home, root = self.new_board("manual-next", {"#": "owner/repo"})
        self.write_row(
            root, "t1", {"status": "进行中", "ticket": "#1", "stage_key": "写代码"}
        )
        run = self.runs_dir / "run-error"
        (run / "turns" / "001").mkdir(parents=True)
        (run / "run.json").write_text(
            json.dumps({
                "run_id": "run-error", "group": "worker", "task_role": "worker",
                "latest_status": "ERROR", "turn_count": 1,
                "updated_at": "2026-12-13T00:00:00+00:00",
                "ticket_links": [{"repo": "owner/repo", "number": 1}],
            }),
            encoding="utf-8",
        )
        (run / "turns" / "001" / "result.json").write_text(
            json.dumps({"status": "ERROR"}), encoding="utf-8"
        )
        built = self.run_board(home, "build")
        self.assertEqual(built.returncode, 0, built.stderr)
        self.assertEqual(
            self.board_rows(root)["t1"]["next_step"], "写手停了或出错，等主管处理"
        )

        manual = "等 #927 合并后重派写手"
        written = self.run_board(
            home, "set", "t1", json.dumps({"next_step": manual}, ensure_ascii=False)
        )
        self.assertEqual(written.returncode, 0, written.stderr)
        self.assertIn(
            "next_step_at",
            json.loads((root / "data" / "rows" / "t1.json").read_text(encoding="utf-8")),
        )
        rebuilt = self.run_board(home, "build")
        self.assertEqual(rebuilt.returncode, 0, rebuilt.stderr)
        item = self.board_rows(root)["t1"]
        self.assertEqual(item["next_step"], manual)
        self.assertEqual(item["waiting_reason"], manual)

        asked = self.run_board(
            home, "set", "t1",
            json.dumps(
                {"status": "等你拍板", "blocker": "选哪个方案？", "next_step": "建议方案 A"},
                ensure_ascii=False,
            ),
        )
        self.assertEqual(asked.returncode, 0, asked.stderr)
        after_ask = self.run_board(home, "build")
        self.assertEqual(after_ask.returncode, 0, after_ask.stderr)
        item = self.board_rows(root)["t1"]
        self.assertEqual(item["next_step"], "建议方案 A")
        self.assertEqual(item["waiting_reason"], "建议方案 A")

        # 没有可发现的写手运行时，更新的手写下一步也不能被自动原因盖掉。
        shutil.rmtree(self.runs_dir, ignore_errors=True)
        self.write_row(
            root, "t1",
            {"status": "进行中", "ticket": "#1", "stage_key": "写代码",
             "result": "ERROR", "next_step": manual,
             "next_step_at": "2026-12-13T00:00:00+00:00"},
        )
        rebuilt = self.run_board(home, "build")
        self.assertEqual(rebuilt.returncode, 0, rebuilt.stderr)
        item = self.board_rows(root)["t1"]
        self.assertEqual(item["next_step"], manual)
        self.assertEqual(item["waiting_reason"], manual)

    def test_stopped_writer_without_commit_waits_for_supervisor(self):
        home, root = self.new_board("writer-stopped", {"#": "owner/repo"})
        self.write_row(
            root, "t1",
            {"status": "进行中", "ticket": "#1", "stage_key": "写代码",
             "next_step": "写完后交审查。"},
        )
        run = self.runs_dir / "run-stop"
        (run / "turns" / "001").mkdir(parents=True)
        (run / "run.json").write_text(
            json.dumps({
                "run_id": "run-stop", "group": "worker", "task_role": "worker",
                "latest_status": "STOPPED", "turn_count": 1,
                "updated_at": "2026-12-13T00:00:00+00:00",
                "ticket_links": [{"repo": "owner/repo", "number": 1}],
            }),
            encoding="utf-8",
        )
        (run / "turns" / "001" / "result.json").write_text(
            json.dumps({"status": "STOPPED"}), encoding="utf-8"
        )
        result = self.run_board(home, "build")
        self.assertEqual(result.returncode, 0, result.stderr)
        item = self.board_rows(root)["t1"]
        self.assertEqual(item["live_status"], "待命")
        self.assertEqual(item["result"], "STOPPED")
        self.assertEqual(item["waiting_reason"], "写手停了或出错，等主管处理")
        self.assertEqual(item["next_step"], "写手停了或出错，等主管处理")
        self.assertNotEqual(item["waiting_reason"], "等主管派审查")

    def test_same_second_manual_next_step_beats_writer_error(self):
        home, root = self.new_board("same-second-manual", {"#": "owner/repo"})
        self.write_row(
            root, "t1",
            {"status": "进行中", "ticket": "#1", "stage_key": "写代码",
             "next_step": "等 #927 合并后重派写手",
             "next_step_at": "2026-12-13T00:00:00+00:00"},
        )
        run = self.runs_dir / "run-error"
        (run / "turns" / "001").mkdir(parents=True)
        (run / "run.json").write_text(
            json.dumps({
                "run_id": "run-error", "group": "worker", "task_role": "worker",
                "latest_status": "ERROR", "turn_count": 1,
                "updated_at": "2026-12-13T00:00:00.250000+00:00",
                "ticket_links": [{"repo": "owner/repo", "number": 1}],
            }),
            encoding="utf-8",
        )
        (run / "turns" / "001" / "result.json").write_text(
            json.dumps({"status": "ERROR"}), encoding="utf-8"
        )
        result = self.run_board(home, "build")
        self.assertEqual(result.returncode, 0, result.stderr)
        item = self.board_rows(root)["t1"]
        self.assertEqual(item["next_step"], "等 #927 合并后重派写手")
        self.assertEqual(item["waiting_reason"], "等 #927 合并后重派写手")

    def test_newer_review_verdict_overrides_older_manual_next_step(self):
        cases = (("FAIL", "等主管派修复"), ("PASS", "等完整测试或合并"))
        for verdict, expected in cases:
            with self.subTest(verdict=verdict):
                home, root = self.new_board(
                    f"review-after-manual-{verdict}", {"#": "owner/repo"}
                )
                self.write_row(
                    root, "t1",
                    {"status": "进行中", "ticket": "#1", "stage_key": "审查",
                     "next_step": "等主管决定要不要改",
                     "next_step_at": "2026-12-13T00:00:00+00:00",
                     "review_active_activity": "act-1", "review_activity_total": 1,
                     "review_verdicts": [{
                         "activity": "act-1", "seat": 1, "total": 1,
                         "verdict": verdict, "status": "SUCCESS", "run": "rv-1"}]},
                )
                run = self.runs_dir / "rv-1"
                (run / "turns" / "001").mkdir(parents=True, exist_ok=True)
                (run / "run.json").write_text(
                    json.dumps({
                        "run_id": "rv-1", "group": "review", "task_role": "reviewer",
                        "latest_status": "SUCCESS",
                        "updated_at": "2026-12-13T00:01:00+00:00",
                        "ticket_links": [{"repo": "owner/repo", "number": 1}],
                    }),
                    encoding="utf-8",
                )
                (run / "turns" / "001" / "result.json").write_text(
                    json.dumps({
                        "status": "SUCCESS",
                        "ended_at": "2026-12-13T00:01:00.123456+00:00",
                    }),
                    encoding="utf-8",
                )
                result = self.run_board(home, "build")
                self.assertEqual(result.returncode, 0, result.stderr)
                item = self.board_rows(root)["t1"]
                self.assertEqual(item["next_step"], expected)
                self.assertEqual(item["waiting_reason"], expected)

    def test_successful_redispatch_overrides_older_writer_error(self):
        home, root = self.new_board("redispatch-success", {"#": "owner/repo"})
        self.write_row(
            root, "t1",
            {"status": "进行中", "ticket": "#1", "stage_key": "写代码",
             "result": "ERROR", "next_step": "写手停了或出错，等主管处理"},
        )
        for run_id, status, when in (
            ("run-error", "ERROR", "2026-12-13T00:00:00+00:00"),
            ("run-ok", "SUCCESS", "2026-12-13T00:01:00+00:00"),
        ):
            run = self.runs_dir / run_id
            (run / "turns" / "001").mkdir(parents=True)
            (run / "run.json").write_text(
                json.dumps({
                    "run_id": run_id, "group": "worker", "task_role": "worker",
                    "latest_status": status, "turn_count": 1, "updated_at": when,
                    "ticket_links": [{"repo": "owner/repo", "number": 1}],
                }),
                encoding="utf-8",
            )
            (run / "turns" / "001" / "result.json").write_text(
                json.dumps({"status": status}), encoding="utf-8"
            )
        result = self.run_board(home, "build")
        self.assertEqual(result.returncode, 0, result.stderr)
        item = self.board_rows(root)["t1"]
        self.assertEqual(item["next_step"], "等主管派审查")
        self.assertEqual(item["waiting_reason"], "等主管派审查")
        self.assertEqual(item["result"], "")

    def test_all_pass_review_shows_wait_full_test_or_merge(self):
        home, root = self.new_board("all-pass", {"#": "owner/repo"})
        self.write_row(
            root, "t1",
            {"status": "进行中", "ticket": "#1", "stage_key": "审查",
             "review_active_activity": "act-1", "review_activity_total": 2,
             "review_verdicts": [
                 {"activity": "act-1", "seat": 1, "total": 2,
                  "verdict": "PASS", "status": "SUCCESS"},
                 {"activity": "act-1", "seat": 2, "total": 2,
                  "verdict": "PASS", "status": "SUCCESS"},
             ]},
        )
        result = self.run_board(home, "build")
        self.assertEqual(result.returncode, 0, result.stderr)
        item = self.board_rows(root)["t1"]
        self.assertEqual(item["waiting_reason"], "等完整测试或合并")
        self.assertEqual(item["next_step"], "等完整测试或合并")

if __name__ == "__main__":
    unittest.main()
