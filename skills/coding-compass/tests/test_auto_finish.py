"""Unit tests for auto-finishing old runs across three signals and approval_request."""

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

os.environ["CODING_COMPASS_TEST"] = "1"

from helpers import slow
from run_history.auto_finish import check_auto_finished
from run_history.timing import derive_run_status, derive_turn_status


class TestAutoFinish(unittest.TestCase):
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_auto_finish_"))
        self.runs_dir = self.temp_dir / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.repo_dir = self.temp_dir / "repo"
        self.repo_dir.mkdir(parents=True, exist_ok=True)


    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_signal_1_ticket_closed_in_cache(self):
        """A run without final result whose ticket is closed in _tickets/ counts as finished."""
        # 1. Create run folder with ticket link #101
        run_folder = self.runs_dir / "worker-t101"
        run_folder.mkdir(parents=True, exist_ok=True)
        (run_folder / "run.json").write_text(json.dumps({
            "run_id": "worker-t101",
            "title": "Fix bug #101",
            "ticket_links": [{"number": 101, "repo": "test/repo"}],
            "created_at": "2026-10-18T10:00:00Z",
        }), encoding="utf-8")

        # 2. Initially without ticket cache, status derives to running/stalled
        is_fin, sig = check_auto_finished(run_folder, runs_dir=self.runs_dir)
        self.assertFalse(is_fin)

        # 3. Create ticket cache with ticket 101 state=closed
        tickets_dir = self.runs_dir / "_tickets"
        tickets_dir.mkdir(parents=True, exist_ok=True)
        (tickets_dir / "test__repo.json").write_text(json.dumps({
            "repo": "test/repo",
            "tickets": [
                {"number": 101, "title": "Bug 101", "state": "closed"},
                {"number": 102, "title": "Bug 102", "state": "open"},
            ],
        }), encoding="utf-8")

        is_fin, sig = check_auto_finished(run_folder, runs_dir=self.runs_dir)
        self.assertTrue(is_fin)
        self.assertEqual(sig, "ticket_closed")

        status = derive_run_status(run_folder)
        self.assertEqual(status, "done")

    def test_signal_2_newer_run_exists_for_same_ticket(self):
        """A run without final result counts as finished if a newer peer run exists for the same ticket."""
        # Older run for #202
        run_old = self.runs_dir / "worker-t202-old"
        run_old.mkdir(parents=True, exist_ok=True)
        (run_old / "run.json").write_text(json.dumps({
            "run_id": "worker-t202-old",
            "title": "Build feature #202 part 1",
            "ticket_links": [{"number": 202}],
            "created_at": "2026-10-18T11:00:00Z",
        }), encoding="utf-8")

        # Before newer run exists
        is_fin, sig = check_auto_finished(run_old, runs_dir=self.runs_dir)
        self.assertFalse(is_fin)

        # Create newer run for #202
        run_new = self.runs_dir / "worker-t202-new"
        run_new.mkdir(parents=True, exist_ok=True)
        (run_new / "run.json").write_text(json.dumps({
            "run_id": "worker-t202-new",
            "title": "Build feature #202 part 2",
            "ticket_links": [{"number": 202}],
            "created_at": "2026-10-18T11:30:00Z",
        }), encoding="utf-8")

        is_fin, sig = check_auto_finished(run_old, runs_dir=self.runs_dir)
        self.assertTrue(is_fin)
        self.assertEqual(sig, "newer_run_exists")

        status = derive_run_status(run_old)
        self.assertEqual(status, "done")

    @slow
    def test_signal_3_branch_was_merged(self):
        """A run without final result counts as finished if its task branch was merged into HEAD."""
        # Initialize synthetic git repo for branch merge testing
        subprocess.run(["git", "init", "-b", "main"], cwd=self.repo_dir, capture_output=True, check=True)
        subprocess.run(["git", "config", "user.name", "TestUser"], cwd=self.repo_dir, capture_output=True, check=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=self.repo_dir, capture_output=True, check=True)
        (self.repo_dir / "init.txt").write_text("initial commit\n", encoding="utf-8")
        subprocess.run(["git", "add", "init.txt"], cwd=self.repo_dir, capture_output=True, check=True)
        subprocess.run(["git", "commit", "-m", "initial commit"], cwd=self.repo_dir, capture_output=True, check=True)

        # Create a branch and merge it into main
        branch_name = "task/feature-303"
        subprocess.run(["git", "checkout", "-b", branch_name], cwd=self.repo_dir, capture_output=True, check=True)
        (self.repo_dir / "feature.txt").write_text("feature completed\n", encoding="utf-8")
        subprocess.run(["git", "add", "feature.txt"], cwd=self.repo_dir, capture_output=True, check=True)
        subprocess.run(["git", "commit", "-m", "feature completed"], cwd=self.repo_dir, capture_output=True, check=True)
        subprocess.run(["git", "checkout", "main"], cwd=self.repo_dir, capture_output=True, check=True)
        subprocess.run(["git", "merge", branch_name], cwd=self.repo_dir, capture_output=True, check=True)

        run_folder = self.runs_dir / "worker-branch-merged"
        run_folder.mkdir(parents=True, exist_ok=True)
        (run_folder / "run.json").write_text(json.dumps({
            "run_id": "worker-branch-merged",
            "branch": branch_name,
            "cwd": str(self.repo_dir),
            "created_at": "2026-10-18T12:00:00Z",
        }), encoding="utf-8")

        is_fin, sig = check_auto_finished(run_folder, runs_dir=self.runs_dir)
        self.assertTrue(is_fin)
        self.assertEqual(sig, "branch_merged")

        status = derive_run_status(run_folder)
        self.assertEqual(status, "done")

    def test_old_approval_request_json_does_not_keep_run_in_progress(self):
        """An old approval_request.json left in a completed or auto-finished folder does not yield needs_approval."""
        run_folder = self.runs_dir / "worker-old-approval"
        run_folder.mkdir(parents=True, exist_ok=True)
        (run_folder / "run.json").write_text(json.dumps({
            "run_id": "worker-old-approval",
            "title": "Worker with old approval request",
            "created_at": "2026-10-18T09:00:00Z",
        }), encoding="utf-8")
        # Leave approval_request.json
        (run_folder / "approval_request.json").write_text(json.dumps({
            "type": "path_out_of_bounds",
            "target": "C:/temp/outside.txt",
        }), encoding="utf-8")
        # Case A: result.json has SUCCESS
        (run_folder / "result.json").write_text(json.dumps({
            "status": "SUCCESS",
            "exit_code": 0,
        }), encoding="utf-8")
        status_a = derive_run_status(run_folder)
        self.assertEqual(status_a, "done")
        self.assertNotEqual(status_a, "needs_approval")

        # Case B: no result.json, but ticket is closed in cache
        (run_folder / "result.json").unlink()
        tickets_dir = self.runs_dir / "_tickets"
        tickets_dir.mkdir(parents=True, exist_ok=True)
        (tickets_dir / "test__repo.json").write_text(json.dumps({
            "repo": "test/repo",
            "tickets": [{"number": 404, "state": "closed"}],
        }), encoding="utf-8")
        (run_folder / "run.json").write_text(json.dumps({
            "run_id": "worker-old-approval",
            "title": "Worker for #404",
            "ticket_links": [{"number": 404}],
        }), encoding="utf-8")
        status_b = derive_run_status(run_folder)
        self.assertEqual(status_b, "done")
        self.assertNotEqual(status_b, "needs_approval")


if __name__ == "__main__":
    unittest.main()
