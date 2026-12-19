import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
import sys
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import importlib.util
spec = importlib.util.spec_from_file_location("agy_task", SCRIPTS_DIR / "agy-task.py")
agy_task = importlib.util.module_from_spec(spec)
try:
    spec.loader.exec_module(agy_task)
except FileNotFoundError:
    agy_task = None


class TestStreamParserAndResult(unittest.TestCase):
    def setUp(self):
        if agy_task is None:
            self.fail("agy-task.py does not exist yet")
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_stream_"))
        self.events_path = self.temp_dir / "events.jsonl"
        self.run_dir = self.temp_dir / "run1"
        self.run_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_parse_timeout(self):
        self.assertEqual(agy_task.parse_timeout("30s"), 30.0)
        self.assertEqual(agy_task.parse_timeout("90m"), 5400.0)
        self.assertEqual(agy_task.parse_timeout("2h"), 7200.0)
        self.assertEqual(agy_task.parse_timeout("120"), 120.0)
        self.assertEqual(agy_task.parse_timeout(None), None)

    def test_stream_processor_normal_flow(self):
        # Synthetic NDJSON stream
        stream_lines = [
            json.dumps({"event": "init", "conversation_id": "conv-123", "init": {"model": "gemini-3.8-flash-medium"}}),
            json.dumps({"event": "step_update", "step_update": {"conversation_id": "conv-123", "step_index": 0, "state": "DONE", "step_type": "user_input"}}),
            json.dumps({"event": "step_update", "step_update": {"conversation_id": "conv-123", "step_index": 1, "state": "ACTIVE", "step_type": "tool", "tool_name": "write_to_file"}}),
            json.dumps({"event": "step_update", "step_update": {"conversation_id": "conv-123", "step_index": 1, "state": "DONE", "step_type": "tool", "tool_name": "write_to_file", "duration_seconds": 0.5}}),
            json.dumps({"event": "result", "result": {"conversation_id": "conv-123", "status": "SUCCESS", "response": "done", "duration_seconds": 3.0, "num_turns": 1, "usage": {"total_tokens": 100}}})
        ]

        processor = agy_task.StreamProcessor(
            task_id="test-task-1",
            run_dir=self.run_dir,
            events_path=self.events_path,
            title="Test Task Title",
            cwd=self.run_dir,
        )

        for line in stream_lines:
            processor.feed_line(line)
        result_data = processor.finalize(exit_code=0)

        # Check result.json
        self.assertEqual(result_data["status"], "SUCCESS")
        self.assertEqual(result_data["conversation_id"], "conv-123")
        self.assertEqual(result_data["exit_code"], 0)
        self.assertEqual(result_data["response"], "done")
        self.assertEqual(result_data["num_turns"], 1)

        result_file = self.run_dir / "result.json"
        self.assertTrue(result_file.exists())
        saved_result = json.loads(result_file.read_text(encoding="utf-8"))
        self.assertEqual(saved_result["conversation_id"], "conv-123")

        # Board events are no longer emitted
        self.assertFalse(self.events_path.exists())

    def test_cli_rejects_events_flag(self):
        import io
        from unittest.mock import patch
        from agy_task.cli import build_parser
        parser = build_parser()
        with patch("sys.stderr", new=io.StringIO()):
            with self.assertRaises(SystemExit):
                parser.parse_args(["spawn", "--id", "x", "--brief", "b", "--cwd", ".", "--why", "w", "--events", "e"])
            with self.assertRaises(SystemExit):
                parser.parse_args(["resume", "--id", "x", "--why", "w", "--events", "e"])

    def test_stream_processor_crash_or_timeout(self):
        processor = agy_task.StreamProcessor(
            task_id="test-task-crash",
            run_dir=self.run_dir,
            events_path=self.events_path,
        )
        processor.feed_line(json.dumps({"event": "init", "conversation_id": "conv-crash"}))
        # Simulated timeout before result event
        result_data = processor.finalize(exit_code=1, timed_out=True, error="Process timed out")

        self.assertEqual(result_data["status"], "TIMEOUT")
        self.assertTrue(result_data["timed_out"])
        self.assertEqual(result_data["exit_code"], 1)
        self.assertEqual(result_data["error"], "Process timed out")

        result_file = self.run_dir / "result.json"
        self.assertTrue(result_file.exists())


    def test_cmd_status_formatting(self):
        # Create dummy result.json
        res_payload = {
            "conversation_id": "cid-abc-123",
            "status": "SUCCESS",
            "exit_code": 0,
            "response": "Done",
            "duration": 4.2,
            "num_turns": 1,
        }
        (self.run_dir / "result.json").write_text(json.dumps(res_payload), encoding="utf-8")

        import io
        from unittest.mock import patch
        with patch("sys.stdout", new=io.StringIO()) as fake_out:
            class DummyArgs:
                id = None
                runs_dir = str(self.temp_dir)
            agy_task.cmd_status(DummyArgs())
            output = fake_out.getvalue()
            self.assertIn("[run1] status: SUCCESS", output)
            self.assertIn("cid-abc-123", output)


if __name__ == "__main__":
    unittest.main()

