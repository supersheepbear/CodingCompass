import contextlib
import io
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
    from .helpers import spawn_cmd, create_fake_agy, create_finished_run, slow
except ImportError:
    from helpers import spawn_cmd, create_fake_agy, create_finished_run, slow

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
AGY_TASK_PY = (SCRIPTS_DIR / "agy-task.py").resolve()
sys.path.insert(0, str(SCRIPTS_DIR))
from agy_task.cli import build_parser


class TestSpawnArguments(unittest.TestCase):
    def test_background_is_default_and_internal_host_flag_is_hidden(self):
        parser = build_parser()
        argv = ["spawn", "--id", "test", "--brief", "brief", "--cwd", ".", "--why", "test"]
        self.assertTrue(parser.parse_args(argv).detach)
        self.assertTrue(parser.parse_args(argv + ["--detach"]).detach)
        self.assertFalse(parser.parse_args(argv + ["--foreground"]).detach)
        self.assertEqual(parser.parse_args(argv + ["--_detach-host", "request.json"])._detach_host, "request.json")
        with self.assertRaises(SystemExit), contextlib.redirect_stdout(io.StringIO()) as output:
            parser.parse_args(["spawn", "--help"])
        for flag in ("--detach", "--foreground"):
            self.assertIn(flag, output.getvalue())
        self.assertNotIn("--_detach-host", output.getvalue())


@slow
class TestAgyTaskEntryPoint(unittest.TestCase):
    """Entry-point tests running agy-task.py by absolute path from a temp directory."""

    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_entrypoint_"))
        self.cwd_dir = self.temp_dir / "somewhere_else"
        self.cwd_dir.mkdir(parents=True, exist_ok=True)
        self.runs_dir = self.temp_dir / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)

        self.fake_agy = create_fake_agy(self.temp_dir / "fake_agy.py")
        self.orig_env = os.environ.copy()
        os.environ["AGY_BIN"] = str(self.fake_agy)
        os.environ.pop("AGY_TASK_RUN_ID", None)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.orig_env)
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_entrypoint_help_from_foreign_cwd(self):
        res = subprocess.run(
            [sys.executable, str(AGY_TASK_PY), "--help"],
            cwd=str(self.cwd_dir),
            capture_output=True,
            text=True,
        )
        self.assertEqual(res.returncode, 0, f"Help failed: {res.stderr}")
        self.assertIn("Deterministic agy task supervisor CLI", res.stdout)
        for subcmd in ("spawn", "resume", "status", "history", "wait", "integrate", "preflight"):
            self.assertIn(subcmd, res.stdout)

    def test_entrypoint_status_from_foreign_cwd(self):
        create_finished_run(self.runs_dir, "ep-worker-1", status="SUCCESS")
        res = subprocess.run(
            [sys.executable, str(AGY_TASK_PY), "status", "--runs-dir", str(self.runs_dir)],
            cwd=str(self.cwd_dir),
            capture_output=True,
            text=True,
        )
        self.assertEqual(res.returncode, 0, f"Status failed: {res.stderr}")
        self.assertIn("[ep-worker-1] status: SUCCESS", res.stdout)

    def test_entrypoint_history_from_foreign_cwd(self):
        create_finished_run(self.runs_dir, "ep-hist-1", status="SUCCESS")
        res = subprocess.run(
            [
                sys.executable,
                str(AGY_TASK_PY),
                "history",
                "--id",
                "ep-hist-1",
                "--runs-dir",
                str(self.runs_dir),
            ],
            cwd=str(self.cwd_dir),
            capture_output=True,
            text=True,
        )
        self.assertEqual(res.returncode, 0, f"History failed: {res.stderr}")
        self.assertIn("# Run History: ep-hist-1", res.stdout)

    def test_entrypoint_wait_from_foreign_cwd(self):
        res_file = create_finished_run(self.runs_dir, "ep-wait-1", status="SUCCESS")
        res = subprocess.run(
            [
                sys.executable,
                str(AGY_TASK_PY),
                "wait",
                "--id",
                "ep-wait-1",
                "--runs-dir",
                str(self.runs_dir),
                "--poll",
                "0.05",
            ],
            cwd=str(self.cwd_dir),
            capture_output=True,
            text=True,
        )
        self.assertEqual(res.returncode, 0, f"Wait failed: {res.stderr}")
        self.assertIn(f"[ep-wait-1] SUCCESS {res_file.resolve()}", res.stdout)

    def test_entrypoint_spawn_from_foreign_cwd(self):
        ws = self.temp_dir / "worker_ws"
        ws.mkdir(parents=True, exist_ok=True)
        brief = ws / "brief.md"
        brief.write_text("## Goal\nEntry point spawn test\n## Current state\nInit\n## Completion criteria\n- pass\n## Validation\nbreadth: smallest\n", encoding="utf-8")

        res = subprocess.run(
            spawn_cmd(
                id='ep-spawn-1',
                brief=brief,
                cwd=ws,
                runs_dir=self.runs_dir,
                why='testing entrypoint spawn',
                group='smoke',
                no_guard=True,
                no_account_check=True,
                foreground=True,
            ),
            cwd=str(self.cwd_dir),
            capture_output=True,
            text=True,
            env=os.environ,
        )
        self.assertEqual(res.returncode, 0, f"Spawn failed: {res.stderr}")
        self.assertIn("[ep-spawn-1] status: SUCCESS", res.stdout)

        # Verify run folder artifacts
        result_json = self.runs_dir / "ep-spawn-1" / "result.json"
        self.assertTrue(result_json.exists())
        data = json.loads(result_json.read_text(encoding="utf-8"))
        self.assertEqual(data.get("status"), "SUCCESS")
        self.assertEqual(data.get("conversation_id"), "conv-fake-1")

    def test_foreground_spawn_waits_and_returns_failure_code(self):
        gate = self.temp_dir / "release"
        started = self.temp_dir / "started"
        self.fake_agy.write_text(
            "import json, sys, time\nfrom pathlib import Path\n"
            f"Path({str(started)!r}).touch()\n"
            f"while not Path({str(gate)!r}).exists(): time.sleep(.02)\n"
            "print(json.dumps({'event': 'result', 'result': {'status': 'ERROR'}}))\n"
            "sys.exit(1)\n", encoding="utf-8")
        brief = self.temp_dir / "brief.md"
        brief.write_text("test", encoding="utf-8")
        proc = subprocess.Popen(spawn_cmd(id="foreground", brief=brief, cwd=self.cwd_dir,
            runs_dir=self.runs_dir, group="smoke", no_guard=True, no_account_check=True,
            foreground=True),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=os.environ)
        try:
            import time
            deadline = time.monotonic() + 8
            while not started.exists() and proc.poll() is None and time.monotonic() < deadline:
                time.sleep(.02)
            self.assertTrue(started.exists())
            self.assertIsNone(proc.poll())
            gate.touch()
            out, err = proc.communicate(timeout=8)
            self.assertEqual(proc.returncode, 1, err)
            self.assertIn("status: ERROR", out)
        finally:
            gate.touch()
            proc.communicate(timeout=8)


if __name__ == "__main__":
    unittest.main()
