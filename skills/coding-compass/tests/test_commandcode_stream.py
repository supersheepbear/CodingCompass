"""Command Code streams through panel and watcher interfaces."""
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
from run_history.stream_steps import commands_and_errors, infer_tool_from_stream, parse_steps
from run_history.runs import parse_worker_run
from agy_task.watch import check_looping, check_stalled, get_active_tool_info

FIXTURES = Path(__file__).parent / "fixtures" / "commandcode"


class TestCommandCodeStream(unittest.TestCase):
    def test_detects_wrapped_events_and_final_result(self):
        for fixture in FIXTURES.glob("panel_*.ndjson"):
            with self.subTest(fixture=fixture.name):
                self.assertEqual(infer_tool_from_stream(fixture), "commandcode")

    def test_existing_stream_formats_keep_their_detection(self):
        with tempfile.TemporaryDirectory() as tmp:
            stream = Path(tmp) / "stream.ndjson"
            for tool, event in [("pi", {"type": "turn_start"}), ("codex", {"type": "thread.started"}),
                                ("agy", {"event": "step_update", "step_update": {}})]:
                with self.subTest(tool=tool):
                    stream.write_text(json.dumps(event), encoding="utf-8")
                    self.assertEqual(infer_tool_from_stream(stream), tool)

    def test_steps_keep_queued_input_and_completed_error(self):
        steps = parse_steps(FIXTURES / "panel_tools.ndjson")
        self.assertEqual(steps, [
            {"tool_name": "read_file", "args": "example.py", "state": "DONE", "error": None, "duration": None},
            {"tool_name": "shell_command", "args": "python check.py", "state": "DONE", "error": None, "duration": None},
        ])
        failed = parse_steps(FIXTURES / "panel_failure.ndjson", "commandcode")
        self.assertEqual(failed, [{"tool_name": "shell_command", "args": "missing", "state": "FAILED",
                                   "error": "command not found", "duration": 0.25}])
        self.assertEqual(commands_and_errors(FIXTURES / "panel_failure.ndjson"),
                         (["missing || \nerror: command not found"], ["command not found"]))

    def test_panel_run_and_card_keep_commandcode_tag(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp) / "cc-run"
            turn = run / "turns" / "001"
            turn.mkdir(parents=True)
            (run / "run.json").write_text(json.dumps({"agent": "commandcode"}), encoding="utf-8")
            (turn / "stream.ndjson").write_bytes((FIXTURES / "panel_tools.ndjson").read_bytes())
            data = parse_worker_run(run)
            self.assertEqual(data["tool"], "commandcode")
            self.assertEqual(len(data["turns"][0]["reply"]["tool_steps"]), 2)

    def test_string_duration_does_not_break_panel_or_watch_parsing(self):
        with tempfile.TemporaryDirectory() as tmp:
            stream = Path(tmp) / "stream.ndjson"
            for duration, expected in [("250", 0.25), ("invalid", None)]:
                with self.subTest(duration=duration):
                    event = {"type": "tool_completed", "toolCallId": "c1", "toolName": "shell_command",
                             "input": {"command": "echo ok"}, "result": "ok", "durationMs": duration}
                    stream.write_text(json.dumps({"type": "event", "event": event}), encoding="utf-8")
                    self.assertEqual(parse_steps(stream)[0]["duration"], expected)
                    self.assertEqual(commands_and_errors(stream), (["echo ok || ok"], []))

    def test_watch_reports_three_identical_commands_and_results(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs = Path(tmp)
            run = runs / "cc-run"
            run.mkdir()
            (run / "run.json").write_text(json.dumps({"agent": "commandcode"}), encoding="utf-8")
            stream = run / "stream.ndjson"
            stream.write_bytes((FIXTURES / "panel_repeat.ndjson").read_bytes())
            self.assertEqual(commands_and_errors(stream), (["git status || clean"] * 3, []))
            finding = check_looping("cc-run", run, runs, repeat=3)
            self.assertEqual(finding.kind, "looping")
            self.assertEqual(finding.details, {"repeat": 3, "command": "git status"})
            rows = [json.loads(line) for line in stream.read_text(encoding="utf-8").splitlines()]
            rows[-1]["event"]["result"][0]["text"] = "changed"
            stream.write_text("\n".join(json.dumps(row) for row in rows), encoding="utf-8")
            self.assertIsNone(check_looping("cc-run", run, runs, repeat=3))

    def test_watch_does_not_treat_differing_errors_as_identical_results(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp) / "cc-run"
            run.mkdir()
            (run / "run.json").write_text(json.dumps({"agent": "commandcode"}), encoding="utf-8")
            stream = run / "stream.ndjson"
            for kind, result in [("tool_errored", None), ("tool_completed", "same output")]:
                with self.subTest(kind=kind):
                    events = []
                    for index in range(3):
                        events.extend([
                            {"type": "tool_running", "toolCallId": str(index), "toolName": "shell_command",
                             "input": {"command": "python check.py"}},
                            {"type": kind, "toolCallId": str(index), "error": f"failure {index}"},
                        ])
                        if result is not None:
                            events[-1]["result"] = result
                    def write_stream():
                        stream.write_text("\n".join(json.dumps({"type": "event", "event": event})
                                                    for event in events), encoding="utf-8")
                    write_stream()
                    self.assertIsNone(check_looping("cc-run", run, Path(tmp), repeat=3))
                    for event in events[1::2]:
                        event["error"] = "same failure"
                    write_stream()
                    self.assertIsNotNone(check_looping("cc-run", run, Path(tmp), repeat=3))

    def test_watch_sees_running_tool_until_completion(self):
        with tempfile.TemporaryDirectory() as tmp:
            stream = Path(tmp) / "stream.ndjson"
            rows = (FIXTURES / "panel_repeat.ndjson").read_text(encoding="utf-8").splitlines()
            stream.write_text("\n".join(rows[:2]), encoding="utf-8")
            active = get_active_tool_info(stream)
            self.assertIsNotNone(active)
            self.assertEqual(active["tool_name"], "shell_command")
            self.assertEqual(active["args"], "git   status")
            stream.write_text("\n".join(rows[:3]), encoding="utf-8")
            self.assertIsNone(get_active_tool_info(stream))

    def test_watch_limits_running_shell_command(self):
        from helpers import create_running_run
        with tempfile.TemporaryDirectory() as tmp:
            turn = create_running_run(Path(tmp), "cc")
            run = Path(tmp) / "cc"
            stream = turn / "stream.ndjson"
            rows = (FIXTURES / "panel_repeat.ndjson").read_text(encoding="utf-8").splitlines()
            stream.write_text("\n".join(rows[:2]), encoding="utf-8")
            now = time.time()
            os.utime(stream, (now - 100, now - 100))
            self.assertIsNone(check_stalled("cc", run, stall_sec=10, now=now, cmd_limit_sec=600))
            finding = check_stalled("cc", run, stall_sec=10, now=now + 600, cmd_limit_sec=600)
            self.assertIsNotNone(finding)
            self.assertTrue(finding.details["active_command"])

    def test_partial_stream_keeps_concurrent_calls_and_real_error_event(self):
        with tempfile.TemporaryDirectory() as tmp:
            stream = Path(tmp) / "stream.ndjson"
            events = [
                {"type": "tool_queued", "toolCallId": "read", "toolName": "read_file", "input": {"file_path": "missing.py"}},
                {"type": "tool_running", "toolCallId": "read", "toolName": "read_file"},
                {"type": "tool_running", "toolCallId": "shell", "toolName": "shell_command", "input": {"command": "echo ok"}},
                {"type": "tool_update", "toolCallId": "shell", "partial": [{"type": "text", "text": "ok"}]},
                {"type": "tool_errored", "toolCallId": "read", "error": "Path does not point to a file"},
            ]
            stream.write_text('null\ninvalid json\n' + "\n".join(json.dumps({"type": "event", "event": e}) for e in events)
                              + '\n{"type":', encoding="utf-8")
            steps = parse_steps(stream)
            self.assertEqual([step["state"] for step in steps], ["FAILED", "ACTIVE"])
            self.assertEqual(steps[0]["args"], "missing.py")
            self.assertEqual(commands_and_errors(stream), ([], ["Path does not point to a file"]))
            self.assertEqual(get_active_tool_info(stream)["tool_name"], "shell_command")


if __name__ == "__main__":
    unittest.main()
