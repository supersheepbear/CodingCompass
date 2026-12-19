"""Tests for ship PR body HEAD line auto-rewrite."""

import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
TESTS_DIR = Path(__file__).resolve().parent
for directory in (SCRIPTS_DIR, TESTS_DIR):
    if str(directory) not in sys.path:
        sys.path.insert(0, str(directory))

from agy_task.ship import ship_commit
from agy_task.ship_body_head import check_pr_body_head, rewrite_head_lines
from helpers import use_temp_home
from test_ship import SAMPLE_VALID_BODY, _ShipCommandMixin, write_review_pass


class TestRewriteHeadLines(unittest.TestCase):
    BASE = (
        "## 大白话\n- 做什么：a。\n- 为什么：b。\n- 怎么算完：c。\n\n"
        "## 概要\nS\n## 证据\nE\n"
        "## 合并风险\n- 双向门\n- 影响范围：本地\n\n"
        "Closes #62\nCloses #70\n\n"
    )
    SHIPPED = "01b6cebc1234567890abcdef1234567890abcdef"

    def test_rewrites_old_head_sha_to_current_short_sha(self):
        body = self.BASE + "HEAD: f51e3836\n"
        rewritten, records = rewrite_head_lines(body, self.SHIPPED)
        self.assertIn("HEAD: 01b6cebc", rewritten)
        self.assertNotIn("f51e3836", rewritten)
        self.assertEqual(records, ["HEAD line f51e3836 -> 01b6cebc"])
        ok, msg = check_pr_body_head(rewritten, self.SHIPPED)
        self.assertTrue(ok, msg)

    def test_rewrites_every_head_line_without_a_match(self):
        body = self.BASE + "HEAD: f51e3836\nHEAD：abc12345\n"
        rewritten, records = rewrite_head_lines(body, self.SHIPPED)
        self.assertIn("HEAD: 01b6cebc", rewritten)
        self.assertIn("HEAD：01b6cebc", rewritten)
        self.assertEqual(len(records), 2)

    def test_only_token_after_head_colon_is_replaced(self):
        body = self.BASE + "Baseline d8bed550 -> HEAD: 36e459c3 -> f51e3836\n"
        rewritten, records = rewrite_head_lines(body, self.SHIPPED)
        self.assertIn("Baseline d8bed550 -> HEAD: 01b6cebc -> f51e3836", rewritten)
        self.assertEqual(records, ["HEAD line 36e459c3 -> 01b6cebc"])

    def test_real_head_line_rewrites_first_sha_and_keeps_history_sha(self):
        body = self.BASE + "- 待发布 HEAD：`f51e3836`（首版提交 `f1ee93a0`，之后四轮修复）\n"
        rewritten, records = rewrite_head_lines(body, self.SHIPPED)
        self.assertIn(
            "- 待发布 HEAD：`01b6cebc`（首版提交 `f1ee93a0`，之后四轮修复）", rewritten
        )
        self.assertEqual(records, ["HEAD line f51e3836 -> 01b6cebc"])

    def test_head_line_with_matching_first_sha_is_untouched(self):
        body = self.BASE + "- 待发布 HEAD：`01b6cebc`（首版提交 `f1ee93a0`）\n"
        rewritten, records = rewrite_head_lines(body, self.SHIPPED)
        self.assertEqual(rewritten, body)
        self.assertEqual(records, [])

    def test_head_line_with_only_old_sha_replaces_it(self):
        body = self.BASE + "- Baseline -> HEAD: `36e459c3`\n"
        rewritten, records = rewrite_head_lines(
            body, "0631cf5f1234567890abcdef1234567890abcdef",
        )
        self.assertIn("- Baseline -> HEAD: `0631cf5f`", rewritten)
        self.assertEqual(len(records), 1)

    def test_body_without_head_line_is_returned_unchanged(self):
        body = self.BASE + "Baseline: f51e3836\n"
        self.assertEqual(rewrite_head_lines(body, self.SHIPPED), (body, []))

    def test_range_form_line_is_not_a_head_line(self):
        body = self.BASE + "2703a0bd..HEAD（214644ea、a0a55141）\n"
        self.assertEqual(rewrite_head_lines(body, self.SHIPPED), (body, []))
        ok, msg = check_pr_body_head(body, self.SHIPPED)
        self.assertTrue(ok, msg)

    def test_head_line_inside_fence_is_not_replaced(self):
        body = self.BASE + "```\nHEAD: f51e3836\n```\n"
        self.assertEqual(rewrite_head_lines(body, self.SHIPPED), (body, []))

    def test_head_inside_identifier_is_not_replaced(self):
        body = self.BASE + "改了 DEFAULT_WORKER_HEADER，见 a1b2c3d4\n"
        self.assertEqual(rewrite_head_lines(body, self.SHIPPED), (body, []))

    def test_head_line_inside_fence_passes_consistency_check(self):
        body = self.BASE + "```\nHEAD: f51e3836\n```\n"
        ok, msg = check_pr_body_head(body, self.SHIPPED)
        self.assertTrue(ok, msg)

    def test_mismatch_problem_suggests_the_fixed_line(self):
        body = self.BASE + "HEAD: f51e3836\n"
        ok, msg = check_pr_body_head(body, self.SHIPPED)
        self.assertFalse(ok)
        self.assertIn("PR body HEAD line names f51e3836, but shipping 01b6cebc", msg)
        self.assertIn("fix it to: HEAD: 01b6cebc", msg)

    def test_arrow_style_uses_token_after_colon(self):
        body = self.BASE + "- Baseline -> HEAD: `36e459c3` -> `0631cf5f`\n"
        ok, msg = check_pr_body_head(body, "0631cf5f1234567890abcdef1234567890abcdef")
        self.assertFalse(ok)
        self.assertIn("PR body HEAD line names 36e459c3, but shipping 0631cf5f", msg)


