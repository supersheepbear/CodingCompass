"""Public tests for board stage timelines, stalled state and row removal."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
COMPASS_DIR = TESTS_DIR.parent
BOARD_PY = COMPASS_DIR / "scripts" / "board.py"
TIMELINE_PY = COMPASS_DIR / "scripts" / "board_timeline.py"


def _load_timeline_module():
    spec = importlib.util.spec_from_file_location(
        "board_timeline_under_test", TIMELINE_PY
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@unittest.skipIf(sys.platform == "win32", "board.py keeps POSIX fcntl file locking")
class TestBoardTimeline(unittest.TestCase):
    def setUp(self):
        self.tmpdir = Path(tempfile.mkdtemp(prefix="board-timeline-"))
        self.addCleanup(shutil.rmtree, self.tmpdir, ignore_errors=True)
        self.home = self.tmpdir / "home"
        self.root = self.tmpdir / "board"
        self.runs_dir = self.tmpdir / "runs"
        config_dir = self.home / ".config" / "compass"
        config_dir.mkdir(parents=True)
        section = {
            "directory": str(self.root),
            "ticket_repositories": {"#": "owner/repo"},
        }
        (config_dir / "local.json").write_text(
            json.dumps({"schema_version": 1, "board": section}), encoding="utf-8"
        )

    def env(self):
        env = os.environ.copy()
        env.update(
            {
                "HOME": str(self.home),
                "USERPROFILE": str(self.home),
                "XDG_CONFIG_HOME": str(self.home / ".config"),
                "TMPDIR": str(self.tmpdir / "tmp"),
                "AGY_TASK_RUNS_DIR": str(self.runs_dir),
                "CODING_COMPASS_TEST": "1",
            }
        )
        for name in (
            "PYTHONPATH",
            "AGY_TASK_RUN_ID",
            "AGY_TASK_GH_BIN",
            "CODING_COMPASS_SUITE_RUNS_DIR",
        ):
            env.pop(name, None)
        return env

    def run_board(self, *args):
        return subprocess.run(
            [sys.executable, str(BOARD_PY), *args],
            check=False,
            env=self.env(),
            cwd=str(self.tmpdir),
            capture_output=True,
            text=True,
            timeout=60,
        )

    def write_row(self, row_id, row):
        rows = self.root / "data" / "rows"
        rows.mkdir(parents=True, exist_ok=True)
        (rows / f"{row_id}.json").write_text(
            json.dumps(row, ensure_ascii=False), encoding="utf-8"
        )

    def row(self, row_id):
        return json.loads(
            (self.root / "data" / "rows" / f"{row_id}.json").read_text(encoding="utf-8")
        )

    def timeline_file(self, number=1):
        return (
            self.runs_dir / "_panel" / "board_timelines" / f"owner__repo__{number}.json"
        )

    def test_set_timeline_failure_does_not_advance_row(self):
        self.write_row(
            "t1",
            {"ticket": "#1", "status": "进行中", "title": "Row", "stage": "写代码"},
        )
        panel = self.runs_dir / "_panel"
        panel.mkdir(parents=True)
        (panel / "board_timelines").write_text("not a directory", encoding="utf-8")
        result = self.run_board("set", "t1", json.dumps({"stage": "审查"}))
        self.assertEqual(result.returncode, 1)
        self.assertEqual(self.row("t1")["stage"], "写代码")

    def test_set_keeps_unreadable_timeline(self):
        self.write_row(
            "t1",
            {"ticket": "#1", "status": "进行中", "title": "Row", "stage": "写代码"},
        )
        path = self.timeline_file()
        path.parent.mkdir(parents=True)
        path.write_text("broken history", encoding="utf-8")
        result = self.run_board("set", "t1", json.dumps({"stage": "审查"}))
        self.assertEqual(result.returncode, 1)
        self.assertEqual(self.row("t1")["stage"], "写代码")
        self.assertEqual(path.read_text(encoding="utf-8"), "broken history")

    def test_timeline_repo_case_variants_share_one_file(self):
        first = self.run_board(
            "set",
            "t1",
            json.dumps(
                {
                    "status": "进行中",
                    "ticket": "https://github.com/Owner/Repo/issues/1",
                    "title": "Case",
                    "stage": "写代码",
                }
            ),
        )
        self.assertEqual(first.returncode, 0, first.stderr)
        second = self.run_board(
            "set", "t1", json.dumps({"ticket": "#1", "stage": "审查"})
        )
        self.assertEqual(second.returncode, 0, second.stderr)
        entries = json.loads(self.timeline_file().read_text(encoding="utf-8"))
        self.assertEqual(len(entries), 2)
        self.assertFalse(
            (
                self.runs_dir / "_panel" / "board_timelines" / "Owner__Repo__1.json"
            ).exists()
        )

    def test_timeline_uses_ticket_identity_even_when_display_url_is_pr(self):
        self.write_row(
            "t671",
            {
                "ticket": "#671",
                "status": "进行中",
                "title": "Legacy",
                "url": "https://github.com/owner/repo/pull/708",
            },
        )
        changed = self.run_board("set", "t671", json.dumps({"stage": "审查"}))
        self.assertEqual(changed.returncode, 0, changed.stderr)
        built = self.run_board("build")
        self.assertEqual(built.returncode, 0, built.stderr)
        board = json.loads(
            (self.root / "data" / "board.json").read_text(encoding="utf-8")
        )
        self.assertEqual(board["mode"], "github")
        self.assertTrue(board["rows"][0]["timeline"])
        self.assertTrue(self.timeline_file(671).is_file())
        self.assertFalse(self.timeline_file(708).exists())
        self.assertEqual(
            board["rows"][0]["url"], "https://github.com/owner/repo/pull/708"
        )

    def test_remove_deletes_row_and_board_but_keeps_timeline(self):
        first = self.run_board(
            "set",
            "t1",
            json.dumps(
                {
                    "status": "进行中",
                    "ticket": "#1",
                    "title": "Timeline",
                    "stage": "写代码",
                }
            ),
        )
        self.assertEqual(first.returncode, 0, first.stderr)
        second = self.run_board("set", "t1", json.dumps({"stage": "审查"}))
        self.assertEqual(second.returncode, 0, second.stderr)
        entries = json.loads(self.timeline_file().read_text(encoding="utf-8"))
        self.assertEqual(len(entries), 2)
        self.assertIn("阶段：写代码 → 审查", entries[1]["text"])
        removed = self.run_board("remove", "t1")
        self.assertEqual(removed.returncode, 0, removed.stderr)
        self.assertFalse((self.root / "data" / "rows" / "t1.json").exists())
        board = json.loads(
            (self.root / "data" / "board.json").read_text(encoding="utf-8")
        )
        self.assertEqual(board["rows"], [])
        self.assertTrue(self.timeline_file().is_file())
        kept = json.loads(self.timeline_file().read_text(encoding="utf-8"))
        self.assertEqual(kept, entries)

    def test_remove_missing_row_is_a_public_error(self):
        result = self.run_board("remove", "missing")
        self.assertEqual(result.returncode, 1)
        self.assertIn("没有这一行", result.stderr)

    def test_stage_state_and_stall_are_derived(self):
        timeline = _load_timeline_module()
        stages = timeline.stage_state({"stage": "审查第 2 轮"})
        self.assertEqual(
            [item["state"] for item in stages],
            ["done", "done", "now", "todo", "todo", "todo"],
        )
        plan = timeline.stage_state({"stage_key": "计划"})
        self.assertEqual(
            [item["state"] for item in plan],
            ["now", "todo", "todo", "todo", "todo", "todo"],
        )
        explicit = timeline.stage_state({"stage_key": "开 PR"})
        self.assertEqual(
            [item["state"] for item in explicit],
            ["done", "done", "done", "done", "now", "todo"],
        )
        now = datetime(2026, 1, 10, 12, tzinfo=UTC)
        self.assertTrue(
            timeline.stalled(
                {"status": "进行中", "last_activity_at": "2026-01-10T06:00:00Z"}, now
            )
        )
        self.assertFalse(
            timeline.stalled(
                {"status": "进行中", "last_activity_at": "2026-01-10T11:00:00Z"}, now
            )
        )
        self.assertFalse(
            timeline.stalled(
                {"status": "进行中", "last_activity_at": "2026-01-10T07:00:01Z"}, now
            )
        )
        self.assertTrue(
            timeline.stalled(
                {"status": "进行中", "last_activity_at": "2026-01-10T06:59:59Z"}, now
            )
        )
        self.assertTrue(
            timeline.stalled(
                {"status": "进行中", "last_activity_at": "2026-01-10T07:00:00Z"}, now
            )
        )
        self.assertFalse(
            timeline.stalled(
                {"status": "等你拍板", "last_activity_at": "2026-01-10T06:00:00Z"}, now
            )
        )

    def test_change_entry_names_status_and_stage_changes(self):
        timeline = _load_timeline_module()
        entry = timeline.change_entry(
            {"status": "进行中", "stage": "写代码"},
            {"status": "等你拍板", "stage": "审查"},
            "2026-01-10T12:00:00-05:00",
        )
        assert entry is not None
        self.assertIn("状态：进行中 → 等你拍板", entry["text"])
        self.assertIn("阶段：写代码 → 审查", entry["text"])
        self.assertIsNone(
            timeline.change_entry(
                {"status": "进行中", "stage": "审查"},
                {"status": "进行中", "stage": "审查"},
                "2026-01-10T12:00:00-05:00",
            )
        )


if __name__ == "__main__":
    unittest.main()
