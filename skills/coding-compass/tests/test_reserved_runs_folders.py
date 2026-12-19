import io
import contextlib
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import importlib.util
spec_task = importlib.util.spec_from_file_location("agy_task", SCRIPTS_DIR / "agy-task.py")
agy_task = importlib.util.module_from_spec(spec_task)
spec_task.loader.exec_module(agy_task)

import run_history

try:
    from .helpers import slow
except ImportError:
    from helpers import slow


@slow
class TestReservedRunsFolders(unittest.TestCase):
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_reserved_runs_"))
        self.runs_dir = self.temp_dir / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.workspace = self.temp_dir / "workspace"
        self.workspace.mkdir(parents=True, exist_ok=True)

        # Create fake agy script for building run folders via agy-task.py
        self.fake_agy = self.temp_dir / "fake_agy.py"
        self.fake_agy.write_text(
            '''import sys
import json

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

print(json.dumps({"event": "init", "conversation_id": conv_id}))
print(json.dumps({
    "event": "result",
    "result": {
        "conversation_id": conv_id,
        "status": "SUCCESS",
        "response": f"Done: {prompt[:20]}",
        "duration_seconds": 0.2,
        "num_turns": 1,
        "usage": {"total_tokens": 10}
    }
}))
sys.exit(0)
''',
            encoding="utf-8",
        )

        self.orig_env = os.environ.copy()
        os.environ["AGY_BIN"] = str(self.fake_agy)
        os.environ.pop("AGY_TASK_RUN_ID", None)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.orig_env)
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def _create_synthetic_environment(self):
        # 1. Step plan folder: _plans/<session>/plan.md
        plans_dir = self.runs_dir / "_plans" / "session-123"
        plans_dir.mkdir(parents=True, exist_ok=True)
        (plans_dir / "plan.md").write_text("# Step plan content\n- Step 1: do something\n", encoding="utf-8")

        # 2. Tickets cache folder: _tickets/<owner>__<repo>.json
        tickets_dir = self.runs_dir / "_tickets"
        tickets_dir.mkdir(parents=True, exist_ok=True)
        (tickets_dir / "owner__repo.json").write_text(
            json.dumps({"repo": "owner/repo", "tickets": [{"number": 1, "title": "Issue 1"}]}),
            encoding="utf-8",
        )

        # 3. Real run folder built through agy-task.py
        brief_file = self.workspace / "brief.md"
        brief_file.write_text("Implement feature", encoding="utf-8")

        class SpawnArgs:
            agent = "agy"
            id = "real-run-1"
            brief = str(brief_file)
            cwd = str(self.workspace)
            parent = None
            title = "Real Worker Run"
            timeout = None
            json_schema = None
            runs_dir = str(self.runs_dir)
            guard = False
            events = str(self.temp_dir / "events.jsonl")
            ticket = []
            group = "smoke"
            backend = "agy"
            model = None
            effort = None
            why = "synthetic env real run"

        with self.assertRaises(SystemExit) as cm:
            agy_task.cmd_spawn(SpawnArgs())
        self.assertEqual(cm.exception.code, 0)
        self.assertTrue((self.runs_dir / "real-run-1").is_dir())

    def test_helpers_identify_reserved_entries(self):
        self.assertTrue(run_history.is_reserved_runs_entry("_plans"))
        self.assertTrue(run_history.is_reserved_runs_entry("_tickets"))
        self.assertTrue(run_history.is_reserved_runs_entry("_custom_reserved"))
        self.assertFalse(run_history.is_reserved_runs_entry("real-run-1"))
        self.assertFalse(run_history.is_reserved_runs_entry("worker_task"))

        self.assertTrue(agy_task.is_reserved_runs_entry("_plans"))
        self.assertTrue(agy_task.is_reserved_runs_entry("_tickets"))
        self.assertTrue(agy_task.is_reserved_runs_entry("_x"))
        self.assertFalse(agy_task.is_reserved_runs_entry("real-run-1"))
        self.assertFalse(agy_task.is_reserved_runs_entry("worker_task"))

    def test_index_ignores_reserved_folders(self):
        self._create_synthetic_environment()

        # Check index (build_history)
        history = run_history.build_history(runs_dir=self.runs_dir)
        runs_by_id = history.get("runs", {})
        self.assertIn("real-run-1", runs_by_id)
        self.assertNotIn("_plans", runs_by_id)
        self.assertNotIn("_tickets", runs_by_id)

    def test_status_ignores_reserved_folders_in_listing(self):
        self._create_synthetic_environment()

        class StatusArgs:
            id = None
            runs_dir = str(self.runs_dir)

        out_io = io.StringIO()
        with contextlib.redirect_stdout(out_io):
            agy_task.cmd_status(StatusArgs())
        output = out_io.getvalue()

        self.assertIn("[real-run-1]", output)
        self.assertNotIn("_plans", output)
        self.assertNotIn("_tickets", output)

    def test_status_explicit_reserved_id_reports_error(self):
        self._create_synthetic_environment()

        class StatusArgsReserved:
            id = "_plans"
            runs_dir = str(self.runs_dir)

        err_io = io.StringIO()
        with contextlib.redirect_stderr(err_io):
            with self.assertRaises(SystemExit) as cm:
                agy_task.cmd_status(StatusArgsReserved())
            self.assertEqual(cm.exception.code, 1)
        err = err_io.getvalue()
        self.assertIn("reserved", err.lower())
        self.assertIn("_plans", err)

        class StatusArgsReservedX:
            id = "_x"
            runs_dir = str(self.runs_dir)

        err_io2 = io.StringIO()
        with contextlib.redirect_stderr(err_io2):
            with self.assertRaises(SystemExit) as cm:
                agy_task.cmd_status(StatusArgsReservedX())
            self.assertEqual(cm.exception.code, 1)
        err2 = err_io2.getvalue()
        self.assertIn("reserved", err2.lower())
        self.assertIn("_x", err2)

    def test_wait_ignores_reserved_folders_and_succeeds_on_real_run(self):
        self._create_synthetic_environment()

        # wait for real run succeeds
        rc = agy_task.wait_for_runs(
            target_ids=["real-run-1"],
            runs_dir=self.runs_dir,
            poll_interval=0.01,
            start_grace_sec=0.1,
        )
        self.assertEqual(rc, 0)

    def test_wait_explicit_reserved_id_reports_error(self):
        self._create_synthetic_environment()

        err_io = io.StringIO()
        with contextlib.redirect_stderr(err_io):
            rc = agy_task.wait_for_runs(
                target_ids=["_plans"],
                runs_dir=self.runs_dir,
                timeout_sec=0.2,
                poll_interval=0.01,
                start_grace_sec=0.1,
            )
            self.assertEqual(rc, 1)
        err = err_io.getvalue()
        self.assertIn("reserved", err.lower())
        self.assertIn("_plans", err)

    def test_cli_subprocess_status_and_wait_reserved_ids(self):
        self._create_synthetic_environment()

        import subprocess

        # status --id _x
        proc_status = subprocess.run(
            [
                sys.executable,
                str(SCRIPTS_DIR / "agy-task.py"),
                "status",
                "--id",
                "_x",
                "--runs-dir",
                str(self.runs_dir),
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc_status.returncode, 1)
        self.assertIn("reserved", proc_status.stderr.lower())
        self.assertIn("_x", proc_status.stderr)

        # wait --id _plans
        proc_wait = subprocess.run(
            [
                sys.executable,
                str(SCRIPTS_DIR / "agy-task.py"),
                "wait",
                "--id",
                "_plans",
                "--runs-dir",
                str(self.runs_dir),
                "--timeout",
                "1s",
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc_wait.returncode, 1)
        self.assertIn("reserved", proc_wait.stderr.lower())
        self.assertIn("_plans", proc_wait.stderr)


if __name__ == "__main__":
    unittest.main()
