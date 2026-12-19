import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

try:
    from .helpers import run_cli, spawn_cmd, create_fake_agy, create_finished_run, slow
except ImportError:
    from helpers import run_cli, spawn_cmd, create_fake_agy, create_finished_run, slow


SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
AGY_TASK_PY = (SCRIPTS_DIR / "agy-task.py").resolve()


class TestWhyAndDecisions(unittest.TestCase):
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_why_"))
        self.cwd_dir = self.temp_dir / "worker_ws"
        self.cwd_dir.mkdir(parents=True, exist_ok=True)
        self.runs_dir = self.temp_dir / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)

        self.fake_agy = create_fake_agy(self.temp_dir / "fake_agy.py")
        self.orig_env = os.environ.copy()
        os.environ["AGY_BIN"] = str(self.fake_agy)
        os.environ["CODING_COMPASS_TEST"] = "1"
        os.environ.pop("AGY_TASK_RUN_ID", None)
        os.environ.pop("CLAUDE_CODE_SESSION_ID", None)
        os.environ.pop("CLAUDE_SESSION_ID", None)

        self.brief_file = self.cwd_dir / "brief.md"
        self.brief_file.write_text(
            "## Goal\nTest\n## Why\nTesting why\n## Current state\nInit\n## Completion criteria\n- ok\n## Validation\nbreadth: smallest\n",
            encoding="utf-8",
        )

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.orig_env)
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def _run_cli(self, args: list[str]) -> subprocess.CompletedProcess:
        return run_cli(args, cwd=self.cwd_dir)

    def test_spawn_missing_why_fails_code_2(self):
        res = self._run_cli((spawn_cmd(
            id='test-w-1',
            brief=self.brief_file,
            cwd=self.cwd_dir,
            runs_dir=self.runs_dir,
            no_guard=True,
            no_account_check=True,
            why=None,
        ))[2:])
        self.assertEqual(res.returncode, 2)
        self.assertIn("--why", res.stderr + res.stdout)

    def test_spawn_empty_why_fails_code_2(self):
        res = self._run_cli((spawn_cmd(
            id='test-w-2',
            brief=self.brief_file,
            cwd=self.cwd_dir,
            runs_dir=self.runs_dir,
            why='   ',
            no_guard=True,
            no_account_check=True,
        ))[2:])
        self.assertEqual(res.returncode, 2)
        self.assertIn("--why", res.stderr + res.stdout)

    def test_resume_missing_why_fails_code_2(self):
        create_finished_run(self.runs_dir, "test-res-1")
        res = self._run_cli([
            "resume",
            "--id", "test-res-1",
            "--brief", "resuming",
            "--runs-dir", str(self.runs_dir),
            "--no-guard",
            "--no-account-check",
        ])
        self.assertEqual(res.returncode, 2)
        self.assertIn("--why", res.stderr + res.stdout)

    def test_resume_empty_why_fails_code_2(self):
        create_finished_run(self.runs_dir, "test-res-2")
        res = self._run_cli([
            "resume",
            "--id", "test-res-2",
            "--brief", "resuming",
            "--runs-dir", str(self.runs_dir),
            "--why", "",
            "--no-guard",
            "--no-account-check",
            "--foreground",
        ])
        self.assertEqual(res.returncode, 2)
        self.assertIn("--why", res.stderr + res.stdout)

    def test_integrate_missing_why_fails_code_2(self):
        res = self._run_cli([
            "integrate",
            "--worktree", str(self.cwd_dir),
            "--branch", "task/foo",
        ])
        self.assertEqual(res.returncode, 2)
        self.assertIn("--why", res.stderr + res.stdout)

    def test_integrate_empty_why_fails_code_2(self):
        res = self._run_cli([
            "integrate",
            "--worktree", str(self.cwd_dir),
            "--branch", "task/foo",
            "--why", "  ",
        ])
        self.assertEqual(res.returncode, 2)
        self.assertIn("--why", res.stderr + res.stdout)

    @slow
    def test_spawn_records_decision_in_session_dir(self):
        os.environ["CLAUDE_CODE_SESSION_ID"] = "session-123"
        res = self._run_cli((spawn_cmd(
            id='spawn-rec-1',
            brief=self.brief_file,
            cwd=self.cwd_dir,
            runs_dir=self.runs_dir,
            ticket='owner/repo#42',
            why='implementing auth feature',
            no_guard=True,
            no_account_check=True,
        ))[2:])
        self.assertEqual(res.returncode, 0, f"Spawn failed: {res.stderr}")

        dec_file = self.runs_dir / "_plans" / "session-123" / "decisions.jsonl"
        self.assertTrue(dec_file.exists(), f"Decisions file not found at {dec_file}")

        lines = [json.loads(line) for line in dec_file.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertEqual(len(lines), 1)
        rec = lines[0]
        self.assertEqual(rec["kind"], "spawn")
        self.assertEqual(rec["run_id"], "spawn-rec-1")
        self.assertEqual(rec["tickets"], ["owner/repo#42"])
        self.assertEqual(rec["why"], "implementing auth feature")
        self.assertIn("ts", rec)

    @slow
    def test_spawn_unlinked_session_dir(self):
        # No session ID in env or args
        res = self._run_cli((spawn_cmd(
            id='spawn-rec-unlinked',
            brief=self.brief_file,
            cwd=self.cwd_dir,
            runs_dir=self.runs_dir,
            why='independent task',
            group='smoke',
            no_guard=True,
            no_account_check=True,
        ))[2:])
        self.assertEqual(res.returncode, 0, f"Spawn failed: {res.stderr}")

        dec_file = self.runs_dir / "_plans" / "_unlinked" / "decisions.jsonl"
        self.assertTrue(dec_file.exists(), f"Decisions file not found at {dec_file}")
        rec = json.loads(dec_file.read_text(encoding="utf-8").strip())
        self.assertEqual(rec["why"], "independent task")

    @slow
    def test_resume_records_decision(self):
        create_finished_run(
            self.runs_dir,
            "res-rec-1",
            parent_session_id="session-res-999",
            ticket_links=[{"repo": "owner/repo", "number": 10}],
        )
        res = self._run_cli([
            "resume",
            "--id", "res-rec-1",
            "--brief", "second turn",
            "--runs-dir", str(self.runs_dir),
            "--why", "fixing review feedback",
            "--no-guard",
            "--no-account-check",
            "--foreground",
        ])
        self.assertEqual(res.returncode, 0, f"Resume failed: {res.stderr}")

        dec_file = self.runs_dir / "_plans" / "session-res-999" / "decisions.jsonl"
        self.assertTrue(dec_file.exists(), f"Decisions file not found at {dec_file}")
        rec = json.loads(dec_file.read_text(encoding="utf-8").strip())
        self.assertEqual(rec["kind"], "resume")
        self.assertEqual(rec["run_id"], "res-rec-1")
        self.assertEqual(rec["tickets"], ["owner/repo#10"])
        self.assertEqual(rec["why"], "fixing review feedback")

    def test_note_command(self):
        os.environ["CLAUDE_SESSION_ID"] = "session-note"
        res = self._run_cli([
            "note",
            "--why", "chose sqlite over postgres for tests",
            "--runs-dir", str(self.runs_dir),
            "--ticket", "owner/repo#55",
        ])
        self.assertEqual(res.returncode, 0, f"Note failed: {res.stderr}")

        dec_file = self.runs_dir / "_plans" / "session-note" / "decisions.jsonl"
        self.assertTrue(dec_file.exists(), f"Decisions file not found at {dec_file}")
        rec = json.loads(dec_file.read_text(encoding="utf-8").strip())
        self.assertEqual(rec["kind"], "note")
        self.assertIsNone(rec["run_id"])
        self.assertEqual(rec["tickets"], ["owner/repo#55"])
        self.assertEqual(rec["why"], "chose sqlite over postgres for tests")

    def test_parent_arg_overrides_session_id(self):
        os.environ["CLAUDE_CODE_SESSION_ID"] = "env-session"
        res = self._run_cli([
            "note",
            "--parent", "custom-parent-session",
            "--why", "parent override test",
            "--runs-dir", str(self.runs_dir),
        ])
        self.assertEqual(res.returncode, 0, f"Note failed: {res.stderr}")

        dec_file = self.runs_dir / "_plans" / "custom-parent-session" / "decisions.jsonl"
        self.assertTrue(dec_file.exists(), f"Decisions file not found at {dec_file}")


class TestDecisionsNeverTouchRealHistory(unittest.TestCase):
    def test_test_env_skips_real_runs_dir(self):
        if str(SCRIPTS_DIR) not in sys.path:
            sys.path.insert(0, str(SCRIPTS_DIR))
        from agy_task.decisions import record_decision
        real = Path.home() / ".agent-runs"
        target = real / "_plans" / "zz-test-session-never" / "decisions.jsonl"
        self.assertTrue(os.environ.get("CODING_COMPASS_TEST"))
        path = record_decision(real, "note", "must not be written", session_id="zz-test-session-never")
        self.assertEqual(path.resolve(), target.resolve())
        self.assertFalse(target.parent.exists())


if __name__ == "__main__":
    unittest.main()
