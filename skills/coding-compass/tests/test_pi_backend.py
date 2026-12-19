"""Tests for Pi backend in agy-task with fake pi CLI."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

os.environ["CODING_COMPASS_TEST"] = "1"
os.environ.setdefault("AGY_TASK_BRIEF_CHECK", "0")
for _v in ("AGY_TASK_RUN_ID", "AGY_TASK_RUNS_DIR"):
    os.environ.pop(_v, None)

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
try:
    from .helpers import slow
except ImportError:
    from helpers import slow
from agy_task import cli
from agy_task.backends.pi import PiBackend


def create_fake_pi_script(dest_path: Path) -> Path:
    """Create a fake pi Python script for tests."""
    dest = Path(dest_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    code = """#!/usr/bin/env python3
import json
import os
from pathlib import Path
import sys

mode = os.environ.get("FAKE_PI_MODE", "success")
args = sys.argv[1:]

rec_path = os.environ.get("FAKE_PI_RECORD")
if rec_path:
    try:
        with open(rec_path, "a", encoding="utf-8") as f:
            f.write(json.dumps({"args": args}) + "\\n")
    except Exception:
        pass

session_id = "01a15080-644a-7622-8d27-458da05c1685"
if "--session-id" in args:
    idx = args.index("--session-id")
    if idx + 1 < len(args):
        session_id = args[idx + 1]

if mode == "quota":
    sys.stderr.write("Error: 429 rate_limit_exceeded: You have exceeded your current quota.\\n")
    sys.exit(1)

if mode == "guard_trigger":
    run_id = os.environ.get("AGY_TASK_RUN_ID")
    runs_dir = os.environ.get("AGY_TASK_RUNS_DIR")
    if run_id and runs_dir:
        req_file = Path(runs_dir) / run_id / "approval_request.json"
        req_file.parent.mkdir(parents=True, exist_ok=True)
        req_file.write_text(json.dumps({
            "type": "path_out_of_bounds",
            "tool": "write",
            "target": "C:/outside/forbidden.txt",
            "timestamp": "2026-10-18T12:00:00Z"
        }), encoding="utf-8")
    sys.exit(4)

print(json.dumps({"type": "session", "version": 3, "id": session_id, "timestamp": "2026-10-18T12:00:00.000Z"}))
print(json.dumps({"type": "agent_start"}))
print(json.dumps({"type": "turn_start"}))

if mode == "with_full_suite":
    print(json.dumps({
        "type": "tool_execution_start",
        "toolName": "powershell",
        "input": {"command": "python -m unittest discover"}
    }))
    print(json.dumps({
        "type": "tool_execution_end",
        "toolName": "powershell",
        "result": {"output": "Ran 10 tests\\nOK"}
    }))

reply_text = \"\"\"Executing: pi | In scope: all | Out of scope: none | Validation: smallest | Authority: worker

## Receipt
Conclusion: completed
Criteria:
- [x] hello created
full-suite runs: 0

## Summary for humans
Asked: create hello
Why: test
Did: created hello
Result: success
Left: none\"\"\"