class TestShipAutoHeadRewrite(_ShipCommandMixin, unittest.TestCase):
    OLD_SHA = "f51e3836"

    def setUp(self):
        super().setUp()
        use_temp_home(self)
        self.body_capture = self.temp_dir / "captured-body.md"
        capture = self.temp_dir / "fake_gh_capture.py"
        capture.write_text("""import json, os, shutil, sys
log_file = os.environ.get("FAKE_GH_LOG")
if log_file:
    with open(log_file, "a", encoding="utf-8") as f:
        f.write(json.dumps(sys.argv[1:]) + "\\n")
args = sys.argv[1:]
if len(args) >= 2 and args[0] == "pr" and args[1] == "view":
    sys.stderr.write("no pull requests found\\n")
    sys.exit(1)
if len(args) >= 2 and args[0] == "pr" and args[1] in ("create", "edit"):
    captured = os.environ.get("FAKE_GH_BODY_CAPTURE")
    if captured and "--body-file" in args:
        shutil.copyfile(args[args.index("--body-file") + 1], captured)
    print("https://github.com/org/repo/pull/12")
    sys.exit(0)
if len(args) >= 2 and args[0] == "api":
    print("true")
    sys.exit(0)
sys.exit(0)
""", encoding="utf-8")
        os.environ["AGY_TASK_GH_BIN"] = str(capture)
        os.environ["AGY_TASK_GH"] = str(capture)
        os.environ["FAKE_GH_BODY_CAPTURE"] = str(self.body_capture)
        subprocess.run(
            ["git", "-C", str(self.repo_dir), "remote", "add", "origin",
             "https://github.com/org/repo.git"],
            check=True, capture_output=True,
        )
        subprocess.run(
            ["git", "-C", str(self.repo_dir), "update-ref", "refs/remotes/origin/main", self.head_sha],
            check=True, capture_output=True,
        )
        self._write_record(self.head_sha, ok=True)
        write_review_pass(self.runs_dir, self.head_sha)

    def _ship(self, body, **kwargs):
        return ship_commit(
            repo_path=self.repo_dir, body=body, spec="62", tickets=["org/repo#70"],
            runs_dir=self.runs_dir, **kwargs,
        )

    def _head_body(self):
        return SAMPLE_VALID_BODY + f"Baseline: deadbeef\nHEAD: {self.OLD_SHA}\n"

    def _gh_calls(self):
        if not self.fake_gh_log.exists():
            return []
        return [
            json.loads(line) for line in self.fake_gh_log.read_text(encoding="utf-8").splitlines()
        ]

    def test_ship_refuses_mismatch_without_fix_flag(self):
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            rc, msg = self._ship(self._head_body())
        self.assertNotEqual(rc, 0)
        self.assertIn(f"HEAD: {self.head_sha[:8]}", msg)
        self.assertIn(self.OLD_SHA, msg)
        self.assertFalse(self.body_capture.exists())
        self.assertFalse(any(call[:2] in (["pr", "create"], ["pr", "edit"]) for call in self._gh_calls()))
        git_calls = self.fake_git_log.read_text(encoding="utf-8") if self.fake_git_log.exists() else ""
        self.assertNotIn("push", git_calls)

    def test_ship_fix_body_head_rewrites_and_publishes(self):
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            rc, msg = self._ship(self._head_body(), fix_body_head=True)
        self.assertEqual(rc, 0, msg)
        self.assertIn("已自动替换", stderr.getvalue())
        captured = self.body_capture.read_text(encoding="utf-8")
        self.assertIn(f"HEAD: {self.head_sha[:8]}", captured)
        self.assertNotIn(self.OLD_SHA, captured)

    def test_ship_fix_body_head_keeps_history_sha(self):
        body = (
            SAMPLE_VALID_BODY
            + f"Baseline: deadbeef\n- 待发布 HEAD: {self.OLD_SHA}"
            "（首版提交 f1ee93a0，之后四轮修复）\n"
        )
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            rc, msg = self._ship(body, fix_body_head=True)
        self.assertEqual(rc, 0, msg)
        self.assertIn("已自动替换", stderr.getvalue())
        captured = self.body_capture.read_text(encoding="utf-8")
        self.assertIn(
            f"- 待发布 HEAD: {self.head_sha[:8]}（首版提交 f1ee93a0，之后四轮修复）",
            captured,
        )
        self.assertIn("f1ee93a0", captured)

    def test_ship_fix_body_head_leaves_range_line_unchanged(self):
        body = SAMPLE_VALID_BODY + "Baseline: deadbeef\n2703a0bd..HEAD (214644ea, a0a55141)\n"
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            rc, msg = self._ship(body, fix_body_head=True)
        self.assertEqual(rc, 0, msg)
        captured = self.body_capture.read_text(encoding="utf-8")
        self.assertIn("2703a0bd..HEAD (214644ea, a0a55141)", captured)

    def test_dry_run_with_fix_flag_previews_without_editing_pr(self):
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            rc, msg = self._ship(self._head_body(), dry_run=True, fix_body_head=True)
        self.assertEqual(rc, 0, msg)
        self.assertIn("Dry run: 正文 HEAD 行将自动替换", stderr.getvalue())
        self.assertFalse(any(call[:2] in (["pr", "create"], ["pr", "edit"]) for call in self._gh_calls()))
        self.assertFalse(self.body_capture.exists())
        git_calls = self.fake_git_log.read_text(encoding="utf-8") if self.fake_git_log.exists() else ""
        self.assertNotIn("push", git_calls)

    def test_body_without_head_line_reminds_and_continues(self):
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            rc, msg = self._ship(SAMPLE_VALID_BODY, dry_run=True)
        self.assertEqual(rc, 0, msg)
        self.assertIn("没有 HEAD 行", stderr.getvalue())
