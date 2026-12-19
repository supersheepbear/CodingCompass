import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path

# Add scripts dir to sys.path
SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
import sys
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import run_history


class TestRunHistoryIndex(unittest.TestCase):
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_rh_"))
        self.runs_dir = self.temp_dir / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.claude_dir = self.temp_dir / "claude_projects"
        self.claude_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_worker_run_parsing_and_folded_tool_steps(self):
        # Create a worker run per #2 contract
        run_id = "worker-run-1"
        run_folder = self.runs_dir / run_id
        run_folder.mkdir()

        run_json = {
            "run_id": run_id,
            "title": "Fix navbar alignment",
            "kind": "worker",
            "backend": "agy",
            "model": "gemini-3.8-flash-medium",
            "effort": "medium",
            "cwd": str(self.temp_dir / "workspace"),
            "project": "C:/Projects/WebApp",
            "branch": "task/fix-navbar",
            "created_at": "2026-10-17T01:00:00Z",
            "updated_at": "2026-10-17T01:05:00Z",
            "turn_count": 1,
            "latest_status": "SUCCESS",
            "conversation_id": "conv-101",
            "parent_session_id": None,
            "parent_run_id": None,
            "parent_transcript_hint": None,
        }
        (run_folder / "run.json").write_text(json.dumps(run_json), encoding="utf-8")

        turn1_dir = run_folder / "turns" / "001"
        turn1_dir.mkdir(parents=True)
        (turn1_dir / "brief.md").write_text("Please fix CSS margin in navbar.", encoding="utf-8")

        stream_lines = [
            json.dumps({"event": "init", "conversation_id": "conv-101"}),
            json.dumps({
                "event": "step_update",
                "step_update": {
                    "step_index": 1,
                    "step_type": "tool",
                    "tool_name": "view_file",
                    "state": "ACTIVE",
                    "tool_info": {"parameters": {"TargetFile": "src/nav.css"}}
                }
            }),
            json.dumps({
                "event": "step_update",
                "step_update": {
                    "step_index": 1,
                    "step_type": "tool",
                    "tool_name": "view_file",
                    "state": "DONE",
                    "duration_seconds": 0.35
                }
            }),
            json.dumps({
                "event": "step_update",
                "step_update": {
                    "step_index": 2,
                    "step_type": "tool",
                    "tool_name": "replace_file_content",
                    "state": "ACTIVE",
                    "tool_info": {"parameters": {"TargetFile": "src/nav.css"}}
                }
            }),
            json.dumps({
                "event": "step_update",
                "step_update": {
                    "step_index": 2,
                    "step_type": "tool",
                    "tool_name": "replace_file_content",
                    "state": "DONE",
                    "duration_seconds": 0.8
                }
            }),
            json.dumps({
                "event": "result",
                "result": {
                    "conversation_id": "conv-101",
                    "status": "SUCCESS",
                    "response": "Navbar margin updated successfully.",
                    "duration_seconds": 5.2,
                    "num_turns": 1,
                    "usage": {"total_tokens": 1500}
                }
            })
        ]
        (turn1_dir / "stream.ndjson").write_text("\n".join(stream_lines), encoding="utf-8")
        (turn1_dir / "result.json").write_text(json.dumps({
            "status": "SUCCESS",
            "response": "Navbar margin updated successfully.",
            "duration_seconds": 5.2,
            "usage": {"total_tokens": 1500}
        }), encoding="utf-8")

        model = run_history.build_history(self.runs_dir, self.claude_dir)
        self.assertIn("runs", model)
        self.assertIn(run_id, model["runs"])

        thread = run_history.parse_worker_run(run_folder)
        self.assertEqual(thread["run_id"], run_id)
        self.assertEqual(thread["title"], "Fix navbar alignment")
        self.assertEqual(thread["model"], "gemini-3.8-flash-medium")
        self.assertEqual(thread["effort"], "medium")
        self.assertEqual(thread["latest_status"], "SUCCESS")
        self.assertEqual(len(thread["turns"]), 1)

        t1 = thread["turns"][0]
        self.assertEqual(t1["turn_num"], 1)
        self.assertEqual(t1["brief"]["text"], "Please fix CSS margin in navbar.")
        self.assertEqual(t1["reply"]["text"], "Navbar margin updated successfully.")
        self.assertEqual(t1["reply"]["status"], "SUCCESS")
        self.assertEqual(t1["reply"]["duration"], 5.2)
        self.assertEqual(t1["reply"]["usage"]["total_tokens"], 1500)

        # Tool steps folded inside reply
        tool_steps = t1["reply"]["tool_steps"]
        self.assertEqual(len(tool_steps), 2)
        self.assertEqual(tool_steps[0]["tool_name"], "view_file")
        self.assertEqual(tool_steps[0]["args"], "src/nav.css")
        self.assertEqual(tool_steps[0]["state"], "DONE")
        self.assertIsNone(tool_steps[0]["error"])
        self.assertEqual(tool_steps[0]["duration"], 0.35)

        self.assertEqual(tool_steps[1]["tool_name"], "replace_file_content")
        self.assertEqual(tool_steps[1]["args"], "src/nav.css")
        self.assertEqual(tool_steps[1]["state"], "DONE")
        self.assertEqual(tool_steps[1]["duration"], 0.8)

    def test_resumed_worker_run_extra_turns(self):
        # Create a worker run with turn 001 and turn 002
        run_id = "worker-resumed"
        run_folder = self.runs_dir / run_id
        run_folder.mkdir()

        run_json = {
            "run_id": run_id,
            "title": "Build feature X",
            "kind": "worker",
            "backend": "agy",
            "model": "gemini-3.8-flash-medium",
            "turn_count": 2,
            "latest_status": "SUCCESS",
            "created_at": "2026-10-17T02:00:00Z",
            "updated_at": "2026-10-17T02:15:00Z",
        }
        (run_folder / "run.json").write_text(json.dumps(run_json), encoding="utf-8")

        # Turn 1
        t1_dir = run_folder / "turns" / "001"
        t1_dir.mkdir(parents=True)
        (t1_dir / "brief.md").write_text("Turn 1: Scaffold module", encoding="utf-8")
        (t1_dir / "result.json").write_text(json.dumps({
            "status": "SUCCESS",
            "response": "Module scaffolded.",
            "duration_seconds": 10.0
        }), encoding="utf-8")

        # Turn 2 (resumed)
        t2_dir = run_folder / "turns" / "002"
        t2_dir.mkdir(parents=True)
        (t2_dir / "brief.md").write_text("Turn 2: Add validation logic", encoding="utf-8")
        (t2_dir / "result.json").write_text(json.dumps({
            "status": "SUCCESS",
            "response": "Validation logic added.",
            "duration_seconds": 8.5
        }), encoding="utf-8")

        model = run_history.build_history(self.runs_dir, self.claude_dir)
        thread = run_history.parse_worker_run(run_folder)
        self.assertEqual(thread["turn_count"], 2)
        self.assertEqual(len(thread["turns"]), 2)

        self.assertEqual(thread["turns"][0]["turn_num"], 1)
        self.assertEqual(thread["turns"][0]["brief"]["text"], "Turn 1: Scaffold module")
        self.assertEqual(thread["turns"][0]["reply"]["text"], "Module scaffolded.")
        self.assertEqual(thread["turns"][0]["reply"]["duration"], 10.0)

        self.assertEqual(thread["turns"][1]["turn_num"], 2)
        self.assertEqual(thread["turns"][1]["brief"]["text"], "Turn 2: Add validation logic")
        self.assertEqual(thread["turns"][1]["reply"]["text"], "Validation logic added.")
        self.assertEqual(thread["turns"][1]["reply"]["duration"], 8.5)

    def test_legacy_run_folder(self):
        # Create a legacy run folder without run.json or turns/
        run_id = "legacy-run-99"
        run_folder = self.runs_dir / run_id
        run_folder.mkdir()

        (run_folder / "brief.txt").write_text("Legacy brief instruction", encoding="utf-8")
        (run_folder / "result.json").write_text(json.dumps({
            "status": "SUCCESS",
            "response": "Legacy task completed.",
            "duration_seconds": 3.7
        }), encoding="utf-8")

        stream_lines = [
            json.dumps({"event": "step_update", "step_update": {
                "step_index": 0, "step_type": "tool", "tool_name": "run_command", "state": "DONE",
                "tool_info": {"parameters": {"CommandLine": "dir"}}
            }})
        ]
        (run_folder / "stream.ndjson").write_text("\n".join(stream_lines), encoding="utf-8")

        model = run_history.build_history(self.runs_dir, self.claude_dir)
        thread = run_history.parse_worker_run(run_folder)

        self.assertEqual(thread["run_id"], run_id)
        self.assertEqual(thread["latest_status"], "SUCCESS")
        self.assertIsNone(thread["model"])  # missing metadata is not fabricated from current defaults
        self.assertEqual(thread["turn_count"], 1)
        self.assertEqual(len(thread["turns"]), 1)

        t1 = thread["turns"][0]
        self.assertEqual(t1["brief"]["text"], "Legacy brief instruction")
        self.assertEqual(t1["reply"]["text"], "Legacy task completed.")
        self.assertEqual(t1["reply"]["status"], "SUCCESS")
        self.assertEqual(t1["reply"]["duration"], 3.7)
        self.assertEqual(len(t1["reply"]["tool_steps"]), 1)
        self.assertEqual(t1["reply"]["tool_steps"][0]["tool_name"], "run_command")
        self.assertEqual(t1["reply"]["tool_steps"][0]["args"], "dir")


if __name__ == "__main__":
    unittest.main()