print(json.dumps({
    "type": "message_end",
    "message": {
        "role": "assistant",
        "content": [{"type": "text", "text": reply_text}],
        "usage": {"input": 100, "output": 50, "cacheRead": 20, "totalTokens": 170},
        "stopReason": "stop"
    }
}))
print(json.dumps({
    "type": "turn_end",
    "message": {
        "role": "assistant",
        "content": [{"type": "text", "text": reply_text}],
        "usage": {"input": 100, "output": 50, "cacheRead": 20, "totalTokens": 170},
        "stopReason": "stop"
    }
}))
print(json.dumps({"type": "agent_settled", "aborted": False}))
sys.exit(0)
"""
    dest.write_text(code, encoding="utf-8")
    return dest


class PiBackendTest(unittest.TestCase):
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_pi_backend_")).resolve()
        self.runs_dir = self.temp_dir / "runs"
        self.runs_dir.mkdir(parents=True)
        self.workspace_dir = self.temp_dir / "workspace"
        self.workspace_dir.mkdir(parents=True)
        self.brief_file = self.temp_dir / "brief.md"
        self.brief_file.write_text(
            "## Goal\\ntest\\n## Current state\\ntest\\n## Completion criteria\\n- [ ] test\\n## Validation\\nbreadth: smallest\\n"
        )
        self.fake_pi = create_fake_pi_script(self.temp_dir / "bin" / "fake_pi.py")
        self.record_file = self.temp_dir / "fake_pi_record.jsonl"

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_pi_model_without_task_role_exits_2_through_cli(self):
        script = Path(__file__).resolve().parent.parent / "scripts" / "agy-task.py"
        proc = subprocess.run(
            [
                sys.executable, str(script), "spawn", "--id", "pi-no-role",
                "--brief", str(self.brief_file), "--cwd", str(self.workspace_dir),
                "--why", "test pi refusal", "--runs-dir", str(self.runs_dir),
                "--agent", "pi", "--model", "claude-relay/claude-sonnet-5-5",
                "--no-account-check",
            ],
            capture_output=True, text=True,
        )
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertIn("has no task role", proc.stderr)
        self.assertIn("ambiguous task_role", proc.stderr)

    def test_empty_effort_omits_thinking_flag(self):
        from agy_task.agent_config import resolve_agent_model
        backend = PiBackend()
        _, model, info = resolve_agent_model("pi", "claude-relay/claude-sonnet-5-5")
        with mock.patch("agy_task.backends.pi._locate_pi_cmd", return_value=["pi"]):
            cmd = backend.build_cmd("brief", None, None, None, model, info["effort"],
                                    self.workspace_dir, self.runs_dir, self.runs_dir)
        self.assertNotIn("--thinking", cmd)
        self.assertIn(model, cmd)

    def test_pi_always_instructs_worker_to_leave_commits_to_runner(self):
        for guarded in (False, True):
            with self.subTest(guarded=guarded):
                backend = PiBackend()
                if guarded:
                    backend.setup_guard(self.workspace_dir, self.runs_dir, True)
                prompt = "Change a file, then git commit -am done"
                with mock.patch("agy_task.backends.pi._locate_pi_cmd", return_value=["pi"]):
                    cmd = backend.build_cmd(
                        prompt, None, None, None, "relay/gpt-6.1-sol", None, self.workspace_dir, self.runs_dir, self.runs_dir
                    )
                self.assertEqual(
                    cmd[-1],
                    "do not run git add/commit/merge/stash; agy-task commits your changes after the turn\n\n" + prompt,
                )

    def test_pi_keeps_all_text_after_last_tool_call(self):
        for tool_event in ("message_end", "tool_execution_start", "tool_execution_end"):
            with self.subTest(tool_event=tool_event):
                backend = PiBackend()
                processor = SimpleNamespace(last_response_text="", turn_count=0, usage=None)
                answer = {"role": "assistant", "content": [{"type": "text", "text": "Final answer"}]}
                summary = {"role": "assistant", "content": "Separate summary"}
                events = [
                    {"type": "message_end", "message": {"role": "assistant", "content": "Progress before tool"}},
                    {"type": tool_event, "toolName": "bash", "message": {
                        "role": "assistant", "content": [
                            {"type": "text", "text": "Calling tool"},
                            {"type": "toolCall", "id": "t1", "name": "bash"},
                        ],
                    }},
                    {"type": "message_end", "message": answer},
                    {"type": "turn_end", "message": answer},
                    {"type": "message_end", "message": summary},
                    {"type": "turn_end", "message": summary},
                ]
                for event in events:
                    backend.feed_stream_line(json.dumps(event), processor)
                backend.finalize_stream(processor)
                self.assertEqual(processor.last_response_text, "Final answer\n\nSeparate summary")

    @slow
    def test_pi_spawn_and_result_fields(self):
        env = {
            "PI_BIN": f"{sys.executable} {self.fake_pi.resolve()}",
            "FAKE_PI_RECORD": str(self.record_file),
            "FAKE_PI_MODE": "success",
        }
        parser = cli.build_parser()
        args = parser.parse_args([
            "spawn", "--id", "pi-test-run-1", "--brief", str(self.brief_file),
            "--cwd", str(self.workspace_dir), "--why", "test pi spawn",
            "--runs-dir", str(self.runs_dir), "--agent", "pi", "--group", "smoke",
            "--foreground",
        ])
        with mock.patch.dict(os.environ, env):
            with self.assertRaises(SystemExit) as ctx:
                cli.cmd_spawn(args)
            self.assertEqual(ctx.exception.code, 0)

        run_dir = self.runs_dir / "pi-test-run-1"
        result_file = run_dir / "result.json"
        self.assertTrue(result_file.exists())
        res = json.loads(result_file.read_text(encoding="utf-8"))

        self.assertEqual(res.get("status"), "SUCCESS")
        self.assertEqual(res.get("conversation_id"), "01a15080-644a-7622-8d27-458da05c1685")
        self.assertIn("## Receipt", res.get("response", ""))
        self.assertEqual(res.get("full_suite_runs_observed"), 0)
        self.assertIsNotNone(res.get("summary"))
        self.assertEqual(res["summary"].get("asked"), "create hello")
        self.assertIsNotNone(res.get("receipt"))
        self.assertEqual(res["receipt"].get("conclusion"), "completed")
        self.assertIsNotNone(res.get("usage"))
        self.assertEqual(res["usage"].get("input_tokens"), 100)

        # Check run.json
        run_json = run_dir / "run.json"
        self.assertTrue(run_json.exists())
        rdata = json.loads(run_json.read_text(encoding="utf-8"))
        self.assertEqual(rdata.get("agent"), "pi")
        self.assertEqual(rdata.get("model"), "grok-relay/grok-4.7")
        self.assertEqual(rdata.get("conversation_id"), "01a15080-644a-7622-8d27-458da05c1685")

    @slow
    def test_pi_full_suite_runs_observed(self):
        env = {
            "PI_BIN": f"{sys.executable} {self.fake_pi.resolve()}",
            "FAKE_PI_RECORD": str(self.record_file),
            "FAKE_PI_MODE": "with_full_suite",
        }
        parser = cli.build_parser()
        args = parser.parse_args([
            "spawn", "--id", "pi-test-suite", "--brief", str(self.brief_file),
            "--cwd", str(self.workspace_dir), "--why", "test suite count",
            "--runs-dir", str(self.runs_dir), "--agent", "pi", "--group", "smoke",
            "--foreground",
        ])
        with mock.patch.dict(os.environ, env):
            with self.assertRaises(SystemExit) as ctx:
                cli.cmd_spawn(args)
            self.assertEqual(ctx.exception.code, 0)

        res = json.loads((self.runs_dir / "pi-test-suite" / "result.json").read_text(encoding="utf-8"))
        self.assertEqual(res.get("full_suite_runs_observed"), 1)

    @slow
    def test_pi_resume(self):
        env = {
            "PI_BIN": f"{sys.executable} {self.fake_pi.resolve()}",
            "FAKE_PI_RECORD": str(self.record_file),
            "FAKE_PI_MODE": "success",
        }
        parser = cli.build_parser()
        spawn_args = parser.parse_args([
            "spawn", "--id", "pi-resume-run", "--brief", str(self.brief_file),
            "--cwd", str(self.workspace_dir), "--why", "spawn before resume",
            "--runs-dir", str(self.runs_dir), "--agent", "pi", "--group", "smoke",
            "--foreground",
        ])
        with mock.patch.dict(os.environ, env):
            with self.assertRaises(SystemExit) as ctx:
                cli.cmd_spawn(spawn_args)
            self.assertEqual(ctx.exception.code, 0)

        resume_args = parser.parse_args([
            "resume", "--id", "pi-resume-run", "--brief", "continue work",
            "--why", "test resume", "--foreground",
            "--runs-dir", str(self.runs_dir),
        ])
        with mock.patch.dict(os.environ, env):
            with self.assertRaises(SystemExit) as ctx:
                cli.cmd_resume(resume_args)
            self.assertEqual(ctx.exception.code, 0)

        self.assertTrue(self.record_file.exists())
        lines = [json.loads(line) for line in self.record_file.read_text(encoding="utf-8").splitlines() if line]
        self.assertEqual(len(lines), 2)
        resume_args_seen = lines[1]["args"]
        self.assertIn("--session-id", resume_args_seen)
        self.assertIn("01a15080-644a-7622-8d27-458da05c1685", resume_args_seen)

    def test_pi_refused_unlisted_model(self):
        parser = cli.build_parser()
        args = parser.parse_args([
            "spawn", "--id", "pi-bad-model", "--brief", str(self.brief_file),
            "--cwd", str(self.workspace_dir), "--why", "test bad model",
            "--runs-dir", str(self.runs_dir), "--agent", "pi", "--group", "smoke", "--model", "nonexistent-model",
            "--foreground",
        ])
        with self.assertRaises(SystemExit) as ctx:
            cli.cmd_spawn(args)
        self.assertEqual(ctx.exception.code, 2)

    @slow
    def test_pi_guard_out_of_folder_write_is_blocked(self):
        env = {
            "PI_BIN": f"{sys.executable} {self.fake_pi.resolve()}",
            "FAKE_PI_RECORD": str(self.record_file),
            "FAKE_PI_MODE": "guard_trigger",
        }
        parser = cli.build_parser()
        args = parser.parse_args([
            "spawn", "--id", "pi-guard-run", "--brief", str(self.brief_file),
            "--cwd", str(self.workspace_dir), "--why", "test pi guard",
            "--runs-dir", str(self.runs_dir), "--agent", "pi", "--group", "smoke",
            "--foreground",
        ])
        with mock.patch.dict(os.environ, env):
            with self.assertRaises(SystemExit) as ctx:
                cli.cmd_spawn(args)
            self.assertEqual(ctx.exception.code, 6)

        res = json.loads((self.runs_dir / "pi-guard-run" / "result.json").read_text(encoding="utf-8"))
        self.assertEqual(res.get("status"), "BLOCKED")
        self.assertIn("approval_request", res)

    def test_pi_guard_missing_fail_closed(self):
        env = {
            "PI_BIN": f"{sys.executable} {self.fake_pi.resolve()}",
            "PI_GUARD_EXTENSION": str(self.temp_dir / "nonexistent-guard.ts"),
            "FAKE_PI_MODE": "success",
        }
        parser = cli.build_parser()
        args = parser.parse_args([
            "spawn", "--id", "pi-missing-guard", "--brief", str(self.brief_file),
            "--cwd", str(self.workspace_dir), "--why", "test missing guard",
            "--runs-dir", str(self.runs_dir), "--agent", "pi", "--group", "smoke",
            "--foreground",
        ])
        with mock.patch.dict(os.environ, env):
            with self.assertRaises((RuntimeError, SystemExit)):
                cli.cmd_spawn(args)


class ExplicitModelGuardTest(unittest.TestCase):
    def test_backend_refuses_missing_model(self):
        from agy_task import runner
        backend = runner.get_backend("pi")
        with self.assertRaises(ValueError):
            backend.build_cmd("p", None, None, None, None, None, Path("."), Path("."), Path("."))


if __name__ == "__main__":
    unittest.main()
