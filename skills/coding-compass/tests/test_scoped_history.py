import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
AGY_TASK_PY = SCRIPTS_DIR / "agy-task.py"

import importlib.util
spec = importlib.util.spec_from_file_location("agy_task", AGY_TASK_PY)
agy_task = importlib.util.module_from_spec(spec)
spec.loader.exec_module(agy_task)

try:
    from .helpers import slow
except ImportError:
    from helpers import slow


def _run_cli(*args, env=None):
    return subprocess.run(
        [sys.executable, str(AGY_TASK_PY), *args],
        capture_output=True, text=True, encoding="utf-8", env=env,
    )


@slow
class TestScopedHistory(unittest.TestCase):
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_scoped_history_"))
        self.runs_dir = self.temp_dir / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.workspace = self.temp_dir / "workspace"
        self.workspace.mkdir(parents=True, exist_ok=True)
        self.claude_projects_dir = self.temp_dir / "claude_projects"
        self.claude_projects_dir.mkdir(parents=True, exist_ok=True)

        # Create fake agy script that echoes prompt in reply or uses static reply
        self.fake_agy = self.temp_dir / "fake_agy.py"
        self.fake_agy.write_text(
            '''import sys
import json
import os

args = sys.argv[1:]
conv_id = "conv-fake-1"
for i, arg in enumerate(args):
    if arg == "--conversation" and i + 1 < len(args):
        conv_id = args[i + 1]

prompt = ""
if "-p" in args:
    p_idx = args.index("-p")
    if p_idx + 1 < len(args):
        prompt = args[p_idx + 1]

static_reply = os.environ.get("FAKE_AGY_STATIC_REPLY")
if static_reply:
    reply_text = static_reply
else:
    reply_prefix = os.environ.get("FAKE_AGY_REPLY_PREFIX", "Reply to: ")
    reply_text = f"{reply_prefix}{prompt.strip()}"

print(json.dumps({"event": "init", "conversation_id": conv_id}))
print(json.dumps({
    "event": "result",
    "result": {
        "conversation_id": conv_id,
        "status": "SUCCESS",
        "response": reply_text,
        "duration_seconds": 0.1,
        "num_turns": 1,
        "usage": {"total_tokens": 10}
    }
}))
sys.exit(0)
''',
            encoding="utf-8",
        )

        self.orig_env = os.environ.copy()
        # Chinese run titles require the child writer and pipe reader to agree.
        os.environ["PYTHONIOENCODING"] = "utf-8"
        os.environ.pop("CLAUDE_CODE_SESSION_ID", None)
        os.environ.pop("AGY_TASK_RUN_ID", None)
        os.environ["AGY_BIN"] = str(self.fake_agy)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.orig_env)
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def _spawn_run(self, run_id: str, brief_text: str, parent: str = None, reply_prefix: str = None, static_reply: str = None):
        brief_file = self.workspace / f"{run_id}_brief.md"
        brief_file.write_text(brief_text, encoding="utf-8")
        class DummyArgs: agent = "agy"
        args = DummyArgs()
        args.id = run_id
        args.brief = str(brief_file)
        args.cwd = str(self.workspace)
        args.parent = parent
        args.title = f"Title for {run_id}"
        args.timeout = None
        args.json_schema = None
        args.runs_dir = str(self.runs_dir)
        args.guard = False
        args.events = str(self.temp_dir / "events.jsonl")
        args.why = f"spawn {run_id}"
        args.group = "smoke"
        if static_reply:
            os.environ["FAKE_AGY_STATIC_REPLY"] = static_reply
        else:
            os.environ.pop("FAKE_AGY_STATIC_REPLY", None)
        if reply_prefix:
            os.environ["FAKE_AGY_REPLY_PREFIX"] = reply_prefix
        else:
            os.environ.pop("FAKE_AGY_REPLY_PREFIX", None)
        with self.assertRaises(SystemExit) as cm:
            agy_task.cmd_spawn(args)
        self.assertEqual(cm.exception.code, 0)

    def _resume_run(self, run_id: str, prompt_text: str, reply_prefix: str = None, static_reply: str = None):
        prompt_file = self.workspace / f"{run_id}_prompt.md"
        prompt_file.write_text(prompt_text, encoding="utf-8")
        class DummyArgs: agent = "agy"
        args = DummyArgs()
        args.id = run_id
        args.prompt = str(prompt_file)
        args.cwd = str(self.workspace)
        args.timeout = None
        args.runs_dir = str(self.runs_dir)
        args.guard = False
        args.events = str(self.temp_dir / "events.jsonl")
        args.why = f"resume {run_id}"
        if static_reply:
            os.environ["FAKE_AGY_STATIC_REPLY"] = static_reply
        else:
            os.environ.pop("FAKE_AGY_STATIC_REPLY", None)
        if reply_prefix:
            os.environ["FAKE_AGY_REPLY_PREFIX"] = reply_prefix
        else:
            os.environ.pop("FAKE_AGY_REPLY_PREFIX", None)
        with self.assertRaises(SystemExit) as cm:
            agy_task.cmd_resume(args)
        self.assertEqual(cm.exception.code, 0)

    def test_missing_id_exits_nonzero_with_message(self):
        """When neither --id nor AGY_TASK_RUN_ID is set, exit non-zero with a clear message."""
        res = _run_cli("status", "--history", "--runs-dir", str(self.runs_dir))
        self.assertNotEqual(res.returncode, 0)
        combined_output = res.stderr + res.stdout
        self.assertTrue(
            "run id" in combined_output.lower() or "agy_task_run_id" in combined_output.lower(),
            f"Expected error message mentioning run ID or AGY_TASK_RUN_ID, got: {combined_output}",
        )

    def test_nonexistent_run_id_exits_nonzero(self):
        """When --id is specified but does not exist in runs_dir, exit non-zero."""
        res = _run_cli("status", "--history", "--id", "no-such-run", "--runs-dir", str(self.runs_dir))
        self.assertNotEqual(res.returncode, 0)
        combined = res.stderr + res.stdout
        self.assertIn("no-such-run", combined)

    def test_env_based_id(self):
        """When --id is omitted, read AGY_TASK_RUN_ID from environment."""
        self._spawn_run("worker-from-env", "Env worker brief")
        env = os.environ.copy()
        env["AGY_TASK_RUN_ID"] = "worker-from-env"
        res = _run_cli("status", "--history", "--runs-dir", str(self.runs_dir), env=env)
        self.assertEqual(res.returncode, 0, f"Failed with: {res.stderr}")
        self.assertIn("worker-from-env", res.stdout)
        self.assertIn("Env worker brief", res.stdout)

    def test_scoped_history_inclusion_and_exclusion_text(self):
        """Verify inclusion of (a) own turns, (b) parent worker briefs, (c) child latest reply,
        and EXCLUSION of parent replies, supervisor transcript, siblings, unrelated runs, and child briefs."""

        # 1. Setup supervisor transcript with human chat in claude projects dir
        proj_dir = self.claude_projects_dir / "test-proj"
        proj_dir.mkdir(parents=True, exist_ok=True)
        transcript_file = proj_dir / "session-super-1.jsonl"
        transcript_lines = [
            json.dumps({"type": "user", "message": {"content": "SECRET HUMAN SUPERVISOR CHAT: Build the rocket ship"}}),
            json.dumps({"type": "assistant", "message": {"content": "SECRET SUPERVISOR ASSISTANT CHAT: Delegating to worker"}}),
        ]
        transcript_file.write_text("\n".join(transcript_lines) + "\n", encoding="utf-8")

        # 2. Spawn parent worker linked to supervisor session
        os.environ["CLAUDE_CODE_SESSION_ID"] = "session-super-1"
        self._spawn_run("parent-worker", "Parent worker brief turn 1", static_reply="SECRET PARENT REPLY 1: done")
        self._resume_run("parent-worker", "Parent worker brief turn 2", static_reply="SECRET PARENT REPLY 2: done")
        os.environ.pop("CLAUDE_CODE_SESSION_ID", None)

        # 3. Spawn target worker with parent parent-worker
        self._spawn_run("target-worker", "Target worker brief turn 1", parent="parent-worker", static_reply="Target reply 1: done")
        self._resume_run("target-worker", "Target worker brief turn 2", static_reply="Target reply 2: done")

        # 4. Spawn sibling worker with parent parent-worker
        self._spawn_run("sibling-worker", "Sibling brief: CSS styles", parent="parent-worker", static_reply="SECRET SIBLING REPLY: done")

        # 5. Spawn child-1 worker with parent target-worker (2 turns)
        self._spawn_run("child-1", "Child 1 brief turn 1: setup db", parent="target-worker", static_reply="Child 1 old reply: db initialized")
        self._resume_run("child-1", "Child 1 brief turn 2: setup migrations", static_reply="CHILD 1 LATEST REPLY: migrations done")

        # 6. Spawn child-2 worker with parent target-worker (1 turn)
        self._spawn_run("child-2", "Child 2 brief: setup redis", parent="target-worker", static_reply="CHILD 2 LATEST REPLY: redis ready")

        # 7. Spawn unrelated worker
        self._spawn_run("unrelated-worker", "Unrelated brief: check logs", static_reply="SECRET UNRELATED REPLY: done")

        # Run agy-task status --history for target-worker
        res = _run_cli("status", "--history", "--id", "target-worker", "--runs-dir", str(self.runs_dir))
        self.assertEqual(res.returncode, 0, f"History command failed: {res.stderr}")
        out = res.stdout

        # === Assert INCLUSIONS ===
        self.assertIn("Target worker brief turn 1", out)
        self.assertIn("Target reply 1:", out)
        self.assertIn("Target worker brief turn 2", out)
        self.assertIn("Target reply 2:", out)
        self.assertIn("SUCCESS", out)
        # (b) Parent run briefs ONLY
        self.assertIn("Parent worker brief turn 1", out)
        self.assertIn("Parent worker brief turn 2", out)
        # (c) Child latest replies and status
        self.assertIn("CHILD 1 LATEST REPLY:", out)
        self.assertIn("CHILD 2 LATEST REPLY:", out)

        # === Assert EXCLUSIONS ===
        for secret in [
            "SECRET PARENT REPLY 1", "SECRET PARENT REPLY 2", "SECRET HUMAN SUPERVISOR CHAT",
            "SECRET SUPERVISOR ASSISTANT CHAT", "sibling-worker", "Sibling brief",
            "SECRET SIBLING REPLY", "unrelated-worker", "Unrelated brief",
            "SECRET UNRELATED REPLY", "Child 1 brief turn 1", "Child 1 brief turn 2",
            "Child 2 brief", "Child 1 old reply"
        ]:
            self.assertNotIn(secret, out)

    def test_scoped_history_json_format(self):
        """Verify --format json outputs structured data conforming to scope rules."""
        self._spawn_run("p-run", "P brief 1", reply_prefix="SECRET P REPLY: ")
        self._spawn_run("c-run", "C brief 1", parent="p-run", reply_prefix="C reply 1: ")
        self._spawn_run("sub-run", "Sub brief 1", parent="c-run", reply_prefix="Sub reply 1: ")
        self._resume_run("sub-run", "Sub prompt 2", reply_prefix="SUB LATEST REPLY: ")

        res = _run_cli("status", "--history", "--id", "c-run", "--runs-dir", str(self.runs_dir), "--format", "json")
        self.assertEqual(res.returncode, 0, f"Failed: {res.stderr}")
        data = json.loads(res.stdout)

        self.assertEqual(data["run_id"], "c-run")
        self.assertEqual(data["status"], "SUCCESS")

        # Parent worker briefs
        self.assertIsNotNone(data["parent"])
        self.assertEqual(data["parent"]["run_id"], "p-run")
        self.assertEqual(len(data["parent"]["briefs"]), 1)
        self.assertIn("P brief 1", data["parent"]["briefs"][0]["brief"])
        self.assertNotIn("SECRET P REPLY", json.dumps(data))

        # This run's turns
        self.assertEqual(len(data["turns"]), 1)
        self.assertIn("C brief 1", data["turns"][0]["brief"])
        self.assertIn("C reply 1:", data["turns"][0]["reply"])

        # Children
        self.assertEqual(len(data["children"]), 1)
        self.assertEqual(data["children"][0]["run_id"], "sub-run")
        self.assertEqual(data["children"][0]["turn_num"], 2)
        self.assertIn("SUB LATEST REPLY:", data["children"][0]["reply"])
        self.assertNotIn("Sub reply 1:", json.dumps(data))

    def test_text_truncation_with_note(self):
        """Verify configurable --max-chars truncates long briefs/replies with a note."""
        long_text = "X" * 300
        self._spawn_run("long-worker", long_text)

        res = _run_cli("status", "--history", "--id", "long-worker", "--runs-dir", str(self.runs_dir), "--max-chars", "100")
        self.assertEqual(res.returncode, 0, f"Failed: {res.stderr}")
        out = res.stdout
        self.assertIn("... [truncated", out)
        # Should not have all 300 consecutive X's
        self.assertNotIn("X" * 300, out)
        self.assertIn("X" * 100, out)

    def test_preview_uses_saved_body_offset_and_full_outputs_keep_header(self) -> None:
        body = "中文前言\n\n  ## Scope\nTask body after an indented heading"
        self._spawn_run(
            "headed-worker", body,
            static_reply="Done",
        )
        self._spawn_run("child-worker", "Child body", parent="headed-worker", static_reply="Done")
        args = ("status", "--history", "--id", "headed-worker", "--runs-dir", str(self.runs_dir))
        preview = _run_cli(*args)
        self.assertEqual(preview.returncode, 0, preview.stderr)
        self.assertIn(f"#### Brief\n{body}", preview.stdout)

        parent = _run_cli(
            "status", "--history", "--id", "child-worker", "--runs-dir", str(self.runs_dir),
        )
        self.assertEqual(parent.returncode, 0, parent.stderr)
        self.assertIn(f"### Turn 1 Brief\n{body}", parent.stdout)

        full = _run_cli(*args, "--max-chars", "0")
        self.assertEqual(full.returncode, 0, full.stderr)
        self.assertIn("Fresh implementation session.", full.stdout)

        raw = _run_cli(*args, "--format", "json")
        self.assertEqual(raw.returncode, 0, raw.stderr)
        stored_brief = json.loads(raw.stdout)["turns"][0]["brief"]
        self.assertIn("Fresh implementation session.", stored_brief)
        run_meta = self.runs_dir / "headed-worker" / "run.json"
        offset = json.loads(run_meta.read_text(encoding="utf-8"))["brief_body_offset"]
        self.assertTrue(stored_brief[offset:].startswith(body))

    def test_preview_of_saved_legacy_header_starts_at_headingless_task(self) -> None:
        from agy_task.briefs import WORKER_BRIEF_HEADER_END, get_reply_contract

        self._spawn_run("legacy-worker", "Body without a heading", static_reply="Done")
        saved = self.runs_dir / "legacy-worker" / "turns/001/brief.md"
        contract = get_reply_contract()
        legacy = saved.read_text(encoding="utf-8").replace(contract, "", 1)
        saved.write_text(legacy.replace(WORKER_BRIEF_HEADER_END, contract), encoding="utf-8")
        run_meta = self.runs_dir / "legacy-worker" / "run.json"
        metadata = json.loads(run_meta.read_text(encoding="utf-8"))
        metadata.pop("brief_body_offset", None)
        run_meta.write_text(json.dumps(metadata), encoding="utf-8")

        preview = _run_cli(
            "status", "--history", "--id", "legacy-worker", "--runs-dir", str(self.runs_dir),
        )
        self.assertEqual(preview.returncode, 0, preview.stderr)
        self.assertIn("#### Brief\nBody without a heading", preview.stdout)

    def test_root_worker_without_parent_worker(self):
        """When a worker has no parent worker run (e.g. root worker started by supervisor), parent is omitted/null."""
        self._spawn_run("root-worker", "Root brief")

        # In text format:
        res_text = _run_cli("status", "--history", "--id", "root-worker", "--runs-dir", str(self.runs_dir))
        self.assertEqual(res_text.returncode, 0)
        self.assertNotIn("Parent Briefs", res_text.stdout)

        # In JSON format:
        res_json = _run_cli("status", "--history", "--id", "root-worker", "--runs-dir", str(self.runs_dir), "--format", "json")
        self.assertEqual(res_json.returncode, 0)
        data = json.loads(res_json.stdout)
        self.assertIsNone(data["parent"])

    def test_history_subcommand_delegates_to_status_history(self):
        """Verify history subcommand delegates to status --history with identical output."""
        self._spawn_run("deleg-worker", "Delegated brief")
        res_status = _run_cli("status", "--history", "--id", "deleg-worker", "--runs-dir", str(self.runs_dir))
        res_history = _run_cli("history", "--id", "deleg-worker", "--runs-dir", str(self.runs_dir))
        self.assertEqual(res_status.returncode, 0)
        self.assertEqual(res_history.returncode, 0)
        self.assertEqual(res_status.stdout, res_history.stdout)


if __name__ == "__main__":
    unittest.main()
