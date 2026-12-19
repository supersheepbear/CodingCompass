"""Tests for agy-task ship PR body, test growth gate, and CLI registration."""

import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
TESTS_DIR = Path(__file__).resolve().parent
for directory in (SCRIPTS_DIR, TESTS_DIR):
    if str(directory) not in sys.path:
        sys.path.insert(0, str(directory))

from agy_task.agent_config import load_agent_config
from agy_task.cli import build_parser
from agy_task.project_risk import effective_review_risk
from agy_task.ship import ship_commit
from agy_task.ship_body_head import check_pr_body_head, rewrite_head_lines
from agy_task.ship_checks import (
    _added_line_counts,
    check_pr_body,
    check_test_growth,
    find_test_growth_problem,
    spec_closed_in_body,
)
from helpers import use_temp_home
from test_ship import SAMPLE_VALID_BODY, _ShipCommandMixin, write_review_pass


class TestPRBodyRefusalListsAllProblems(unittest.TestCase):
    def test_lists_every_missing_item_once_with_template_path(self):
        body = "## 概要\nS\n## 证据\nE\nCloses #62\n"
        ok, msg = check_pr_body(body, "", [])
        self.assertFalse(ok)
        self.assertEqual(msg.count("Refusal:"), 1)
        self.assertIn("references/gates.md", msg)
        for needle in ("--spec is required", "At least one --ticket is required", "大白话", "合并风险"):
            self.assertIn(needle, msg)

    def test_empty_body_still_lists_every_missing_section(self):
        ok, msg = check_pr_body("", "62", [])
        self.assertFalse(ok)
        self.assertIn("PR body is empty", msg)
        for needle in ("大白话", "概要", "证据", "合并风险"):
            self.assertIn(f"PR body lacks required template section: {needle}", msg)

    def test_reports_door_radius_and_missing_ticket_together(self):
        body = (
            "## 大白话\n- 做什么：a。\n- 为什么：b。\n- 怎么算完：c。\n\n"
            "## 概要\nS\n## 证据\nE\n"
            "## 合并风险\n仅内部改动\n\nCloses #62\n"
        )
        ok, msg = check_pr_body(body, "62", ["70"])
        self.assertFalse(ok)
        self.assertEqual(msg.count("Refusal:"), 1)
        self.assertIn("door and blast radius", msg)
        self.assertIn("Closes #70", msg)

    def test_cross_repo_ticket_requires_owner_repo_prefix(self):
        base = (
            "## 大白话\n- 做什么：a。\n## 概要\nS\n## 证据\nE\n"
            "## 合并风险\n- 双向门 (two-way)\n- 影响范围：本地\n\nCloses #62\n"
        )
        for bare in ("Refs #70", "Closes #70"):
            ok, msg = check_pr_body(base + bare + "\n", "owner/repo#62", ["other/repo#70"], target_repo="owner/repo")
            self.assertFalse(ok)
            self.assertIn("PR body lacks Refs other/repo#70 for cross-repo ticket", msg)

        ok_full, msg_full = check_pr_body(
            base + "Refs other/repo#70\n", "owner/repo#62", ["other/repo#70"], target_repo="owner/repo",
        )
        self.assertTrue(ok_full, msg_full)


