"""Tests for Codex backend in agy-task with fake codex CLI."""

import contextlib
import io
from itertools import product
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest import mock

os.environ["CODING_COMPASS_TEST"] = "1"
os.environ.setdefault("AGY_TASK_BRIEF_CHECK", "0")
for _v in ("AGY_TASK_RUN_ID", "AGY_TASK_RUNS_DIR"):
    os.environ.pop(_v, None)

_scripts_dir = Path(__file__).resolve().parent.parent / "scripts"
_tests_dir = Path(__file__).resolve().parent
sys.path.insert(0, str(_scripts_dir))
sys.path.insert(0, str(_tests_dir))
try:
    from .helpers import slow
except ImportError:
    from helpers import slow
from agy_task import cli, runner  # noqa: E402



def create_fake_codex_script(dest_path: Path) -> Path:
    dest = Path(dest_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    code = """#!/usr/bin/env python3
import json, os, sys
import time
from pathlib import Path
mode = os.environ.get("FAKE_CODEX_MODE", "success")
args = sys.argv[1:]
sys.stdout.reconfigure(encoding="utf-8")
sys.stderr.reconfigure(encoding="utf-8")
raw_input = b"" if mode == "no_read" else sys.stdin.buffer.read()
if mode == "silent" or os.environ.get("FAKE_CODEX_SILENT") == "1":
    time.sleep(10)
rec_path = os.environ.get("FAKE_CODEX_RECORD")
if rec_path:
    try:
        with open(rec_path, "a", encoding="utf-8") as f:
            f.write(json.dumps({"args": args, "stdin_hex": raw_input.hex(), "cwd": os.getcwd(), "run_id": os.environ.get("AGY_TASK_RUN_ID"), "env_codex_home": os.environ.get("CODEX_HOME"), "api_key": os.environ.get("CODEX_API_KEY")}) + "\\n")
    except Exception:
        pass
out_file = None
for i, arg in enumerate(args):
    if arg in ("-o", "--output-last-message") and i + 1 < len(args):
        out_file = Path(args[i + 1])
        break
thread_id = os.environ.get("FAKE_CODEX_THREAD_ID", "thread-codex-abc-123")
if "resume" in args:
    idx = args.index("resume")
    if idx + 1 < len(args):
        thread_id = args[idx + 1]
if mode == "quota":
    sys.stderr.write("Error: 429 rate_limit_exceeded: You have exceeded your current quota.\\n")
    sys.exit(1)
if mode in ("chinese_error", "invalid_bytes"):
    sys.stderr.buffer.write("中文错误：无法读取文件 空格。".encode("utf-8") + (b"\\xff" if mode == "invalid_bytes" else b""))
    sys.exit(23)
count = len(Path(rec_path).read_text(encoding="utf-8").splitlines()) - 1 if rec_path else 0
if os.environ.get("FAKE_CODEX_NO_THREAD") != "1" and not (os.environ.get("FAKE_CODEX_NO_THREAD_FIRST") == "1" and count == 0):
    print(json.dumps({"type": "thread.started", "thread_id": thread_id}), flush=True)
if os.environ.get("FAKE_CODEX_QUOTA_FIRST") == "1" and count == 0:
    sys.stderr.write("Error: usage_limit_reached\\n")
    sys.exit(1)
if os.environ.get("FAKE_CODEX_BALANCE_FIRST") == "1" and count == 0:
    sys.stderr.write("HTTP 403: 预扣费额度失败，用户剩余额度 ¥0.05\\n")
    sys.exit(1)
if os.environ.get("FAKE_CODEX_RELAY_RESUME_FAIL") == "1" and "resume" in args:
    sys.stderr.write("invalid_encrypted_content\\n")
    sys.exit(1)
print(json.dumps({"type": "turn.started"}))
if mode == "with_full_suite":
    print(json.dumps({"type": "item.completed", "item": {"id": "item_cmd_1", "type": "command_execution", "command": "python -m unittest discover"}}))
conclusion = "blocked" if mode == "receipt_blocked" else "completed"
reply_text = f'''Executing: codex | In scope: all | Out of scope: none | Validation: smallest | Authority: worker

## Receipt
Conclusion: {conclusion}
Criteria:
- [x] hello created
full-suite runs: 0

## Summary for humans
Asked: 创建中文文件 空格
Why: test
Did: created hello
Result: success
Left: none'''
print(json.dumps({"type": "item.completed", "item": {"id": "item_msg_1", "type": "agent_message", "text": reply_text}}, ensure_ascii=False))
print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 1500, "cached_input_tokens": 1000, "output_tokens": 120}}))
if out_file:
    try:
        out_file.write_text(reply_text, encoding="utf-8")
    except Exception:
        pass
sys.exit(0)
"""
    dest.write_text(code, encoding="utf-8")
    return dest


class CodexBackendSetupMixin:
    def setUp(self):
        patcher = mock.patch.dict(os.environ, {'CODEX_FAILOVER': '0'})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_codex_backend_")).resolve()
        self.runs_dir = self.temp_dir / "中文输出 runs"
        self.runs_dir.mkdir(parents=True)
        self.workspace_dir = self.temp_dir / "中文工作区 workspace"
        self.workspace_dir.mkdir(parents=True)
        self.brief_file = self.temp_dir / "中文任务 brief.md"
        self.brief_file.write_text(
            "## Goal\ntest\n## Current state\ntest\n## Completion criteria\n- [ ] test\n## Validation\nbreadth: smallest\n", encoding="utf-8"
        )
        self.fake_codex = create_fake_codex_script(self.temp_dir / "bin" / "fake_codex.py")
        self.record_file = self.temp_dir / "fake_codex_record.jsonl"
        self.child_temp = self.temp_dir / "中文临时 temp"
        self.child_temp.mkdir()
        patcher = mock.patch.dict(os.environ, {"TEMP": str(self.child_temp), "TMP": str(self.child_temp)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)


class CodexBackendTest(CodexBackendSetupMixin, unittest.TestCase):
    def test_codex_balance_403_is_quota_but_auth_and_permission_403_are_not(self):
        backend = runner.get_backend("codex")
        balance_error = "HTTP 403: 预扣费额度失败，用户剩余额度 ¥0.05"
        self.assertTrue(backend.is_quota_exhausted("ERROR", 1, stderr_text=balance_error))
        self.assertFalse(backend.is_quota_exhausted("ERROR", 1, stderr_text="HTTP 403: authentication failed"))
        self.assertFalse(backend.is_quota_exhausted("ERROR", 1, stderr_text="HTTP 403: permission denied"))
        self.assertFalse(backend.is_quota_exhausted("ERROR", 1, stderr_text="403 Forbidden: invalid api key"))
        english_balance = 'unexpected status 403 Forbidden: {"code":"INSUFFICIENT_BALANCE","message":"您的账户余额不足，当前账户余额为 $-0.00338964，请充值后再试。\\nYour account has an insufficient balance. ..."}'
        self.assertTrue(backend.is_quota_exhausted("ERROR", 1, stderr_text=english_balance))

    def test_codex_balance_403_event_sets_quota_detected(self):
        backend = runner.get_backend("codex")
        processor = type("Processor", (), {"quota_detected": False})()
        backend.feed_stream_line(json.dumps({
            "type": "item.completed",
            "item": {"type": "error", "message": "HTTP 403: 预扣费额度失败，用户剩余额度 ¥0.05"},
        }), processor)
        self.assertTrue(processor.quota_detected)

    @slow
    def test_codex_spawn_and_result_fields(self):
        long_brief = self.brief_file.read_text(encoding="utf-8") + "中文任务" * 11000 + "\r\nB3-FINAL-SENTINEL"
        self.brief_file.write_bytes(long_brief.encode("utf-8"))
        env = {
            "CODEX_BIN": f"{sys.executable} {self.fake_codex.resolve()}",
            "FAKE_CODEX_RECORD": str(self.record_file),
            "FAKE_CODEX_MODE": "success",
        }
        parser = cli.build_parser()
        args = parser.parse_args([
            "spawn", "--id", "codex-test-run-1", "--brief", str(self.brief_file),
            "--cwd", str(self.workspace_dir), "--why", "test codex spawn",
            "--runs-dir", str(self.runs_dir), "--agent", "codex", "--group", "smoke",
            "--foreground",
        ])
        with mock.patch.dict(os.environ, env):
            with self.assertRaises(SystemExit) as ctx:
                cli.cmd_spawn(args)
            self.assertEqual(ctx.exception.code, 0)

        run_dir = self.runs_dir / "codex-test-run-1"
        res = json.loads((run_dir / "result.json").read_text(encoding="utf-8"))
        self.assertEqual(res.get("status"), "SUCCESS")
        self.assertEqual(res.get("conversation_id"), "thread-codex-abc-123")
        self.assertEqual(res["receipt"].get("conclusion"), "completed")
        self.assertEqual(res["usage"].get("input_tokens"), 1500)

        rdata = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(rdata.get("agent"), "codex")
        self.assertEqual(rdata.get("model"), "gpt-6.2-sol")
        records = [json.loads(line) for line in self.record_file.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(records), 1)
        sent = bytes.fromhex(records[0]["stdin_hex"])
        self.assertEqual(sent, (run_dir / "turns/001/brief.md").read_bytes())
        self.assertIn(long_brief.replace("\r\n", "\n").encode("utf-8"), sent)
        self.assertEqual(sent.count(b"B3-FINAL-SENTINEL"), 1)
        self.assertIn(b"do not run git commit", sent)
        self.assertEqual(records[0]["args"][-1], "-")
        self.assertNotIn(long_brief, records[0]["args"])
        self.assertLess(sum(map(len, records[0]["args"])), 10000)
        self.assertFalse(sent.startswith(b"\xef\xbb\xbf"))
        self.assertEqual(records[0]["cwd"], str(self.workspace_dir))
        reply = (run_dir / "turns/001/last_message.txt").read_text(encoding="utf-8")
        self.assertIn("创建中文文件 空格", reply)
        self.assertEqual(res["response"], reply)
        stream = (run_dir / "turns/001/stream.ndjson").read_text(encoding="utf-8")
        event = next(json.loads(line) for line in stream.splitlines() if "创建中文文件" in line)
        self.assertEqual(event["item"]["text"], reply)

    @slow
    def test_codex_full_suite_runs_observed(self):
        env = {
            "CODEX_BIN": f"{sys.executable} {self.fake_codex.resolve()}",
            "FAKE_CODEX_RECORD": str(self.record_file),
            "FAKE_CODEX_MODE": "with_full_suite",
        }
        parser = cli.build_parser()
        args = parser.parse_args([
            "spawn", "--id", "codex-test-suite", "--brief", str(self.brief_file),
            "--cwd", str(self.workspace_dir), "--why", "test suite count",
            "--runs-dir", str(self.runs_dir), "--agent", "codex", "--group", "smoke",
            "--foreground",
        ])
        with mock.patch.dict(os.environ, env):
            with self.assertRaises(SystemExit) as ctx:
                cli.cmd_spawn(args)
            self.assertEqual(ctx.exception.code, 0)

        res = json.loads((self.runs_dir / "codex-test-suite" / "result.json").read_text(encoding="utf-8"))
        self.assertEqual(res.get("full_suite_runs_observed"), 1)

    @slow
    def test_codex_resume(self):
        env = {
            "CODEX_BIN": f"{sys.executable} {self.fake_codex.resolve()}",
            "FAKE_CODEX_RECORD": str(self.record_file),
            "FAKE_CODEX_MODE": "success",
        }
        parser = cli.build_parser()
        spawn_args = parser.parse_args([
            "spawn", "--id", "codex-resume-run", "--brief", str(self.brief_file),
            "--cwd", str(self.workspace_dir), "--why", "spawn before resume",
            "--runs-dir", str(self.runs_dir), "--agent", "codex", "--group", "smoke",
            "--foreground",
        ])
        with mock.patch.dict(os.environ, env):
            with self.assertRaises(SystemExit) as ctx:
                cli.cmd_spawn(spawn_args)
            self.assertEqual(ctx.exception.code, 0)

        run_dir = self.runs_dir / "codex-resume-run"
        original_meta = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
        follow_up = "## Goal\ntest\n## Current state\n" + "中文续做" * 11000 + "\nB4-FINAL-SENTINEL"
        self.brief_file.write_bytes(follow_up.encode("utf-8"))
        resume_args = parser.parse_args([
            "resume", "--id", "codex-resume-run", "--brief", str(self.brief_file),
            "--why", "test resume", "--foreground",
            "--runs-dir", str(self.runs_dir),
        ])
        env["FAKE_CODEX_NO_THREAD"] = "1"
        with mock.patch.dict(os.environ, env):
            with self.assertRaises(SystemExit) as ctx:
                cli.cmd_resume(resume_args)
            self.assertEqual(ctx.exception.code, 0)

        lines = [json.loads(line) for line in self.record_file.read_text(encoding="utf-8").splitlines() if line]
        self.assertEqual(len(lines), 2)
        self.assertIn("resume", lines[1]["args"])
        resumed = lines[1]
        sent = bytes.fromhex(resumed["stdin_hex"])
        self.assertEqual(sent, (run_dir / "turns/002/brief.md").read_bytes())
        self.assertIn(follow_up.encode("utf-8"), sent)
        self.assertEqual(sent.count(b"B4-FINAL-SENTINEL"), 1)
        self.assertEqual(resumed["args"][-1], "-")
        self.assertLess(sum(map(len, resumed["args"])), 10000)
        self.assertEqual(resumed["args"][resumed["args"].index("resume") + 1], original_meta["conversation_id"])
        self.assertEqual(resumed["cwd"], str(self.workspace_dir))
        self.assertEqual(resumed["run_id"], "codex-resume-run")
        current_meta = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
        for key in ("conversation_id", "cwd", "profile", "network", "created_at", "ticket_links"):
            self.assertEqual(current_meta.get(key), original_meta.get(key), key)
        result = json.loads((run_dir / "turns/002/result.json").read_text(encoding="utf-8"))
        self.assertEqual(result["conversation_id"], original_meta["conversation_id"])
        self.assertFalse(sent.startswith(b"\xef\xbb\xbf"))
        reply = (run_dir / "turns/002/last_message.txt").read_text(encoding="utf-8")
        self.assertIn("创建中文文件 空格", reply)
        self.assertEqual(result["response"], reply)
        stream = (run_dir / "turns/002/stream.ndjson").read_text(encoding="utf-8")
        event = next(json.loads(line) for line in stream.splitlines() if "创建中文文件" in line)
        self.assertEqual(event["item"]["text"], reply)

    def test_child_stderr_keeps_unicode_and_failure_exit_code(self) -> None:
        cases = product(("chinese_error", "invalid_bytes"), (None, "thread-b8-resume"))
        for mode, cid in cases:
            with self.subTest(mode=mode, cid=cid):
                task_id = mode + ("-resume" if cid else "-new")
                env = {"CODEX_BIN": f"{sys.executable} {self.fake_codex}", "FAKE_CODEX_MODE": mode}
                with mock.patch.dict(os.environ, env):
                    code = runner.run_headless_agy(
                        task_id, "中文正文", self.workspace_dir, runs_dir=self.runs_dir,
                        no_account_check=True, agent="codex", model="gpt-6.1-sol", resume_cid=cid,
                    )
                self.assertEqual(code, 1)
                run_dir = self.runs_dir / task_id
                result = json.loads((run_dir / "result.json").read_text(encoding="utf-8"))
                self.assertEqual(result["status"], "ERROR")
                self.assertEqual(result["exit_code"], 23)
                raw = (run_dir / "turns/001/stderr.txt").read_bytes()
                expected = "中文错误：无法读取文件 空格。" + ("\ufffd" if mode == "invalid_bytes" else "")
                self.assertEqual(raw.decode("utf-8", errors="replace"), expected)
                self.assertEqual(raw.endswith(b"\xff"), mode == "invalid_bytes")

    def test_resume_missing_or_unreadable_conversation_does_not_launch(self) -> None:
        parser = cli.build_parser()
        run_dir = self.runs_dir / "missing-conversation"
        run_dir.mkdir()
        args = parser.parse_args([
            "resume", "--id", run_dir.name, "--brief", "continue",
            "--why", "test missing session", "--runs-dir", str(self.runs_dir),
            "--foreground",
        ])
        original_read = Path.read_text

        def denied(path: Path, *args, **kwargs) -> str:
            if path == run_dir / "run.json":
                raise PermissionError("B4 saved conversation read denied")
            return original_read(path, *args, **kwargs)

        for contents in (None, '{"agent":"codex"}', '{invalid json', "unreadable"):
            with self.subTest(contents=contents):
                if contents is not None:
                    saved = '{"agent":"codex","conversation_id":"thread-b4"}' if contents == "unreadable" else contents
                    (run_dir / "run.json").write_text(saved, encoding="utf-8")
                before = {p.name: p.read_bytes() for p in run_dir.iterdir()}
                access = mock.patch.object(Path, "read_text", denied) if contents == "unreadable" else contextlib.nullcontext()
                with access, mock.patch("agy_task.spawn.run_headless_agy") as launch, contextlib.redirect_stderr(io.StringIO()) as error, self.assertRaises(SystemExit) as refused:
                    cli.cmd_resume(args)
                self.assertEqual(refused.exception.code, 1)
                self.assertIn("conversation_id not found", error.getvalue())
                if contents == "unreadable":
                    self.assertIn("B4 saved conversation read denied", error.getvalue())
                launch.assert_not_called()
                self.assertEqual({p.name: p.read_bytes() for p in run_dir.iterdir()}, before)


class ExplicitModelGuardTest(unittest.TestCase):
    def test_backend_refuses_missing_model(self):
        from agy_task import runner
        backend = runner.get_backend("codex")
        with self.assertRaises(ValueError):
            backend.build_cmd("p", None, None, None, None, None, Path("."), Path("."), Path("."))


if __name__ == "__main__":
    unittest.main()

