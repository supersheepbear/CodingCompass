import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import os
from unittest import mock

from run_history.timing import derive_turn_status, derive_run_status
from run_history.runs import parse_worker_run
from run_history.index import build_history


class TestRunApprovalIndex(unittest.TestCase):
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_approval_"))
        self.runs_dir = self.temp_dir / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.claude_dir = self.temp_dir / "claude"
        self.claude_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_run_with_approval_request_file(self):
        run_id = "run-needs-approval"
        run_folder = self.runs_dir / run_id
        run_folder.mkdir()

        (run_folder / "run.json").write_text(json.dumps({
            "run_id": run_id,
            "title": "Run awaiting approval",
            "latest_status": "NEEDS_APPROVAL",
            "turn_count": 1,
        }), encoding="utf-8")

        approval_payload = {
            "type": "path_out_of_bounds",
            "tool": "write_to_file",
            "target": "C:/path/file.txt",
            "timestamp": "2026-10-18T12:00:00Z",
        }
        (run_folder / "approval_request.json").write_text(
            json.dumps(approval_payload), encoding="utf-8"
        )

        turn_dir = run_folder / "turns" / "001"
        turn_dir.mkdir(parents=True)
        (turn_dir / "brief.md").write_text("Write file outside workspace", encoding="utf-8")
        (turn_dir / "result.json").write_text(json.dumps({
            "status": "NEEDS_APPROVAL",
            "exit_code": 0,
            "response": "Waiting for approval to write outside workspace",
        }), encoding="utf-8")

        # Test timing functions directly: legacy NEEDS_APPROVAL maps to blocked
        self.assertEqual(derive_turn_status(turn_dir, run_folder=run_folder), "blocked")
        self.assertEqual(derive_run_status(run_folder), "blocked")

        # Test worker run parsing
        run_data = parse_worker_run(run_folder)
        self.assertIsNotNone(run_data)
        self.assertEqual(run_data["status"], "blocked")
        self.assertEqual(run_data["turns"][0]["status"], "blocked")
        self.assertEqual(run_data["approval_request"], approval_payload)

        # Test index builder model
        model = build_history(self.runs_dir, self.claude_dir)
        self.assertIn(run_id, model["runs"])
        indexed_run = model["runs"][run_id]
        self.assertEqual(indexed_run["status"], "blocked")
        self.assertEqual(indexed_run["approval_request"], approval_payload)

    def test_run_with_needs_approval_without_file(self):
        run_id = "run-no-approval-file"
        run_folder = self.runs_dir / run_id
        run_folder.mkdir()

        (run_folder / "run.json").write_text(json.dumps({
            "run_id": run_id,
            "title": "Run without approval file",
            "latest_status": "NEEDS_APPROVAL",
            "turn_count": 1,
        }), encoding="utf-8")

        turn_dir = run_folder / "turns" / "001"
        turn_dir.mkdir(parents=True)
        (turn_dir / "brief.md").write_text("Task in progress", encoding="utf-8")
        (turn_dir / "result.json").write_text(json.dumps({
            "status": "NEEDS_APPROVAL",
            "exit_code": 0,
        }), encoding="utf-8")

        # Test status maps to blocked, and approval_request is None
        self.assertEqual(derive_turn_status(turn_dir, run_folder=run_folder), "blocked")
        self.assertEqual(derive_run_status(run_folder), "blocked")

        run_data = parse_worker_run(run_folder)
        self.assertIsNotNone(run_data)
        self.assertEqual(run_data["status"], "blocked")
        self.assertIsNone(run_data.get("approval_request"))

        model = build_history(self.runs_dir, self.claude_dir)
        self.assertEqual(model["runs"][run_id]["status"], "blocked")
        self.assertIsNone(model["runs"][run_id].get("approval_request"))


if __name__ == "__main__":
    unittest.main()