class TestPRBodyClosesIgnoredInsideCode(unittest.TestCase):
    BASE = (
        "## 大白话\n- 做什么：a。\n- 为什么：b。\n- 怎么算完：c。\n\n"
        "## 概要\nS\n## 证据\nE\n"
        "## 合并风险\n- 双向门\n- 影响范围：本地\n\n"
        "Closes #62\n"
    )

    def test_inline_backtick_closes_does_not_count_for_ticket(self):
        body = self.BASE + "\n## 给 AI 的细节\n\n`Closes #70`\n"
        ok, msg = check_pr_body(body, "62", ["70"])
        self.assertFalse(ok)
        self.assertIn("PR body has Closes #70 only inside backticks", msg)

    def test_fenced_closes_does_not_count_for_ticket(self):
        body = self.BASE + "\n## 给 AI 的细节\n\n```\nCloses #70\n```\n"
        ok, msg = check_pr_body(body, "62", ["70"])
        self.assertFalse(ok)
        self.assertIn("PR body has Closes #70 only inside backticks", msg)

    def test_plain_closes_counts_even_with_backticked_copy(self):
        body = self.BASE + "Closes #70\n\n## 给 AI 的细节\n\n`Closes #70`\n"
        ok, msg = check_pr_body(body, "62", ["70"])
        self.assertTrue(ok, msg)

    def test_spec_closed_only_outside_code(self):
        self.assertFalse(spec_closed_in_body("`Closes #62`\n", "62"))
        self.assertFalse(spec_closed_in_body("```\nCloses #62\n```\n", "62"))
        self.assertTrue(spec_closed_in_body("Closes #62\n", "62"))

    def test_keep_ticket_open_accepts_refs_for_same_repo_ticket(self):
        body = self.BASE + "Refs #70\n"
        ok, msg = check_pr_body(body, "62", ["70"], keep_ticket_open=True)
        self.assertTrue(ok, msg)
        ok_closed, msg_closed = check_pr_body(body, "62", ["70"])
        self.assertFalse(ok_closed)
        self.assertIn("PR body lacks Closes #70 for ticket", msg_closed)

    def test_keep_ticket_open_refuses_closing_keyword_for_same_repo_ticket(self):
        for keyword in ("close", "closes", "closed", "fix", "fixes", "fixed",
                        "resolve", "resolves", "resolved"):
            with self.subTest(keyword=keyword):
                ok, msg = check_pr_body(
                    self.BASE + f"{keyword} #70\n", "62", ["70"], keep_ticket_open=True,
                )
                self.assertFalse(ok)
                self.assertIn("use Refs #70 for a non-final card", msg)

    def test_keep_ticket_open_refuses_repo_closing_for_short_ticket(self):
        ok, msg = check_pr_body(self.BASE + "Closes owner/repo#70\n", "62", ["#70"], keep_ticket_open=True)
        self.assertFalse(ok)
        self.assertIn("use Refs #70 for a non-final card", msg)
        ok_refs, msg_refs = check_pr_body(
            self.BASE + "Refs owner/repo#70\n", "62", ["owner/repo#70"], keep_ticket_open=True,
        )
        self.assertTrue(ok_refs, msg_refs)


class TestPRBodyHeadCommit(unittest.TestCase):
    BASE = (
        "## 大白话\n- 做什么：a。\n- 为什么：b。\n- 怎么算完：c。\n\n"
        "## 概要\nS\n## 证据\nE\n"
        "## 合并风险\n- 双向门\n- 影响范围：本地\n\n"
        "Closes #62\nCloses #70\n\n"
    )
    SHIPPED = "01b6cebc1234567890abcdef1234567890abcdef"

    def test_head_line_with_mismatching_sha_is_refused(self):
        body = self.BASE + "HEAD: f51e3836\n"
        ok, msg = check_pr_body_head(body, self.SHIPPED)
        self.assertFalse(ok)
        self.assertIn("PR body HEAD line names f51e3836, but shipping 01b6cebc", msg)

    def test_head_line_matching_short_sha_ignores_baseline_sha(self):
        body = self.BASE + "Baseline: f51e3836\nHEAD: 01b6cebc\n"
        ok, msg = check_pr_body_head(body, self.SHIPPED)
        self.assertTrue(ok, msg)

    def test_body_without_head_line_passes(self):
        body = self.BASE + "Baseline: f51e3836\n"
        ok, msg = check_pr_body_head(body, self.SHIPPED)
        self.assertTrue(ok, msg)

    def test_baseline_sha_before_head_on_same_line_is_ignored(self):
        body = self.BASE + "Baseline d8bed550 → HEAD: 01b6cebc\n"
        ok, msg = check_pr_body_head(body, self.SHIPPED)
        self.assertTrue(ok, msg)

    def test_range_form_line_is_not_a_head_line(self):
        body = self.BASE + "2703a0bd..HEAD（214644ea、a0a55141）\n"
        ok, msg = check_pr_body_head(body, self.SHIPPED)
        self.assertTrue(ok, msg)

    def test_head_line_checks_first_token_after_head(self):
        body = self.BASE + "- 待发布 HEAD：`6d183ae8`（首版提交 `f1ee93a0`，之后四轮修复）\n"
        self.assertTrue(check_pr_body_head(body, "6d183ae8abcdef1234567890abcdef1234567890")[0])
        self.assertFalse(check_pr_body_head(body, "f1ee93a0abcdef1234567890abcdef1234567890")[0])

    def test_review_head_line_on_draft_pr_is_refused(self):
        body = self.BASE + "- 待审 HEAD：`f51e3836`（分支 `t661`）\n"
        ok, msg = check_pr_body_head(body, self.SHIPPED)
        self.assertFalse(ok)
        self.assertIn("PR body HEAD line names f51e3836, but shipping 01b6cebc", msg)

    def test_head_glued_to_chinese_text_is_refused(self):
        body = self.BASE + "待审HEAD：f51e3836是旧的\n"
        ok, msg = check_pr_body_head(body, self.SHIPPED)
        self.assertFalse(ok)
        self.assertIn("PR body HEAD line names f51e3836, but shipping 01b6cebc", msg)

    def test_head_inside_identifier_is_ignored(self):
        body = self.BASE + "改了 DEFAULT_WORKER_HEADER，见 a1b2c3d4\n"
        ok, msg = check_pr_body_head(body, self.SHIPPED)
        self.assertTrue(ok, msg)

    def test_ship_gates_pass_after_rewriting_old_head(self):
        from agy_task.ship import _ship_gates
        body = self.BASE + "HEAD: f51e3836\n"
        body, _records = rewrite_head_lines(body, self.SHIPPED)
        with tempfile.TemporaryDirectory() as temp:
            gates = list(_ship_gates(
                Path(temp), body, "62", ["70"], None, [], False, None, 300,
                "main", self.SHIPPED, Path(temp), risk="low",
            ))
        self.assertIn(("PR body HEAD", True, ""), gates)


