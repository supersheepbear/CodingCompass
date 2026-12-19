"""Tests for ship merge freshness against the remote target branch."""

import json
import os
from pathlib import Path
import subprocess
import sys
import unittest

TESTS_DIR = Path(__file__).resolve().parent
SCRIPTS_DIR = TESTS_DIR.parent / "scripts"
for _p in (SCRIPTS_DIR, TESTS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from test_ship import SAMPLE_VALID_BODY, _ShipCommandMixin, slow, write_review_lineup, write_review_pass

REMINDER = "先变基或合入最新主线，在新提交上重跑完整测试再发"


@slow
class TestShipMergeFreshness(_ShipCommandMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.body_file = self.temp_dir / "body.md"
        self.body_file.write_text(SAMPLE_VALID_BODY, encoding="utf-8")

    def _git(self, *args: str) -> str:
        res = subprocess.run(
            ["git", "-C", str(self.repo_dir), *args],
            check=True, capture_output=True, text=True,
        )
        return res.stdout.strip()

    def _add_local_origin(self, push_main: bool = True) -> Path:
        remote = self.temp_dir / "remotes" / "github.com" / "org" / "repo.git"
        remote.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init", "--bare", str(remote)], check=True, capture_output=True)
        self._git("remote", "add", "origin", str(remote))
        if push_main:
            self._git("push", "-q", "origin", "main")
        return remote

    def _advance_remote_main(self) -> str:
        remote = self.temp_dir / "remotes" / "github.com" / "org" / "repo.git"
        other = self.temp_dir / "other-main"
        subprocess.run(
            ["git", "clone", "-q", "-b", "main", str(remote), str(other)],
            check=True, capture_output=True,
        )
        name = self._git("config", "user.name")
        email = self._git("config", "user.email")
        for key, value in (("user.name", name), ("user.email", email)):
            subprocess.run(
                ["git", "-C", str(other), "config", key, value],
                check=True, capture_output=True,
            )
        (other / "main.txt").write_text("main moved ahead\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(other), "add", "main.txt"], check=True, capture_output=True)
        subprocess.run(
            ["git", "-C", str(other), "commit", "-m", "main moved ahead"],
            check=True, capture_output=True,
        )
        new_main = subprocess.run(
            ["git", "-C", str(other), "rev-parse", "HEAD"],
            check=True, capture_output=True, text=True,
        ).stdout.strip()
        subprocess.run(
            ["git", "-C", str(other), "push", "-q", "origin", "main"],
            check=True, capture_output=True,
        )
        return new_main

    def _commit_feature(self) -> str:
        (self.repo_dir / "feature.txt").write_text("feature\n", encoding="utf-8")
        self._git("add", "feature.txt")
        self._git("commit", "-m", "feat: branch work")
        self.head_sha = self._git("rev-parse", "HEAD")
        self._write_record(self.head_sha, ok=True)
        write_review_pass(self.runs_dir, self.head_sha, ticket=("org/repo", 70))
        self.review_args = [f for r in write_review_lineup(self.runs_dir, self.head_sha) for f in ("--review", r)]
        return self.head_sha

    def _run_ship(self, *extra: str) -> subprocess.CompletedProcess:
        cmd = [
            sys.executable,
            str(SCRIPTS_DIR / "agy-task.py"),
            "ship",
            "--cwd", str(self.repo_dir),
            "--runs-dir", str(self.runs_dir),
            "--body-file", str(self.body_file),
            "--spec", "62",
            "--ticket", "org/repo#70",
            "--no-cleanup",
            *extra,
            *(self.review_args if "--merge" in extra else []),
        ]
        return subprocess.run(cmd, capture_output=True, text=True)

    def _git_calls(self) -> list[list[str]]:
        if not self.fake_git_log.exists():
            return []
        return [json.loads(line) for line in self.fake_git_log.read_text(encoding="utf-8").splitlines()]

    def _gh_calls(self) -> list[list[str]]:
        if not self.fake_gh_log.exists():
            return []
        return [json.loads(line) for line in self.fake_gh_log.read_text(encoding="utf-8").splitlines()]

    def test_merge_refuses_branch_behind_remote_main_without_push_or_merge(self):
        self._add_local_origin()
        self._advance_remote_main()
        self._commit_feature()

        result = self._run_ship("--merge")

        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(REMINDER, result.stderr)
        self.assertFalse(any("fetch" in call for call in self._git_calls()))
        self.assertFalse(any("push" in call for call in self._git_calls()))
        self.assertFalse(any(call[:2] in (["pr", "create"], ["pr", "merge"]) for call in self._gh_calls()))

    def test_merge_succeeds_when_branch_contains_remote_main_latest(self):
        self._add_local_origin()
        self._commit_feature()

        result = self._run_ship("--merge")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn(REMINDER, result.stderr)
        self.assertTrue(any("push" in call for call in self._git_calls()))
        self.assertTrue(any(call[:2] == ["pr", "merge"] for call in self._gh_calls()))

    def test_non_merge_ship_warns_but_creates_pr_when_behind(self):
        self._add_local_origin()
        self._advance_remote_main()
        self._commit_feature()

        result = self._run_ship()

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(REMINDER, result.stderr)
        self.assertTrue(any("push" in call for call in self._git_calls()))
        calls = self._gh_calls()
        self.assertTrue(any(call[:2] == ["pr", "create"] for call in calls))
        self.assertFalse(any(call[:2] == ["pr", "merge"] for call in calls))

    def test_dry_run_warns_about_behind_without_blocking(self):
        self._add_local_origin()
        self._advance_remote_main()
        self._commit_feature()

        result = self._run_ship("--dry-run")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("no blockers", result.stdout)
        self.assertIn(REMINDER, result.stderr)
        self.assertFalse(any("push" in call for call in self._git_calls()))

    def test_merge_refuses_when_remote_lookup_fails(self):
        self._write_record(self.head_sha, ok=True)
        write_review_pass(self.runs_dir, self.head_sha, ticket=("org/repo", 70))
        self.review_args = [f for r in write_review_lineup(self.runs_dir, self.head_sha) for f in ("--review", r)]

        result = self._run_ship("--merge")

        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("查询远端", result.stderr)
        self.assertFalse(any("push" in call for call in self._git_calls()))
        self.assertFalse(any(call[:2] == ["pr", "merge"] for call in self._gh_calls()))

    def test_merge_refuses_when_remote_base_branch_is_missing(self):
        self._add_local_origin(push_main=False)
        self._write_record(self.head_sha, ok=True)
        write_review_pass(self.runs_dir, self.head_sha, ticket=("org/repo", 70))
        self.review_args = [f for r in write_review_lineup(self.runs_dir, self.head_sha) for f in ("--review", r)]

        result = self._run_ship("--merge")

        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("找不到目标分支", result.stderr)
        self.assertFalse(any("push" in call for call in self._git_calls()))
        self.assertFalse(any(call[:2] == ["pr", "merge"] for call in self._gh_calls()))

    def test_merge_refuses_when_remote_only_has_same_named_tag(self):
        self._add_local_origin(push_main=False)
        self._git("tag", "main")
        self._git("push", "-q", "origin", "refs/tags/main")
        self._write_record(self.head_sha, ok=True)
        write_review_pass(self.runs_dir, self.head_sha, ticket=("org/repo", 70))
        self.review_args = [f for r in write_review_lineup(self.runs_dir, self.head_sha) for f in ("--review", r)]

        result = self._run_ship("--merge")

        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("找不到目标分支", result.stderr)
        self.assertFalse(any("push" in call for call in self._git_calls()))
        self.assertFalse(any(call[:2] == ["pr", "merge"] for call in self._gh_calls()))

    def test_merge_refuses_existing_pr_with_different_base_branch(self):
        self._add_local_origin()
        self._commit_feature()
        os.environ["FAKE_GH_PR_EXISTS"] = "1"
        os.environ["FAKE_GH_PR_BASE"] = "release"

        result = self._run_ship("--merge")

        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("目标分支", result.stderr)
        self.assertIn("release", result.stderr)
        self.assertFalse(any("push" in call for call in self._git_calls()))
        calls = self._gh_calls()
        self.assertFalse(any(call[:2] in (["pr", "create"], ["pr", "edit"], ["pr", "merge"]) for call in calls))

    def test_dry_run_does_not_change_local_remote_refs(self):
        self._add_local_origin()
        self._advance_remote_main()
        self._commit_feature()
        before = self._git("for-each-ref", "refs/remotes")

        result = self._run_ship("--dry-run")

        after = self._git("for-each-ref", "refs/remotes")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(before, after)
        self.assertIn(REMINDER, result.stderr)
        self.assertFalse(any("fetch" in call for call in self._git_calls()))
        self.assertFalse(any("push" in call for call in self._git_calls()))

    def test_merge_refuses_when_existing_pr_lookup_keeps_failing(self):
        self._add_local_origin()
        self._commit_feature()
        os.environ["FAKE_GH_PR_ERROR_ALWAYS"] = "1"

        result = self._run_ship("--merge")

        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("查已有 PR 失败", result.stderr)
        self.assertFalse(any("push" in call for call in self._git_calls()))
        calls = self._gh_calls()
        self.assertTrue(any(call[:2] == ["pr", "view"] for call in calls))
        self.assertFalse(
            any(call[:2] in (["pr", "create"], ["pr", "edit"], ["pr", "merge"]) for call in calls)
        )


if __name__ == "__main__":
    unittest.main()
