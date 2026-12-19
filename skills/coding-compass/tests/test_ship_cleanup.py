"""Tests for safe cleanup after ship --merge."""

import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from agy_task.cli import build_parser
from agy_task.ship import ship_commit
from agy_task.ship_cleanup import cleanup_after_merge
from agy_task.worktree_inspect import parse_worktree_porcelain
from test_ship import write_review_pass, write_review_lineup


class TestShipCleanup(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="test_ship_clean_"))
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        self._git("init", "-b", "main")
        self._git("config", "user.name", "Test Worker")
        self._git("config", "user.email", "worker@example.com")
        (self.repo / "README.md").write_text("base", encoding="utf-8")
        self._git("add", "README.md")
        self._git("commit", "-m", "initial")
        self.runs = self.tmp / "runs"
        self.runs.mkdir()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _git(self, *args):
        return subprocess.run(["git", "-C", str(self.repo), *args], check=True, capture_output=True, text=True)

    def _task_worktree(self, name: str) -> Path:
        path = self.tmp / name
        self._git("worktree", "add", "-b", f"task/{name}", str(path), "main")
        (path / "feature.txt").write_text(name, encoding="utf-8")
        subprocess.run(["git", "-C", str(path), "add", "feature.txt"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(path), "commit", "-m", name], check=True, capture_output=True)
        return path

    def _cleanup(self, head: str = "task/head") -> str:
        return cleanup_after_merge(self.repo, "main", head, tickets=[], runs_dir=self.runs)

    def _bare_remote(self) -> Path:
        remote = self.tmp / "remote.git"
        subprocess.run(["git", "init", "--bare", str(remote)], check=True, capture_output=True)
        self._git("remote", "add", "origin", str(remote))
        self._git("push", "-q", "origin", "main")
        return remote

    def _remote_branches(self, remote: Path) -> str:
        return subprocess.run(
            ["git", "-C", str(remote), "branch", "--list"], check=True, capture_output=True, text=True,
        ).stdout

    def test_merged_clean_head_worktree_and_branch_removed(self):
        path = self._task_worktree("merged")
        self._git("merge", "--no-ff", "task/merged", "-m", "merge task")
        line = self._cleanup("task/merged")
        self.assertFalse(path.exists())
        self.assertNotIn("task/merged", self._git("branch", "--list", "task/merged").stdout)
        self.assertIn("worktree+branch 'task/merged'", line)

    def test_dirty_worktree_kept_with_reason(self):
        path = self._task_worktree("dirty")
        self._git("merge", "--no-ff", "task/dirty", "-m", "merge task")
        (path / "uncommitted.txt").write_text("scratch", encoding="utf-8")
        line = self._cleanup("task/dirty")
        self.assertTrue(path.exists())
        self.assertEqual((path / "uncommitted.txt").read_text(encoding="utf-8"), "scratch")
        self.assertIn("task/dirty", self._git("branch", "--list", "task/dirty").stdout)
        self.assertIn("uncommitted changes (dirty)", line)

    def test_unmerged_worktree_kept_with_reason(self):
        path = self._task_worktree("unmerged")
        line = self._cleanup("task/unmerged")
        self.assertTrue(path.exists())
        self.assertIn("not merged", line)

    def test_unrelated_merged_clean_worktree_kept_with_reason(self):
        path = self._task_worktree("other")
        self._git("merge", "--no-ff", "task/other", "-m", "merge other")
        line = self._cleanup()
        self.assertTrue((path / "feature.txt").is_file())
        self.assertIn("task/other", self._git("branch", "--list", "task/other").stdout)
        self.assertIn(f"'task/other' ({path.resolve()}): not this PR", line)

    def test_desktop_worktree_kept_even_when_pr_head(self):
        for branch, relative_path in (
            ("claude/session", "desktop-branch"),
            ("task/desktop-path", "repo/.claude/worktrees/session"),
        ):
            with self.subTest(branch=branch):
                path = self.tmp / relative_path
                path.parent.mkdir(parents=True, exist_ok=True)
                self._git("worktree", "add", "-b", branch, str(path), "main")
                line = self._cleanup(branch)
                self.assertTrue((path / "README.md").is_file())
                self.assertIn(branch, self._git("branch", "--list", branch).stdout)
                registered = self._git("worktree", "list", "--porcelain").stdout.replace("\\", "/")
                self.assertIn(path.resolve().as_posix(), registered)
                self.assertIn(f"worktree '{path.resolve()}': desktop session worktree", line)

    def test_shared_head_branch_does_not_remove_desktop_worktree(self):
        desktop = self.repo / ".claude" / "worktrees" / "session"
        desktop.parent.mkdir(parents=True)
        ordinary = self.tmp / "zzz-ordinary"
        self._git("worktree", "add", "-b", "task/shared", str(desktop), "main")
        self._git("worktree", "add", "--force", str(ordinary), "task/shared")
        before = self._git("worktree", "list", "--porcelain").stdout
        # Resolve Windows short names; Path equality also normalizes Windows case and slashes.
        paths = [Path(entry["path"]).resolve() for entry in parse_worktree_porcelain(before)]
        self.assertLess(paths.index(desktop.resolve()), paths.index(ordinary.resolve()))

        line = self._cleanup("task/shared")

        self.assertTrue((desktop / "README.md").is_file())
        self.assertTrue((ordinary / "README.md").is_file())
        self.assertEqual(before, self._git("worktree", "list", "--porcelain").stdout)
        self.assertIn("desktop session worktree", line)
        self.assertIn("multiple worktrees", line)

    def test_registered_alias_to_desktop_worktree_is_kept(self):
        registered_parent = self.tmp / "registered"
        candidate = registered_parent / "session"
        self._git("worktree", "add", "-b", "task/alias", str(candidate), "main")
        desktop_parent = self.repo / ".ClAuDe" / "WoRkTrEeS"
        desktop_parent.parent.mkdir()
        registered_parent.rename(desktop_parent)
        if sys.platform == "win32":
            subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(registered_parent), str(desktop_parent)],
                check=True, capture_output=True,
            )
        else:
            registered_parent.symlink_to(desktop_parent, target_is_directory=True)
        desktop = desktop_parent / "session"
        self.assertEqual(candidate.resolve(), desktop.resolve())
        status = subprocess.run(
            ["git", "-C", str(candidate), "status", "--porcelain"],
            check=True, capture_output=True, text=True,
        )
        self.assertEqual(status.stdout, "")
        before = self._git("worktree", "list", "--porcelain").stdout

        line = self._cleanup("task/alias")

        self.assertTrue((desktop / "README.md").is_file())
        self.assertEqual(before, self._git("worktree", "list", "--porcelain").stdout)
        self.assertIn("task/alias", self._git("branch", "--list", "task/alias").stdout)
        self.assertIn(f"worktree '{desktop.resolve()}': desktop session worktree", line)

    def test_temp_folder_removed_only_for_matching_ticket(self):
        run_a, run_b = self.runs / "run-a", self.runs / "run-b"
        for run, number in ((run_a, 70), (run_b, 71)):
            run.mkdir()
            (run / "run.json").write_text(json.dumps(
                {"run_id": run.name, "latest_status": "SUCCESS", "turn_count": 1,
                 "ticket_links": [{"repo": "owner/repo", "number": number}]}), encoding="utf-8")
            (run / "result.json").write_text(json.dumps({"status": "SUCCESS"}), encoding="utf-8")
            (run / "receipt_read.json").write_text(json.dumps({"turn": 1}), encoding="utf-8")
            (self.tmp / run.name).mkdir()
        with mock.patch("agy_task.ticket_cleanup.platform_ops.temp_dir", return_value=self.tmp), \
                mock.patch("agy_task.ship_cleanup._repo_slug", return_value=None):
            line = cleanup_after_merge(self.repo, "main", "task/head", tickets=["owner/repo#70"], runs_dir=self.runs)
        self.assertFalse((self.tmp / "run-a").exists())
        self.assertTrue((self.tmp / "run-b").exists())
        self.assertIn("temp 'run-a'", line)

    def test_temp_folder_not_removed_without_matching_repo_identity(self):
        links = {"run-other-repo": {"repo": "org/code", "number": 70}, "run-no-repo": {"number": 70}}
        for name, link in links.items():
            run = self.runs / name
            run.mkdir()
            (run / "run.json").write_text(json.dumps(
                {"run_id": name, "latest_status": "SUCCESS", "turn_count": 1, "ticket_links": [link]}), encoding="utf-8")
            (run / "result.json").write_text(json.dumps({"status": "SUCCESS"}), encoding="utf-8")
            (run / "receipt_read.json").write_text(json.dumps({"turn": 1}), encoding="utf-8")
            (self.tmp / name).mkdir()
        with mock.patch("agy_task.ticket_cleanup.platform_ops.temp_dir", return_value=self.tmp), \
                mock.patch("agy_task.ship_cleanup._repo_slug", return_value=None):
            cleanup_after_merge(self.repo, "main", "task/head", tickets=["org/issues#70"], runs_dir=self.runs)
        for name in links:
            self.assertTrue((self.tmp / name).exists(), name)

    def _ticket_run_with_temp(self, name: str, worktree: Path, *, receipt_read: bool = True) -> Path:
        run = self.runs / name
        run.mkdir()
        (run / "run.json").write_text(json.dumps(
            {"run_id": run.name, "cwd": str(worktree), "latest_status": "SUCCESS", "turn_count": 1,
             "ticket_links": [{"repo": "owner/repo", "number": 70}]}), encoding="utf-8")
        (run / "result.json").write_text(json.dumps({"status": "SUCCESS"}), encoding="utf-8")
        if receipt_read:
            (run / "receipt_read.json").write_text(json.dumps({"turn": 1}), encoding="utf-8")
        temp = self.tmp / run.name
        temp.mkdir()
        return temp

    def test_keep_ticket_open_cleanup_leaves_temp_and_removes_worktree(self):
        path = self._task_worktree("keep-open")
        self._git("merge", "--no-ff", "task/keep-open", "-m", "merge keep-open")
        temp = self._ticket_run_with_temp("run-keep-open", path)
        with mock.patch("agy_task.ticket_cleanup.platform_ops.temp_dir", return_value=self.tmp), \
                mock.patch("agy_task.ship_cleanup._repo_slug", return_value=None):
            line = cleanup_after_merge(
                self.repo, "main", "task/keep-open", tickets=["owner/repo#70"],
                runs_dir=self.runs, keep_ticket_temp=True,
            )

        self.assertTrue(temp.exists())
        self.assertFalse(path.exists())
        self.assertNotIn("task/keep-open", self._git("branch", "--list", "task/keep-open").stdout)
        self.assertIn("worktree+branch 'task/keep-open'", line)

    def test_keep_ticket_open_cleanup_keeps_unread_receipt_worktree(self):
        path = self._task_worktree("unread-open")
        self._git("merge", "--no-ff", "task/unread-open", "-m", "merge unread-open")
        temp = self._ticket_run_with_temp("run-unread-open", path, receipt_read=False)
        with mock.patch("agy_task.ticket_cleanup.platform_ops.temp_dir", return_value=self.tmp), \
                mock.patch("agy_task.ship_cleanup._repo_slug", return_value=None):
            line = cleanup_after_merge(
                self.repo, "main", "task/unread-open", tickets=["owner/repo#70"],
                runs_dir=self.runs, keep_ticket_temp=True,
            )

        self.assertTrue(temp.exists())
        self.assertTrue(path.exists())
        self.assertIn("active/unread", line)

    def test_remote_head_deleted_with_lease(self):
        remote = self._bare_remote()
        path = self._task_worktree("lease")
        self._git("push", "-q", "origin", "task/lease")
        merged_sha = self._git("rev-parse", "task/lease").stdout.strip()
        self._git("merge", "--no-ff", "task/lease", "-m", "merge task")
        self._git("push", "-q", "origin", "main")

        line = cleanup_after_merge(self.repo, "main", "task/lease", head_sha=merged_sha, runs_dir=self.runs)

        self.assertFalse(path.exists())
        self.assertNotIn("task/lease", self._remote_branches(remote))
        self.assertIn("remote origin/task/lease", line)

    def test_remote_head_moved_after_merge_is_kept(self):
        remote = self._bare_remote()
        path = self._task_worktree("moved")
        self._git("push", "-q", "origin", "task/moved")
        merged_sha = self._git("rev-parse", "task/moved").stdout.strip()
        self._git("merge", "--no-ff", "task/moved", "-m", "merge task")
        (path / "later.txt").write_text("later", encoding="utf-8")
        subprocess.run(["git", "-C", str(path), "add", "later.txt"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(path), "commit", "-m", "later"], check=True, capture_output=True)
        self._git("push", "-q", "origin", "task/moved")

        line = cleanup_after_merge(self.repo, "main", "task/moved", head_sha=merged_sha, runs_dir=self.runs)

        self.assertIn("task/moved", self._remote_branches(remote))
        self.assertIn("remote origin/task/moved:", line)

    def test_ticket_ship_cleanup_archives_cherry_picked_worktree_and_probe_log(self):
        import tarfile
        path = self._task_worktree("cherry")
        sha = self._git("rev-parse", "task/cherry").stdout.strip()
        self._git("cherry-pick", "--no-commit", sha)
        self._git("commit", "-m", "cherry copy")
        (path / "probe.log").write_text("probe\n", encoding="utf-8")
        run = self.runs / "run-cherry"
        run.mkdir()
        (run / "run.json").write_text(json.dumps(
            {"run_id": run.name, "cwd": str(path), "latest_status": "SUCCESS", "turn_count": 1,
             "ticket_links": [{"repo": "owner/repo", "number": 70}]}), encoding="utf-8")
        (run / "result.json").write_text(json.dumps({"status": "SUCCESS"}), encoding="utf-8")
        (run / "receipt_read.json").write_text(json.dumps({"turn": 1}), encoding="utf-8")
        temp = self.tmp / run.name
        temp.mkdir()

        with mock.patch("agy_task.ticket_cleanup.platform_ops.temp_dir", return_value=self.tmp), \
                mock.patch("agy_task.ship_cleanup._repo_slug", return_value=None):
            line = cleanup_after_merge(
                self.repo, "main", "task/cherry", tickets=["owner/repo#70"],
                runs_dir=self.runs,
            )

        self.assertFalse(path.exists())
        self.assertFalse(temp.exists())
        self.assertEqual(self._git("rev-parse", "archive/task/cherry").stdout.strip(), sha)
        self.assertNotIn("task/cherry", self._git("branch", "--list", "task/cherry").stdout)
        bundle = self.runs / "_worktree-archive" / self.repo.name / path.name / "changes.tar.gz"
        with tarfile.open(bundle, "r:gz") as tf:
            self.assertIn("probe.log", tf.getnames())
        self.assertIn("archived", line)

    def test_no_cleanup_flag_skips_cleanup(self):
        self.assertTrue(build_parser().parse_args(["ship", "--body", "x", "--no-cleanup"]).no_cleanup)

        def fake_run(cmd, **kwargs):
            stdout = json.dumps({"url": "https://example/pull/1"}) if "view" in cmd else ""
            return subprocess.CompletedProcess(cmd, 0, stdout, "")

        no_git = self.tmp / "not-a-repo"
        no_git.mkdir()
        write_review_pass(self.runs, "abc")
        reviews = write_review_lineup(self.runs, "abc")
        with mock.patch("agy_task.ship.get_git_branch_sha", return_value="abc"), \
                mock.patch("agy_task.ship.check_branch_freshness", return_value=None), \
                mock.patch("agy_task.ship.check_full_suite_record", return_value=(True, "")), \
                mock.patch("agy_task.ship.check_pr_body", return_value=(True, "")), \
                mock.patch("agy_task.ship.is_change_large", return_value=(False, None)), \
                mock.patch("agy_task.ship.check_test_growth", return_value=(True, "")), \
                mock.patch("agy_task.ship.subprocess.run", side_effect=fake_run), \
                mock.patch("agy_task.ship.cleanup_after_merge") as cleanup:
            rc, msg = ship_commit(no_git, "body", tickets=["org/repo#70"], head_branch="task/head",
                                  merge=True, no_cleanup=True, runs_dir=self.runs, reviews=reviews)
        self.assertEqual(rc, 0, msg)
        cleanup.assert_not_called()

    def test_keep_ticket_open_ship_passes_real_tickets_and_temp_flag(self):
        self.assertTrue(
            build_parser().parse_args(["ship", "--body", "x", "--keep-ticket-open"]).keep_ticket_open
        )

        def fake_run(cmd, **kwargs):
            stdout = json.dumps({"url": "https://example/pull/1"}) if "view" in cmd else ""
            return subprocess.CompletedProcess(cmd, 0, stdout, "")

        no_git = self.tmp / "not-a-repo"
        no_git.mkdir()
        write_review_pass(self.runs, "abc")
        reviews = write_review_lineup(self.runs, "abc")
        with mock.patch("agy_task.ship.get_git_branch_sha", return_value="abc"), \
                mock.patch("agy_task.ship.check_branch_freshness", return_value=None), \
                mock.patch("agy_task.ship.check_full_suite_record", return_value=(True, "")), \
                mock.patch("agy_task.ship.check_pr_body", return_value=(True, "")), \
                mock.patch("agy_task.ship.is_change_large", return_value=(False, None)), \
                mock.patch("agy_task.ship.check_test_growth", return_value=(True, "")), \
                mock.patch("agy_task.ship.subprocess.run", side_effect=fake_run), \
                mock.patch("agy_task.ship.cleanup_after_merge", return_value="Cleanup: removed 0; kept 0.") as cleanup:
            rc, msg = ship_commit(no_git, "body", tickets=["org/repo#70"], head_branch="task/head",
                                  merge=True, keep_ticket_open=True, runs_dir=self.runs, reviews=reviews)
        self.assertEqual(rc, 0, msg)
        self.assertEqual(cleanup.call_args.kwargs["tickets"], ["org/repo#70"])
        self.assertTrue(cleanup.call_args.kwargs["keep_ticket_temp"])

    def test_keep_ticket_open_ship_skips_closing_side_effects(self):
        def fake_run(cmd, **kwargs):
            stdout = json.dumps({"url": "https://example/pull/1"}) if "view" in cmd else ""
            return subprocess.CompletedProcess(cmd, 0, stdout, "")

        no_git = self.tmp / "not-a-repo"
        no_git.mkdir()
        write_review_pass(self.runs, "abc")
        reviews = write_review_lineup(self.runs, "abc")
        for keep, expected in ((True, False), (False, True)):
            with self.subTest(keep_ticket_open=keep), \
                    mock.patch("agy_task.ship.get_git_branch_sha", return_value="abc"), \
                    mock.patch("agy_task.ship.check_branch_freshness", return_value=None), \
                    mock.patch("agy_task.ship.check_full_suite_record", return_value=(True, "")), \
                    mock.patch("agy_task.ship.check_pr_body", return_value=(True, "")), \
                    mock.patch("agy_task.ship.is_change_large", return_value=(False, None)), \
                    mock.patch("agy_task.ship.check_test_growth", return_value=(True, "")), \
                    mock.patch("agy_task.ship.subprocess.run", side_effect=fake_run), \
                    mock.patch("agy_task.ship._board_ship_merged") as merged, \
                    mock.patch("agy_task.ship.cleanup_after_merge", return_value="Cleanup: removed 0; kept 0."):
                rc, msg = ship_commit(
                    no_git, "body", tickets=["org/repo#70"], head_branch="task/head",
                    merge=True, keep_ticket_open=keep, runs_dir=self.runs, reviews=reviews,
                )
            self.assertEqual(rc, 0, msg)
            self.assertIs(merged.called, expected)


if __name__ == "__main__":
    unittest.main()