class TestTestGrowthGate(unittest.TestCase):
    def test_reminds_without_refusal_when_added_tests_outgrow_source(self):
        numstat = "151\t0\ttests/test_a.py\x00"
        msg = find_test_growth_problem(*_added_line_counts(numstat))
        self.assertIn("Reminder:", msg)
        self.assertNotIn("Refusal:", msg)
        self.assertIn("151 test lines", msg)
        self.assertIn("0 source .py lines", msg)

    def test_passes_under_floor_or_ratio(self):
        self.assertIsNone(find_test_growth_problem(120, 10))
        self.assertIsNone(find_test_growth_problem(400, 300))

    def test_override_reason_skips_gate(self):
        self.assertIsNone(find_test_growth_problem(250, 50, allow_reason="one-off migration matrix"))

    def test_renamed_test_file_counts_added_lines_on_new_path(self):
        numstat = "0\t0\ttests/test_old.py\x00250\t0\ttests/test_new.py\x00"
        counts = _added_line_counts(numstat)
        self.assertEqual(counts, (250, 0))
        self.assertIn("250 test lines", find_test_growth_problem(*counts))

    def test_added_test_lines_counted_for_non_ascii_path(self):
        numstat = "200\t0\ttests/test_中文.py\x00"
        counts = _added_line_counts(numstat)
        self.assertEqual(counts, (200, 0))
        self.assertIn("200 test lines", find_test_growth_problem(*counts))

    def test_renamed_source_file_stays_source(self):
        numstat = "0\t0\tsrc/old_name.py\x00120\t0\tsrc/new_name.py\x00"
        counts = _added_line_counts(numstat)
        self.assertEqual(counts, (0, 120))
        self.assertIsNone(find_test_growth_problem(*counts))

    def test_file_moved_from_src_into_tests_counts_as_test(self):
        numstat = "0\t60\tsrc/module.py\x00250\t0\ttests/module.py\x00"
        counts = _added_line_counts(numstat)
        self.assertEqual(counts, (250, 0))
        self.assertIn("250 test lines", find_test_growth_problem(*counts))

    def test_numstat_command_disables_rename_detection(self):
        numstat = "0\t0\ttests/test_old.py\x00151\t0\ttests/test_new.py\x00"
        completed = mock.Mock(returncode=0, stdout=numstat)
        with mock.patch("agy_task.ship_checks.resolve_base_ref", return_value="main"), \
                mock.patch("agy_task.ship_checks.subprocess.run", return_value=completed) as run:
            ok, msg = check_test_growth(Path("."), "main", "abc123")
        self.assertTrue(ok)
        self.assertIn("Reminder:", msg)
        self.assertIn("151 test lines", msg)
        cmd = run.call_args.args[0]
        self.assertIn("--numstat", cmd)
        self.assertIn("-z", cmd)
        self.assertIn("--no-renames", cmd)


