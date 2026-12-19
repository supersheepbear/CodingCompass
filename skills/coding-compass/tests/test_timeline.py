"""Tests for `agy-task.py timeline`: read-only low-concurrency windows."""

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

CLI = Path(__file__).resolve().parents[1] / "scripts" / "agy-task.py"
BASE = datetime(2026, 1, 1, 10, 0, tzinfo=timezone.utc)


def _iso(minutes: float) -> str:
    return (BASE + timedelta(minutes=minutes)).isoformat()


class TimelineTest(unittest.TestCase):
    def setUp(self):
        holder = tempfile.TemporaryDirectory(prefix="test_timeline_")
        self.addCleanup(holder.cleanup)
        self.root = Path(holder.name)
        self.runs = self.root / "runs"
        self.runs.mkdir()

    def _run(self, run_id, session="sess-1", created_at=None, turns=(), raw_results=None):
        run_dir = self.runs / run_id
        (run_dir / "turns").mkdir(parents=True)
        run_data = {
            "run_id": run_id,
            "parent_session_id": session,
            "created_at": created_at or _iso(0),
            "latest_status": "SUCCESS",
            "turn_count": max(len(turns), 1),
        }
        (run_dir / "run.json").write_text(json.dumps(run_data), encoding="utf-8")
        for index, (start, end) in enumerate(turns, 1):
            turn_dir = run_dir / "turns" / f"{index:03d}"
            turn_dir.mkdir()
            if start is not None or end is not None:
                payload = {"status": "SUCCESS", "started_at": start, "ended_at": end}
                (turn_dir / "result.json").write_text(json.dumps(payload), encoding="utf-8")
        for index, text in enumerate(raw_results or (), 1):
            turn_dir = run_dir / "turns" / f"{index:03d}"
            turn_dir.mkdir(exist_ok=True)
            (turn_dir / "result.json").write_text(text, encoding="utf-8")
        return run_dir

    def _cli(self, *extra):
        cmd = [sys.executable, str(CLI), "timeline", "--session", "sess-1",
               "--runs-dir", str(self.runs), "--format", "json", *extra]
        return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", check=False)

    def _json(self, *extra):
        proc = self._cli(*extra)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)

    def test_overlapping_intervals_split_one_and_two_worker_windows(self):
        self._run("a", turns=[(_iso(0), _iso(40))])
        self._run("b", turns=[(_iso(10), _iso(20))])

        data = self._json("--min-minutes", "10")

        self.assertEqual(data["total_seconds"], 2400)
        self.assertEqual(data["average_concurrency"], 1.25)
        self.assertEqual([p["concurrency"] for p in data["low_periods"]], [1, 1])
        self.assertEqual(data["low_periods"][0]["run_ids"], ["a"])
        self.assertEqual(data["low_periods"][1]["minutes"], 20)

    def test_idle_gap_and_single_long_run(self):
        self._run("a", turns=[(_iso(0), _iso(10))])
        self._run("b", turns=[(_iso(20), _iso(30))])
        self._run("c", session="other", turns=[(_iso(0), _iso(60))])

        data = self._json("--min-minutes", "5")

        idle = [p for p in data["low_periods"] if p["concurrency"] == 0]
        self.assertEqual(len(idle), 1)
        self.assertEqual(idle[0]["start"], _iso(10))
        self.assertEqual(idle[0]["end"], _iso(20))
        self.assertEqual(idle[0]["minutes"], 10)
        self.assertEqual(data["total_minutes"], 30)

        single = self._json("--min-minutes", "45")
        self.assertEqual(len(single["low_periods"]), 0)

    def test_single_long_run_is_one_period(self):
        self._run("only", turns=[(_iso(-30), _iso(15))])

        data = self._json("--min-minutes", "10")

        self.assertEqual(len(data["low_periods"]), 1)
        self.assertEqual(data["low_periods"][0]["concurrency"], 1)
        self.assertEqual(data["low_periods"][0]["run_ids"], ["only"])
        self.assertEqual(data["low_periods"][0]["minutes"], 45)

    def test_since_truncates_window(self):
        self._run("a", turns=[(_iso(0), _iso(30))])
        self._run("b", turns=[(_iso(15), _iso(45))])

        data = self._json("--min-minutes", "10", "--since", _iso(20))

        self.assertEqual(data["window_start"], _iso(20))
        self.assertEqual(data["window_end"], _iso(45))
        self.assertEqual(data["total_seconds"], 1500)
        self.assertEqual(data["average_concurrency"], 1.4)
        self.assertEqual(len(data["low_periods"]), 1)
        self.assertEqual(data["low_periods"][0]["run_ids"], ["b"])

    def test_bad_records_are_skipped_and_counted(self):
        self._run("good", turns=[(_iso(0), _iso(20))])
        self._run("missing-end", turns=[(_iso(0), None)])
        self._run("bad-time")
        (self.runs / "bad-time" / "turns" / "001").mkdir(parents=True, exist_ok=True)
        (self.runs / "bad-time" / "turns" / "001" / "result.json").write_text(
            json.dumps({"status": "SUCCESS", "started_at": "not-a-time", "ended_at": _iso(10)}))

        data = self._json("--min-minutes", "10")

        self.assertEqual(data["skipped_records"], 2)
        self.assertEqual(len(data["low_periods"]), 1)
        self.assertEqual(data["low_periods"][0]["run_ids"], ["good"])

    def test_running_turn_ends_at_now(self):
        now = datetime.now(timezone.utc)
        self._run("live", created_at=(now - timedelta(minutes=30)).isoformat(), turns=[(None, None)])

        proc = self._cli("--min-minutes", "10")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertEqual(len(data["low_periods"]), 1)
        self.assertEqual(data["low_periods"][0]["run_ids"], ["live"])
        self.assertGreaterEqual(data["total_minutes"], 29)
        self.assertLess(data["total_minutes"], 32)

    def test_help_lists_timeline_options(self):
        proc = subprocess.run([sys.executable, str(CLI), "timeline", "--help"], capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        for option in ("--session", "--since", "--min-minutes", "--format", "--runs-dir"):
            self.assertIn(option, proc.stdout)
        top = subprocess.run([sys.executable, str(CLI), "--help"], capture_output=True, text=True, encoding="utf-8")
        self.assertIn("timeline", top.stdout)

    def test_unknown_session_exits_one(self):
        self._run("a", session="other", turns=[(_iso(0), _iso(10))])

        proc = self._cli()

        self.assertEqual(proc.returncode, 1)
        self.assertIn("no runs for session 'sess-1'", proc.stderr)


if __name__ == "__main__":
    unittest.main()
