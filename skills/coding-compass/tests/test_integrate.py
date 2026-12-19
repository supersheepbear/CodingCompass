import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from contextlib import redirect_stderr
import io
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

AGY_TASK_PY = SCRIPTS_DIR / "agy-task.py"

from agy_task.cli import main
from agy_task.integrate import integrate_branch


class TestIntegrationTargetChecks(unittest.TestCase):
    def test_invalid_targets_refused_before_any_mutation(self):
        cases = [
            (None, "task/source", "compass/v6-b5"),
            ("", "task/source", "compass/v6-b5"),
            ("  ", "task/source", "compass/v6-b5"),
            ("task/other", "task/source", "task/other"),
            ("compass/v6-b5", "compass/v6-b5", "compass/v6-b5"),
            ("compass/v6-b5", "task/source", "main"),
            ("compass/v6-b5", "task/source", ""),
        ]
        with tempfile.TemporaryDirectory() as td:
            for into, source, current in cases:
                for via_cli in (False, True):
                    with self.subTest(into=into, source=source, current=current, cli=via_cli):
                        with mock.patch("agy_task.integrate.subprocess.run", return_value=
                                        subprocess.CompletedProcess([], 0, current, "")) as git, \
                             mock.patch("agy_task.integrate.cleanup_task_worktree_and_branch") as cleanup, \
                             mock.patch("agy_task.integrate.record_decision"), redirect_stderr(io.StringIO()):
                            if via_cli:
                                argv = ["integrate", "--worktree", td, "--branch", source,
                                        "--why", "test target check", "--push"]
                                if into is not None:
                                    argv += ["--into", into]
                                with self.assertRaises(SystemExit) as exc:
                                    main(argv)
                                self.assertNotEqual(exc.exception.code, 0)
                            else:
                                self.assertEqual(integrate_branch(Path(td), source, into=into, push=True), 1)
                            # A rejected request may only read the checked-out branch.
                            for call in git.call_args_list:
                                self.assertEqual(call.args[0], ["git", "-C", str(Path(td).resolve()),
                                                               "branch", "--show-current"])
                            cleanup.assert_not_called()


try:
    from .helpers import slow
except ImportError:
    from helpers import slow


