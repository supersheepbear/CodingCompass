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

AGY_TASK_PY = SCRIPTS_DIR / "agy-task.py"

import platform_ops
from agy_task.cli import build_parser
from agy_task.integrate import integrate_branch
from unittest import mock

try:
    from .helpers import slow
except ImportError:
    from helpers import slow


@slow
class TestIntegrateCleanup(unittest.TestCase):
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_integ_clean_"))
        self.bare_dir = self.temp_dir / "remote.git"
        self.target_wt = self.temp_dir / "target_wt"

        self.target_wt.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init", "-b", "compass/v6-b5", str(self.target_wt)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.target_wt), "config", "user.name", "Test Worker"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.target_wt), "config", "user.email", "worker@example.com"], check=True, capture_output=True)

        readme = self.target_wt / "README.md"
        readme.write_text("# Project\nInitial commit\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.target_wt), "add", "README.md"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.target_wt), "commit", "-m", "Initial commit"], check=True, capture_output=True)
        shutil.copytree(self.target_wt / ".git", self.bare_dir)
        subprocess.run(["git", "config", "--file", str(self.bare_dir / "config"), "core.bare", "true"],
                       check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.target_wt), "remote", "add", "origin", str(self.bare_dir)], check=True, capture_output=True)

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def _create_task_worktree(self, branch_name: str, wt_name: str) -> Path:
        task_wt = self.temp_dir / wt_name
        subprocess.run(
            ["git", "-C", str(self.target_wt), "worktree", "add", "-b", branch_name, str(task_wt), "compass/v6-b5"],
            check=True,
            capture_output=True,
        )
        subprocess.run(["git", "-C", str(task_wt), "config", "user.name", "Test Worker"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(task_wt), "config", "user.email", "worker@example.com"], check=True, capture_output=True)
        return task_wt

    def test_default_test_cmd_is_run_fast(self):
        """Default --test-cmd uses the host interpreter and run_fast.py."""
        parser = build_parser()
        args = parser.parse_args(["integrate", "--into", "compass/v6-b5", "--why", "test default cmd", "--worktree", str(self.target_wt), "--branch", "foo"])
        self.assertEqual(
            args.test_cmd,
            f"{platform_ops.python_command()} skills/coding-compass/tests/run_fast.py",
        )

    def test_clean_worktree_and_branch_removed_after_successful_merge(self):
        """Clean task worktree is removed via git worktree remove and branch deleted via git branch -d."""
        task_wt = self._create_task_worktree("task/clean-1", "clean_wt_1")
        feature_file = task_wt / "feature.txt"
        feature_file.write_text("Clean feature", encoding="utf-8")
        subprocess.run(["git", "-C", str(task_wt), "add", "feature.txt"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(task_wt), "commit", "-m", "Add feature"], check=True, capture_output=True)

        res = subprocess.run(
            [
                sys.executable,
                str(AGY_TASK_PY),
                "integrate",
                "--into", "compass/v6-b5",
                "--why",
                "clean worktree removal",
                "--worktree",
                str(self.target_wt),
                "--branch",
                "task/clean-1",
                "--test-cmd",
                f"{sys.executable} -c \"print('tests ok')\"",
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(res.returncode, 0, f"Integrate failed: {res.stderr}\n{res.stdout}")

        # Worktree path should be removed
        self.assertFalse(task_wt.exists(), f"Task worktree directory {task_wt} should have been removed")

        # Not in git worktree list
        wt_list = subprocess.run(
            ["git", "-C", str(self.target_wt), "worktree", "list", "--porcelain"],
            capture_output=True,
            text=True,
        ).stdout
        self.assertNotIn("clean_wt_1", wt_list)

        # Branch should be deleted
        br_list = subprocess.run(
            ["git", "-C", str(self.target_wt), "branch", "--list", "task/clean-1"],
            capture_output=True,
            text=True,
        ).stdout
        self.assertNotIn("task/clean-1", br_list)

    def test_keep_flag_preserves_worktree_and_branch(self):
        """Flag --keep preserves task worktree and branch."""
        task_wt = self._create_task_worktree("task/keep-1", "keep_wt_1")
        feature_file = task_wt / "feature.txt"
        feature_file.write_text("Keep feature", encoding="utf-8")
        subprocess.run(["git", "-C", str(task_wt), "add", "feature.txt"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(task_wt), "commit", "-m", "Add keep feature"], check=True, capture_output=True)

        res = subprocess.run(
            [
                sys.executable,
                str(AGY_TASK_PY),
                "integrate",
                "--into", "compass/v6-b5",
                "--why",
                "keep flag test",
                "--worktree",
                str(self.target_wt),
                "--branch",
                "task/keep-1",
                "--keep",
                "--test-cmd",
                f"{sys.executable} -c \"print('tests ok')\"",
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(res.returncode, 0, f"Integrate failed: {res.stderr}\n{res.stdout}")

        # Worktree directory and branch still exist
        self.assertTrue(task_wt.exists())
        br_list = subprocess.run(
            ["git", "-C", str(self.target_wt), "branch", "--list", "task/keep-1"],
            capture_output=True,
            text=True,
        ).stdout
        self.assertIn("task/keep-1", br_list)

    def test_dirty_worktree_skipped_and_reason_printed(self):
        """Dirty task worktree is skipped, reason printed, worktree and branch kept."""
        task_wt = self._create_task_worktree("task/dirty-1", "dirty_wt_1")
        feature_file = task_wt / "feature.txt"
        feature_file.write_text("Dirty feature", encoding="utf-8")
        subprocess.run(["git", "-C", str(task_wt), "add", "feature.txt"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(task_wt), "commit", "-m", "Add dirty feature"], check=True, capture_output=True)

        # Leave an uncommitted dirty file in task_wt
        (task_wt / "uncommitted.txt").write_text("dirty uncommitted", encoding="utf-8")

        res = subprocess.run(
            [
                sys.executable,
                str(AGY_TASK_PY),
                "integrate",
                "--into", "compass/v6-b5",
                "--why",
                "dirty worktree test",
                "--worktree",
                str(self.target_wt),
                "--branch",
                "task/dirty-1",
                "--test-cmd",
                f"{sys.executable} -c \"print('tests ok')\"",
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(res.returncode, 0, f"Integrate failed: {res.stderr}\n{res.stdout}")

        combined = res.stdout + res.stderr
        self.assertTrue(
            "dirty" in combined.lower() or "uncommitted" in combined.lower(),
            f"Expected dirty/uncommitted reason in output, got: {combined}",
        )

        # Worktree and branch still exist
        self.assertTrue(task_wt.exists())
        br_list = subprocess.run(
            ["git", "-C", str(self.target_wt), "branch", "--list", "task/dirty-1"],
            capture_output=True,
            text=True,
        ).stdout
        self.assertIn("task/dirty-1", br_list)


class TestIntegrationDefaultTestCommand(unittest.TestCase):
    def test_default_test_cmd_uses_python3_on_linux(self):
        with mock.patch.object(platform_ops.sys, "platform", "linux"):
            args = build_parser().parse_args([
                "integrate",
                "--into", "compass/v6-b5",
                "--why", "test default cmd",
                "--worktree", "/tmp/worktree",
                "--branch", "foo",
            ])
        self.assertEqual(
            args.test_cmd,
            "python3 skills/coding-compass/tests/run_fast.py",
        )


class TestIntegrationKeepCheck(unittest.TestCase):
    def test_compass_target_with_keep_succeeds_without_cleanup(self):
        with tempfile.TemporaryDirectory() as td, \
             mock.patch("agy_task.integrate.subprocess.run", side_effect=[
                 subprocess.CompletedProcess([], 0, "compass/v6-b5\n", ""),
                 subprocess.CompletedProcess([], 0, "", ""),
                 subprocess.CompletedProcess([], 0, "green", ""),
             ]) as commands, \
             mock.patch("agy_task.integrate.cleanup_task_worktree_and_branch") as cleanup:
            self.assertEqual(integrate_branch(Path(td), "task/source", into="compass/v6-b5",
                                              keep=True, test_cmd="fake-test"), 0)
            self.assertEqual(commands.call_count, 3)
            self.assertIn("merge", commands.call_args_list[1].args[0])
            cleanup.assert_not_called()



if __name__ == "__main__":
    unittest.main()
