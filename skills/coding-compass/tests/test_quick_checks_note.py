"""Public spawn/resume briefs append the Compass quick checks exactly once."""

import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

TESTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS_DIR))
sys.path.insert(0, str(TESTS_DIR.parent / "scripts"))

from agy_task import build_parser, cmd_resume, cmd_spawn
from agy_task.briefs import append_brief_tail, strip_brief_tail_notes
from agy_task.dispatch_brief import get_quick_checks_note
from model_config_fixtures import build_model_config

COMMANDS = (
    "`python3 skills/coding-compass/tests/test_lint_skills.py`",
    "`python3 skills/coding-compass/tests/test_docs_rules.py`",
    "`python3 skills/coding-compass/tests/test_size_limits.py`",
)


class QuickChecksNoteTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.home = self.root / "home"
        self.home.mkdir()
        self.worktree = self.root / "worktree"
        self.worktree.mkdir()
        self.runs = self.root / "runs"
        self.temp = self.root / "temp"
        config = self.root / "agents.json"
        config.write_text(
            json.dumps(build_model_config(), ensure_ascii=False), encoding="utf-8"
        )
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "HOME": str(self.home),
                    "USERPROFILE": str(self.home),
                    "AGY_TASK_AGENTS_CONFIG": str(config),
                    "CODING_COMPASS_TEST": "1",
                },
            )
        )
        os.environ.pop("AGY_TASK_RUN_ID", None)
        self.enterContext(
            patch("agy_task.spawn_checks.platform_ops.temp_dir", return_value=self.temp)
        )
        self.enterContext(
            patch(
                "agy_task.concurrency.check_spawn_concurrency",
                return_value=(True, None),
            )
        )
        self.enterContext(
            patch("agy_task.spawn._board_first_dispatch", return_value=None)
        )

    def _compass_repo(self) -> None:
        (self.worktree / "skills" / "coding-compass").mkdir(parents=True)

    def _brief_text(self) -> str:
        return (
            "## Goal\nImplement login\n## Why\ntest\n"
            "## Current state\nBaseline: abcdef0\n"
            "## Completion criteria\n- done\n"
            "## Validation\nbreadth: smallest\n"
        )

    def _spawn(self, *, run_id: str = "r1") -> str:
        brief = self.root / f"{run_id}.md"
        brief.write_text(self._brief_text(), encoding="utf-8")
        argv = [
            "spawn", "--id", run_id, "--brief", str(brief),
            "--cwd", str(self.worktree), "--runs-dir", str(self.runs),
            "--why", "test", "--group", "worker",
            "--ticket", "owner/repo#1", "--no-account-check", "--no-guard",
            "--no-brief-check", "--timeout", "30s", "--title", "Brief",
            "--foreground",
        ]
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

    def _spawn_review(self, *, run_id: str = "rv1") -> str:
        review_tree = self.root / "review-worktree"
        (review_tree / "skills" / "coding-compass").mkdir(parents=True, exist_ok=True)
        brief = self.root / f"{run_id}.md"
        brief.write_text(
            self._brief_text() + "## Approved decisions\n- none\n", encoding="utf-8"
        )
        argv = [
            "spawn", "--id", run_id, "--brief", str(brief),
            "--cwd", str(review_tree), "--runs-dir", str(self.runs),
            "--why", "test", "--group", "review", "--task-role", "pre_reviewer",
            "--ticket", "owner/repo#1", "--no-account-check", "--no-guard",
            "--no-brief-check", "--timeout", "30s", "--title", "Review",
            "--foreground",
        ]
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

    def _resume_cli(self, runs: Path, run_id: str, brief_text: str) -> str:
        brief = self.root / "resume.md"
        brief.write_text(brief_text, encoding="utf-8")
        args = build_parser().parse_args([
            "resume", "--id", run_id, "--runs-dir", str(runs),
            "--brief", str(brief), "--why", "test",
            "--no-account-check", "--no-guard", "--timeout", "30s",
            "--foreground",
        ])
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
            cmd_resume(args)
        self.assertEqual(result.exception.code, 0, error.getvalue())
        self.assertTrue(prompts)
        return prompts[0]

    def _resume(
        self,
        *,
        group: str = "worker",
        task_role: str = "worker",
    ) -> str:
        runs = self.root / "resume-runs"
        run_dir = runs / "r1"
        run_dir.mkdir(parents=True, exist_ok=True)
        run_data = {
            "conversation_id": "conv-1",
            "cwd": str(self.worktree),
            "agent": "codex",
            "model": "model-a",
            "group": group,
            "task_role": task_role,
            "temp_dir": str(self.temp / "r1"),
        }
        (run_dir / "run.json").write_text(
            json.dumps(run_data, ensure_ascii=False), encoding="utf-8"
        )
        return self._resume_cli(runs, "r1", self._brief_text())

    def _assert_three_commands(self, prompt: str) -> None:
        for command in COMMANDS:
            self.assertIn(command, prompt)
        self.assertIn("在仓库根目录运行", prompt)
        self.assertEqual(prompt.count(get_quick_checks_note()), 1)

    def test_spawn_and_resume_attach_three_commands_for_worker_and_review(self) -> None:
        self._compass_repo()
        self._assert_three_commands(self._spawn(run_id="w1"))
        self._assert_three_commands(self._spawn_review())
        self._assert_three_commands(self._resume())
        self._assert_three_commands(
            self._resume(group="review", task_role="pre_reviewer")
        )

    def test_non_compass_repository_skips_spawn_and_resume(self) -> None:
        note = get_quick_checks_note()
        self.assertNotIn(note, self._spawn())
        self.assertNotIn(note, self._resume())

    def test_note_is_idempotent_and_stripped_by_tail_rebuild(self) -> None:
        self._compass_repo()
        kwargs = dict(
            agent="codex", model="model-a", group=None, task_role="worker",
            cwd=self.worktree,
        )
        once = append_brief_tail("## Goal\nCheck\n", **kwargs)
        twice = append_brief_tail(once, **kwargs)
        self._assert_three_commands(once)
        self.assertEqual(twice.count(get_quick_checks_note()), 1)
        self.assertNotIn(get_quick_checks_note(), strip_brief_tail_notes(twice))

    def test_review_spawn_then_resume_has_single_quick_checks_note(self) -> None:
        from agy_task.resume_session import _prepare_resume_session

        self._compass_repo()
        note = get_quick_checks_note()
        first_prompt = self._spawn_review(run_id="rv-handoff")
        self.assertEqual(first_prompt.count(note), 1)
        run_dir = self.runs / "rv-handoff"
        turn_dir = run_dir / "turns" / "001"
        turn_dir.mkdir(parents=True)
        (turn_dir / "brief.md").write_text(first_prompt, encoding="utf-8")
        (turn_dir / "result.json").write_text(json.dumps({
            "status": "SUCCESS", "response": "上一轮：PASS",
        }), encoding="utf-8")
        run_json = run_dir / "run.json"
        data = json.loads(run_json.read_text(encoding="utf-8"))
        data.update({
            "conversation_id": "conv-rv",
            "cwd": str(self.worktree),
            "temp_dir": str(self.temp / "rv-handoff"),
        })
        run_json.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        resume_prompt = self._resume_cli(
            self.runs, "rv-handoff",
            self._brief_text() + "## Approved decisions\n- none\n",
        )
        run_data = json.loads(run_json.read_text(encoding="utf-8"))
        final_prompt, _, _, _ = _prepare_resume_session(
            "codex", 2, resume_prompt, "conv-rv", run_dir, run_data, self.worktree,
        )
        self.assertEqual(final_prompt.count(note), 1)


if __name__ == "__main__":
    unittest.main()
