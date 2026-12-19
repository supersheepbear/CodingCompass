"""Claude Code backend: command, sandbox settings by group, stream parsing, run-history steps."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from agy_task.backends import get_backend
from agy_task.run_summary import RunSummary
from agy_task.stream import StreamProcessor
from run_history.stream_steps import _parse_stream, infer_tool_from_stream

SID = "1338eb92-4d9a-4577-93df-e7ccfe211302"
STREAM = [
    {"type": "system", "subtype": "init", "session_id": SID},
    {"type": "assistant", "session_id": SID, "timestamp": "2026-12-02T10:00:00.000Z",
     "message": {"content": [{"type": "text", "text": "looking"},
                             {"type": "tool_use", "id": "t1", "name": "Bash",
                              "input": {"command": "uv run pytest -q tests/x.py"}}]}},
    {"type": "system", "subtype": "permission_denied", "session_id": SID, "message": "denied"},
    {"type": "user", "session_id": SID, "timestamp": "2026-12-02T10:00:04.500Z",
     "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "content": "1 passed", "is_error": False}]}},
    {"type": "assistant", "session_id": SID, "message": {"content": [{"type": "text", "text": "VERDICT: PASS"}]}},
    {"type": "result", "session_id": SID, "subtype": "success", "is_error": False, "num_turns": 3,
     "result": "## Receipt\nVERDICT: PASS",
     "usage": {"input_tokens": 10, "cache_read_input_tokens": 100, "cache_creation_input_tokens": 5, "output_tokens": 7},
     "permission_denials": [{"tool_name": "Write", "tool_input": {"file_path": "/data/x"}}]},
]


class TestClaudeBackend(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.cwd, self.run_dir, self.temp = root / "wt", root / "run", root / "tmp" / "r1"
        for d in (self.cwd / ".git", self.run_dir / "turns" / "001", self.temp):
            d.mkdir(parents=True)
        self.turn_dir = self.run_dir / "turns" / "001"
        self.prompt = f"## Goal\nx\n\nTemp dir: {self.temp.as_posix()}/\n"

    def tearDown(self):
        self._tmp.cleanup()

    def _build(self, group, cid=None, network=False):
        (self.run_dir / "run.json").write_text(json.dumps({"group": group}), encoding="utf-8")
        backend = get_backend("claude")
        with mock.patch.dict("os.environ", {"CLAUDE_BIN": "claude", "AGY_GUARD_ALLOWED_DIRS": ""}):
            cmd = backend.build_cmd(self.prompt, cid, None, None, "claude-opus-5-5", "high",
                                    self.cwd, self.run_dir, self.turn_dir, network=network)
        settings = json.loads((self.run_dir / "claude-settings.json").read_text(encoding="utf-8"))
        return backend, cmd, settings

    def test_review_group_cannot_write_worktree_and_nobody_writes_data(self):
        wt, tmp = self.cwd.resolve().as_posix(), self.temp.resolve().as_posix()
        _, cmd, ro = self._build("review")
        self.assertEqual(cmd[:2], ["claude", "-p"])
        for flag in ("--settings", "--permission-prompts", "--setting-sources", "--effort", "--add-dir"):
            self.assertIn(flag, cmd)
        self.assertEqual(cmd[cmd.index("--permission-mode") + 1], "acceptEdits")
        self.assertNotIn("--resume", cmd)
        sandbox = ro["sandbox"]
        self.assertTrue(sandbox["enabled"] and sandbox["failIfUnavailable"])
        self.assertFalse(sandbox["allowUnsandboxedCommands"])
        self.assertIn(wt, sandbox["filesystem"]["denyWrite"])
        self.assertIn("/data", sandbox["filesystem"]["denyWrite"])
        self.assertIn(tmp, sandbox["filesystem"]["allowWrite"])
        self.assertIn(f"Edit(/{wt}/**)", ro["permissions"]["deny"])
        self.assertIn("WebFetch", ro["permissions"]["deny"])

        backend, cmd, rw = self._build("smoke", cid=SID, network=True)
        self.assertEqual(cmd[cmd.index("--resume") + 1], SID)
        self.assertNotIn(wt, rw["sandbox"]["filesystem"]["denyWrite"])
        self.assertIn(f"{wt}/.git", rw["sandbox"]["filesystem"]["denyWrite"])
        self.assertIn("/data", rw["sandbox"]["filesystem"]["denyWrite"])
        self.assertIn("Bash(git commit:*)", rw["permissions"]["deny"])
        self.assertNotIn("WebFetch", rw["permissions"]["deny"])
        self.assertIn("WebFetch", rw["permissions"]["allow"])
        brief = backend.stdin_path.read_text(encoding="utf-8")
        self.assertTrue(brief.startswith("do not run git commit"))

    def test_linked_worktree_git_dirs_denied_and_only_own_temp_dir_writable(self):
        root = Path(self._tmp.name)
        main, wt = root / "main", root / "linked"
        git = lambda *a: subprocess.run(["git", *a], check=True, capture_output=True)
        git("init", "-q", str(main))
        git("-C", str(main), "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "i")
        git("-C", str(main), "worktree", "add", "-q", str(wt))
        self.cwd, self.prompt = wt, "## Goal\nx\n"  # roundtable seats: no Temp dir line, no run.json temp_dir
        (self.run_dir / "run.json").write_text(json.dumps({"group": "roundtable"}), encoding="utf-8")
        with mock.patch.dict("os.environ", {"CLAUDE_BIN": "claude", "AGY_GUARD_ALLOWED_DIRS": str(root)}), \
                mock.patch("platform_ops.temp_dir", return_value=root / "systmp"):
            get_backend("claude").build_cmd(self.prompt, None, None, None, "claude-opus-5-5", "high",
                                            wt, self.run_dir, self.turn_dir)
        fs = json.loads((self.run_dir / "claude-settings.json").read_text(encoding="utf-8"))["sandbox"]["filesystem"]
        common = (main / ".git").resolve().as_posix()
        self.assertIn(common, fs["denyWrite"])
        self.assertIn(f"{common}/worktrees/linked", fs["denyWrite"])
        own = (root / "systmp" / "compass" / "_unlinked" / "run").resolve().as_posix()
        self.assertEqual(fs["allowWrite"][0], own)
        self.assertNotIn(root.resolve().as_posix(), fs["allowWrite"])
        self.assertNotIn((root / "systmp").resolve().as_posix(), fs["allowWrite"])

    def test_stream_fills_receipt_fields_and_run_history_steps(self):
        backend = get_backend("claude")
        proc = StreamProcessor(task_id="c1", run_dir=self.run_dir, cwd=self.cwd,
                               output_dir=self.turn_dir, backend=backend)
        summary = RunSummary(proc, {"run_id": "c1"})
        for ev in STREAM:
            proc.feed_line(json.dumps(ev))
        payload = proc.finalize(exit_code=0)
        self.assertEqual(payload["status"], "SUCCESS")
        self.assertEqual(payload["conversation_id"], SID)
        self.assertEqual(payload["response"], "## Receipt\nVERDICT: PASS")
        self.assertEqual(payload["num_turns"], 3)
        self.assertEqual(payload["usage"], {"input_tokens": 115, "output_tokens": 7, "cached_input_tokens": 100})
        self.assertEqual((summary.steps, summary.last_command), (1, "uv run pytest -q tests/x.py"))
        with mock.patch("agy_task.backends.claude.auto_commit"):
            backend.post_turn(self.cwd, self.run_dir, self.turn_dir, payload, "c1", None)
        self.assertIn("Write /data/x", payload["warning"])

        stream = self.turn_dir / "stream.ndjson"
        self.assertEqual(infer_tool_from_stream(stream), "claude")
        steps, commands, errors = _parse_stream(stream)
        self.assertEqual(len(steps), 1)
        self.assertEqual((steps[0]["tool_name"], steps[0]["state"]), ("bash", "DONE"))
        self.assertAlmostEqual(steps[0]["duration"], 4.5, places=2)
        self.assertEqual(commands, ["uv run pytest -q tests/x.py || 1 passed"])
        self.assertEqual(errors, [])

    def test_usage_limit_is_an_error_and_counts_as_quota(self):
        backend = get_backend("claude")
        proc = StreamProcessor(task_id="c2", run_dir=self.run_dir, cwd=self.cwd,
                               output_dir=self.turn_dir, backend=backend)
        proc.feed_line(json.dumps({"type": "result", "session_id": SID, "is_error": True,
                                   "result": "Claude AI usage limit reached", "api_error_status": 429}))
        payload = proc.finalize(exit_code=1)
        self.assertEqual(payload["status"], "ERROR")
        self.assertTrue(backend.is_quota_exhausted(payload["status"], 1, payload["error"], "", payload))
        self.assertFalse(backend.is_quota_exhausted("ERROR", 1, "claude: exit 1: boom", "", {}))


class ExplicitModelGuardTest(unittest.TestCase):
    def test_backend_refuses_missing_model(self):
        from agy_task import runner
        backend = runner.get_backend("claude")
        with self.assertRaises(ValueError):
            backend.build_cmd("p", None, None, None, None, None, Path("."), Path("."), Path("."))


if __name__ == "__main__":
    unittest.main()
