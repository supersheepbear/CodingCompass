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
    from .helpers import run_cli, spawn_cmd, create_fake_agy, slow
except ImportError:
    from helpers import run_cli, spawn_cmd, create_fake_agy, slow


SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
AGY_TASK_PY = (SCRIPTS_DIR / "agy-task.py").resolve()


class TestRunGroup(unittest.TestCase):
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_group_"))
        self.cwd_dir = self.temp_dir / "worker_ws"
        self.cwd_dir.mkdir(parents=True, exist_ok=True)
        self.runs_dir = self.temp_dir / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)

        self.fake_agy = create_fake_agy(self.temp_dir / "fake_agy.py")
        self.orig_env = os.environ.copy()
        os.environ["AGY_BIN"] = str(self.fake_agy)
        os.environ["CODING_COMPASS_TEST"] = "1"
        os.environ.pop("AGY_TASK_RUN_ID", None)

        self.brief_file = self.cwd_dir / "brief.md"
        self.brief_file.write_text(
            "## Goal\nTest group\n## Why\nTesting group storage\n## Current state\nInit\n## Completion criteria\n- ok\n## Validation\nbreadth: smallest\n",
            encoding="utf-8",
        )

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.orig_env)
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def _run_cli(self, args: list[str]) -> subprocess.CompletedProcess:
        return run_cli(args, cwd=self.cwd_dir)

    @slow
    def test_spawn_with_group_stores_in_run_json(self):
        res = self._run_cli((spawn_cmd(
            id='group-run-1',
            brief=self.brief_file,
            cwd=self.cwd_dir,
            runs_dir=self.runs_dir,
            group='core-features',
            ticket='owner/repo#10',
            title='组测试',
            why='testing group flag',
            no_guard=True,
            no_account_check=True,
        ))[2:])
        self.assertEqual(res.returncode, 0, f"Spawn failed: {res.stderr}")

        run_json = self.runs_dir / "group-run-1" / "run.json"
        self.assertTrue(run_json.exists())
        data = json.loads(run_json.read_text(encoding="utf-8"))
        self.assertEqual(data.get("group"), "core-features")

    @slow
    def test_spawn_without_group_stores_null_in_run_json(self):
        res = self._run_cli((spawn_cmd(
            id='group-run-2',
            brief=self.brief_file,
            cwd=self.cwd_dir,
            runs_dir=self.runs_dir,
            ticket='owner/repo#10',
            title='组测试',
            why='testing no group',
            no_guard=True,
            no_account_check=True,
        ))[2:])
        self.assertEqual(res.returncode, 0, f"Spawn failed: {res.stderr}")

        run_json = self.runs_dir / "group-run-2" / "run.json"
        self.assertTrue(run_json.exists())
        data = json.loads(run_json.read_text(encoding="utf-8"))
        self.assertIn("group", data)
        self.assertIsNone(data.get("group"))

    @slow
    def test_resume_preserves_group(self):
        res = self._run_cli((spawn_cmd(
            id='group-run-3',
            brief=self.brief_file,
            cwd=self.cwd_dir,
            runs_dir=self.runs_dir,
            group='preserved-group',
            ticket='owner/repo#10',
            title='组测试',
            why='initial spawn with group',
            no_guard=True,
            no_account_check=True,
        ))[2:])
        self.assertEqual(res.returncode, 0, f"Spawn failed: {res.stderr}")

        # Now resume
        res2 = self._run_cli([
            "resume",
            "--id", "group-run-3",
            "--brief", "resuming for turn 2",
            "--runs-dir", str(self.runs_dir),
            "--why", "resuming preserved group run",
            "--no-guard",
            "--no-account-check",
            "--foreground",
        ])
        self.assertEqual(res2.returncode, 0, f"Resume failed: {res2.stderr}")

        run_json = self.runs_dir / "group-run-3" / "run.json"
        data = json.loads(run_json.read_text(encoding="utf-8"))
        self.assertEqual(data.get("group"), "preserved-group")


if __name__ == "__main__":
    unittest.main()
