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

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

try:
    from .helpers import create_finished_run
except ImportError:
    from helpers import create_finished_run

from run_history.index import build_history
from run_history.runs import parse_worker_run
from run_history.transcripts import parse_claude_transcript


class TestRunHistorySummaryIndex(unittest.TestCase):
    def test_run_and_turn_summary_exposure(self):
        tmp_dir = Path(tempfile.mkdtemp(prefix="test_rh_summary_runs_"))
        try:
            runs_dir = tmp_dir / "runs"
            runs_dir.mkdir(parents=True, exist_ok=True)

            # Run 1: 2 turns, each with a summary
            r1_dir = runs_dir / "run-with-summary"
            r1_dir.mkdir(parents=True, exist_ok=True)
            r1_meta = {
                "run_id": "run-with-summary",
                "title": "Run with Summary",
                "turn_count": 2,
                "latest_status": "SUCCESS",
            }
            (r1_dir / "run.json").write_text(json.dumps(r1_meta), encoding="utf-8")

            t1_dir = r1_dir / "turns" / "001"
            t1_dir.mkdir(parents=True, exist_ok=True)
            (t1_dir / "brief.md").write_text("Turn 1 brief", encoding="utf-8")
            t1_summary = {
                "asked": "Implement turn 1",
                "did": "Built core logic",
                "result": "Passed unit tests",
                "left": "Turn 2 integration",
                "text": "Turn 1 summary text",
            }
            (t1_dir / "result.json").write_text(json.dumps({
                "status": "SUCCESS",
                "response": "Done turn 1\n## Summary for humans\n...",
                "summary": t1_summary,
            }), encoding="utf-8")

            t2_dir = r1_dir / "turns" / "002"
            t2_dir.mkdir(parents=True, exist_ok=True)
            (t2_dir / "brief.md").write_text("Turn 2 brief", encoding="utf-8")
            t2_summary = {
                "asked": "Implement turn 2",
                "did": "Connected components",
                "result": "All tests green",
                "left": "None",
                "text": "Turn 2 summary text",
            }
            (t2_dir / "result.json").write_text(json.dumps({
                "status": "SUCCESS",
                "response": "Done turn 2\n## Summary for humans\n...",
                "summary": t2_summary,
            }), encoding="utf-8")
            (r1_dir / "result.json").write_text(json.dumps({
                "status": "SUCCESS",
                "response": "Done turn 2\n## Summary for humans\n...",
                "summary": t2_summary,
            }), encoding="utf-8")

            # Run 2: 1 turn without summary
            r2_dir = runs_dir / "run-no-summary"
            r2_dir.mkdir(parents=True, exist_ok=True)
            r2_meta = {
                "run_id": "run-no-summary",
                "title": "Run No Summary",
                "turn_count": 1,
                "latest_status": "SUCCESS",
            }
            (r2_dir / "run.json").write_text(json.dumps(r2_meta), encoding="utf-8")
            r2_t1 = r2_dir / "turns" / "001"
            r2_t1.mkdir(parents=True, exist_ok=True)
            (r2_t1 / "brief.md").write_text("Turn 1 brief", encoding="utf-8")
            (r2_t1 / "result.json").write_text(json.dumps({
                "status": "SUCCESS",
                "response": "First line of reply\nSecond line details",
                "summary": None,
            }), encoding="utf-8")
            (r2_dir / "result.json").write_text(json.dumps({
                "status": "SUCCESS",
                "response": "First line of reply\nSecond line details",
                "summary": None,
            }), encoding="utf-8")

            # Parse runs
            run1 = parse_worker_run(r1_dir)
            self.assertIsNotNone(run1)
            self.assertEqual(len(run1["turns"]), 2)
            self.assertEqual(run1["turns"][0]["summary"], t1_summary)
            self.assertEqual(run1["turns"][1]["summary"], t2_summary)
            # Run summary exposes latest turn's summary
            self.assertEqual(run1["summary"], t2_summary)

            run2 = parse_worker_run(r2_dir)
            self.assertIsNotNone(run2)
            self.assertEqual(len(run2["turns"]), 1)
            self.assertIsNone(run2["turns"][0]["summary"])
            self.assertIsNone(run2["summary"])
            self.assertEqual(run2["reply_first_line"], "First line of reply")
            self.assertEqual(run2["turns"][0]["reply_first_line"], "First line of reply")

            # In history index
            hist = build_history(runs_dir=runs_dir, claude_projects_dir=tmp_dir / "claude")
            runs = hist["runs"]
            self.assertEqual(runs["run-with-summary"]["summary"], t2_summary)
            self.assertIsNone(runs["run-no-summary"]["summary"])

        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def test_supervisor_recaps_in_transcript_and_sidebar_metadata(self):
        tmp_dir = Path(tempfile.mkdtemp(prefix="test_rh_summary_transcript_"))
        try:
            claude_dir = tmp_dir / "claude"
            proj_dir = claude_dir / "my-project"
            proj_dir.mkdir(parents=True, exist_ok=True)
            tfile = proj_dir / "session-recap-1.jsonl"

            lines = [
                json.dumps({"type": "user", "timestamp": "2026-10-18T01:00:00Z", "cwd": str(tmp_dir), "message": {"content": "Start work on feature X"}}),
                json.dumps({
                    "type": "assistant",
                    "timestamp": "2026-10-18T01:05:00Z",
                    "message": {
                        "content": [
                            {"type": "text", "text": "I will inspect the workspace."},
                            {
                                "type": "tool_use",
                                "id": "tu_1",
                                "name": "mcp__ccd_turn__wrap_up",
                                "input": {
                                    "recap": "Inspected workspace and identified requirements.",
                                    "ask": "Should I proceed with implementation?",
                                },
                            },
                        ]
                    },
                }),
                json.dumps({"type": "user", "timestamp": "2026-10-18T01:10:00Z", "message": {"content": "Yes, proceed"}}),
                json.dumps({
                    "type": "assistant",
                    "timestamp": "2026-10-18T01:20:00Z",
                    "message": {
                        "content": [
                            {
                                "type": "tool_use",
                                "id": "tu_2",
                                "name": "mcp__ccd_turn__wrap_up",
                                "input": {
                                    "recap": "Implemented feature X and verified all tests pass.",
                                },
                            },
                        ]
                    },
                }),
            ]
            tfile.write_text("\n".join(lines) + "\n", encoding="utf-8")

            # 1. Transcript parser
            sdata = parse_claude_transcript(tfile)
            self.assertIsNotNone(sdata)

            # Latest recap exposed on session data
            self.assertEqual(sdata.get("summary"), "Implemented feature X and verified all tests pass.")
            self.assertEqual(sdata.get("recap"), "Implemented feature X and verified all tests pass.")

            # 2. Build history with a linked worker run
            create_finished_run(tmp_dir / "runs", "worker-1", parent_session_id="session-recap-1")
            hist = build_history(runs_dir=tmp_dir / "runs", claude_projects_dir=claude_dir)
            session = hist["sessions"]["session-recap-1"]
            self.assertEqual(session.get("summary"), "Implemented feature X and verified all tests pass.")
            self.assertEqual(session.get("recap"), "Implemented feature X and verified all tests pass.")
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
