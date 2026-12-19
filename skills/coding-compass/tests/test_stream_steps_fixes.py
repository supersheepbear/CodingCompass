"""Tests covering review findings and edge-case fixes for stream_steps."""

import json
from pathlib import Path
import sys
import tempfile
import unittest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from run_history.stream_steps import commands_and_errors, parse_steps


class TestStreamStepsFixes(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.temp_dir = Path(self.td.name)

    def tearDown(self):
        self.td.cleanup()

    def test_parse_stream_handles_null_events_gracefully(self):
        """Review finding: null or non-dict line in stream raises AttributeError."""
        stream_file = self.temp_dir / "null_stream.ndjson"
        content = "null\n123\n\"string\"\n{}\n"
        stream_file.write_text(content, encoding="utf-8")

        for tool in ("agy", "codex", "pi"):
            steps = parse_steps(stream_file, tool)
            self.assertEqual(steps, [])
            cmds, errs = commands_and_errors(stream_file, tool)
            self.assertEqual(cmds, [])
            self.assertEqual(errs, [])

    def test_parse_agy_stream_captures_error_steps_and_commands(self):
        """Review finding: agy failed tool calls (state=='ERROR') excluded from commands and errors."""
        stream_file = self.temp_dir / "agy_error.ndjson"
        events = [
            {"event": "step_update", "step_update": {
                "step_index": 1, "step_type": "tool", "tool_name": "run_command", "state": "ERROR",
                "tool_info": {
                    "parameters": {"CommandLine": "python bad_script.py"},
                    "error": {"message": "Traceback: FileNotFoundError: bad_script.py"},
                    "output": "bad_script.py: command failed",
                },
            }},
        ]
        stream_file.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")

        steps = parse_steps(stream_file, "agy")
        self.assertEqual(len(steps), 1)
        self.assertEqual(steps[0]["state"], "ERROR")
        self.assertEqual(steps[0]["error"], "Traceback: FileNotFoundError: bad_script.py")

        cmds, errs = commands_and_errors(stream_file, "agy")
        self.assertEqual(len(cmds), 1)
        self.assertIn("python bad_script.py", cmds[0])
        self.assertEqual(len(errs), 1)
        self.assertIn("FileNotFoundError", errs[0])

    def test_parse_codex_stream_ignores_cli_warning_error_banners(self):
        """Review finding: CLI startup warning banners (type=='error') treated as failed tool steps."""
        stream_file = self.temp_dir / "codex_banner.ndjson"
        events = [
            {"type": "item.completed", "item": {
                "id": "item_0", "type": "error",
                "message": "`--dangerously-bypass-hook-trust` is enabled. Enabled hooks may run without review.",
            }},
            {"type": "item.completed", "item": {
                "id": "item_1", "type": "command_execution",
                "command": "git status", "aggregated_output": "clean", "exit_code": 0, "status": "completed",
            }},
        ]
        stream_file.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")

        steps = parse_steps(stream_file, "codex")
        self.assertEqual(len(steps), 1)
        self.assertEqual(steps[0]["tool_name"], "command_execution")
        self.assertEqual(steps[0]["args"], "git status")

        cmds, errs = commands_and_errors(stream_file, "codex")
        self.assertEqual(len(cmds), 1)
        self.assertEqual(errs, [])

    def test_parse_codex_stream_mcp_and_file_change(self):
        """Review finding: Codex mcp_tool_call and file_change items missing."""
        stream_file = self.temp_dir / "codex_mcp.ndjson"
        events = [
            {"type": "item.completed", "item": {
                "id": "item_mcp", "type": "mcp_tool_call", "tool_name": "search_docs",
                "arguments": {"query": "auth flow"}, "status": "failed",
                "error": "connection refused",
            }},
            {"type": "item.completed", "item": {
                "id": "item_file", "type": "file_change", "path": "src/app.py",
                "status": "completed",
            }},
        ]
        stream_file.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")

        steps = parse_steps(stream_file, "codex")
        self.assertEqual(len(steps), 2)
        self.assertIn(steps[0]["tool_name"], ("search_docs", "mcp_tool_call"))
        self.assertIn("auth flow", steps[0]["args"])
        self.assertEqual(steps[0]["state"], "FAILED")
        self.assertEqual(steps[0]["error"], "connection refused")

        self.assertEqual(steps[1]["tool_name"], "file_change")
        self.assertEqual(steps[1]["args"], "src/app.py")
        self.assertEqual(steps[1]["state"], "DONE")

        cmds, errs = commands_and_errors(stream_file, "codex")
        self.assertIn("connection refused", errs)

    def test_parse_codex_stream_duration_from_timestamps_or_none(self):
        """Review finding: Codex events without duration should compute from timestamps or remain None."""
        stream_file = self.temp_dir / "codex_dur.ndjson"
        events = [
            {"type": "item.started", "timestamp": "2026-10-18T12:00:00Z", "item": {
                "id": "item_1", "type": "command_execution", "command": "sleep 5", "status": "in_progress",
            }},
            {"type": "item.completed", "timestamp": "2026-10-18T12:00:05Z", "item": {
                "id": "item_1", "type": "command_execution", "command": "sleep 5", "exit_code": 0, "status": "completed",
            }},
            {"type": "item.completed", "item": {
                "id": "item_2", "type": "command_execution", "command": "pwd", "exit_code": 0, "status": "completed",
            }},
        ]
        stream_file.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")

        steps = parse_steps(stream_file, "codex")
        self.assertEqual(len(steps), 2)
        self.assertAlmostEqual(steps[0]["duration"], 5.0)
        self.assertIsNone(steps[1]["duration"])

    def test_parse_codex_stream_in_progress_web_search_active(self):
        """Review finding: in-progress item.started for web_search was wrongly marked DONE."""
        stream_file = self.temp_dir / "codex_search.ndjson"
        events = [
            {"type": "item.started", "item": {
                "id": "item_s1", "type": "web_search", "query": "python unittest",
            }},
        ]
        stream_file.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")

        steps = parse_steps(stream_file, "codex")
        self.assertEqual(len(steps), 1)
        self.assertEqual(steps[0]["tool_name"], "web_search")
        self.assertEqual(steps[0]["args"], "python unittest")
        self.assertEqual(steps[0]["state"], "ACTIVE")


if __name__ == "__main__":
    unittest.main()
