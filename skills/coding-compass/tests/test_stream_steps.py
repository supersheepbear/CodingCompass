"""Tests for stream_steps: parsing codex, pi, and agy streams into normalized steps."""

from helpers import slow

import json
from pathlib import Path
import sys
import tempfile
import unittest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from run_history.stream_steps import commands_and_errors, infer_tool_from_stream, parse_steps


class TestStreamSteps(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.temp_dir = Path(self.td.name)

    def tearDown(self):
        self.td.cleanup()

    def test_parse_steps_agy_unchanged(self):
        stream_file = self.temp_dir / "stream.ndjson"
        events = [
            {"event": "init", "conversation_id": "conv-1"},
            {"event": "step_update", "step_update": {"step_index": 0, "step_type": "user_input", "state": "DONE"}},
            {"event": "step_update", "step_update": {"step_index": 1, "step_type": "tool", "tool_name": "run_command", "state": "ACTIVE", "tool_info": {"parameters": {"CommandLine": "git status"}}}},
            {"event": "step_update", "step_update": {"step_index": 1, "step_type": "tool", "tool_name": "run_command", "state": "DONE", "duration_seconds": 1.2, "tool_info": {"parameters": {"CommandLine": "git status"}, "output": "clean"}}},
            {"event": "step_update", "step_update": {"step_index": 2, "step_type": "tool", "tool_name": "run_command", "state": "ERROR", "duration_seconds": 0.5, "tool_info": {"parameters": {"CommandLine": "false"}, "error": {"message": "exit 1"}}}},
        ]
        stream_file.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")

        steps = parse_steps(stream_file, "agy")
        self.assertEqual(len(steps), 2)
        self.assertEqual(steps[0]["tool_name"], "run_command")
        self.assertEqual(steps[0]["args"], "git status")
        self.assertEqual(steps[0]["state"], "DONE")
        self.assertAlmostEqual(steps[0]["duration"], 1.2)
        self.assertIsNone(steps[0]["error"])

        self.assertEqual(steps[1]["tool_name"], "run_command")
        self.assertEqual(steps[1]["args"], "false")
        self.assertEqual(steps[1]["state"], "ERROR")
        self.assertAlmostEqual(steps[1]["duration"], 0.5)
        self.assertEqual(steps[1]["error"], "exit 1")

    def test_parse_steps_codex(self):
        stream_file = self.temp_dir / "stream.ndjson"
        events = [
            {"type": "thread.started", "thread_id": "01a1508f"},
            {"type": "turn.started"},
            {"type": "item.completed", "item": {"id": "item_0", "type": "agent_message", "text": "Starting"}},
            {
                "type": "item.started",
                "item": {
                    "id": "item_1",
                    "type": "command_execution",
                    "command": "powershell -Command Get-Location",
                    "aggregated_output": "",
                    "exit_code": None,
                    "status": "in_progress",
                },
            },
            {
                "type": "item.completed",
                "item": {
                    "id": "item_1",
                    "type": "command_execution",
                    "command": "powershell -Command Get-Location",
                    "aggregated_output": "C:\\repo\r\n",
                    "exit_code": 0,
                    "status": "completed",
                    "duration": 0.8,
                },
            },
            {
                "type": "item.started",
                "item": {
                    "id": "item_2",
                    "type": "command_execution",
                    "command": "powershell -Command fail-cmd",
                    "aggregated_output": "",
                    "exit_code": None,
                    "status": "in_progress",
                },
            },
            {
                "type": "item.completed",
                "item": {
                    "id": "item_2",
                    "type": "command_execution",
                    "command": "powershell -Command fail-cmd",
                    "aggregated_output": "CommandNotFoundException: fail-cmd is not recognized",
                    "exit_code": 1,
                    "status": "failed",
                    "duration": 1.5,
                },
            },
        ]
        stream_file.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")

        steps = parse_steps(stream_file, "codex")
        self.assertEqual(len(steps), 2)

        # Successful step
        self.assertEqual(steps[0]["tool_name"], "command_execution")
        self.assertEqual(steps[0]["args"], "powershell -Command Get-Location")
        self.assertEqual(steps[0]["state"], "DONE")
        self.assertAlmostEqual(steps[0]["duration"], 0.8)
        self.assertIsNone(steps[0]["error"])

        # Failed step
        self.assertEqual(steps[1]["tool_name"], "command_execution")
        self.assertEqual(steps[1]["args"], "powershell -Command fail-cmd")
        self.assertIn(steps[1]["state"], ("FAILED", "ERROR"))
        self.assertAlmostEqual(steps[1]["duration"], 1.5)
        self.assertIn("fail-cmd is not recognized", steps[1]["error"])

    def test_parse_steps_pi(self):
        stream_file = self.temp_dir / "stream.ndjson"
        events = [
            {"type": "session", "id": "pi-sess-1"},
            {"type": "agent_start"},
            {"type": "turn_start"},
            {
                "type": "tool_execution_start",
                "toolCallId": "call_1",
                "toolName": "bash",
                "args": {"command": "ls -la"},
            },
            {
                "type": "tool_execution_end",
                "toolCallId": "call_1",
                "toolName": "bash",
                "result": {
                    "structuredContent": {"output": "total 0\n", "exit_code": 0},
                },
                "isError": False,
                "durationMs": 450,
            },
            {
                "type": "tool_execution_start",
                "toolCallId": "call_2",
                "toolName": "bash",
                "args": {"command": "cat nonexistent.txt"},
            },
            {
                "type": "tool_execution_end",
                "toolCallId": "call_2",
                "toolName": "bash",
                "result": {
                    "structuredContent": {"output": "No such file or directory", "exit_code": 1},
                },
                "isError": True,
                "durationMs": 620,
            },
        ]
        stream_file.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")

        steps = parse_steps(stream_file, "pi")
        self.assertEqual(len(steps), 2)

        # Successful step
        self.assertEqual(steps[0]["tool_name"], "bash")
        self.assertEqual(steps[0]["args"], "ls -la")
        self.assertEqual(steps[0]["state"], "DONE")
        self.assertAlmostEqual(steps[0]["duration"], 0.45)
        self.assertIsNone(steps[0]["error"])

        # Failed step
        self.assertEqual(steps[1]["tool_name"], "bash")
        self.assertEqual(steps[1]["args"], "cat nonexistent.txt")
        self.assertIn(steps[1]["state"], ("FAILED", "ERROR"))
        self.assertAlmostEqual(steps[1]["duration"], 0.62)
        self.assertIn("No such file or directory", steps[1]["error"])

    def test_infer_tool_from_stream(self):
        # Codex stream
        codex_file = self.temp_dir / "codex_stream.ndjson"
        codex_file.write_text(json.dumps({"type": "thread.started", "thread_id": "abc"}) + "\n" +
                              json.dumps({"type": "item.completed", "item": {"id": "1", "type": "command_execution", "command": "ls"}}) + "\n",
                              encoding="utf-8")
        self.assertEqual(infer_tool_from_stream(codex_file), "codex")

        # Pi stream
        pi_file = self.temp_dir / "pi_stream.ndjson"
        pi_file.write_text(json.dumps({"type": "session", "id": "p1"}) + "\n" +
                           json.dumps({"type": "tool_execution_start", "toolCallId": "c1", "toolName": "bash", "args": {"command": "ls"}}) + "\n",
                           encoding="utf-8")
        self.assertEqual(infer_tool_from_stream(pi_file), "pi")

        # Agy stream
        agy_file = self.temp_dir / "agy_stream.ndjson"
        agy_file.write_text(json.dumps({"event": "init"}) + "\n" +
                            json.dumps({"event": "step_update", "step_update": {"step_index": 1, "step_type": "tool"}}) + "\n",
                            encoding="utf-8")
        self.assertEqual(infer_tool_from_stream(agy_file), "agy")

        # Auto-infer when tool is omitted in parse_steps
        steps = parse_steps(codex_file)
        self.assertEqual(len(steps), 1)
        self.assertEqual(steps[0]["args"], "ls")

    def test_commands_and_errors_codex_repeat(self):
        stream_file = self.temp_dir / "codex_repeat.ndjson"
        events = []
        for i in range(3):
            events.append({
                "type": "item.completed",
                "item": {
                    "id": f"item_{i}",
                    "type": "command_execution",
                    "command": "git   status  ",
                    "aggregated_output": "nothing to commit\n",
                    "exit_code": 0,
                    "status": "completed",
                },
            })
        # Plus an error item
        events.append({
            "type": "item.completed",
            "item": {
                "id": "item_err",
                "type": "command_execution",
                "command": "bad_cmd",
                "aggregated_output": "Command not found: bad_cmd",
                "exit_code": 1,
                "status": "failed",
            },
        })
        stream_file.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")

        cmds, errs = commands_and_errors(stream_file, "codex")
        self.assertEqual(len(cmds), 4)
        # Repeated commands should normalize whitespace and output
        self.assertEqual(cmds[0], cmds[1])
        self.assertEqual(cmds[1], cmds[2])
        self.assertTrue(cmds[0].startswith("git status || "))
        self.assertIn("Command not found: bad_cmd", errs[0])

    def test_commands_and_errors_pi_repeat(self):
        stream_file = self.temp_dir / "pi_repeat.ndjson"
        events = []
        for i in range(3):
            events.append({
                "type": "tool_execution_start",
                "toolCallId": f"call_{i}",
                "toolName": "bash",
                "args": {"command": "git\nstatus"},
            })
            events.append({
                "type": "tool_execution_end",
                "toolCallId": f"call_{i}",
                "toolName": "bash",
                "result": {"structuredContent": {"output": "working tree clean\n", "exit_code": 0}},
                "isError": False,
            })
        # Plus an error
        events.append({
            "type": "tool_execution_start",
            "toolCallId": "call_err",
            "toolName": "bash",
            "args": {"command": "git checkout bad"},
        })
        events.append({
            "type": "tool_execution_end",
            "toolCallId": "call_err",
            "toolName": "bash",
            "result": {"structuredContent": {"output": "error: pathspec not found", "exit_code": 1}},
            "isError": True,
        })
        stream_file.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")

        cmds, errs = commands_and_errors(stream_file, "pi")
        self.assertEqual(len(cmds), 4)
        self.assertEqual(cmds[0], cmds[1])
        self.assertEqual(cmds[1], cmds[2])
        self.assertTrue(cmds[0].startswith("git status || "))
        self.assertIn("error: pathspec not found", errs[0])

    @slow
    def test_parse_worker_run_infers_tool_when_missing_from_run_json(self):
        from run_history.runs import parse_worker_run
        # Codex run without backend/agent in run.json
        run_folder = self.temp_dir / "codex_old_run"
        t1 = run_folder / "turns" / "001"
        t1.mkdir(parents=True, exist_ok=True)
        (run_folder / "run.json").write_text(json.dumps({"run_id": "codex_old_run", "title": "Old Codex Run"}), encoding="utf-8")
        codex_events = [
            {"type": "thread.started", "thread_id": "abc"},
            {"type": "item.completed", "item": {"id": "1", "type": "command_execution", "command": "git log", "status": "completed", "exit_code": 0}},
        ]
        (t1 / "stream.ndjson").write_text("\n".join(json.dumps(e) for e in codex_events) + "\n", encoding="utf-8")

        res = parse_worker_run(run_folder)
        self.assertIsNotNone(res)
        self.assertEqual(res.get("tool"), "codex")
        self.assertEqual(res.get("backend"), "codex")
        steps = res["turns"][0]["reply"]["tool_steps"]
        self.assertEqual(len(steps), 1)
        self.assertEqual(steps[0]["args"], "git log")

        # Pi run without backend/agent in run.json
        pi_folder = self.temp_dir / "pi_old_run"
        pi_t1 = pi_folder / "turns" / "001"
        pi_t1.mkdir(parents=True, exist_ok=True)
        (pi_folder / "run.json").write_text(json.dumps({"run_id": "pi_old_run", "title": "Old Pi Run"}), encoding="utf-8")
        pi_events = [
            {"type": "session", "id": "pi-1"},
            {"type": "tool_execution_start", "toolCallId": "c1", "toolName": "bash", "args": {"command": "ls"}},
            {"type": "tool_execution_end", "toolCallId": "c1", "toolName": "bash", "result": {"structuredContent": {"output": "ok", "exit_code": 0}}, "isError": False},
        ]
        (pi_t1 / "stream.ndjson").write_text("\n".join(json.dumps(e) for e in pi_events) + "\n", encoding="utf-8")

        pi_res = parse_worker_run(pi_folder)
        self.assertIsNotNone(pi_res)
        self.assertEqual(pi_res.get("tool"), "pi")
        self.assertEqual(pi_res.get("backend"), "pi")
        pi_steps = pi_res["turns"][0]["reply"]["tool_steps"]
        self.assertEqual(len(pi_steps), 1)
        self.assertEqual(pi_steps[0]["args"], "ls")

    def test_parse_worker_run_explicit_tool(self):
        from run_history.runs import parse_worker_run
        run_folder = self.temp_dir / "explicit_run"
        run_folder.mkdir(parents=True, exist_ok=True)
        (run_folder / "run.json").write_text(json.dumps({"run_id": "explicit_run", "agent": "codex"}), encoding="utf-8")
        res = parse_worker_run(run_folder)
        self.assertEqual(res.get("tool"), "codex")


if __name__ == "__main__":
    unittest.main()
