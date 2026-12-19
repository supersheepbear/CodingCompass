import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import typing
import unittest

try:
    from .helpers import run_cli
except ImportError:
    from helpers import run_cli

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
AGY_TASK_PY = (SCRIPTS_DIR / "agy-task.py").resolve()
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))


class TestDismissCLI(unittest.TestCase):
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_dismiss_"))
        self.runs_dir = self.temp_dir / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.orig_env = os.environ.copy()
        os.environ["CODING_COMPASS_TEST"] = "1"
        os.environ.pop("AGY_TASK_RUN_ID", None)
        os.environ.pop("CLAUDE_CODE_SESSION_ID", None)
        os.environ.pop("CLAUDE_SESSION_ID", None)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.orig_env)
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def _run_cli(self, args: list[str]) -> subprocess.CompletedProcess:
        return run_cli(args, cwd=self.temp_dir)

    def _create_run(self, run_id: str, turn_count: int = 1) -> Path:
        run_dir = self.runs_dir / run_id
        run_dir.mkdir(parents=True, exist_ok=True)
        turns_dir = run_dir / "turns"
        turns_dir.mkdir(parents=True, exist_ok=True)
        for t in range(1, turn_count + 1):
            td = turns_dir / f"{t:03d}"
            td.mkdir(parents=True, exist_ok=True)
            (td / "result.json").write_text(json.dumps({"status": "SUCCESS"}), encoding="utf-8")
        run_meta = {
            "run_id": run_id,
            "title": run_id,
            "turn_count": turn_count,
            "parent_session_id": "test-session",
        }
        (run_dir / "run.json").write_text(json.dumps(run_meta, indent=2), encoding="utf-8")
        return run_dir

    def test_dismiss_without_why_fails(self):
        self._create_run("run-1")
        res = self._run_cli(["dismiss", "--id", "run-1", "--runs-dir", str(self.runs_dir)])
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("why", (res.stderr + res.stdout).lower())

    def test_dismiss_with_empty_why_fails(self):
        self._create_run("run-1")
        res = self._run_cli(["dismiss", "--id", "run-1", "--why", "   ", "--runs-dir", str(self.runs_dir)])
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("why", (res.stderr + res.stdout).lower())

    def test_dismiss_reason_alias_marks_run(self):
        self._create_run("run-1")
        res = self._run_cli([
            "dismiss",
            "--id", "run-1",
            "--reason", "handled via alias in test",
            "--runs-dir", str(self.runs_dir),
        ])
        self.assertEqual(res.returncode, 0, f"CLI error: {res.stderr}")

        run_json = json.loads((self.runs_dir / "run-1" / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(run_json["dismissed"]["why"], "handled via alias in test")

    def test_dismiss_usage_error_first_line_says_not_marked(self):
        self._create_run("run-1")
        res = self._run_cli([
            "dismiss",
            "--id", "run-1",
            "--unknown-option", "x",
            "--runs-dir", str(self.runs_dir),
        ])
        self.assertEqual(res.returncode, 2, f"unexpected output: {res.stderr}")
        first_line = res.stderr.splitlines()[0]
        self.assertIn("the run was NOT marked", first_line)
        self.assertIn("agy-task.py dismiss", first_line)
        self.assertIn("--why", first_line)

        run_json = json.loads((self.runs_dir / "run-1" / "run.json").read_text(encoding="utf-8"))
        self.assertNotIn("dismissed", run_json)

    def test_dismiss_unknown_option_with_required_args_says_not_marked(self):
        self._create_run("run-1")
        res = self._run_cli([
            "dismiss",
            "--id", "run-1",
            "--why", "handled in test",
            "--parnet", "x",
            "--runs-dir", str(self.runs_dir),
        ])
        self.assertEqual(res.returncode, 2, f"unexpected output: {res.stderr}")
        first_line = res.stderr.splitlines()[0]
        self.assertIn("the run was NOT marked", first_line)
        self.assertIn("agy-task.py dismiss", first_line)
        self.assertIn("--why", first_line)

        run_json = json.loads((self.runs_dir / "run-1" / "run.json").read_text(encoding="utf-8"))
        self.assertNotIn("dismissed", run_json)

    def test_dismiss_run_annotations_resolve(self):
        from agy_task.dismiss import dismiss_run

        hints = typing.get_type_hints(dismiss_run)
        self.assertEqual(hints["repo_root"], Path | str | None)

    def test_dismiss_missing_run_fails(self):
        res = self._run_cli([
            "dismiss",
            "--id", "absent-run",
            "--why", "handled in test",
            "--runs-dir", str(self.runs_dir),
        ])
        self.assertEqual(res.returncode, 1, f"unexpected output: {res.stderr}")
        self.assertIn("Run folder not found", res.stderr)

    def test_dismiss_single_run_writes_field_and_records_decision(self):
        self._create_run("run-1", turn_count=2)
        res = self._run_cli([
            "dismiss",
            "--id", "run-1",
            "--why", "supervisor handled in test",
            "--runs-dir", str(self.runs_dir),
        ])
        self.assertEqual(res.returncode, 0, f"CLI error: {res.stderr}")

        run_json = json.loads((self.runs_dir / "run-1" / "run.json").read_text(encoding="utf-8"))
        self.assertIn("dismissed", run_json)
        dismissed = run_json["dismissed"]
        self.assertEqual(dismissed["why"], "supervisor handled in test")
        self.assertEqual(dismissed["turn"], 2)
        self.assertIn("at", dismissed)

        # Check decision record
        decisions_file = self.runs_dir / "_plans" / "test-session" / "decisions.jsonl"
        self.assertTrue(decisions_file.exists())
        records = [json.loads(line) for line in decisions_file.read_text(encoding="utf-8").strip().splitlines()]
        self.assertTrue(any(r.get("kind") == "note" and r.get("run_id") == "run-1" and "supervisor handled" in r.get("why", "") for r in records))

    def test_dismiss_multiple_runs(self):
        self._create_run("run-a", turn_count=1)
        self._create_run("run-b", turn_count=3)
        res = self._run_cli([
            "dismiss",
            "--id", "run-a",
            "--id", "run-b",
            "--why", "bulk cleared",
            "--runs-dir", str(self.runs_dir),
        ])
        self.assertEqual(res.returncode, 0, f"CLI error: {res.stderr}")

        meta_a = json.loads((self.runs_dir / "run-a" / "run.json").read_text(encoding="utf-8"))
        meta_b = json.loads((self.runs_dir / "run-b" / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(meta_a["dismissed"]["turn"], 1)
        self.assertEqual(meta_b["dismissed"]["turn"], 3)
        self.assertEqual(meta_a["dismissed"]["why"], "bulk cleared")
        self.assertEqual(meta_b["dismissed"]["why"], "bulk cleared")


if __name__ == "__main__":
    unittest.main()