class TestPRBodyHomePath(unittest.TestCase):
    BASE = (
        "## 大白话\n- 做什么：a。\n- 为什么：b。\n- 怎么算完：c。\n\n"
        "## 概要\nS\n## 证据\nE\n"
        "## 合并风险\n- 双向门\n- 影响范围：本地\n\n"
        "Closes #62\nCloses #70\n"
    )

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name) / "home"
        self.home.mkdir()

    def _check(self, body):
        with mock.patch.object(Path, "home", return_value=self.home):
            return check_pr_body(body, "62", ["70"])

    def test_home_directory_path_in_body_is_refused(self):
        body = self.BASE + f"\n## 给 AI 的细节\n\n```\n{self.home}/wt/x\n```\n"
        ok, msg = self._check(body)
        self.assertFalse(ok)
        self.assertIn(str(self.home), msg)
        self.assertIn("repo-relative", msg)

    def test_repo_relative_path_in_body_passes(self):
        body = self.BASE + "\n## 给 AI 的细节\n\nskills/coding-compass/scripts/x.py\n"
        ok, msg = self._check(body)
        self.assertTrue(ok, msg)

    def test_root_home_is_ignored(self):
        body = self.BASE + "\n## 给 AI 的细节\n\nskills/coding-compass/scripts/x.py\n"
        with mock.patch.object(Path, "home", return_value=Path("/")):
            ok, msg = check_pr_body(body, "62", ["70"])
        self.assertTrue(ok, msg)


class TestShipCLIRegistration(unittest.TestCase):
    def test_cli_subcommand_registration(self):
        parser = build_parser()
        args = parser.parse_args(["ship", "--body", "test", "--spec", "62", "--ticket", "70"])
        self.assertEqual(args.subcommand, "ship")
        self.assertFalse(args.merge)

    def test_keep_ticket_open_flag_is_shared_by_ship_and_finish(self):
        parser = build_parser()
        ship = parser.parse_args(["ship", "--body", "test", "--keep-ticket-open"])
        finish = parser.parse_args([
            "finish", "--body-file", "body.md", "--review", "review-run",
            "--keep-ticket-open",
        ])
        self.assertTrue(ship.keep_ticket_open)
        self.assertTrue(finish.keep_ticket_open)

    def test_ship_and_finish_share_the_pr_writer_run_flag(self):
        parser = build_parser()
        ship = parser.parse_args(["ship", "--body", "test", "--pr-writer-run", "writer-run"])
        finish = parser.parse_args([
            "finish", "--body-file", "body.md", "--review", "review-run",
            "--pr-writer-run", "writer-run",
        ])
        self.assertEqual(ship.pr_writer_run, "writer-run")
        self.assertEqual(finish.pr_writer_run, "writer-run")

    def test_ship_rejects_a_writer_run_that_is_not_a_pr_writer(self):
        from agy_task.ship import ship_commit

        with tempfile.TemporaryDirectory() as temp:
            runs = Path(temp) / "runs"
            run_dir = runs / "writer-run"
            run_dir.mkdir(parents=True)
            (run_dir / "run.json").write_text(
                json.dumps({"task_role": "reviewer", "ticket_links": []}),
                encoding="utf-8",
            )
            rc, msg = ship_commit(
                repo_path=Path(temp), body="", tickets=["#1"],
                runs_dir=runs, pr_writer_run="writer-run",
            )
        self.assertEqual(rc, 1)
        self.assertIn("--pr-writer-run", msg)
        self.assertIn("not 'pr_writer'", msg)

    def test_cli_merge_is_explicit_and_forwarded(self):
        from agy_task.commands import ship_cmd
        for flags, expected in (([], False), (["--merge"], True)):
            with self.subTest(flags=flags):
                args = build_parser().parse_args(["ship", "--body", "test", *flags])
                with mock.patch.object(ship_cmd, "ship_commit", return_value=(0, "PR ready")) as ship:
                    with self.assertRaises(SystemExit) as exit_info:
                        ship_cmd.run(args)
                self.assertEqual(exit_info.exception.code, 0)
                self.assertIs(ship.call_args.kwargs["merge"], expected)

    def test_cli_allow_test_growth_is_forwarded(self):
        from agy_task.commands import ship_cmd
        args = build_parser().parse_args(["ship", "--body", "test", "--allow-test-growth", "legacy matrix"])
        self.assertEqual(args.allow_test_growth, "legacy matrix")
        with mock.patch.object(ship_cmd, "ship_commit", return_value=(0, "PR ready")) as ship:
            with self.assertRaises(SystemExit) as exit_info:
                ship_cmd.run(args)
        self.assertEqual(exit_info.exception.code, 0)
        self.assertEqual(ship.call_args.kwargs["allow_test_growth"], "legacy matrix")

    def test_ship_help_merge_mentions_merge_permission_rule(self):
        import io
        from contextlib import redirect_stdout

        buf = io.StringIO()
        with redirect_stdout(buf), self.assertRaises(SystemExit) as exit_info:
            build_parser().parse_args(["ship", "--help"])
        self.assertEqual(exit_info.exception.code, 0)
        ship_help = " ".join(buf.getvalue().split())
        self.assertIn("Merge the PR when merge permission is granted (see references/gates.md)", ship_help)
        self.assertNotIn("after explicit user approval", ship_help)


