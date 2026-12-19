"""Tests for the agy-task finish subcommand."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

os.environ["CODING_COMPASS_TEST"] = "1"
os.environ.setdefault("AGY_TASK_BRIEF_CHECK", "0")
os.environ.pop("AGY_TASK_RUN_ID", None)

TESTS_DIR = Path(__file__).resolve().parent
SCRIPTS_DIR = TESTS_DIR.parent / "scripts"

BODY = """## 大白话
要做什么：交付收尾命令，把发布前的机械步骤按顺序跑完。
为什么做：减少主管为机械步骤反复醒来。
怎么算做完：检查全绿，摘要说可以发布。

## 概要
新增收尾命令。

## 证据
修改前没有统一收尾入口；修改后一条命令串起预检、正文返工和全测。

## 合并风险
Door: 双向门，收尾命令不推送也不合并。
Blast Radius: 影响发布前的检查顺序。

Closes #1
"""
NO_EVIDENCE = BODY.replace(
    "## 证据\n修改前没有统一收尾入口；修改后一条命令串起预检、正文返工和全测。\n\n", ""
)
NO_CLOSES = BODY.replace("\nCloses #1\n", "\n")
SHIP_OK = (0, "Ship succeeded: https://github.com/org/repo/pull/9")


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


class FinishCommandTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.temp_dir = Path(self._tmp.name)
        self._orig_home = os.environ.get("HOME")
        sys.path.insert(0, str(TESTS_DIR))
        sys.path.insert(0, str(SCRIPTS_DIR))
        from helpers import use_temp_home

        use_temp_home(self)
        self.repo = self.temp_dir / "repo"
        self.repo.mkdir()
        _git(self.repo, "init", "-b", "main")
        _git(self.repo, "config", "user.name", "Test Writer")
        _git(self.repo, "config", "user.email", "test-writer")
        _git(self.repo, "remote", "add", "origin", "https://github.com/org/repo.git")
        (self.repo / "README.md").write_text("hello\n", encoding="utf-8")
        self.compass_suite = self.repo / "skills/coding-compass/tests/run_full.py"
        self.compass_suite.parent.mkdir(parents=True)
        self.compass_suite.write_text("# fake compass suite entry\n", encoding="utf-8")
        _git(
            self.repo,
            "add",
            "README.md",
            str(self.compass_suite.relative_to(self.repo)),
        )
        _git(self.repo, "commit", "-m", "initial")
        self.sha = _git(self.repo, "rev-parse", "HEAD")
        self.runs = self.temp_dir / "runs"
        self.runs.mkdir()
        self.review_args = [
            arg for run_id in self._lineup_runs() for arg in ("--review", run_id)
        ]
        self._writer_run("writer-run")
        self.body = self.temp_dir / "body.md"
        self.body.write_text(BODY, encoding="utf-8")

    def tearDown(self):
        if self._orig_home is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = self._orig_home
        self._tmp.cleanup()

    def _review(
        self,
        run_id: str,
        verdict: str,
        sha: str,
        target: str = "codex/gpt-6.1-sol",
        minute: int = 0,
    ) -> str:
        agent, model = target.split("/", 1)
        run_dir = self.runs / run_id
        run_dir.mkdir()
        (run_dir / "run.json").write_text(
            json.dumps(
                {
                    "group": "review",
                    "agent": agent,
                    "model": model,
                    "latest_status": "SUCCESS",
                    "ticket_links": [{"repo": "org/repo", "number": 1}],
                }
            ),
            encoding="utf-8",
        )
        (run_dir / "result.json").write_text(
            json.dumps(
                {
                    "status": "SUCCESS",
                    "response": f"VERDICT: {verdict}",
                    "head_sha": sha,
                    "started_at": f"2026-12-08T00:{minute:02d}:00+00:00",
                    "ended_at": f"2026-12-08T00:{minute + 10:02d}:00+00:00",
                }
            ),
            encoding="utf-8",
        )
        return run_id

    def _writer_run(
        self, run_id: str, task_role: str = "pr_writer", ticket: int = 1
    ) -> Path:
        run_dir = self.runs / run_id
        run_dir.mkdir()
        (run_dir / "run.json").write_text(
            json.dumps(
                {
                    "group": "worker",
                    "task_role": task_role,
                    "ticket_links": [{"repo": "org/repo", "number": ticket}],
                }
            ),
            encoding="utf-8",
        )
        return run_dir

    def _record(self, sha: str | None = None) -> Path:
        sha = sha or self.sha
        path = self.repo / ".git" / "compass" / "full-suite" / f"{sha}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {
                    "commit": sha,
                    "ran": 2,
                    "failures": 0,
                    "errors": 0,
                    "skipped": 0,
                    "allowed_skips": [],
                    "ok": True,
                    "finished_at": "2026-12-08T00:00:00Z",
                    "duration_s": 1.0,
                }
            ),
            encoding="utf-8",
        )
        return path

    def _small_commit(self) -> str:
        (self.repo / "README.md").write_text("hello\nsmall\n", encoding="utf-8")
        _git(self.repo, "add", "README.md")
        _git(self.repo, "commit", "-m", "small")
        return _git(self.repo, "rev-parse", "HEAD")

    def _finish(self, *extra: str, review_args=None):
        from helpers import run_cli

        args = self.review_args if review_args is None else review_args
        argv = [
            "finish",
            "--cwd",
            str(self.repo),
            "--runs-dir",
            str(self.runs),
            "--ticket",
            "#1",
            "--body-file",
            str(self.body),
            *args,
            *extra,
        ]
        return run_cli(argv)

    def test_review_gate_failure_stops_before_worker_or_suite(self):
        self._review("bad", "FAIL", self.sha)
        with (
            mock.patch("agy_task.commands.finish_cmd._run_full_suite") as suite,
            mock.patch("agy_task.commands.finish_cmd._resume_writer") as writer,
        ):
            result = self._finish("--review", "bad")
        self.assertEqual(result.returncode, 1)
        self.assertIn("Review requires latest", result.stdout)
        self.assertIn("bad", result.stdout)
        suite.assert_not_called()
        writer.assert_not_called()

    def test_small_change_reuse_old_pass_reaches_suite(self):
        from agy_task.agent_config import load_agent_config

        old_sha = self.sha
        self.sha = self._small_commit()
        lineup = load_agent_config()["legacy_review_policy"]["risk_tiers"]["high"]
        panel = [
            ("reuse-strong", lineup[0], "PASS", self.sha, 30),
            ("reuse-fail", lineup[1], "FAIL", old_sha, 1),
            ("reuse-head", lineup[1], "PASS", self.sha, 12),
            ("reuse-old2", lineup[2], "PASS", old_sha, 2),
            ("reuse-old3", lineup[3], "PASS", old_sha, 3),
        ]
        reuse_args = [
            arg
            for row in panel
            for arg in (
                "--review",
                self._review(row[0], row[2], row[3], row[1], row[4]),
            )
        ]
        calls = []

        def command(argv, cwd, timeout):
            calls.append(argv)
            self._record()
            return 0

        with (
            mock.patch("agy_task.commands.finish_cmd._resume_writer") as writer,
            mock.patch(
                "agy_task.commands.finish_cmd._run_command", side_effect=command
            ),
        ):
            result = self._finish(review_args=reuse_args)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(len(calls), 1)
        writer.assert_not_called()

    def test_body_repair_then_suite_runs_program_command_and_reports_green(self):
        self.body.write_text(NO_EVIDENCE, encoding="utf-8")
        calls = []

        def repair(run_id, body_file, body_blocks, cwd, runs_dir):
            self.assertEqual(run_id, "writer-run")
            self.assertIn("lacks required template section", body_blocks[0][1])
            Path(body_file).write_text(BODY, encoding="utf-8")
            return 0

        def command(argv, cwd, timeout):
            calls.append(argv)
            self._record()
            return 0

        with (
            mock.patch(
                "agy_task.commands.finish_cmd._resume_writer", side_effect=repair
            ) as writer,
            mock.patch(
                "agy_task.commands.finish_cmd._run_command", side_effect=command
            ),
        ):
            result = self._finish("--pr-writer-run", "writer-run")
        self.assertEqual(result.returncode, 0)
        self.assertEqual(writer.call_count, 1)
        self.assertEqual(len(calls), 1)
        self.assertTrue(calls[0][1].endswith("skills/coding-compass/tests/run_full.py"))
        self.assertIn("Finish: ready to release", result.stdout)
        self.assertIn(f"HEAD: {self.sha}", result.stdout)
        self.assertIn("Full suite record:", result.stdout)
        self.assertIn(f"PR body: {self.body}", result.stdout)
        self.assertIn("可以发布", result.stdout)

    def test_body_repair_gives_up_after_two_unfixed_attempts(self):
        self.body.write_text(NO_EVIDENCE, encoding="utf-8")
        self._record()
        with (
            mock.patch(
                "agy_task.commands.finish_cmd._resume_writer", return_value=0
            ) as writer,
            mock.patch("agy_task.commands.finish_cmd._run_full_suite") as suite,
        ):
            result = self._finish("--pr-writer-run", "writer-run")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(writer.call_count, 2)
        self.assertIn("after 2 repair(s)", result.stdout)
        suite.assert_not_called()

    def test_non_body_blocker_stops_without_repair_or_suite(self):
        self.body.write_text(NO_CLOSES, encoding="utf-8")
        self._record()
        with (
            mock.patch("agy_task.commands.finish_cmd._resume_writer") as writer,
            mock.patch("agy_task.commands.finish_cmd._run_full_suite") as suite,
        ):
            result = self._finish("--pr-writer-run", "writer-run")
        self.assertEqual(result.returncode, 1)
        self.assertIn("non-body blocker", result.stdout)
        self.assertIn("lacks Closes #1", result.stdout)
        writer.assert_not_called()
        suite.assert_not_called()

    def test_suite_failure_exits_nonzero(self):
        with mock.patch("agy_task.commands.finish_cmd._run_command", return_value=1):
            result = self._finish()
        self.assertEqual(result.returncode, 1)
        self.assertIn("full suite failed", result.stdout)

    def test_review_flag_is_required(self):
        from helpers import run_cli

        result = run_cli(
            [
                "finish",
                "--cwd",
                str(self.repo),
                "--runs-dir",
                str(self.runs),
                "--ticket",
                "#1",
                "--body-file",
                str(self.body),
            ]
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("--review", result.stderr)

    def test_dirty_worktree_blocks_full_suite(self):
        (self.repo / "README.md").write_text("dirty\n", encoding="utf-8")
        with mock.patch("agy_task.commands.finish_cmd._run_full_suite") as suite:
            result = self._finish()
        self.assertEqual(result.returncode, 1)
        self.assertIn("worktree is not clean", result.stdout)
        self.assertIn("README.md", result.stdout)
        suite.assert_not_called()

    def test_resume_that_dirties_worktree_blocks_suite(self):
        self.body.write_text(NO_EVIDENCE, encoding="utf-8")

        def repair(run_id, body_file, body_blocks, cwd, runs_dir):
            (self.repo / "README.md").write_text(
                "changed by writer\n", encoding="utf-8"
            )
            Path(body_file).write_text(BODY, encoding="utf-8")
            return 0

        with (
            mock.patch(
                "agy_task.commands.finish_cmd._resume_writer", side_effect=repair
            ),
            mock.patch("agy_task.commands.finish_cmd._run_full_suite") as suite,
        ):
            result = self._finish("--pr-writer-run", "writer-run")
        self.assertEqual(result.returncode, 1)
        self.assertIn("worktree is not clean", result.stdout)
        suite.assert_not_called()

    def test_head_change_after_resume_stops_before_suite(self):
        self.body.write_text(NO_EVIDENCE, encoding="utf-8")

        def repair(run_id, body_file, body_blocks, cwd, runs_dir):
            Path(body_file).write_text(BODY, encoding="utf-8")
            self._small_commit()
            return 0

        with (
            mock.patch(
                "agy_task.commands.finish_cmd._resume_writer", side_effect=repair
            ),
            mock.patch("agy_task.commands.finish_cmd._run_full_suite") as suite,
        ):
            result = self._finish("--pr-writer-run", "writer-run")
        self.assertEqual(result.returncode, 1)
        self.assertIn("HEAD changed during finish", result.stdout)
        suite.assert_not_called()

    def test_head_change_before_suite_stops(self):
        from agy_task.commands import finish_cmd

        real = finish_cmd._preflight
        moved = []

        def moving(*args, **kwargs):
            blockers = real(*args, **kwargs)
            if not moved:
                self._small_commit()
                moved.append(True)
            return blockers

        with (
            mock.patch("agy_task.commands.finish_cmd._preflight", side_effect=moving),
            mock.patch("agy_task.commands.finish_cmd._run_full_suite") as suite,
        ):
            result = self._finish()
        self.assertEqual(result.returncode, 1)
        self.assertIn("HEAD changed during finish", result.stdout)
        suite.assert_not_called()

    def test_head_change_before_release_stops_after_suite(self):
        calls = []

        def probe(*args, **kwargs):
            calls.append(True)
            if len(calls) > 1:
                self._small_commit()
                return []
            return [
                (
                    "full-suite record",
                    f"Refusal: No full-suite record found for commit {self.sha}",
                )
            ]

        with (
            mock.patch("agy_task.commands.finish_cmd._preflight", side_effect=probe),
            mock.patch("agy_task.commands.finish_cmd._run_full_suite", return_value=0),
        ):
            result = self._finish()
        self.assertEqual(result.returncode, 1)
        self.assertIn("HEAD changed during finish", result.stdout)
        self.assertNotIn("可以发布", result.stdout)

    def test_suite_that_dirties_worktree_marks_record_untrustworthy(self):
        calls = []

        def command(argv, cwd, timeout):
            calls.append(argv)
            self._record()
            if len(calls) == 1:
                (self.repo / "README.md").write_text(
                    "changed in suite\n", encoding="utf-8"
                )
            return 0

        with mock.patch(
            "agy_task.commands.finish_cmd._run_command", side_effect=command
        ):
            first = self._finish()
        record = self.repo / ".git" / "compass" / "full-suite" / f"{self.sha}.json"
        self.assertEqual(first.returncode, 1)
        self.assertIn("full-suite record is not trustworthy", first.stdout)
        self.assertNotIn("可以发布", first.stdout)
        self.assertFalse(record.exists())

        (self.repo / "README.md").write_text("hello\n", encoding="utf-8")
        self.assertEqual(_git(self.repo, "status", "--porcelain"), "")
        with mock.patch(
            "agy_task.commands.finish_cmd._run_command", side_effect=command
        ):
            second = self._finish()
        self.assertEqual(second.returncode, 0)
        self.assertEqual(len(calls), 2)
        self.assertIn("可以发布", second.stdout)

    def test_suite_that_moves_head_marks_record_untrustworthy(self):
        new_heads = []

        def command(argv, cwd, timeout):
            self._record()
            new_heads.append(self._small_commit())
            self._record(new_heads[0])
            return 0

        with mock.patch(
            "agy_task.commands.finish_cmd._run_command", side_effect=command
        ):
            result = self._finish()
        self.assertEqual(result.returncode, 1)
        self.assertIn("HEAD changed during the full suite", result.stdout)
        self.assertIn("full-suite record is not trustworthy", result.stdout)
        self.assertNotIn("可以发布", result.stdout)
        folder = self.repo / ".git" / "compass" / "full-suite"
        self.assertFalse((folder / f"{self.sha}.json").exists())
        self.assertFalse((folder / f"{new_heads[0]}.json").exists())

    def test_finish_cmd_does_not_import_tests_modules(self):
        import ast

        source = SCRIPTS_DIR / "agy_task/commands/finish_cmd.py"
        tree = ast.parse(source.read_text(encoding="utf-8"))
        modules = []
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                modules.append(node.module)
            elif isinstance(node, ast.Import):
                modules.extend(alias.name for alias in node.names)
        self.assertFalse([name for name in modules if name.split(".")[0] == "tests"])

    def test_writer_run_must_be_pr_writer_for_same_ticket(self):
        cases = [
            ("wrong-role", {"task_role": "reviewer", "ticket": 1}, "not 'pr_writer'"),
            (
                "wrong-ticket",
                {"task_role": "pr_writer", "ticket": 2},
                "does not link --ticket #1",
            ),
        ]
        for run_id, options, expected in cases:
            with self.subTest(run_id=run_id):
                self._writer_run(run_id, **options)
                self.body.write_text(NO_EVIDENCE, encoding="utf-8")
                with mock.patch(
                    "agy_task.commands.finish_cmd._resume_writer"
                ) as writer:
                    result = self._finish("--pr-writer-run", run_id)
                self.assertEqual(result.returncode, 1)
                self.assertIn(expected, result.stdout)
                writer.assert_not_called()

    def test_all_green_exits_zero_and_prints_summary(self):
        self._record()
        with mock.patch("agy_task.commands.finish_cmd._run_full_suite") as suite:
            result = self._finish()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"HEAD: {self.sha}", result.stdout)
        self.assertIn("Full suite record:", result.stdout)
        self.assertIn(f"PR body: {self.body}", result.stdout)
        self.assertIn("可以发布", result.stdout)
        self.assertNotIn("在本仓试派一次最小写手任务", result.stdout)
        suite.assert_not_called()

    def _smoke_result(
        self,
        run_id: str,
        status: str = "SUCCESS",
        conclusion: str = "completed",
        top_conclusion: str | None = None,
    ) -> Path:
        run_dir = self.runs / run_id
        turn = run_dir / "turns" / "001"
        turn.mkdir(parents=True, exist_ok=True)
        (run_dir / "run.json").write_text(
            json.dumps({"turn_count": 1, "latest_status": status}), encoding="utf-8"
        )
        payload = {
            "status": status,
            "receipt": {"conclusion": conclusion, "conclusion_label": "Conclusion"},
        }
        (turn / "result.json").write_text(json.dumps(payload), encoding="utf-8")
        if top_conclusion is not None:
            payload["receipt"]["conclusion"] = top_conclusion
            (run_dir / "result.json").write_text(json.dumps(payload), encoding="utf-8")
        return run_dir

    def _run_ship(self, *extra, ship=None, spawn=None, wait=0):
        with (
            mock.patch(
                "agy_task.commands.finish_cmd._ship_pr",
                return_value=SHIP_OK if ship is None else ship,
            ) as ship_mock,
            mock.patch(
                "agy_task.commands.finish_cmd._spawn_smoke", side_effect=spawn
            ) as spawn_mock,
            mock.patch(
                "agy_task.commands.finish_cmd._wait_smokes", return_value=wait
            ) as wait_mock,
        ):
            result = self._finish("--ship", *extra)
        return result, ship_mock, spawn_mock, wait_mock

    def _smoke_spawner(self, *results):
        run_ids = []

        def spawn(run_id, brief, smoke_cwd, runs_dir, script):
            run_ids.append(run_id)
            self.assertTrue(Path(brief).is_file())
            self._smoke_result(run_id, **(results[len(run_ids) - 1] if results else {}))
            return 0

        return spawn, run_ids

    def test_ship_success_with_smoke_prints_final_line(self):
        self._record()
        smoke = self.temp_dir / "project"
        smoke.mkdir()
        spawn, run_ids = self._smoke_spawner({})
        result, ship_mock, spawn_mock, wait_mock = self._run_ship(
            "--smoke-cwd",
            str(smoke),
            spawn=spawn,
            ship=(
                0,
                "Ship succeeded: https://github.com/org/repo/pull/9 — 按合并许可规则处理（见 gates.md）。",
            ),
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        ship_mock.assert_called_once()
        spawn_mock.assert_called_once()
        wait_mock.assert_called_once()
        self.assertEqual(len(run_ids), 1)
        self.assertEqual(
            result.stdout.strip().splitlines()[-1],
            "已开 PR 并试派通过：https://github.com/org/repo/pull/9",
        )

    def test_smoke_spawn_uses_readonly_group_and_real_validation(self):
        self._record()
        smoke = self.temp_dir / "project"
        smoke.mkdir()
        release = self.repo / "skills/coding-compass/scripts/agy-task.py"
        exclude = self.repo / ".git" / "info" / "exclude"
        exclude.parent.mkdir(parents=True, exist_ok=True)
        exclude.write_text(
            "skills/coding-compass/scripts/agy-task.py\n", encoding="utf-8"
        )
        from agy_task.commands.finish_cmd import ENTRY_POINT

        delivered = []
        for release_exists in (False, True):
            with self.subTest(release_exists=release_exists):
                if release_exists:
                    release.parent.mkdir(parents=True, exist_ok=True)
                    release.write_text("# release entry\n", encoding="utf-8")
                else:
                    release.unlink(missing_ok=True)
                calls = []

                def command(argv, cwd, timeout):
                    from agy_task.backends.commit import auto_commit_skip_reason
                    from agy_task.briefs import validate_brief
                    from agy_task.cli import build_parser
                    from agy_task.spawn_checks import prepare_spawn

                    calls.append(argv)
                    if "spawn" not in argv:
                        return 0
                    self.assertLessEqual(
                        {"--id", "--brief", "--cwd", "--why"}, set(argv)
                    )
                    brief = Path(argv[argv.index("--brief") + 1])
                    with mock.patch.dict(os.environ, {"AGY_TASK_BRIEF_CHECK": "1"}):
                        prepared = prepare_spawn(build_parser().parse_args(argv[2:]))
                    delivered.append(prepared.prompt)
                    self.assertIsNotNone(auto_commit_skip_reason("investigation", None))
                    self.assertNotIn("Fresh implementation session.", prepared.prompt)
                    self.assertEqual(prepared.errors, [])
                    self.assertEqual(
                        validate_brief(brief.read_text(encoding="utf-8")), []
                    )
                    self.assertEqual(validate_brief(prepared.prompt), [])
                    self._smoke_result(argv[argv.index("--id") + 1])
                    return 0

                with (
                    mock.patch(
                        "agy_task.commands.finish_cmd._ship_pr", return_value=SHIP_OK
                    ),
                    mock.patch(
                        "agy_task.commands.finish_cmd._run_command", side_effect=command
                    ),
                ):
                    result = self._finish("--ship", "--smoke-cwd", str(smoke))
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                script = str(release) if release_exists else str(ENTRY_POINT)
                self.assertEqual(calls[0][1], script)
                self.assertEqual(calls[1][1], script)
                self.assertEqual(
                    calls[0][calls[0].index("--group") + 1], "investigation"
                )
                self.assertNotIn("--task-role", calls[0])
        self.assertEqual(len(delivered), 2)
        for prompt in delivered:
            self.assertIn("Baseline: " + self.sha, prompt)

    def test_ship_refuses_dirty_release_worktree_before_pr(self):
        self._record()
        smoke = self.temp_dir / "project"
        smoke.mkdir()
        (self.repo / "README.md").write_text("dirty\n", encoding="utf-8")
        result, ship_mock, spawn_mock, _ = self._run_ship("--smoke-cwd", str(smoke))
        self.assertEqual(result.returncode, 1)
        self.assertIn("worktree is not clean", result.stdout)
        self.assertIn("README.md", result.stdout)
        ship_mock.assert_not_called()
        spawn_mock.assert_not_called()

    def test_smoke_result_failures_use_turn_result(self):
        self._record()
        first = self.temp_dir / "first"
        second = self.temp_dir / "second"
        first.mkdir()
        second.mkdir()
        top = {"conclusion": "partial", "top_conclusion": "completed"}
        scenarios = (
            ([first, second], ({}, {"conclusion": "partial"}), 1, False),
            ([first], (top,), 0, True),
        )
        for dirs, results, bad, check_top_level in scenarios:
            with self.subTest(dirs=len(dirs)):
                spawn, run_ids = self._smoke_spawner(*results)
                extra = [arg for d in dirs for arg in ("--smoke-cwd", str(d))]
                result, *_ = self._run_ship(*extra, spawn=spawn)
                self.assertEqual(result.returncode, 1)
                self.assertIn("试派未通过", result.stdout)
                self.assertIn(run_ids[bad], result.stdout)
                self.assertIn("回执 Conclusion 为 partial", result.stdout)
                self.assertNotIn("已开 PR 并试派通过", result.stdout)
                if check_top_level:
                    self.assertTrue((self.runs / run_ids[0] / "result.json").is_file())
                else:
                    self.assertIn("第 2 个", result.stdout)

    def test_no_smoke_paths_keep_success(self):
        self._record()
        with (
            mock.patch("agy_task.commands.finish_cmd._ship_pr") as ship,
            mock.patch("agy_task.commands.finish_cmd._spawn_smoke") as spawn,
            mock.patch("agy_task.commands.finish_cmd._wait_smokes") as wait,
        ):
            plain = self._finish()
        self.assertEqual(plain.returncode, 0, plain.stdout + plain.stderr)
        self.assertIn("可以发布", plain.stdout)
        self.assertNotIn("已开 PR", plain.stdout)
        ship.assert_not_called()
        spawn.assert_not_called()
        wait.assert_not_called()

        shipped, _, spawn_mock, wait_mock = self._run_ship()
        self.assertEqual(shipped.returncode, 0, shipped.stdout + shipped.stderr)
        self.assertIn("可以发布", shipped.stdout)
        self.assertNotIn("试派通过", shipped.stdout)
        self.assertEqual(
            shipped.stdout.strip().splitlines()[-1],
            "已开 PR（未试派）：https://github.com/org/repo/pull/9",
        )
        spawn_mock.assert_not_called()
        wait_mock.assert_not_called()

    def test_ship_failure_stops_before_smoke(self):
        self._record()
        smoke = self.temp_dir / "project"
        smoke.mkdir()
        result, ship_mock, spawn_mock, wait_mock = self._run_ship(
            "--smoke-cwd", str(smoke), ship=(1, "Refusal: git push failed: denied")
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("开 PR 失败", result.stdout)
        self.assertIn("git push failed: denied", result.stdout)
        ship_mock.assert_called_once()
        spawn_mock.assert_not_called()
        wait_mock.assert_not_called()
        self.assertNotIn("已开 PR 并试派通过", result.stdout)

    def test_smoke_spawn_or_wait_failure_exits_one_and_names_run(self):
        self._record()
        smoke = self.temp_dir / "project"
        smoke.mkdir()
        for spawn_rc, wait_rc, expected in ((1, 0, "试派失败"), (0, 2, "等待超时")):
            with self.subTest(spawn_rc=spawn_rc):
                run_ids = []

                def spawn(run_id, brief, smoke_cwd, runs_dir, script):
                    run_ids.append(run_id)
                    if spawn_rc == 0:
                        self._smoke_result(run_id)
                    return spawn_rc

                result, _, _, wait_mock = self._run_ship(
                    "--smoke-cwd", str(smoke), spawn=spawn, wait=wait_rc
                )
                self.assertEqual(result.returncode, 1)
                self.assertIn(expected, result.stdout)
                self.assertIn(run_ids[0], result.stdout)
                if spawn_rc:
                    self.assertIn("第 1 个", result.stdout)
                    wait_mock.assert_not_called()
                else:
                    wait_mock.assert_called_once()

    def test_smoke_cwd_without_ship_is_argument_error(self):
        smoke = self.temp_dir / "project"
        smoke.mkdir()
        with mock.patch("agy_task.commands.finish_cmd._ship_pr") as ship:
            result = self._finish("--smoke-cwd", str(smoke))
        self.assertEqual(result.returncode, 2)
        self.assertIn("--smoke-cwd requires --ship", result.stderr)
        ship.assert_not_called()

    def _lineup_runs(self, prefix: str = "seat") -> list[str]:
        from agy_task.agent_config import load_agent_config

        lineup = load_agent_config()["legacy_review_policy"]["risk_tiers"]["high"]
        return [
            self._review(f"{prefix}-{index}", "PASS", self.sha, target, index)
            for index, target in enumerate(lineup)
        ]


if __name__ == "__main__":
    unittest.main()