@slow
class TestAgyTaskIntegrate(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._template_base = Path(tempfile.mkdtemp(prefix="test_integrate_tpl_"))
        cls._template_bare = cls._template_base / "remote.git"
        cls._template_worktree = cls._template_base / "worktree"

        cls._template_worktree.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init", "-b", "main", str(cls._template_worktree)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(cls._template_worktree), "config", "user.name", "Test Worker"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(cls._template_worktree), "config", "user.email", "worker@example.com"], check=True, capture_output=True)

        readme = cls._template_worktree / "README.md"
        readme.write_text("# Project\nInitial commit\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(cls._template_worktree), "add", "README.md"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(cls._template_worktree), "commit", "-m", "Initial commit"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(cls._template_worktree), "remote", "add", "origin", str(cls._template_bare)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(cls._template_worktree), "checkout", "-b", "feat/target"], check=True, capture_output=True)
        # Seed the local fixture without invoking Git's shell-based transport.
        shutil.copytree(cls._template_worktree / ".git", cls._template_bare)
        subprocess.run(["git", "config", "--file", str(cls._template_bare / "config"),
                        "core.bare", "true"], check=True, capture_output=True)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls._template_base, ignore_errors=True)

    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_integrate_"))
        self.bare_dir = self.temp_dir / "remote.git"
        self.worktree_dir = self.temp_dir / "worktree"

        shutil.copytree(self._template_bare, self.bare_dir)
        shutil.copytree(self._template_worktree, self.worktree_dir)
        self._run_git(self.worktree_dir, ["remote", "set-url", "origin", str(self.bare_dir)])

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def _run_git(self, cwd: Path, args: list[str]) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["git", "-C", str(cwd)] + args,
            check=True,
            capture_output=True,
            text=True,
        )

    def _create_task_branch(self, branch_name: str, file_name: str, file_content: str, commit_msg: str):
        # Checkout task branch from current target
        self._run_git(self.worktree_dir, ["checkout", "-b", branch_name, "feat/target"])
        target_file = self.worktree_dir / file_name
        target_file.write_text(file_content, encoding="utf-8")
        self._run_git(self.worktree_dir, ["add", file_name])
        self._run_git(self.worktree_dir, ["commit", "-m", commit_msg])
        # Switch back to feat/target
        self._run_git(self.worktree_dir, ["checkout", "feat/target"])

    def test_clean_merge_green_tests_without_push(self):
        """Clean merge + green tests without --push succeeds (exit 0) and does not push."""
        self._create_task_branch("task/feature-1", "feature.txt", "Feature 1 content\n", "Add feature 1")

        # Head commit on remote before integrate
        remote_head_before = self._run_git(self.bare_dir, ["rev-parse", "feat/target"]).stdout.strip()

        res = subprocess.run(
            [
                sys.executable, str(AGY_TASK_PY),
                "integrate",
                "--into", "feat/target",
                "--why",
                "clean merge test",
                "--worktree",
                str(self.worktree_dir),
                "--branch",
                "task/feature-1",
                "--test-cmd",
                f"{sys.executable} -c \"print('tests green')\"",
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(res.returncode, 0, f"integrate failed: {res.stderr}\n{res.stdout}")

        # Check merge commit exists locally in worktree
        log_res = self._run_git(self.worktree_dir, ["log", "-n", "1", "--oneline"])
        self.assertIn("Merge branch 'task/feature-1'", log_res.stdout)
        self.assertTrue((self.worktree_dir / "feature.txt").exists())

        # Check remote was NOT pushed
        remote_head_after = self._run_git(self.bare_dir, ["rev-parse", "feat/target"]).stdout.strip()
        self.assertEqual(remote_head_before, remote_head_after, "Remote should not have been updated without --push")

    def test_clean_merge_green_tests_with_push(self):
        """Clean merge + green tests with --push succeeds (exit 0) and pushes to remote."""
        self._create_task_branch("task/feature-2", "feature2.txt", "Feature 2 content\n", "Add feature 2")

        res = subprocess.run(
            [
                sys.executable, str(AGY_TASK_PY),
                "integrate",
                "--into", "feat/target",
                "--why",
                "clean merge with push",
                "--worktree",
                str(self.worktree_dir),
                "--branch",
                "task/feature-2",
                "--push",
                "--test-cmd",
                f"{sys.executable} -c \"print('tests green')\"",
            ],
            capture_output=True,
            text=True,
        )
        if res.returncode == 5 and "CreateFileMapping" in res.stderr and "Win32 error 5" in res.stderr:
            self.skipTest("Windows sandbox denies Git sh.exe local transport (CreateFileMapping error 5)")
        self.assertEqual(res.returncode, 0, f"integrate failed: {res.stderr}\n{res.stdout}")

        local_head = self._run_git(self.worktree_dir, ["rev-parse", "HEAD"]).stdout.strip()
        remote_head = self._run_git(self.bare_dir, ["rev-parse", "feat/target"]).stdout.strip()
        self.assertEqual(local_head, remote_head, "Remote should match local HEAD after --push")

    def test_custom_message(self):
        """--message flag sets the merge commit message."""
        self._create_task_branch("task/feature-msg", "msg.txt", "msg content\n", "Add msg")

        res = subprocess.run(
            [
                sys.executable, str(AGY_TASK_PY),
                "integrate",
                "--into", "feat/target",
                "--why",
                "custom message merge",
                "--worktree",
                str(self.worktree_dir),
                "--branch",
                "task/feature-msg",
                "--message",
                "feat: integrate feature-msg (#24)",
                "--test-cmd",
                f"{sys.executable} -c \"print('ok')\"",
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(res.returncode, 0, f"integrate failed: {res.stderr}\n{res.stdout}")

        log_res = self._run_git(self.worktree_dir, ["log", "-n", "1", "--pretty=%B"]).stdout
        self.assertIn("feat: integrate feature-msg (#24)", log_res)

    def test_conflict_aborts_merge_lists_files_and_exits_code_3(self):
        """Conflict exits 3, prints conflicted files, aborts merge, and does not push."""
        # Modify README.md on feat/target
        (self.worktree_dir / "README.md").write_text("# Target modification\n", encoding="utf-8")
        self._run_git(self.worktree_dir, ["commit", "-am", "Modify README on target"])

        # Create task branch with conflicting modification to README.md
        self._run_git(self.worktree_dir, ["checkout", "-b", "task/conflict", "HEAD~1"])
        (self.worktree_dir / "README.md").write_text("# Conflicting modification\n", encoding="utf-8")
        self._run_git(self.worktree_dir, ["commit", "-am", "Conflicting change on task branch"])
        self._run_git(self.worktree_dir, ["checkout", "feat/target"])

        remote_head_before = self._run_git(self.bare_dir, ["rev-parse", "feat/target"]).stdout.strip()

        res = subprocess.run(
            [
                sys.executable, str(AGY_TASK_PY),
                "integrate",
                "--into", "feat/target",
                "--why",
                "conflict merge test",
                "--worktree",
                str(self.worktree_dir),
                "--branch",
                "task/conflict",
                "--push",
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(res.returncode, 3, f"Expected exit code 3 on conflict, got {res.returncode}")
        combined = res.stdout + res.stderr
        self.assertIn("README.md", combined)

        # Verify merge was aborted (working directory is clean and no MERGE_HEAD exists)
        status_res = self._run_git(self.worktree_dir, ["status", "--porcelain"]).stdout
        self.assertEqual(status_res.strip(), "", "Working directory should be clean after merge abort")
        self.assertFalse((self.worktree_dir / ".git" / "MERGE_HEAD").exists())

        # Verify nothing was pushed
        remote_head_after = self._run_git(self.bare_dir, ["rev-parse", "feat/target"]).stdout.strip()
        self.assertEqual(remote_head_before, remote_head_after)

    def test_failing_tests_keeps_merge_exits_code_4_prints_undo(self):
        """Failing test exits 4, keeps merge commit, prints undo instruction, and does not push."""
        self._create_task_branch("task/feature-fail-test", "failing.txt", "content\n", "Feature fail test")

        remote_head_before = self._run_git(self.bare_dir, ["rev-parse", "feat/target"]).stdout.strip()

        res = subprocess.run(
            [
                sys.executable, str(AGY_TASK_PY),
                "integrate",
                "--into", "feat/target",
                "--why",
                "failing tests merge",
                "--worktree",
                str(self.worktree_dir),
                "--branch",
                "task/feature-fail-test",
                "--push",
                "--test-cmd",
                f"{sys.executable} -c \"import sys; sys.exit(1)\"",
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(res.returncode, 4, f"Expected exit code 4 on test failure, got {res.returncode}")
        combined = res.stderr + res.stdout
        self.assertIn("git revert -m 1 --no-edit HEAD", combined)

        # Merge commit was kept locally
        self.assertTrue((self.worktree_dir / "failing.txt").exists())
        log_res = self._run_git(self.worktree_dir, ["log", "-n", "1", "--oneline"]).stdout
        self.assertIn("Merge branch 'task/feature-fail-test'", log_res)

        # Nothing pushed
        remote_head_after = self._run_git(self.bare_dir, ["rev-parse", "feat/target"]).stdout.strip()
        self.assertEqual(remote_head_before, remote_head_after)

    def test_push_failure_exits_code_5(self):
        """Push failure exits 5."""
        self._create_task_branch("task/feature-push-fail", "pf.txt", "content\n", "Feature push fail")

        # Break the remote URL to simulate network or push rejection
        self._run_git(self.worktree_dir, ["remote", "set-url", "origin", str(self.temp_dir / "non-existent.git")])

        res = subprocess.run(
            [
                sys.executable, str(AGY_TASK_PY),
                "integrate",
                "--into", "feat/target",
                "--why",
                "push fail merge",
                "--worktree",
                str(self.worktree_dir),
                "--branch",
                "task/feature-push-fail",
                "--push",
                "--test-cmd",
                f"{sys.executable} -c \"print('ok')\"",
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(res.returncode, 5, f"Expected exit code 5 on push failure, got {res.returncode}")

    def test_integrate_conflict_modify_delete_clean_file_list(self):
        """modify/delete conflict prints only clean file name without freeform text."""
        (self.worktree_dir / "mod_del.txt").write_text("initial\n", encoding="utf-8")
        self._run_git(self.worktree_dir, ["add", "mod_del.txt"])
        self._run_git(self.worktree_dir, ["commit", "-m", "Add mod_del.txt"])

        self._run_git(self.worktree_dir, ["checkout", "-b", "task/mod-del", "HEAD"])
        (self.worktree_dir / "mod_del.txt").write_text("modified in task\n", encoding="utf-8")
        self._run_git(self.worktree_dir, ["commit", "-am", "Modify in task"])

        self._run_git(self.worktree_dir, ["checkout", "feat/target"])
        self._run_git(self.worktree_dir, ["rm", "mod_del.txt"])
        self._run_git(self.worktree_dir, ["commit", "-m", "Delete in target"])

        res = subprocess.run(
            [sys.executable, str(AGY_TASK_PY), "integrate", "--into", "feat/target", "--why", "test mod/del conflict", "--worktree", str(self.worktree_dir), "--branch", "task/mod-del"],
            capture_output=True, text=True,
        )
        self.assertEqual(res.returncode, 3)
        self.assertIn("mod_del.txt", res.stdout)
        self.assertNotIn("Version task", res.stdout)
        self.assertNotIn("deleted in", res.stdout)


if __name__ == "__main__":
    unittest.main()
