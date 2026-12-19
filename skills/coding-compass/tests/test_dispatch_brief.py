"""Public spawn/resume briefs: repair doc checks and plan-file copies."""

import contextlib
import io
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import unittest
from unittest.mock import patch

TESTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS_DIR))
sys.path.insert(0, str(TESTS_DIR.parent / "scripts"))

from agy_task import build_parser, cmd_resume, cmd_spawn
from agy_task.brief_rules import extract_brief_sections
from model_config_fixtures import build_model_config


class DispatchBriefTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.home = self.root / "home"
        self.home.mkdir()
        self.worktree = self.root / "worktree"
        self.worktree.mkdir()
        self.runs = self.root / "runs"
        self.temp = self.root / "temp"
        self.plan = self.home / ".agent-runs" / "_plans" / "session-1"
        self.plan.mkdir(parents=True)
        config = self.root / "agents.json"
        config.write_text(json.dumps(build_model_config(), ensure_ascii=False), encoding="utf-8")
        self.enterContext(patch.dict(os.environ, {
            "HOME": str(self.home),
            "USERPROFILE": str(self.home),
            "AGY_TASK_AGENTS_CONFIG": str(config),
            "CODING_COMPASS_TEST": "1",
        }))
        os.environ.pop("AGY_TASK_RUN_ID", None)
        self.enterContext(patch("agy_task.spawn_checks.platform_ops.temp_dir", return_value=self.temp))
        self.enterContext(patch("agy_task.concurrency.check_spawn_concurrency", return_value=(True, None)))
        self.enterContext(patch("agy_task.spawn._board_first_dispatch", return_value=None))

    def _mark_compass_repo(self) -> None:
        tests = self.worktree / "skills" / "coding-compass" / "tests"
        tests.mkdir(parents=True)
        for name in ("test_lint_skills.py", "test_docs_rules.py"):
            (tests / name).write_text("", encoding="utf-8")

    def _add_fail_history(self) -> None:
        review = self.runs / "rv-fail"
        turn = review / "turns" / "001"
        turn.mkdir(parents=True)
        (review / "run.json").write_text(json.dumps({
            "group": "review",
            "agent": "codex",
            "model": "model-a",
            "ticket_links": [{"repo": "owner/repo", "number": 1}],
            "latest_status": "SUCCESS",
            "conversation_id": "cid-rv",
            "created_at": "2026-12-12T10:00:00+00:00",
        }), encoding="utf-8")
        (turn / "result.json").write_text(json.dumps({
            "status": "SUCCESS",
            "response": "VERDICT: FAIL",
            "started_at": "2026-12-12T10:00:00+00:00",
            "ended_at": "2026-12-12T10:10:00+00:00",
        }), encoding="utf-8")

    def _brief_text(self, *, goal: str = "Implement login", extra: str = "") -> str:
        return (
            f"## Goal\n{goal}\n## Why\ntest\n## Current state\nBaseline: abcdef0\n"
            f"## Completion criteria\n- done\n## Validation\nbreadth: smallest\n{extra}"
        )

    def _spawn(
        self, brief_text: str, *, run_id: str = "r1", group: str = "investigation"
    ) -> str:
        brief = self.root / f"{run_id}.md"
        brief.write_text(brief_text, encoding="utf-8")
        argv = [
            "spawn", "--id", run_id, "--brief", str(brief), "--cwd", str(self.worktree),
            "--runs-dir", str(self.runs), "--why", "test", "--group", group,
            "--no-account-check", "--no-guard", "--no-brief-check", "--timeout", "30s",
            "--title", "Brief", "--foreground",
        ]
        if group not in ("investigation", "smoke"):
            argv.extend(["--ticket", "owner/repo#1"])
        args = build_parser().parse_args(argv)
        prompts: list[str] = []

        def worker(**kwargs) -> int:
            prompts.append(kwargs["prompt"])
            return 0

        error = io.StringIO()
        with (
            patch("agy_task.spawn.run_headless_agy", side_effect=worker),
            contextlib.redirect_stderr(error),
            self.assertRaises(SystemExit) as result,
        ):
            cmd_spawn(args)
        self.assertEqual(result.exception.code, 0, error.getvalue())
        self.assertTrue(prompts)
        return prompts[0]

    def _resume(self, brief_text: str, run_data: dict) -> str:
        run_dir = self.runs / "r1"
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "run.json").write_text(json.dumps(run_data, ensure_ascii=False), encoding="utf-8")
        brief = self.root / "resume.md"
        brief.write_text(brief_text, encoding="utf-8")
        args = build_parser().parse_args([
            "resume", "--id", "r1", "--runs-dir", str(self.runs), "--brief", str(brief),
            "--why", "test", "--no-account-check", "--no-guard", "--timeout", "30s",
            "--foreground",
        ])
        prompts: list[str] = []

        def worker(**kwargs) -> int:
            prompts.append(kwargs["prompt"])
            return 0

        with (
            patch("agy_task.spawn.run_headless_agy", side_effect=worker),
            self.assertRaises(SystemExit) as result,
        ):
            cmd_resume(args)
        self.assertEqual(result.exception.code, 0)
        self.assertTrue(prompts)
        return prompts[0]

    def test_spawn_with_fail_history_and_quick_checks_skips_old_doc_checks(self) -> None:
        self._mark_compass_repo()
        self._add_fail_history()
        prompt = self._spawn(self._brief_text(goal="Implement login"), group="worker")
        self.assertIn("## 快速检查（Compass 仓库）", prompt)
        self.assertNotIn("修复轮文档检查", prompt)
        validation = dict(extract_brief_sections(prompt))["Validation"]
        self.assertNotIn("test_lint_skills.py", validation)
        self.assertNotIn("test_docs_rules.py", validation)

    def test_non_compass_repo_with_fail_history_keeps_old_doc_checks(self) -> None:
        tests = self.worktree / "tests"
        tests.mkdir()
        for name in ("test_lint_skills.py", "test_docs_rules.py"):
            (tests / name).write_text("", encoding="utf-8")
        self._add_fail_history()
        prompt = self._spawn(self._brief_text(goal="Implement login"), group="worker")
        self.assertNotIn("## 快速检查（Compass 仓库）", prompt)
        validation = dict(extract_brief_sections(prompt))["Validation"]
        self.assertIn("`python3 tests/test_lint_skills.py`", validation)
        self.assertIn("`python3 tests/test_docs_rules.py`", validation)
        self.assertEqual(prompt.count("修复轮文档检查"), 2)

    def test_spawn_without_fail_history_does_not_append_doc_checks(self) -> None:
        self._mark_compass_repo()
        prompt = self._spawn(self._brief_text(goal="修复登录超时"), group="worker")
        self.assertNotIn("修复轮文档检查", prompt)

    def test_fail_history_without_repo_doc_checks_does_not_append(self) -> None:
        self._add_fail_history()
        prompt = self._spawn(self._brief_text(goal="Implement login"), group="worker")
        self.assertNotIn("test_lint_skills.py", prompt)
        self.assertNotIn("test_docs_rules.py", prompt)

    def test_spawn_copies_plan_file_and_lists_copy(self) -> None:
        design = self.plan / "design.md"
        design.write_text("PLAN BODY", encoding="utf-8")
        (self.plan / "notes").mkdir()
        absent = self.plan / "missing.md"
        extra = (
            f"Read `{design}` or [design]({design}); "
            f"skip `{self.plan / 'notes'}` and `{absent}`.\n"
        )
        prompt = self._spawn(self._brief_text(extra=extra), run_id="plan-copy")
        folder = re.search(r"(?m)^Temp dir:\s*([^\n]*)$", prompt).group(1).rstrip("/ ")
        copied = Path(folder) / "plans" / "session-1" / "design.md"
        self.assertTrue(copied.is_file())
        self.assertEqual(copied.read_text(encoding="utf-8"), "PLAN BODY")
        self.assertIn(f"`{design}`", prompt)
        self.assertIn(f"[design]({design})", prompt)
        self.assertIn(f"- {design} → {copied.as_posix()}", prompt)
        self.assertIn("## 计划文件副本", prompt)
        self.assertIn("读不到原路径时读副本，不要在 plans/ 下写东西", prompt)
        self.assertIn(f"`{self.plan / 'notes'}`", prompt)
        self.assertIn(f"`{absent}`", prompt)

    def test_two_sessions_plan_files_get_separate_copies(self) -> None:
        second = self.home / ".agent-runs" / "_plans" / "session-2"
        second.mkdir()
        first_plan = self.plan / "plan.md"
        second_plan = second / "plan.md"
        first_plan.write_text("FIRST", encoding="utf-8")
        second_plan.write_text("SECOND", encoding="utf-8")
        prompt = self._spawn(
            self._brief_text(extra=f"Read `{first_plan}` and `{second_plan}`.\n"),
            run_id="plan-two",
        )
        folder = re.search(r"(?m)^Temp dir:\s*([^\n]*)$", prompt).group(1).rstrip("/ ")
        first_copy = Path(folder) / "plans" / "session-1" / "plan.md"
        second_copy = Path(folder) / "plans" / "session-2" / "plan.md"
        self.assertEqual(first_copy.read_text(encoding="utf-8"), "FIRST")
        self.assertEqual(second_copy.read_text(encoding="utf-8"), "SECOND")
        self.assertIn(f"`{first_plan}`", prompt)
        self.assertIn(f"`{second_plan}`", prompt)
        self.assertIn(f"- {first_plan} → {first_copy.as_posix()}", prompt)
        self.assertIn(f"- {second_plan} → {second_copy.as_posix()}", prompt)

    def test_existing_temp_copy_is_refreshed_from_source(self) -> None:
        design = self.plan / "design.md"
        design.write_text("NEW", encoding="utf-8")
        folder = self.temp / "compass" / "_unlinked" / "plan-existing"
        existing = folder / "plans" / "session-1" / "design.md"
        existing.parent.mkdir(parents=True)
        existing.write_text("OLD", encoding="utf-8")
        prompt = self._spawn(
            self._brief_text(extra=f"Read `{design}`.\n"), run_id="plan-existing",
        )
        self.assertEqual(existing.read_text(encoding="utf-8"), "NEW")
        self.assertIn(f"`{design}`", prompt)
        self.assertIn(f"- {design} → {existing.as_posix()}", prompt)
        self.assertIn("读不到原路径时读副本，不要在 plans/ 下写东西", prompt)

    def test_resume_refreshes_plan_copy_from_source(self) -> None:
        temp_dir = self.temp / "compass" / "_unlinked" / "r1"
        temp_dir.mkdir(parents=True)
        design = self.plan / "design.md"
        existing = temp_dir / "plans" / "session-1" / "design.md"
        existing.parent.mkdir(parents=True)
        existing.write_text("OLD", encoding="utf-8")
        design.write_text("NEW", encoding="utf-8")
        prompt = self._resume(self._brief_text(extra=f"Read `{design}`.\n"), {
            "conversation_id": "conv-1",
            "cwd": str(self.worktree),
            "agent": "codex",
            "model": "model-a",
            "group": "worker",
            "task_role": "worker",
            "temp_dir": str(temp_dir),
        })
        self.assertEqual(existing.read_text(encoding="utf-8"), "NEW")
        self.assertIn(f"`{design}`", prompt)
        self.assertIn(f"- {design} → {existing.as_posix()}", prompt)
        self.assertIn("读不到原路径时读副本，不要在 plans/ 下写东西", prompt)

    def test_resume_with_fail_history_and_quick_checks_copies_plan_file(self) -> None:
        self._mark_compass_repo()
        self._add_fail_history()
        temp_dir = self.temp / "compass" / "_unlinked" / "r1"
        temp_dir.mkdir(parents=True)
        design = self.plan / "design.md"
        design.write_text("PLAN BODY", encoding="utf-8")
        brief_text = self._brief_text(extra=f"Read `{design}`.\n")
        prompt = self._resume(brief_text, {
            "conversation_id": "conv-1",
            "cwd": str(self.worktree),
            "agent": "codex",
            "model": "model-a",
            "group": "worker",
            "task_role": "worker",
            "ticket_links": [{"repo": "owner/repo", "number": 1}],
            "temp_dir": str(temp_dir),
        })
        self.assertIn("## 快速检查（Compass 仓库）", prompt)
        self.assertNotIn("修复轮文档检查", prompt)
        copied = temp_dir / "plans" / "session-1" / "design.md"
        self.assertTrue(copied.is_file())
        self.assertEqual(copied.read_text(encoding="utf-8"), "PLAN BODY")
        self.assertIn(f"`{design}`", prompt)
        self.assertIn(f"- {design} → {copied.as_posix()}", prompt)

    def test_resume_keeps_goal_plan_path_and_lists_copy(self) -> None:
        temp_dir = self.temp / "compass" / "_unlinked" / "r1"
        temp_dir.mkdir(parents=True)
        design = self.plan / "design.md"
        design.write_text("PLAN BODY", encoding="utf-8")
        brief_text = self._brief_text(goal=f"Follow {design}")
        turn = self.runs / "r1" / "turns" / "001"
        turn.mkdir(parents=True)
        (turn / "brief.md").write_text(brief_text, encoding="utf-8")
        prompt = self._resume(brief_text, {
            "conversation_id": "conv-1",
            "cwd": str(self.worktree),
            "agent": "codex",
            "model": "model-a",
            "group": "worker",
            "task_role": "worker",
            "temp_dir": str(temp_dir),
        })
        copied = temp_dir / "plans" / "session-1" / "design.md"
        self.assertEqual(copied.read_text(encoding="utf-8"), "PLAN BODY")
        self.assertIn(f"## Goal\nFollow {design}", prompt)
        self.assertIn(f"- {design} → {copied.as_posix()}", prompt)

    def test_resume_short_brief_in_non_compass_repo_gets_old_doc_checks(self) -> None:
        tests = self.worktree / "tests"
        tests.mkdir()
        for name in ("test_lint_skills.py", "test_docs_rules.py"):
            (tests / name).write_text("", encoding="utf-8")
        self._add_fail_history()
        temp_dir = self.temp / "compass" / "_unlinked" / "r1"
        temp_dir.mkdir(parents=True)
        prompt = self._resume("继续修复。\n", {
            "conversation_id": "conv-1",
            "cwd": str(self.worktree),
            "agent": "codex",
            "model": "model-a",
            "group": "worker",
            "task_role": "worker",
            "ticket_links": [{"repo": "owner/repo", "number": 1}],
            "temp_dir": str(temp_dir),
        })
        self.assertNotIn("## 快速检查（Compass 仓库）", prompt)
        validation = dict(extract_brief_sections(prompt))["Validation"]
        self.assertIn("`python3 tests/test_lint_skills.py`", validation)
        self.assertIn("`python3 tests/test_docs_rules.py`", validation)

    def test_resume_without_fail_history_does_not_append_doc_checks(self) -> None:
        self._mark_compass_repo()
        temp_dir = self.temp / "compass" / "_unlinked" / "r1"
        temp_dir.mkdir(parents=True)
        prompt = self._resume(self._brief_text(goal="修复登录超时"), {
            "conversation_id": "conv-1",
            "cwd": str(self.worktree),
            "agent": "codex",
            "model": "model-a",
            "group": "worker",
            "task_role": "worker",
            "ticket_links": [{"repo": "owner/repo", "number": 1}],
            "temp_dir": str(temp_dir),
        })
        self.assertNotIn("修复轮文档检查", prompt)


if __name__ == "__main__":
    unittest.main()
