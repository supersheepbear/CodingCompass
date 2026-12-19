"""Tests for Codex auto-commit, line-limit checks, and access-denied approval flow."""

import json
import os
from pathlib import Path
import shutil
import subprocess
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
from agy_task import cli  # noqa: E402



def create_fake_codex_script(dest_path: Path) -> Path:
    dest = Path(dest_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    code = """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
mode = os.environ.get("FAKE_CODEX_MODE", "success")
args = sys.argv[1:]
if args[-1:] == ["-"]:
    sys.stdin.buffer.read()
out_file = None
for i, arg in enumerate(args):
    if arg in ("-o", "--output-last-message") and i + 1 < len(args):
        out_file = Path(args[i + 1])
        break

commit_line = "- Commit: fix: add hello file"
if mode == "fallback_msg":
    commit_line = "- Commit: none; file creation done"
elif mode == "no_changes":
    commit_line = "- Commit: none"

if mode in ("create_file", "success"):
    Path("hello.txt").write_text("ok\\n", encoding="utf-8")
elif mode == "fallback_msg":
    Path("hello.txt").write_text("ok fallback\\n", encoding="utf-8")
elif mode == "oversized_file":
    p = Path("skills/coding-compass/scripts/oversized.py")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("\\n" * 355, encoding="utf-8")
elif mode == "access_denied_outside":
    tgt = "C:\\\\forbidden_test.txt" if sys.platform == "win32" else "/forbidden_test.txt"
    sys.stderr.write(f"Set-Content : Access to the path '{tgt}' is denied.\\n")

print(json.dumps({"type": "thread.started", "thread_id": "thread-codex-guard-123"}))
print(json.dumps({"type": "turn.started"}))

if mode == "access_denied_outside":
    tgt = "C:\\\\forbidden_test.txt" if sys.platform == "win32" else "/forbidden_test.txt"
    print(json.dumps({
        "type": "item.completed",
        "item": {
            "id": "item_cmd_denied",
            "type": "command_execution",
            "command": f"Set-Content -Path '{tgt}' -Value 'denied'",
            "aggregated_output": f"Access to the path '{tgt}' is denied.",
            "exit_code": 1,
            "status": "failed",
        }
    }))
    reply_text = "Write blocked by access denial outside workspace."
else:
    reply_text = f'''Executing: codex | In scope: all | Out of scope: none | Validation: smallest | Authority: worker

## Receipt
- Conclusion: completed
- Criteria:
  - [x] hello created
{commit_line}
- full-suite runs: 0

## Summary for humans
Asked: test
Why: test
Did: test
Result: success
Left: none'''

print(json.dumps({"type": "item.completed", "item": {"id": "item_msg_1", "type": "agent_message", "text": reply_text}}))
print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 100, "output_tokens": 50}}))
if out_file:
    try:
        out_file.write_text(reply_text, encoding="utf-8")
    except Exception:
        pass
sys.exit(0)
"""
    dest.write_text(code, encoding="utf-8")
    return dest


class CodexAutoCommitAndApprovalTest(unittest.TestCase):
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_codex_auto_commit_")).resolve()
        self.runs_dir = self.temp_dir / "runs"
        self.runs_dir.mkdir(parents=True)
        self.workspace_dir = self.temp_dir / "workspace"
        self.workspace_dir.mkdir(parents=True)
        subprocess.run(["git", "init"], cwd=str(self.workspace_dir), check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "Tester"], cwd=str(self.workspace_dir), check=True)
        subprocess.run(["git", "config", "user.email", "tester@example.com"], cwd=str(self.workspace_dir), check=True)

        self.brief_file = self.temp_dir / "brief.md"
        self.brief_file.write_text(
            "## Goal\ntest\n## Current state\ntest\n## Completion criteria\n- [ ] test\n## Validation\nbreadth: smallest\n"
        )
        self.fake_codex = create_fake_codex_script(self.temp_dir / "bin" / "fake_codex.py")

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    @slow
    def test_codex_auto_commit_message_from_receipt(self):
        env = {
            "CODEX_BIN": f"{sys.executable} {self.fake_codex.resolve()}",
            "FAKE_CODEX_MODE": "create_file",
        }
        parser = cli.build_parser()
        args = parser.parse_args([
            "spawn", "--id", "codex-commit-receipt", "--brief", str(self.brief_file),
            "--cwd", str(self.workspace_dir), "--why", "test commit from receipt",
            "--runs-dir", str(self.runs_dir), "--agent", "codex", "--group", "smoke",
            "--foreground",
        ])
        with mock.patch.dict(os.environ, env):
            with self.assertRaises(SystemExit) as ctx:
                cli.cmd_spawn(args)
            self.assertEqual(ctx.exception.code, 0)

        run_dir = self.runs_dir / "codex-commit-receipt"
        res = json.loads((run_dir / "result.json").read_text(encoding="utf-8"))
        self.assertEqual(res.get("status"), "SUCCESS")
        auto_commit_sha = res.get("auto_commit")
        self.assertIsNotNone(auto_commit_sha)
        self.assertEqual(len(auto_commit_sha), 40)

        log_proc = subprocess.run(["git", "log", "-1", "--pretty=%B"], cwd=str(self.workspace_dir), capture_output=True, text=True)
        self.assertIn("fix: add hello file", log_proc.stdout)

    @slow
    def test_codex_auto_commit_fallback_message(self):
        env = {
            "CODEX_BIN": f"{sys.executable} {self.fake_codex.resolve()}",
            "FAKE_CODEX_MODE": "fallback_msg",
        }
        parser = cli.build_parser()
        args = parser.parse_args([
            "spawn", "--id", "codex-commit-fallback", "--title", "My Custom Title",
            "--brief", str(self.brief_file), "--cwd", str(self.workspace_dir),
            "--why", "test fallback commit msg", "--runs-dir", str(self.runs_dir), "--agent", "codex", "--group", "smoke",
            "--foreground",
        ])
        with mock.patch.dict(os.environ, env):
            with self.assertRaises(SystemExit) as ctx:
                cli.cmd_spawn(args)
            self.assertEqual(ctx.exception.code, 0)

        res = json.loads((self.runs_dir / "codex-commit-fallback" / "result.json").read_text(encoding="utf-8"))
        self.assertEqual(res.get("status"), "SUCCESS")
        auto_commit_sha = res.get("auto_commit")
        self.assertIsNotNone(auto_commit_sha)

        log_proc = subprocess.run(["git", "log", "-1", "--pretty=%B"], cwd=str(self.workspace_dir), capture_output=True, text=True)
        # fallback = "<run id>: <summary Did, else title>"
        self.assertTrue(log_proc.stdout.startswith("codex-commit-fallback: "), log_proc.stdout)

    @slow
    def test_commit_line_that_is_not_a_message_is_ignored(self):
        from agy_task.backends.codex import extract_commit_message
        self.assertEqual(extract_commit_message("- Commit: 尚未提交，等待 agy-task。", "fb"), "fb")
        self.assertEqual(extract_commit_message("- Commit: none (agy-task commits)", "fb"), "fb")
        self.assertEqual(extract_commit_message("- Commit: abc1234 fix: add hello file", "fb"), "fix: add hello file")

    @slow
    def test_codex_auto_commit_no_commit_when_no_changes(self):
        (self.workspace_dir / "init.txt").write_text("initial", encoding="utf-8")
        subprocess.run(["git", "add", "init.txt"], cwd=str(self.workspace_dir), check=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=str(self.workspace_dir), check=True)
        init_rev = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(self.workspace_dir), capture_output=True, text=True).stdout.strip()

        env = {
            "CODEX_BIN": f"{sys.executable} {self.fake_codex.resolve()}",
            "FAKE_CODEX_MODE": "no_changes",
        }
        parser = cli.build_parser()
        args = parser.parse_args([
            "spawn", "--id", "codex-no-changes", "--brief", str(self.brief_file),
            "--cwd", str(self.workspace_dir), "--why", "test no changes commit",
            "--runs-dir", str(self.runs_dir), "--agent", "codex", "--group", "smoke",
            "--foreground",
        ])
        with mock.patch.dict(os.environ, env):
            with self.assertRaises(SystemExit) as ctx:
                cli.cmd_spawn(args)
            self.assertEqual(ctx.exception.code, 0)

        res = json.loads((self.runs_dir / "codex-no-changes" / "result.json").read_text(encoding="utf-8"))
        self.assertEqual(res.get("status"), "SUCCESS")
        self.assertIsNone(res.get("auto_commit"))
        cur_rev = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(self.workspace_dir), capture_output=True, text=True).stdout.strip()
        self.assertEqual(cur_rev, init_rev)

    @slow
    def test_codex_access_denied_outside_path_blocked(self):
        env = {
            "CODEX_BIN": f"{sys.executable} {self.fake_codex.resolve()}",
            "FAKE_CODEX_MODE": "access_denied_outside",
        }
        parser = cli.build_parser()
        args = parser.parse_args([
            "spawn", "--id", "codex-denied-run", "--brief", str(self.brief_file),
            "--cwd", str(self.workspace_dir), "--why", "test access denied blocked",
            "--runs-dir", str(self.runs_dir), "--agent", "codex", "--group", "smoke",
            "--foreground",
        ])
        with mock.patch.dict(os.environ, env):
            with self.assertRaises(SystemExit) as ctx:
                cli.cmd_spawn(args)
            self.assertNotEqual(ctx.exception.code, 0)

        run_dir = self.runs_dir / "codex-denied-run"
        res = json.loads((run_dir / "result.json").read_text(encoding="utf-8"))
        self.assertEqual(res.get("status"), "BLOCKED")
        self.assertIn("wanted to write", res.get("blocked_reason", "").lower())
        self.assertIn("blocked", res.get("blocked_reason", "").lower())
        req_file = run_dir / "approval_request.json"
        self.assertFalse(req_file.exists())


if __name__ == "__main__":
    unittest.main()
