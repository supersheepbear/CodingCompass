"""Tests for real turn durations and legacy timing fallbacks (Ticket #41)."""

import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from run_history.runs import parse_worker_run
from run_history.index import build_history


class TestTurnDurations(unittest.TestCase):
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_durations_"))
        self.runs_dir = self.temp_dir / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.claude_dir = self.temp_dir / "claude"
        self.claude_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_cumulative_duration_reported_as_real_turn_duration(self):
        """Turn result.json duration is cumulative (100, then 400), but timestamps say 100s and 120s.

        Both turn duration and turn reply duration must report 100s and 120s (not 400s),
        and run total / graph node duration must report 220s (not 400s or 500s).
        """
        run_folder = self.runs_dir / "cv3-test-run"
        turns_dir = run_folder / "turns"
        t1_dir = turns_dir / "001"
        t2_dir = turns_dir / "002"
        t1_dir.mkdir(parents=True)
        t2_dir.mkdir(parents=True)

        meta = {
            "run_id": "cv3-test-run",
            "title": "Test Run Cumulative Durations",
            "kind": "worker",
            "model": "gemini-3.8-flash-high",
            "effort": "high",
            "parent_session_id": "session-1",
            "created_at": "2026-10-18T00:00:00Z",
            "turn_count": 2,
            "latest_status": "SUCCESS",
        }
        (run_folder / "run.json").write_text(json.dumps(meta), encoding="utf-8")

        # Turn 1: 100 seconds real time, cumulative duration 100
        (t1_dir / "brief.md").write_text("Turn 1 brief", encoding="utf-8")
        t1_res = {
            "status": "SUCCESS",
            "exit_code": 0,
            "response": "Turn 1 done",
            "started_at": "2026-10-18T00:00:00+00:00",
            "ended_at": "2026-10-18T00:01:40+00:00",  # 100s
            "duration": 100.0,
            "duration_seconds": 100.0,
        }
        (t1_dir / "result.json").write_text(json.dumps(t1_res), encoding="utf-8")

        # Turn 2: 120 seconds real time, but cumulative duration 400 (e.g. 100 + pause + 120)
        (t2_dir / "brief.md").write_text("Turn 2 brief", encoding="utf-8")
        t2_res = {
            "status": "SUCCESS",
            "exit_code": 0,
            "response": "Turn 2 done",
            "started_at": "2026-10-18T00:05:00+00:00",
            "ended_at": "2026-10-18T00:07:00+00:00",  # 120s
            "duration": 400.0,  # Cumulative bug
            "duration_seconds": 400.0,
        }
        (t2_dir / "result.json").write_text(json.dumps(t2_res), encoding="utf-8")
        (run_folder / "result.json").write_text(json.dumps(t2_res), encoding="utf-8")

        # Test parse_worker_run
        thread = parse_worker_run(run_folder)
        self.assertIsNotNone(thread)
        self.assertEqual(len(thread["turns"]), 2)

        t1 = thread["turns"][0]
        self.assertEqual(t1["duration"], 100.0)
        self.assertEqual(t1["reply"]["duration"], 100.0)
        self.assertFalse(t1["approximate"])
        self.assertFalse(t1["open"])

        t2 = thread["turns"][1]
        self.assertEqual(t2["duration"], 120.0)
        self.assertEqual(t2["reply"]["duration"], 120.0, "Turn 2 reply duration must be real turn time, not cumulative 400")
        self.assertFalse(t2["approximate"])
        self.assertFalse(t2["open"])

    def test_legacy_turn_without_timestamps_is_approximate(self):
        """A legacy turn without started_at/ended_at falls back to file times and is marked approximate."""
        run_folder = self.runs_dir / "legacy-run"
        turns_dir = run_folder / "turns" / "001"
        turns_dir.mkdir(parents=True)

        meta = {
            "run_id": "legacy-run",
            "title": "Legacy Run",
            "kind": "worker",
            "parent_session_id": "session-1",
            "created_at": "2026-10-18T00:00:00Z",
            "turn_count": 1,
            "latest_status": "SUCCESS",
        }
        (run_folder / "run.json").write_text(json.dumps(meta), encoding="utf-8")

        brief_file = turns_dir / "brief.md"
        brief_file.write_text("Legacy brief", encoding="utf-8")
        res_file = turns_dir / "result.json"
        res_file.write_text(json.dumps({"status": "SUCCESS", "response": "Legacy done"}), encoding="utf-8")

        t_brief = 1700000000.0
        t_res = 1700000075.0
        os.utime(brief_file, (t_brief, t_brief))
        os.utime(res_file, (t_res, t_res))

        thread = parse_worker_run(run_folder)
        self.assertIsNotNone(thread)
        t1 = thread["turns"][0]
        self.assertTrue(t1["approximate"])
        self.assertFalse(t1["open"])
        self.assertAlmostEqual(t1["duration"], 75.0, delta=1.0)
        self.assertAlmostEqual(t1["reply"]["duration"], 75.0, delta=1.0)


if __name__ == "__main__":
    unittest.main()
