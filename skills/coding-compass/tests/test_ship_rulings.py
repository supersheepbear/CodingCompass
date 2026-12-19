"""Tests for posting supervisor rulings to tickets after ship --merge."""

import contextlib
import io
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
SCRIPTS_DIR = TESTS_DIR.parent / "scripts"
for _p in (SCRIPTS_DIR, TESTS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from agy_task.ship import ship_commit
from test_ship import SAMPLE_VALID_BODY, _ShipCommandMixin, add_local_remote, write_review_lineup, write_review_pass


class TestShipRulings(_ShipCommandMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        add_local_remote(self.repo_dir, self.temp_dir)
        os.environ["CLAUDE_SESSION_ID"] = "rulings-session"
        self._write_record(self.head_sha, ok=True)
        write_review_pass(self.runs_dir, self.head_sha)
        self.reviews = write_review_lineup(self.runs_dir, self.head_sha)
        self.plan_dir = self.runs_dir / "_plans" / "rulings-session"
        self.plan_dir.mkdir(parents=True)

    def _ship(self, **kwargs):
        defaults = dict(
            repo_path=self.repo_dir,
            body=SAMPLE_VALID_BODY,
            spec="62",
            tickets=["org/repo#70"],
            runs_dir=self.runs_dir,
            reviews=self.reviews,
            merge=True,
            no_cleanup=True,
        )
        defaults.update(kwargs)
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            rc, msg = ship_commit(**defaults)
        return rc, msg, stderr.getvalue()

    def _gh_calls(self):
        if not self.fake_gh_log.exists():
            return []
        return [
            json.loads(line)
            for line in self.fake_gh_log.read_text(encoding="utf-8").splitlines()
        ]

    def _comment_calls(self):
        return [call for call in self._gh_calls() if call[:2] == ["issue", "comment"]]

    def test_merge_posts_rulings_file_as_issue_comment(self):
        ruling_file = self.plan_dir / "70-rulings.md"
        content = "- 不修：旧问题不影响结果。\n"
        ruling_file.write_text(content, encoding="utf-8")

        rc, msg, err = self._ship()

        self.assertEqual(rc, 0, msg)
        self.assertEqual(
            self._comment_calls(),
            [[
                "issue", "comment", "70", "--repo", "org/repo",
                "--body-file", str(ruling_file),
            ]],
        )
        self.assertEqual(ruling_file.read_text(encoding="utf-8"), content)

    def test_merge_without_rulings_file_skips_and_prints_hint(self):
        rc, msg, err = self._ship()

        self.assertEqual(rc, 0, msg)
        self.assertEqual(self._comment_calls(), [])
        self.assertIn("没有找到裁定文件", err)
        self.assertIn("70-rulings.md", err)

    def test_comment_failure_warns_without_changing_merge_result(self):
        (self.plan_dir / "70-rulings.md").write_text("裁定记录\n", encoding="utf-8")
        os.environ["FAKE_GH_COMMENT_FAIL"] = "1"

        rc, msg, err = self._ship()

        self.assertEqual(rc, 0, msg)
        self.assertEqual(len(self._comment_calls()), 1)
        self.assertIn("Warning:", err)
        self.assertIn("贴裁定评论失败", err)

    def test_queued_pr_skips_comment_until_merged(self):
        (self.plan_dir / "70-rulings.md").write_text("裁定记录\n", encoding="utf-8")
        os.environ["FAKE_GH_PR_STATE"] = "OPEN"

        rc, msg, err = self._ship()

        self.assertEqual(rc, 0, msg)
        self.assertEqual(self._comment_calls(), [])
        self.assertIn("还不是 MERGED 状态", err)
        self.assertIn("OPEN", err)

    def test_non_default_remote_posts_to_merge_repo_for_bare_ticket(self):
        add_local_remote(self.repo_dir, self.temp_dir, name="upstream", slug="upstream/repo")
        ruling_file = self.plan_dir / "70-rulings.md"
        ruling_file.write_text("裁定记录\n", encoding="utf-8")
        os.environ["FAKE_GH_PR_EXISTS"] = "1"

        rc, msg, _err = self._ship(tickets=["#70"], remote="upstream")

        self.assertEqual(rc, 0, msg)
        self.assertIn(
            ["pr", "view", "12", "--repo", "upstream/repo", "--json", "state"],
            self._gh_calls(),
        )
        self.assertEqual(
            self._comment_calls(),
            [[
                "issue", "comment", "70", "--repo", "upstream/repo",
                "--body-file", str(ruling_file),
            ]],
        )

    def test_default_remote_uses_pr_repo_when_gh_default_differs_from_origin(self):
        ruling_file = self.plan_dir / "70-rulings.md"
        ruling_file.write_text("裁定记录\n", encoding="utf-8")
        os.environ["FAKE_GH_PR_EXISTS"] = "1"
        os.environ["FAKE_GH_PR_URL"] = "https://github.com/upstream/repo/pull/12"

        rc, msg, _err = self._ship(tickets=["#70"])

        self.assertEqual(rc, 0, msg)
        self.assertIn(
            ["pr", "view", "12", "--repo", "upstream/repo", "--json", "state"],
            self._gh_calls(),
        )
        self.assertEqual(
            self._comment_calls(),
            [[
                "issue", "comment", "70", "--repo", "upstream/repo",
                "--body-file", str(ruling_file),
            ]],
        )

    def test_missing_merge_repo_skips_without_query_or_comment(self):
        ruling_file = self.plan_dir / "70-rulings.md"
        ruling_file.write_text("裁定记录\n", encoding="utf-8")
        os.environ["FAKE_GH_PR_EXISTS"] = "1"
        os.environ["FAKE_GH_PR_URL"] = "not-a-pr-url"

        rc, msg, err = self._ship(tickets=["#70"])

        self.assertEqual(rc, 0, msg)
        state_calls = [
            call for call in self._gh_calls()
            if call[:2] == ["pr", "view"] and "--json" in call
            and call[call.index("--json") + 1] == "state"
        ]
        self.assertEqual(state_calls, [])
        self.assertEqual(self._comment_calls(), [])
        self.assertIn("算不出合并目标仓库", err)

    def test_non_merge_ship_does_not_post_rulings(self):
        (self.plan_dir / "70-rulings.md").write_text("裁定记录\n", encoding="utf-8")

        rc, msg, _err = self._ship(merge=False)

        self.assertEqual(rc, 0, msg)
        self.assertEqual(self._comment_calls(), [])


if __name__ == "__main__":
    unittest.main()
