import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

os.environ["CODING_COMPASS_TEST"] = "1"  # never touch the real aswap login
import run_history



class TestInteractiveAndUnlinkedRuns(unittest.TestCase):
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_ticket8_"))
        self.runs_dir = self.temp_dir / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.workspace = self.temp_dir / "workspace"
        self.workspace.mkdir(parents=True, exist_ok=True)
        self.claude_projects_dir = self.temp_dir / "claude_projects"
        self.claude_projects_dir.mkdir(parents=True, exist_ok=True)

        self.orig_env = os.environ.copy()
        os.environ.pop("CLAUDE_CODE_SESSION_ID", None)
        os.environ.pop("AGY_TASK_RUN_ID", None)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.orig_env)
        shutil.rmtree(self.temp_dir, ignore_errors=True)


    def test_interactive_run_indexing(self):
        """Interactive run appears in index as a thread with status, raw_log, brief, and no tool steps."""
        run_folder = self.runs_dir / "interactive-thread"
        run_folder.mkdir()
        log_file = self.workspace / "session.log"
        log_file.write_text("PTY log content\n", encoding="utf-8")

        run_json = {
            "run_id": "interactive-thread",
            "title": "Interactive Debug Session",
            "kind": "interactive",
            "backend": "agy-pty",
            "model": "gemini-3.8-flash-medium",
            "effort": "medium",
            "cwd": str(self.workspace),
            "project": str(self.workspace),
            "created_at": "2026-10-17T02:00:00Z",
            "updated_at": "2026-10-17T02:10:00Z",
            "turn_count": 1,
            "latest_status": "SUCCESS",
            "parent_session_id": None,
            "parent_run_id": None,
            "raw_log": str(log_file),
        }
        (run_folder / "run.json").write_text(json.dumps(run_json), encoding="utf-8")

        turn1 = run_folder / "turns" / "001"
        turn1.mkdir(parents=True)
        (turn1 / "brief.md").write_text("Fix crashing test interactively", encoding="utf-8")
        (turn1 / "result.json").write_text(json.dumps({
            "status": "SUCCESS",
            "exit_code": 0,
            "duration": 5.2,
            "raw_log": str(log_file),
        }), encoding="utf-8")

        parsed = run_history.parse_worker_run(run_folder)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["run_id"], "interactive-thread")
        self.assertEqual(parsed["kind"], "interactive")
        self.assertEqual(parsed["backend"], "agy-pty")
        self.assertEqual(parsed["raw_log"], str(log_file))
        self.assertEqual(len(parsed["turns"]), 1)
        self.assertEqual(parsed["turns"][0]["brief"]["text"], "Fix crashing test interactively")
        self.assertEqual(parsed["turns"][0]["reply"]["status"], "SUCCESS")
        self.assertEqual(parsed["turns"][0]["reply"]["tool_steps"], [])
        self.assertEqual(parsed["turns"][0]["reply"]["raw_log"], str(log_file))

    def test_unlinked_fallback_inferred_from_transcript(self):
        """A run without parent_session_id is linked to the session whose transcript contains its start command."""
        # 1. Create transcript with tool_use calling agy-task.py spawn --id worker-inferred
        proj_dir = self.claude_projects_dir / "my-project"
        proj_dir.mkdir(parents=True, exist_ok=True)
        transcript = proj_dir / "session-alpha-123.jsonl"
        lines = [
            json.dumps({"type": "user", "message": {"content": "Please start the worker"}}),
            json.dumps({
                "type": "assistant",
                "message": {
                    "content": [
                        {
                            "type": "tool_use",
                            "name": "Bash",
                            "input": {
                                "command": "python skills/coding-compass/scripts/agy-task.py spawn --id worker-inferred --brief brief.md --cwd ."
                            }
                        }
                    ]
                }
            })
        ]
        transcript.write_text("\n".join(lines) + "\n", encoding="utf-8")

        # 2. Create worker run without parent_session_id
        run_folder = self.runs_dir / "worker-inferred"
        run_folder.mkdir()
        run_json = {
            "run_id": "worker-inferred",
            "title": "Inferred Worker",
            "kind": "worker",
            "latest_status": "SUCCESS",
            "parent_session_id": None,
            "parent_run_id": None,
        }
        (run_folder / "run.json").write_text(json.dumps(run_json), encoding="utf-8")
        turn1 = run_folder / "turns" / "001"
        turn1.mkdir(parents=True)
        (turn1 / "brief.md").write_text("Do work", encoding="utf-8")
        (turn1 / "result.json").write_text(json.dumps({"status": "SUCCESS", "exit_code": 0}), encoding="utf-8")

        # Build history
        model = run_history.build_history(runs_dir=self.runs_dir, claude_projects_dir=self.claude_projects_dir)
        sessions = model["sessions"]

        # Assert worker-inferred is linked to session-alpha-123 and marked inferred
        self.assertIn("session-alpha-123", sessions)
        s_data = sessions["session-alpha-123"]
        self.assertIn("worker-inferred", s_data["run_ids"])

        self.assertTrue(model["runs"]["worker-inferred"].get("link_inferred"))

    def test_unmatched_run_stays_in_unlinked(self):
        """A run without parent_session_id and with no matching transcript stays in Unlinked."""
        run_folder = self.runs_dir / "orphan-run"
        run_folder.mkdir()
        run_json = {
            "run_id": "orphan-run",
            "title": "Orphan Worker",
            "kind": "worker",
            "latest_status": "SUCCESS",
            "parent_session_id": None,
            "parent_run_id": None,
        }
        (run_folder / "run.json").write_text(json.dumps(run_json), encoding="utf-8")
        turn1 = run_folder / "turns" / "001"
        turn1.mkdir(parents=True)
        (turn1 / "brief.md").write_text("Lonely work", encoding="utf-8")
        (turn1 / "result.json").write_text(json.dumps({"status": "SUCCESS", "exit_code": 0}), encoding="utf-8")

        model = run_history.build_history(runs_dir=self.runs_dir, claude_projects_dir=self.claude_projects_dir)
        sessions = model["sessions"]
        self.assertIn("unlinked", sessions)
        self.assertIn("orphan-run", sessions["unlinked"]["run_ids"])


if __name__ == "__main__":
    unittest.main()