class TestEffectiveReviewRisk(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.repo = Path(self._tmp.name) / "repo"
        self.repo.mkdir()
        self._git("init", "-b", "main")
        self._git("config", "user.name", "Test Worker")
        self._git("config", "user.email", "worker@example.com")
        (self.repo / "README.md").write_text("base\n", encoding="utf-8")
        self._git("add", "-A")
        self._git("commit", "-m", "base")

    def _git(self, *args):
        res = subprocess.run(
            ["git", "-C", str(self.repo), *args],
            check=True, capture_output=True, text=True,
        )
        return res.stdout.strip()

    def _commit(self, files):
        for name, content in files.items():
            path = self.repo / name
            if content is None:
                if path.exists():
                    path.unlink()
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content, encoding="utf-8")
        self._git("add", "-A")
        self._git("commit", "-m", "change")
        return self._git("rev-parse", "HEAD")

    def _target(self, files, branch="task"):
        self._git("checkout", "main")
        self._git("checkout", "-B", branch)
        return self._commit(files)

    def _config(self, raw):
        return "[tool.coding-compass]\n" + raw + "\n"

    def test_no_declaration_keeps_requested(self):
        sha = self._target({"docs/guide.md": "x\n"})
        risk, _hit, err = effective_review_risk(self.repo, "main", sha, "medium")
        self.assertEqual(risk, "medium")
        self.assertIsNone(err)

    def test_directory_declaration_matches_within_directory_only(self):
        cfg = self._config('high_risk_paths = ["db/migrations/"]\n')
        sha = self._target({"pyproject.toml": cfg, "db/migrations/001.sql": "x\n"})
        risk, _hit, err = effective_review_risk(self.repo, "main", sha, "low")
        self.assertEqual(risk, "high")
        self.assertIsNone(err)
        sha_sibling = self._target(
            {"pyproject.toml": cfg, "db/migrations_old/x.sql": "x\n"}, branch="sibling"
        )
        self.assertEqual(effective_review_risk(self.repo, "main", sha_sibling, "low")[0], "low")

    def test_file_declaration_requires_exact_match(self):
        cfg = self._config('high_risk_paths = ["scripts/delete_data.sh"]\n')
        sha = self._target({"pyproject.toml": cfg, "scripts/delete_data.sh": "x\n"})
        self.assertEqual(effective_review_risk(self.repo, "main", sha, "low")[0], "high")
        sha_suffix = self._target(
            {"pyproject.toml": cfg, "scripts/delete_data.sh.bak": "x\n"}, branch="suffix"
        )
        self.assertEqual(effective_review_risk(self.repo, "main", sha_suffix, "low")[0], "low")

    def test_deleted_named_file_still_matches(self):
        self._git("checkout", "main")
        self._commit({"scripts/delete_data.sh": "x\n"})
        cfg = self._config('high_risk_paths = ["scripts/delete_data.sh"]\n')
        sha = self._target({"pyproject.toml": cfg, "scripts/delete_data.sh": None})
        self.assertEqual(effective_review_risk(self.repo, "main", sha, "medium")[0], "high")

    def test_file_moved_out_of_declared_directory_still_matches(self):
        self._git("checkout", "main")
        self._commit({"db/migrations/x.sql": "x\n"})
        cfg = self._config('high_risk_paths = ["db/migrations/"]\n')
        sha = self._target({
            "pyproject.toml": cfg,
            "db/migrations/x.sql": None,
            "db/archive/x.sql": "x\n",
        })
        self.assertEqual(effective_review_risk(self.repo, "main", sha, "low")[0], "high")

    def test_no_hit_keeps_every_requested_tier(self):
        cfg = self._config('high_risk_paths = ["db/migrations/"]\n')
        sha = self._target({"pyproject.toml": cfg, "docs/guide.md": "x\n"}, branch="nohit")
        for requested in ("low", "medium", "high", "structural"):
            with self.subTest(requested=requested):
                self.assertEqual(effective_review_risk(self.repo, "main", sha, requested)[0], requested)

    def test_structural_and_high_are_not_lowered(self):
        cfg = self._config('high_risk_paths = ["db/migrations/"]\n')
        sha = self._target({"pyproject.toml": cfg, "db/migrations/001.sql": "x\n"})
        self.assertEqual(effective_review_risk(self.repo, "main", sha, "structural")[0], "structural")
        self.assertEqual(effective_review_risk(self.repo, "main", sha, "high")[0], "high")

    def test_invalid_declarations_are_refused(self):
        cases = (
            'high_risk_paths = "db/"',
            'high_risk_paths = ["/etc/passwd"]',
            'high_risk_paths = ["../outside.sql"]',
            'high_risk_paths = ["db/*.sql"]',
            'high_risk_paths = [""]',
        )
        for idx, raw in enumerate(cases):
            with self.subTest(raw=raw):
                sha = self._target({"pyproject.toml": self._config(raw + "\n")}, branch=f"bad{idx}")
                risk, _hit, err = effective_review_risk(self.repo, "main", sha, "low")
                self.assertEqual(risk, "")
                self.assertIn("Refusal:", err)
                self.assertIn("high_risk_paths", err)

    def test_unresolvable_base_is_refused_when_paths_are_declared(self):
        cfg = self._config('high_risk_paths = ["db/migrations/"]\n')
        sha = self._target({"pyproject.toml": cfg, "db/migrations/001.sql": "x\n"})
        risk, _hit, err = effective_review_risk(self.repo, "missing-base", sha, "low")
        self.assertEqual(risk, "")
        self.assertIn("Cannot resolve base branch", err)

    def test_standalone_config_file_is_read(self):
        cfg = 'high_risk_paths = ["db/migrations/"]\n'
        sha = self._target({".coding-compass.toml": cfg, "db/migrations/001.sql": "x\n"})
        self.assertEqual(effective_review_risk(self.repo, "main", sha, "medium")[0], "high")

