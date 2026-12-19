"""Tests for ship PR title derivation and refusal of worker-style titles."""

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

from test_ship import SAMPLE_VALID_BODY, _ShipCommandMixin, add_local_remote, slow, write_review_lineup, write_review_pass


@slow
class TestShipPrTitle(_ShipCommandMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        os.environ["AGY_TASK_GH"] = str(self.fake_gh_script)
        add_local_remote(self.repo_dir, self.temp_dir)

    def _body_file(self):
        body_file = self.temp_dir / "body.md"
        body_file.write_text(SAMPLE_VALID_BODY, encoding="utf-8")
        return body_file

    def _run_ship(self, *extra):
        cmd = [
            sys.executable,
            str(SCRIPTS_DIR / "agy-task.py"),
            "ship",
            "--cwd", str(self.repo_dir),
            "--runs-dir", str(self.runs_dir),
            "--body-file", str(self._body_file()),
            *extra,
        ]
        return subprocess.run(cmd, capture_output=True, text=True)

    def _gh_calls(self):
        if not self.fake_gh_log.exists():
            return []
        text = self.fake_gh_log.read_text(encoding="utf-8")
        return [json.loads(line) for line in text.splitlines()]

    def _created_title(self):
        create = next(call for call in self._gh_calls() if call[:2] == ["pr", "create"])
        return create[create.index("--title") + 1]

    def test_uses_first_ticket_title_for_both_ticket_forms(self):
        self._write_record(self.head_sha, ok=True)
        write_review_pass(self.runs_dir, self.head_sha, ticket=("org/repo", 70))
        os.environ["FAKE_GH_ISSUE_TITLE"] = "把发布标题换成人话"
        for ticket in ("org/repo#70", "#70"):
            with self.subTest(ticket=ticket):
                result = self._run_ship("--ticket", ticket)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self._created_title(), "把发布标题换成人话")

    def test_dry_run_lists_title_blocker_with_other_blockers(self):
        subjects = (
            "w-954: 修一下标题",
            "Merge remote-tracking branch 'origin/main' into task",
        )
        for subject in subjects:
            with self.subTest(subject=subject):
                subprocess.run(
                    ["git", "-C", str(self.repo_dir), "commit", "--allow-empty", "-m", subject],
                    check=True, capture_output=True,
                )
                result = self._run_ship("--dry-run")
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("[title]", result.stderr)
                self.assertIn(subject, result.stderr)
                self.assertIn("[full-suite record]", result.stderr)
                self.assertIn("[PR body]", result.stderr)
                self.assertIn("--title", result.stderr)

    def test_dry_run_pr_query_error_warns_without_title_blocker(self):
        subprocess.run(
            ["git", "-C", str(self.repo_dir), "commit", "--allow-empty",
             "-m", "w-954: 新提交"],
            check=True, capture_output=True,
        )
        os.environ["FAKE_GH_PR_ERROR_ALWAYS"] = "1"
        result = self._run_ship("--dry-run")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("Warning: 查已有 PR 失败", result.stderr)
        self.assertNotIn("[title]", result.stderr)

    def test_existing_open_pr_keeps_title_without_rejection(self):
        self._write_record(self.head_sha, ok=True)
        write_review_pass(self.runs_dir, self.head_sha, ticket=("org/repo", 70))
        reviews = write_review_lineup(self.runs_dir, self.head_sha)
        os.environ["FAKE_GH_PR_EXISTS"] = "1"
        os.environ["FAKE_GH_PR_TITLE"] = "w-954: 老 PR 标题"
        os.environ["FAKE_GH_ISSUE_TITLE"] = "工单里的人类标题"
        result = self._run_ship("--ticket", "org/repo#70", "--merge", *(f for r in reviews for f in ("--review", r)))
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self._gh_calls()
        edit = next(call for call in calls if call[:2] == ["pr", "edit"])
        self.assertIn("--body-file", edit)
        self.assertNotIn("--title", edit)
        self.assertFalse(any(call[:2] == ["pr", "create"] for call in calls))
        self.assertTrue(any(call[:2] == ["pr", "merge"] for call in calls))

    def test_transient_pr_query_error_still_merges_existing_pr(self):
        self._write_record(self.head_sha, ok=True)
        write_review_pass(self.runs_dir, self.head_sha, ticket=("org/repo", 70))
        reviews = write_review_lineup(self.runs_dir, self.head_sha)
        os.environ["FAKE_GH_PR_EXISTS"] = "1"
        os.environ["FAKE_GH_PR_TITLE"] = "w-954: 老 PR 标题"
        os.environ["FAKE_GH_PR_FAIL_ONCE"] = str(self.temp_dir / "pr-view-failed")
        os.environ["FAKE_GH_ISSUE_TITLE"] = "工单里的人类标题"
        result = self._run_ship("--ticket", "org/repo#70", "--merge", *(f for r in reviews for f in ("--review", r)))
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self._gh_calls()
        self.assertTrue(any(call[:2] == ["pr", "merge"] for call in calls))
        self.assertFalse(any(call[:2] == ["pr", "create"] for call in calls))
        edit = next(call for call in calls if call[:2] == ["pr", "edit"])
        self.assertNotIn("--title", edit)

    def test_dry_run_custom_remote_open_pr_skips_title_blocker(self):
        subprocess.run(
            ["git", "-C", str(self.repo_dir), "remote", "add", "release",
             "https://github.com/org/repo.git"],
            check=True, capture_output=True,
        )
        subprocess.run(
            ["git", "-C", str(self.repo_dir), "commit", "--allow-empty",
             "-m", "w-954: 新提交"],
            check=True, capture_output=True,
        )
        os.environ["FAKE_GH_PR_EXISTS"] = "1"
        os.environ["FAKE_GH_PR_REPO"] = "org/repo"
        os.environ["FAKE_GH_PR_TITLE"] = "w-954: release 上的老 PR 标题"
        result = self._run_ship("--ticket", "#70", "--remote", "release", "--dry-run")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertNotIn("[title]", result.stderr)

    def test_merge_uses_release_repo_for_pr_calls(self):
        add_local_remote(self.repo_dir, self.temp_dir, name="release", slug="release/repo")
        self.fake_gh_script.write_text("""import json, os, sys
log = os.environ.get("FAKE_GH_LOG")
if log:
    with open(log, "a", encoding="utf-8") as f:
        f.write(json.dumps(sys.argv[1:]) + "\\n")
args = sys.argv[1:]
repo = args[args.index("--repo") + 1] if "--repo" in args else ""
if args[:2] == ["pr", "view"]:
    if repo == "release/repo":
        print(json.dumps({
            "number": 77,
            "url": "https://github.com/release/repo/pull/77",
            "state": "OPEN",
            "baseRefName": "main",
            "title": "release 的 PR",
        }))
        sys.exit(0)
    if repo == "org/repo":
        print(json.dumps({
            "number": 12,
            "url": "https://github.com/org/repo/pull/12",
            "state": "OPEN",
            "baseRefName": "main",
            "title": "origin 的 PR",
        }))
        sys.exit(0)
    sys.stderr.write("no pull requests found\\n")
    sys.exit(1)
if args[:2] == ["pr", "edit"]:
    print("edited")
    sys.exit(0)
if args[:2] == ["pr", "merge"]:
    print("Merged pull request")
    sys.exit(0)
if args[:2] == ["pr", "create"]:
    print("https://github.com/release/repo/pull/99")
    sys.exit(0)
if args[:2] == ["api"]:
    print("true")
    sys.exit(0)
sys.exit(0)
""", encoding="utf-8")
        self._write_record(self.head_sha, ok=True)
        write_review_pass(self.runs_dir, self.head_sha, ticket=("org/repo", 70))
        reviews = write_review_lineup(self.runs_dir, self.head_sha)
        result = self._run_ship("--ticket", "org/repo#70", "--remote", "release", "--merge", *(f for r in reviews for f in ("--review", r)))
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self._gh_calls()
        edit = next(call for call in calls if call[:2] == ["pr", "edit"])
        merge = next(call for call in calls if call[:2] == ["pr", "merge"])
        for call in (edit, merge):
            self.assertEqual(call[call.index("--repo") + 1], "release/repo")
        self.assertFalse(any(call[:2] == ["pr", "create"] for call in calls))

    def test_finish_preflight_reports_bad_auto_title(self):
        body_file = self._body_file()
        os.environ["FAKE_GH_ISSUE_TITLE"] = "w-954: 工单标题"
        result = subprocess.run(
            [
                sys.executable,
                str(SCRIPTS_DIR / "agy-task.py"),
                "finish",
                "--cwd", str(self.repo_dir),
                "--runs-dir", str(self.runs_dir),
                "--ticket", "#70",
                "--body-file", str(body_file),
                "--review", "missing-review",
                "--ship",
            ],
            capture_output=True,
            text=True,
        )
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 1, output)
        self.assertIn("[title]", output)
        self.assertIn("w-954", output)
        self.assertNotIn("可以发布", output)

    def test_no_open_pr_blocks_worker_title_before_push(self):
        subprocess.run(
            ["git", "-C", str(self.repo_dir), "commit", "--allow-empty",
             "-m", "w-954: 新提交"],
            check=True, capture_output=True,
        )
        head = subprocess.run(
            ["git", "-C", str(self.repo_dir), "rev-parse", "HEAD"],
            check=True, capture_output=True, text=True,
        ).stdout.strip()
        self._write_record(head, ok=True)
        write_review_pass(self.runs_dir, head, ticket=("org/repo", 70))
        result = self._run_ship("--ticket", "org/repo#70")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("--title", result.stderr)
        git_log = (
            self.fake_git_log.read_text(encoding="utf-8")
            if self.fake_git_log.exists()
            else ""
        )
        self.assertNotIn("push", git_log)
        self.assertFalse(any(call[:2] == ["pr", "create"] for call in self._gh_calls()))

    def test_explicit_title_overrides_ticket_title(self):
        self._write_record(self.head_sha, ok=True)
        write_review_pass(self.runs_dir, self.head_sha, ticket=("org/repo", 70))
        os.environ["FAKE_GH_ISSUE_TITLE"] = "工单里的标题"
        result = self._run_ship(
            "--ticket", "org/repo#70", "--title", "主管指定的人话标题",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self._created_title(), "主管指定的人话标题")


if __name__ == "__main__":
    unittest.main()
