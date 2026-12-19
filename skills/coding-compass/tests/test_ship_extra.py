"""Tests for agy-task ship subcommand core happy paths and cross-repo flows."""

import contextlib
import io
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import unittest

TESTS_DIR = Path(__file__).resolve().parent
SCRIPTS_DIR = TESTS_DIR.parent / "scripts"
for _p in (SCRIPTS_DIR, TESTS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from agy_task.agent_config import load_agent_config
from agy_task.review_snapshot import open_review_activity
from agy_task.ship import ship_commit
from agy_task.ship_checks import check_pr_body
from helpers import use_temp_home
from test_ship import SAMPLE_VALID_BODY, _ShipCommandMixin, slow, write_review_pass


@slow
class TestShipCommandExtra(_ShipCommandMixin, unittest.TestCase):
    def test_happy_path_large_with_available_reviewers_passes(self):
        self._write_record(self.head_sha, ok=True)
        cfg = load_agent_config()
        lineup = cfg["roles"]["round1_reviewers"]
        review_ids = []
        for i, target in enumerate(lineup, 1):
            rid = f"primary-{i}"
            review_ids.append(rid)

            def writer(snapshot, _decision, rid=rid, target=target, i=i):
                run = self.runs_dir / rid
                run.mkdir()
                turn = run / "turns" / "001"
                turn.mkdir(parents=True)
                payload = {"status": "SUCCESS", "response": "VERDICT: PASS", "head_sha": self.head_sha}
                (turn / "result.json").write_text(json.dumps(payload), encoding="utf-8")
                (run / "result.json").write_text(json.dumps(payload), encoding="utf-8")
                agent, model = target.split("/", 1)
                (run / "run.json").write_text(json.dumps({
                    "run_id": rid, "agent": agent, "backend": agent, "model": model,
                    "group": "review", "task_role": "reviewer", "latest_status": "SUCCESS",
                    "review_activity_id": snapshot["activity_id"],
                    "review_snapshot": snapshot,
                    "review_config_fingerprint": snapshot["config_fingerprint"],
                    "review_sequence": {"k": i, "m": len(lineup)},
                    "model_config_version": 2,
                    "conversation_id": f"conversation-{rid}",
                    "turn_count": 1,
                    "ticket_links": [{"repo": "org/repo", "number": 70}],
                }), encoding="utf-8")

            open_review_activity(
                self.runs_dir, config=cfg, target=target,
                ticket={"repo": "org/repo", "number": 70},
                review_sequence=(i, len(lineup)), risk="high", run_id=rid, write_run=writer,
            )

        rc, msg = ship_commit(
            repo_path=self.repo_dir,
            body=SAMPLE_VALID_BODY,
            spec="62",
            tickets=["70"],
            reviews=review_ids,
            is_large=True,
            runs_dir=self.runs_dir,
        )
        self.assertEqual(rc, 0, f"Expected success but got: {msg}")

    def test_default_fake_git_gh_create_stops_at_pr(self):
        self._write_record(self.head_sha, ok=True, skipped=0)
        write_review_pass(self.runs_dir, self.head_sha)
        rc, msg = ship_commit(
            repo_path=self.repo_dir,
            body=SAMPLE_VALID_BODY,
            spec="62",
            tickets=["org/repo#70"],
            runs_dir=self.runs_dir,
        )
        self.assertEqual(rc, 0, f"Expected success but got: {msg}")
        self.assertIn("succeeded", msg.lower())
        self.assertIn("https://github.com/org/repo/pull/12", msg)
        self.assertIn("按合并许可规则处理（见 gates.md）", msg)

        git_calls = self.fake_git_log.read_text(encoding="utf-8").splitlines()
        self.assertTrue(any("push" in call for call in git_calls))

        gh_calls = self.fake_gh_log.read_text(encoding="utf-8").splitlines()
        self.assertTrue(any("view" in call for call in gh_calls))
        create_call = json.loads(next(call for call in gh_calls if "create" in call))
        self.assertIn("--body-file", create_call)
        self.assertNotIn("--body", create_call)
        self.assertFalse(Path(create_call[create_call.index("--body-file") + 1]).exists())
        self.assertFalse(any("merge" in call for call in gh_calls))

    def test_happy_path_fake_git_gh_edit_existing_pr(self):
        self._write_record(self.head_sha, ok=True, skipped=0)
        write_review_pass(self.runs_dir, self.head_sha)
        subprocess.run(
            ["git", "-C", str(self.repo_dir), "remote", "add", "origin",
             "https://github.com/org/repo.git"],
            check=True, capture_output=True,
        )
        os.environ["FAKE_GH_PR_EXISTS"] = "1"
        rc, msg = ship_commit(
            repo_path=self.repo_dir,
            body=SAMPLE_VALID_BODY,
            spec="62",
            tickets=["org/repo#70"],
            runs_dir=self.runs_dir,
        )
        self.assertEqual(rc, 0, f"Expected success but got: {msg}")

        gh_calls = self.fake_gh_log.read_text(encoding="utf-8").splitlines()
        edit_call = json.loads(next(call for call in gh_calls if "edit" in call))
        self.assertIn("--body-file", edit_call)
        self.assertNotIn("--body", edit_call)
        self.assertFalse(Path(edit_call[edit_call.index("--body-file") + 1]).exists())
        self.assertFalse(any("create" in call for call in gh_calls))
        self.assertFalse(
            any(json.loads(call)[:2] == ["pr", "merge"] for call in gh_calls)
        )
        self.assertIn("https://github.com/org/repo/pull/12", msg)
        self.assertIn("按合并许可规则处理（见 gates.md）", msg)

    def test_refusal_python_package_check_before_push(self):
        self._write_record(self.head_sha, ok=True)
        (self.repo_dir / "pyproject.toml").write_text(
            '[tool.python-package-development]\npackage = "pkg"\n', encoding="utf-8"
        )
        source = self.repo_dir / "src" / "pkg" / "report"
        source.mkdir(parents=True)
        (source / "utils.py").write_text("x = 1\n", encoding="utf-8")

        rc, msg = ship_commit(
            repo_path=self.repo_dir,
            body=SAMPLE_VALID_BODY,
            spec="62",
            tickets=["70"],
            runs_dir=self.runs_dir,
        )

        self.assertNotEqual(rc, 0)
        self.assertIn("python-package-development checks failed", msg)
        self.assertIn("no utils.py", msg)
        git_calls = self.fake_git_log.read_text(encoding="utf-8") if self.fake_git_log.exists() else ""
        self.assertNotIn("push", git_calls)

    def test_cross_repo_ticket_refuses_with_runnable_gh_command(self):
        self._write_record(self.head_sha, ok=True)
        write_review_pass(self.runs_dir, self.head_sha, ticket=("owner/repo", 70))
        subprocess.run(
            ["git", "-C", str(self.repo_dir), "remote", "add", "origin", "git@github.com:other/name.git"],
            check=True, capture_output=True,
        )
        body = SAMPLE_VALID_BODY + "\nRefs owner/repo#70\n"

        rc, msg = ship_commit(
            repo_path=self.repo_dir,
            body=body,
            spec="62",
            tickets=["owner/repo#70"],
            runs_dir=self.runs_dir,
        )

        self.assertNotEqual(rc, 0)
        self.assertEqual(msg.count("Refusal:"), 1)
        self.assertIn("gh pr create --repo other/name", msg)
        self.assertIn("--head task/v6-ship", msg)
        self.assertIn("--body-file", msg)
        body_path = self.common_dir / "compass" / "pr-bodies" / f"{self.head_sha}.md"
        self.assertIn("Refs owner/repo#70", body_path.read_text(encoding="utf-8"))

        git_calls = self.fake_git_log.read_text(encoding="utf-8").splitlines()
        self.assertTrue(any("push" in call for call in git_calls))
        gh_calls = self.fake_gh_log.read_text(encoding="utf-8").splitlines() if self.fake_gh_log.exists() else []
        self.assertFalse(any("create" in call for call in gh_calls))

    def test_cross_repo_printed_command_preserves_shell_metacharacters(self):
        self._write_record(self.head_sha, ok=True)
        write_review_pass(self.runs_dir, self.head_sha, ticket=("owner/repo", 70))
        subprocess.run(
            ["git", "-C", str(self.repo_dir), "remote", "add", "origin", "git@github.com:other/name.git"],
            check=True, capture_output=True,
        )
        title = "fix \"quoted\" $HOME $(Write-Output REVIEW_PROBE) `tick` it's spaced"
        body = SAMPLE_VALID_BODY + "\nRefs owner/repo#70\n"

        rc, msg = ship_commit(
            repo_path=self.repo_dir,
            body=body,
            spec="62",
            tickets=["owner/repo#70"],
            title=title,
            runs_dir=self.runs_dir,
        )

        self.assertNotEqual(rc, 0)
        self.assertIn("POSIX shell", msg)
        command = next(line for line in msg.splitlines() if line.startswith("gh pr create"))
        argv = shlex.split(command)
        self.assertEqual(argv[argv.index("--title") + 1], title)
        self.assertEqual(argv[argv.index("--repo") + 1], "other/name")
        self.assertEqual(argv[argv.index("--head") + 1], "task/v6-ship")
        self.assertEqual(argv[argv.index("--base") + 1], "main")
        self.assertEqual(
            argv[argv.index("--body-file") + 1],
            str(self.common_dir / "compass" / "pr-bodies" / f"{self.head_sha}.md"),
        )

    def test_happy_path_skipped_allowed_passes(self):
        self._write_record(self.head_sha, ok=True, skipped=2, allowed_skips=["test_a", "test_b"])
        write_review_pass(self.runs_dir, self.head_sha)
        rc, msg = ship_commit(
            repo_path=self.repo_dir,
            body=SAMPLE_VALID_BODY,
            spec="62",
            tickets=["org/repo#70"],
            runs_dir=self.runs_dir,
        )
        self.assertEqual(rc, 0, f"Expected success but got: {msg}")

    def _add_github_origin(self):
        use_temp_home(self)
        subprocess.run(
            ["git", "-C", str(self.repo_dir), "remote", "add", "origin", "git@github.com:org/repo.git"],
            check=True, capture_output=True,
        )
        subprocess.run(
            ["git", "-C", str(self.repo_dir), "update-ref", "refs/remotes/origin/main", self.head_sha],
            check=True, capture_output=True,
        )
        write_review_pass(self.runs_dir, self.head_sha)

    def _gh_calls(self) -> list[list[str]]:
        if not self.fake_gh_log.exists():
            return []
        return [json.loads(line) for line in self.fake_gh_log.read_text(encoding="utf-8").splitlines()]

    def test_delete_branch_on_merge_already_enabled_skips_patch(self):
        self._write_record(self.head_sha, ok=True)
        self._add_github_origin()
        os.environ["FAKE_GH_DELETE_BRANCH"] = "true"
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            rc, msg = ship_commit(self.repo_dir, SAMPLE_VALID_BODY, spec="62", tickets=["70"], runs_dir=self.runs_dir)
        self.assertEqual(rc, 0, msg)
        self.assertNotIn("Warning:", stderr.getvalue())
        calls = self._gh_calls()
        self.assertIn(["api", "repos/org/repo", "--jq", ".delete_branch_on_merge"], calls)
        self.assertFalse(any("PATCH" in c for c in calls))

    def test_delete_branch_on_merge_disabled_sends_one_patch(self):
        self._write_record(self.head_sha, ok=True)
        self._add_github_origin()
        os.environ["FAKE_GH_DELETE_BRANCH"] = "false"
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            rc, msg = ship_commit(self.repo_dir, SAMPLE_VALID_BODY, spec="62", tickets=["70"], runs_dir=self.runs_dir)
        self.assertEqual(rc, 0, msg)
        self.assertNotIn("Warning:", stderr.getvalue())
        patch_calls = [c for c in self._gh_calls() if "PATCH" in c]
        self.assertEqual(patch_calls, [["api", "-X", "PATCH", "repos/org/repo", "-F", "delete_branch_on_merge=true"]])

    def test_delete_branch_on_merge_patch_failure_warns_without_failing(self):
        self._write_record(self.head_sha, ok=True)
        self._add_github_origin()
        os.environ["FAKE_GH_DELETE_BRANCH"] = "false"
        os.environ["FAKE_GH_PATCH_FAIL"] = "1"
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            rc, msg = ship_commit(self.repo_dir, SAMPLE_VALID_BODY, spec="62", tickets=["70"], runs_dir=self.runs_dir)
        self.assertEqual(rc, 0, msg)
        self.assertIn("Warning:", stderr.getvalue())

    def test_delete_branch_on_merge_dry_run_warns_without_patch(self):
        self._write_record(self.head_sha, ok=True)
        self._add_github_origin()
        os.environ["FAKE_GH_DELETE_BRANCH"] = "false"
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            rc, msg = ship_commit(
                self.repo_dir, SAMPLE_VALID_BODY, spec="62", tickets=["70"], runs_dir=self.runs_dir, dry_run=True
            )
        self.assertEqual(rc, 0, msg)
        self.assertIn("no blockers", msg)
        self.assertIn("Warning:", stderr.getvalue())
        self.assertFalse(any("PATCH" in c for c in self._gh_calls()))
        git_calls = self.fake_git_log.read_text(encoding="utf-8") if self.fake_git_log.exists() else ""
        self.assertNotIn("push", git_calls)


class TestBacktickedClosesMessage(unittest.TestCase):
    def test_backticked_spec_closes_reports_exact_hint(self):
        body = SAMPLE_VALID_BODY.replace("Closes #62", "`Closes #62`")
        ok, msg = check_pr_body(body, "62", ["70"])
        self.assertFalse(ok)
        self.assertIn(
            "PR body has Closes #62 only inside backticks; GitHub ignores it, remove the backticks", msg
        )

    def test_backticked_spec_refs_quotes_matched_text(self):
        body = SAMPLE_VALID_BODY.replace("Closes #62", "`Refs #62`")
        ok, msg = check_pr_body(body, "62", ["70"])
        self.assertFalse(ok)
        self.assertIn(
            "PR body has Refs #62 only inside backticks; GitHub ignores it, remove the backticks", msg
        )

    def test_backticked_cross_repo_refs_quotes_matched_text(self):
        body = SAMPLE_VALID_BODY.replace("Closes #70", "`Refs other/repo#70`")
        ok, msg = check_pr_body(body, "62", ["other/repo#70"], target_repo="owner/repo")
        self.assertFalse(ok)
        self.assertIn(
            "PR body has Refs other/repo#70 only inside backticks; GitHub ignores it, remove the backticks",
            msg,
        )


class TestShipHumanBodyCheck(unittest.TestCase):
    def test_pr_body_with_code_words_before_details_is_refused(self):
        body = SAMPLE_VALID_BODY.replace("要做什么：加 ship 命令。", "要做什么：改 `src/app.py`。")
        ok, msg = check_pr_body(body, "62", ["70"])
        self.assertFalse(ok)
        self.assertIn("开头应说人话", msg)
        self.assertIn("src/app.py", msg)

    def test_pre_detail_plain_text_and_detail_section_pass(self):
        body = SAMPLE_VALID_BODY + "\n## 给 AI 的细节\n\n改了 `src/app.py`，跑 `git status`。\n"
        ok, msg = check_pr_body(body, "62", ["70"])
        self.assertTrue(ok, msg)

    def test_mermaid_flow_chart_before_details_passes(self):
        body = SAMPLE_VALID_BODY.replace(
            "要做什么：加 ship 命令。",
            "要做什么：加 ship 命令。\n\n```mermaid\nflowchart TD\n    A-->B\n```",
        )
        ok, msg = check_pr_body(body, "62", ["70"])
        self.assertTrue(ok, msg)


if __name__ == "__main__":
    unittest.main()