class TestShipReviewRiskWiring(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.repo = Path(self._tmp.name) / "repo"
        self.repo.mkdir()
        self.runs_dir = Path(self._tmp.name) / "runs"
        self.runs_dir.mkdir()
        self._git("init", "-b", "main")
        self._git("config", "user.name", "Test Worker")
        self._git("config", "user.email", "worker@example.com")
        (self.repo / "README.md").write_text("base\n", encoding="utf-8")
        self._git("add", "-A")
        self._git("commit", "-m", "base")

    def _git(self, *args):
        res = subprocess.run(
            ["git", "-C", str(self.repo), *args],
            check=True, capture_output=True, text=True,
        )
        return res.stdout.strip()

    def _target(self, files):
        self._git("checkout", "main")
        self._git("checkout", "-B", "task")
        for name, content in files.items():
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        self._git("add", "-A")
        self._git("commit", "-m", "change")
        return self._git("rev-parse", "HEAD")

    def _run_ship(self, is_large):
        calls = []

        def fake_reviews(_runs_dir, _reviews, **kwargs):
            calls.append(kwargs.get("risk"))
            return True, ""

        with mock.patch("agy_task.ship.check_reviews", side_effect=fake_reviews):
            ship_commit(
                repo_path=self.repo,
                body="## 概要\ns\n## 证据\ne\n## 合并风险\nnone\nCloses #1\n",
                spec="1",
                tickets=["2"],
                runs_dir=self.runs_dir,
                base_branch="main",
                risk="low",
                is_large=is_large,
                dry_run=True,
            )
        return calls

    def test_triggered_review_receives_raised_risk(self):
        cfg = '[tool.coding-compass]\nhigh_risk_paths = ["db/migrations/"]\n'
        self._target({"pyproject.toml": cfg, "db/migrations/001.sql": "x\n"})
        calls = self._run_ship(is_large=True)
        self.assertEqual(calls, ["high"])

    def test_high_risk_small_change_requires_formal_review(self):
        cfg = '[tool.coding-compass]\nhigh_risk_paths = ["db/migrations/"]\n'
        self._target({"pyproject.toml": cfg, "db/migrations/001.sql": "x\n"})
        calls = self._run_ship(is_large=False)
        self.assertEqual(calls, ["high"])


class TestShipOriginBasePublicEntry(_ShipCommandMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        use_temp_home(self)

    def _git(self, *args):
        res = subprocess.run(
            ["git", "-C", str(self.repo_dir), *args],
            check=True, capture_output=True, text=True,
        )
        return res.stdout.strip()

    def _write_config(self):
        (self.repo_dir / "pyproject.toml").write_text(
            '[tool.coding-compass]\nhigh_risk_paths = ["db/migrations/"]\n', encoding="utf-8",
        )
        self._git("add", "-A")
        self._git("commit", "-m", "declare high risk")

    def _upstream_commit(self, files, message):
        base = self._git("rev-parse", "main")
        self._git("checkout", "-B", "upstream", base)
        for name, content in files.items():
            path = self.repo_dir / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        self._git("add", "-A")
        self._git("commit", "-m", message)
        return self._git("rev-parse", "HEAD")

    def _branch_from_origin_main(self):
        self._git("remote", "add", "origin", "git@github.com:org/repo.git")
        self._git("checkout", "main")
        self._write_config()
        upstream = self._upstream_commit({"db/migrations/001.sql": "x\n"}, "upstream migration")
        self._git("update-ref", "refs/remotes/origin/main", upstream)
        self._git("checkout", "-B", "task/v6-ship", upstream)
        (self.repo_dir / "tests/test_only.py").parent.mkdir(parents=True, exist_ok=True)
        (self.repo_dir / "tests/test_only.py").write_text(
            "def test_x():\n    assert True\n", encoding="utf-8",
        )
        self._git("add", "-A")
        self._git("commit", "-m", "test only")
        self.head_sha = self._git("rev-parse", "HEAD")

    def _ship(self, **kwargs):
        return ship_commit(
            repo_path=self.repo_dir,
            body=SAMPLE_VALID_BODY,
            spec="62",
            tickets=["org/repo#70"],
            runs_dir=self.runs_dir,
            base_branch="main",
            **kwargs,
        )

    def test_stale_origin_main_tests_only_accepts_low_minimum_review(self):
        self._branch_from_origin_main()
        self._write_record(self.head_sha, ok=True)
        write_review_pass(self.runs_dir, self.head_sha, ticket=("org/repo", 70))
        rc, msg = self._ship()
        self.assertEqual(rc, 0, msg)

    def test_stale_origin_main_high_risk_auto_discovery_requires_lineup(self):
        self._branch_from_origin_main()
        (self.repo_dir / "db/migrations/ticket.sql").write_text("y\n", encoding="utf-8")
        self._git("add", "-A")
        self._git("commit", "-m", "ticket migration")
        self.head_sha = self._git("rev-parse", "HEAD")
        self._write_record(self.head_sha, ok=True)
        write_review_pass(self.runs_dir, self.head_sha, ticket=("org/repo", 70))
        rc, msg = self._ship()
        self.assertNotEqual(rc, 0)
        self.assertIn("Refusal", msg)
        self.assertIn("Review requires latest", msg)

    def test_structural_high_risk_hit_requires_full_lineup_before_push(self):
        self._branch_from_origin_main()
        (self.repo_dir / "db/migrations/ticket.sql").write_text("y\n", encoding="utf-8")
        self._git("add", "-A")
        self._git("commit", "-m", "ticket migration")
        self.head_sha = self._git("rev-parse", "HEAD")
        self._write_record(self.head_sha, ok=True)
        write_review_pass(self.runs_dir, self.head_sha, ticket=("org/repo", 70))
        rc, msg = self._ship(risk="structural")
        self.assertNotEqual(rc, 0)
        self.assertIn("Refusal", msg)
        self.assertIn("Review requires latest", msg)
        log = self.fake_git_log.read_text(encoding="utf-8") if self.fake_git_log.exists() else ""
        self.assertNotIn("push", log)

    def test_high_risk_branch_with_low_activity_names_risk_and_file(self):
        from agy_task.review_snapshot import build_review_snapshot
        from model_config_fixtures import build_model_config

        self._git("checkout", "-B", "task/v6-ship")
        self._write_config()
        (self.repo_dir / "db/migrations/001.sql").parent.mkdir(parents=True, exist_ok=True)
        (self.repo_dir / "db/migrations/001.sql").write_text("x\n", encoding="utf-8")
        self._git("add", "-A")
        self._git("commit", "-m", "high risk")
        self.head_sha = self._git("rev-parse", "HEAD")

        cfg = build_model_config()
        snapshot = build_review_snapshot(cfg, "low", "act_mismatch")
        activity = self.runs_dir / "_review_activities" / "act_mismatch.json"
        activity.parent.mkdir(parents=True)
        activity.write_text(json.dumps({
            "schema_version": 2, "activity_id": "act_mismatch", "risk": "low",
            "snapshot": snapshot, "slot_runs": {}, "attempts": [],
        }), encoding="utf-8")
        target = cfg["roles"]["round1_reviewers_low"][0]
        agent, model = target.split("/", 1)
        run = self.runs_dir / "mm_low"
        run.mkdir()
        (run / "run.json").write_text(json.dumps({
            "run_id": "mm_low", "agent": agent, "model": model, "group": "review",
            "latest_status": "SUCCESS", "task_role": "reviewer",
            "review_activity_id": "act_mismatch",
            "review_config_fingerprint": snapshot["config_fingerprint"],
            "review_sequence": {"k": 1, "m": 2},
            "model_config_version": 2, "review_snapshot": snapshot,
        }), encoding="utf-8")
        (run / "result.json").write_text(
            json.dumps({"response": "VERDICT: PASS", "head_sha": self.head_sha}), encoding="utf-8",
        )
        self._write_record(self.head_sha, ok=True)
        rc, msg = self._ship(reviews=["mm_low"], risk="low")
        self.assertNotEqual(rc, 0)
        self.assertIn("snapshot risk 'low'", msg)
        self.assertIn("computed risk 'high'", msg)
        self.assertIn("db/migrations/001.sql", msg)

    def test_no_origin_falls_back_to_local_base_and_warns_once(self):
        self._write_record(self.head_sha, ok=True)
        write_review_pass(self.runs_dir, self.head_sha, ticket=("org/repo", 70))
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            rc, msg = self._ship()
        self.assertEqual(rc, 0, msg)
        self.assertEqual(stderr.getvalue().count("not found, using local base"), 1)

    def test_finish_preflight_passes_keep_ticket_open_to_ship_gates(self):
        from agy_task.commands import finish_cmd

        body = self.temp_dir / "body.md"
        body.write_text(SAMPLE_VALID_BODY, encoding="utf-8")
        with mock.patch.object(finish_cmd, "_ship_gates", return_value=[]) as gates:
            finish_cmd._preflight(
                self.repo_dir, body, "62", ["org/repo#70"], [], "main", "high",
                self.runs_dir, keep_ticket_open=True,
            )
        self.assertTrue(gates.call_args.kwargs["keep_ticket_open"])

class TestShipExecutorOrderingPublicEntry(_ShipCommandMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        use_temp_home(self)

    @staticmethod
    def _turn(sha, verdict, minute):
        return {
            "status": "SUCCESS", "response": f"VERDICT: {verdict}", "head_sha": sha,
            "started_at": f"2026-12-01T12:{minute:02d}:00+00:00",
            "ended_at": f"2026-12-01T12:{minute + 1:02d}:00+00:00",
        }

    def _seat(self, run_id, target, turns):
        agent, model = target.split("/", 1)
        run = self.runs_dir / run_id
        run.mkdir()
        for index, turn in enumerate(turns, 1):
            turn_dir = run / "turns" / f"{index:03d}"
            turn_dir.mkdir(parents=True)
            (turn_dir / "result.json").write_text(json.dumps(turn), encoding="utf-8")
        (run / "result.json").write_text(json.dumps(turns[-1]), encoding="utf-8")
        (run / "run.json").write_text(json.dumps({
            "agent": agent, "model": model, "group": "review", "latest_status": "SUCCESS",
            "turn_count": len(turns), "conversation_id": f"cid-{run_id}",
        }), encoding="utf-8")
        return run_id

    def _ship(self, **kwargs):
        return ship_commit(
            repo_path=self.repo_dir, body=SAMPLE_VALID_BODY, spec="62",
            tickets=["org/repo#70"], runs_dir=self.runs_dir,
            base_branch="main", **kwargs,
        )

    def _panel(self, strong_sha, executor_sha):
        lineup = load_agent_config()["legacy_review_policy"]["risk_tiers"]["medium"]
        return [
            self._seat("order_sol", lineup[0], [
                self._turn(strong_sha, "FAIL", 5), self._turn(strong_sha, "PASS", 10),
            ]),
            *(self._seat(f"order_exec_{index}", lineup[index], [self._turn(executor_sha, "PASS", 3)])
              for index in (1, 2)),
        ]

    def test_executor_head_pass_before_other_seat_fail_ships(self):
        head = self.head_sha
        self._write_record(head, ok=True)
        reviews = self._panel(head, head)
        rc, msg = self._ship(reviews=reviews, risk="medium")
        self.assertEqual(rc, 0, msg)

    def test_executor_pass_on_older_commit_is_refused(self):
        older = self.head_sha
        (self.repo_dir / "README.md").write_text("Hello 2\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.repo_dir), "add", "-A"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.repo_dir), "commit", "-m", "fix"],
                       check=True, capture_output=True)
        self.head_sha = subprocess.run(
            ["git", "-C", str(self.repo_dir), "rev-parse", "HEAD"],
            check=True, capture_output=True, text=True,
        ).stdout.strip()
        self._write_record(self.head_sha, ok=True)
        reviews = self._panel(self.head_sha, older)
        rc, msg = self._ship(reviews=reviews, risk="medium")
        self.assertNotEqual(rc, 0)
        self.assertIn("Refusal", msg)


if __name__ == "__main__":
    unittest.main()
