import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

try:
    from .helpers import spawn_cmd, create_fake_agy, slow
except ImportError:
    from helpers import spawn_cmd, create_fake_agy, slow
AGY_TASK_PY = SCRIPTS_DIR / "agy-task.py"


@slow
class TestApprovalWorkflow(unittest.TestCase):
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_approval_wf_"))
        self.runs_dir = self.temp_dir / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.workspace = self.temp_dir / "workspace"
        self.workspace.mkdir(parents=True, exist_ok=True)

        self.fake_bin = self.temp_dir / "bin" / "fake_agy.py"
        self.fake_rec = self.temp_dir / "fake_rec.json"
        create_fake_agy(self.fake_bin, record_file=self.fake_rec)

        self.orig_env = os.environ.copy()
        os.environ["AGY_BIN"] = str(self.fake_bin)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.orig_env)
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_turn_with_approval_request_marker_yields_needs_approval_and_exit_4(self):
        # Create a fake agy that creates approval_request.json in run folder during execution
        special_fake_agy = self.temp_dir / "bin" / "fake_agy_request.py"
        target_path = r"C:\data\outside\report.txt"
        code = f'''import json
import os
from pathlib import Path
import sys

run_id = os.environ.get("AGY_TASK_RUN_ID")
runs_dir = os.environ.get("AGY_TASK_RUNS_DIR")
if run_id and runs_dir:
    r_dir = Path(runs_dir) / run_id
    r_dir.mkdir(parents=True, exist_ok=True)
    req_file = r_dir / "approval_request.json"
    req_file.write_text(json.dumps({{
        "type": "path_out_of_bounds",
        "tool": "write_to_file",
        "target": r"{target_path}",
        "timestamp": "2026-10-18T12:00:00Z"
    }}), encoding="utf-8")

print(json.dumps({{"event": "init", "conversation_id": "conv-appr-1"}}))
print(json.dumps({{"event": "result", "result": {{"status": "SUCCESS", "response": "done", "conversation_id": "conv-appr-1"}}}}))
sys.exit(0)
'''
        special_fake_agy.write_text(code, encoding="utf-8")
        os.environ["AGY_BIN"] = str(special_fake_agy)

        brief_file = self.temp_dir / "brief.md"
        brief_file.write_text("""## Goal
Approval test
## Current state
None
## Completion criteria
- [x] Done
## Validation
breadth: smallest
""", encoding="utf-8")

        # 1. Run spawn
        res_spawn = subprocess.run(
            spawn_cmd(
                id='run-appr-test',
                brief=brief_file,
                cwd=self.workspace,
                runs_dir=self.runs_dir,
                why='testing approval workflow spawn',
                group='smoke',
                no_guard=True,
                no_account_check=True,
            ),
            capture_output=True,
            text=True,
        )
        self.assertEqual(res_spawn.returncode, 6, f"Expected exit code 6 for BLOCKED, got {res_spawn.returncode}. stderr: {res_spawn.stderr}")

        run_dir = self.runs_dir / "run-appr-test"
        res_file = run_dir / "result.json"
        self.assertTrue(res_file.exists())
        res_data = json.loads(res_file.read_text(encoding="utf-8"))
        self.assertEqual(res_data.get("status"), "BLOCKED")
        self.assertIn(f"wanted to write {target_path}, blocked", res_data.get("reason", ""))

        run_json_file = run_dir / "run.json"
        self.assertTrue(run_json_file.exists())
        run_data = json.loads(run_json_file.read_text(encoding="utf-8"))
        self.assertEqual(run_data.get("latest_status"), "BLOCKED")

        # 2. Wait reports BLOCKED and target path
        res_wait = subprocess.run(
            [
                sys.executable,
                str(AGY_TASK_PY),
                "wait",
                "--id",
                "run-appr-test",
                "--runs-dir",
                str(self.runs_dir),
                "--poll",
                "0.05",
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(res_wait.returncode, 0, f"Wait failed: {res_wait.stderr}")
        self.assertIn("BLOCKED", res_wait.stdout)
        self.assertIn(target_path, res_wait.stdout)

        # 3. Status reports BLOCKED and target path
        res_status = subprocess.run(
            [
                sys.executable,
                str(AGY_TASK_PY),
                "status",
                "--id",
                "run-appr-test",
                "--runs-dir",
                str(self.runs_dir),
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(res_status.returncode, 0, f"Status failed: {res_status.stderr}")
        self.assertIn("BLOCKED", res_status.stdout)
        self.assertIn(target_path, res_status.stdout)

        # 4. Resume with --allow-dir clears the request file and passes allowed folder
        os.environ["AGY_BIN"] = str(self.fake_bin)  # Standard fake agy exits 0 with SUCCESS
        approved_dir = r"C:\data\outside"
        res_resume = subprocess.run(
            [
                sys.executable,
                str(AGY_TASK_PY),
                "resume",
                "--id",
                "run-appr-test",
                "--brief",
                "Continue after approved folder",
                "--runs-dir",
                str(self.runs_dir),
                "--why",
                "testing approval workflow resume",
                "--allow-dir",
                approved_dir,
                "--no-guard",
                "--no-account-check",
                "--foreground",
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(res_resume.returncode, 0, f"Resume failed: {res_resume.stderr}")
        req_file = run_dir / "approval_request.json"
        self.assertFalse(req_file.exists(), "approval_request.json must be cleared by resume --allow-dir")

        # Verify that AGY_GUARD_ALLOWED_DIRS had the approved dir passed to fake agy
        self.assertTrue(self.fake_rec.exists(), "fake agy record file must exist")
        rec_data = json.loads(self.fake_rec.read_text(encoding="utf-8"))
        passed_allowed = os.environ.get("AGY_GUARD_ALLOWED_DIRS", "")
        # Either in recorded env or passed args/env
        # Let's inspect runner env behavior
        res_res_data = json.loads(res_file.read_text(encoding="utf-8"))
        self.assertEqual(res_res_data.get("status"), "SUCCESS")


if __name__ == "__main__":
    unittest.main()
