"""Public spawn/stop boundaries with isolated files and fake system dependencies."""

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from agy_task import build_parser, cmd_resume, cmd_spawn
from agy_task.detach import reserve_run, run_claim_path
from agy_task.ship_checks import check_reviews
from agy_task.stop import stop_worker


class SpawnLifecycleTest(unittest.TestCase):
    def setUp(self) -> None:
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.root = Path(holder.name)
        self.runs = self.root / "runs"

    def test_no_account_check_help_names_its_backend_scope(self) -> None:
        with contextlib.redirect_stdout(io.StringIO()) as output, self.assertRaises(SystemExit):
            build_parser().parse_args(["spawn", "--help"])
        help_text = " ".join(output.getvalue().split())
        self.assertIn("Skip agy/aswap account checks and agy failover", help_text)
        self.assertIn("codex quota failover is unchanged", help_text)

    def test_spawn_delivers_created_temp_directory(self) -> None:
        for agent in ("agy", "codex", "commandcode"):
            for index, line in enumerate(("", "Temp dir: /tmp/<run-id>/", "Temp dir: %TEMP%/<run-id>/")):
                with self.subTest(agent=agent, line=line):
                    run_id = f"{agent}-{index}"
                    brief = self.root / "brief.md"
                    brief.write_text("task\n" + line, encoding="utf-8")
                    args = build_parser().parse_args([
                        "spawn", "--id", run_id, "--brief", str(brief),
                        "--cwd", str(self.root), "--runs-dir", str(self.runs),
                        "--why", "test", "--group", "investigation", "--agent", agent,
                        "--no-brief-check", "--no-account-check", "--foreground",
                    ])
                    folder = self.root / "temp" / "compass" / "_unlinked" / run_id

                    def worker(**kwargs) -> int:
                        self.assertIn(f"Temp dir: {folder.as_posix()}/", kwargs["prompt"])
                        self.assertNotIn("<run-id>", kwargs["prompt"])
                        self.assertTrue(folder.is_dir())
                        data = json.loads((self.runs / run_id / "run.json").read_text())
                        self.assertEqual(data["spawn_token"], run_claim_path(self.runs, run_id).read_text())
                        return 0

                    with (
                        patch("agy_task.spawn_checks.platform_ops.temp_dir", return_value=self.root / "temp"),
                        patch("agy_task.spawn.run_headless_agy", side_effect=worker),
                        patch("agy_task.concurrency.check_spawn_concurrency", return_value=(True, None)),
                        self.assertRaises(SystemExit) as result,
                    ):
                        cmd_spawn(args)
                    self.assertEqual(result.exception.code, 0)
                    self.assertFalse(run_claim_path(self.runs, run_id).exists())

    def test_temp_creation_failure_releases_claim_without_starting_worker(self) -> None:
        brief = self.root / "brief.md"
        brief.write_text("task", encoding="utf-8")
        blocked = self.root / "file"
        blocked.touch()
        args = build_parser().parse_args([
            "spawn", "--id", "bad-temp", "--brief", str(brief), "--cwd", str(self.root),
            "--runs-dir", str(self.runs), "--why", "test", "--group", "investigation",
            "--no-brief-check", "--no-account-check", "--foreground",
        ])
        with (
            patch("agy_task.spawn_checks.platform_ops.temp_dir", return_value=blocked),
            patch("agy_task.spawn.run_headless_agy") as worker,
            patch("agy_task.concurrency.check_spawn_concurrency", return_value=(True, None)),
            contextlib.redirect_stderr(io.StringIO()) as error,
            self.assertRaises(SystemExit) as result,
        ):
            cmd_spawn(args)
        self.assertEqual(result.exception.code, 2)
        self.assertIn("Cannot create worker temp directory", error.getvalue())
        self.assertFalse(run_claim_path(self.runs, "bad-temp").exists())
        worker.assert_not_called()

    def _synthetic_env(self):
        from model_config_fixtures import build_model_config

        config = self.root / "agents.json"
        config.write_text(json.dumps(build_model_config(), ensure_ascii=False), encoding="utf-8")
        return patch.dict("os.environ", {"AGY_TASK_AGENTS_CONFIG": str(config)})

    def _spawn_with(self, *extra, run_id="life"):
        brief = self.root / "brief.md"
        brief.write_text("## Goal\nLife\n## Why\nTest\n## Current state\nReady\n"
                         "## Completion criteria\n- done\n## Validation\nbreadth: smallest\n",
                         encoding="utf-8")
        argv = ["spawn", "--id", run_id, "--brief", str(brief), "--cwd", str(self.root),
                "--runs-dir", str(self.runs), "--why", "life", "--no-account-check", "--no-brief-check", *extra, "--foreground"]
        return build_parser().parse_args(argv)

    def test_default_spawn_uses_worker_even_when_worker_target_writes_docs(self) -> None:
        with self._synthetic_env(), \
                patch("agy_task.spawn.run_headless_agy", return_value=0), \
                patch("agy_task.concurrency.check_spawn_concurrency", return_value=(True, None)), \
                self.assertRaises(SystemExit) as result:
            cmd_spawn(self._spawn_with("--ticket", "owner/repo#1", "--title", "Life"))
        self.assertEqual(result.exception.code, 0)
        data = json.loads((self.runs / "life" / "run.json").read_text())
        self.assertEqual((data["agent"], data["model"], data["task_role"]),
                         ("codex", "model-a", "worker"))

    def test_overlapping_writers_in_same_resolved_directory_are_refused(self) -> None:
        def first_worker(**kwargs):
            args = self._spawn_with("--ticket", "owner/repo#1", "--title", "Second", run_id="second")
            args.cwd = str(self.root / "runs" / "..")
            with contextlib.redirect_stderr(io.StringIO()) as error, self.assertRaises(SystemExit) as result:
                cmd_spawn(args)
            self.assertEqual(result.exception.code, 2)
            self.assertIn("Run 'first'", error.getvalue())
            self.assertIn("another working directory or wait", error.getvalue())
            self.assertFalse((self.runs / "second" / "run.json").exists())
            return 0

        with self._synthetic_env(), \
                patch("agy_task.spawn.run_headless_agy", side_effect=first_worker) as worker, \
                patch("agy_task.concurrency.check_spawn_concurrency", return_value=(True, None)), \
                self.assertRaises(SystemExit) as result:
            cmd_spawn(self._spawn_with("--ticket", "owner/repo#1", "--title", "First", run_id="first"))
        self.assertEqual(result.exception.code, 0)
        worker.assert_called_once()

    def test_read_only_pr_writer_and_finished_runs_do_not_conflict(self) -> None:
        writer = {"task_role": "worker", "latest_status": "RUNNING", "cwd": str(self.root)}
        reviewer = ("--group", "investigation")
        pr_writer = ("--task-role", "pr_writer", "--agent", "agy", "--model", "model-c")
        cases = (
            (writer, reviewer),
            (writer, pr_writer),
            ({**writer, "group": "review"}, ()),
            ({**writer, "group": "roundtable"}, ()),
            ({**writer, "group": "investigation"}, ()),
            ({**writer, "task_role": "pr_writer"}, ()),
            ({**writer, "cwd": str(self.root / "other")}, ()),
            (None, ()),  # unreadable run record
        )
        existing = self.runs / "existing" / "run.json"
        existing.parent.mkdir(parents=True)
        for index, (metadata, extra) in enumerate(cases):
            with self.subTest(metadata=metadata, extra=extra):
                existing.write_text(json.dumps(metadata) if metadata else "{broken", encoding="utf-8")
                with self._synthetic_env(), \
                        patch("agy_task.spawn.run_headless_agy", return_value=0) as worker, \
                        patch("agy_task.concurrency.check_spawn_concurrency", return_value=(True, None)), \
                        patch("agy_task.repair_diff.capture_dirty_paths", return_value=["other.py"] if extra else []), \
                        self.assertRaises(SystemExit) as result:
                    cmd_spawn(self._spawn_with("--ticket", "owner/repo#1", "--title", "Life", *extra,
                                               run_id=f"allowed-{index}"))
                self.assertEqual(result.exception.code, 0)
                worker.assert_called_once()
                (self.runs / f"allowed-{index}" / "result.json").write_text('{"status":"SUCCESS"}', encoding="utf-8")

    def test_opencode_pr_writer_conflicts_with_running_writer_in_same_directory(self) -> None:
        pr_writer = ("--task-role", "pr_writer", "--agent", "opencode", "--model", "model-b")
        existing = self.runs / "existing" / "run.json"
        existing.parent.mkdir(parents=True)
        existing.write_text(json.dumps({
            "task_role": "worker", "latest_status": "RUNNING", "cwd": str(self.root),
        }), encoding="utf-8")
        with self._synthetic_env(), \
                patch("agy_task.spawn.run_headless_agy") as blocked_worker, \
                patch("agy_task.concurrency.check_spawn_concurrency", return_value=(True, None)), \
                contextlib.redirect_stderr(io.StringIO()) as error, \
                self.assertRaises(SystemExit) as blocked:
            cmd_spawn(self._spawn_with("--ticket", "owner/repo#1", "--title", "Life", *pr_writer,
                                       run_id="blocked-pr"))
        self.assertEqual(blocked.exception.code, 2)
        self.assertIn("Run 'existing'", error.getvalue())
        blocked_worker.assert_not_called()
        self.assertFalse((self.runs / "blocked-pr" / "run.json").exists())

        existing.write_text(json.dumps({
            "task_role": "worker", "latest_status": "RUNNING", "cwd": str(self.root / "other"),
        }), encoding="utf-8")
        with self._synthetic_env(), \
                patch("agy_task.spawn.run_headless_agy", return_value=0) as allowed_worker, \
                patch("agy_task.concurrency.check_spawn_concurrency", return_value=(True, None)), \
                self.assertRaises(SystemExit) as allowed:
            cmd_spawn(self._spawn_with("--ticket", "owner/repo#1", "--title", "Life", *pr_writer,
                                       run_id="allowed-pr"))
        self.assertEqual(allowed.exception.code, 0)
        allowed_worker.assert_called_once()

    def test_writer_conflicts_with_running_opencode_pr_writer_in_same_directory(self) -> None:
        existing = self.runs / "existing" / "run.json"
        existing.parent.mkdir(parents=True)
        existing.write_text(json.dumps({
            "agent": "opencode", "task_role": "pr_writer", "latest_status": "RUNNING", "cwd": str(self.root),
        }), encoding="utf-8")
        with self._synthetic_env(), \
                patch("agy_task.spawn.run_headless_agy") as blocked_worker, \
                patch("agy_task.concurrency.check_spawn_concurrency", return_value=(True, None)), \
                contextlib.redirect_stderr(io.StringIO()) as error, \
                self.assertRaises(SystemExit) as blocked:
            cmd_spawn(self._spawn_with("--ticket", "owner/repo#1", "--title", "Life", run_id="blocked-writer"))
        self.assertEqual(blocked.exception.code, 2)
        self.assertIn("Run 'existing'", error.getvalue())
        blocked_worker.assert_not_called()
        self.assertFalse((self.runs / "blocked-writer" / "run.json").exists())

        existing.write_text(json.dumps({
            "agent": "opencode", "task_role": "pr_writer", "latest_status": "RUNNING", "cwd": str(self.root / "other"),
        }), encoding="utf-8")
        with self._synthetic_env(), \
                patch("agy_task.spawn.run_headless_agy", return_value=0) as allowed_worker, \
                patch("agy_task.concurrency.check_spawn_concurrency", return_value=(True, None)), \
                self.assertRaises(SystemExit) as allowed:
            cmd_spawn(self._spawn_with("--ticket", "owner/repo#1", "--title", "Life", run_id="allowed-writer"))
        self.assertEqual(allowed.exception.code, 0)
        allowed_worker.assert_called_once()

    def test_explicit_ambiguous_target_requires_task_role(self) -> None:
        with self._synthetic_env(), \
                patch("agy_task.spawn.run_headless_agy", return_value=0), \
                patch("agy_task.concurrency.check_spawn_concurrency", return_value=(True, None)), \
                self.assertRaises(SystemExit) as result:
            cmd_spawn(self._spawn_with("--ticket", "owner/repo#1", "--title", "Life", "--agent", "opencode", "--model", "model-b"))
        self.assertEqual(result.exception.code, 2)
        self.assertFalse((self.runs / "life" / "run.json").exists())

    def test_docs_purpose_stays_on_the_docs_chain(self) -> None:
        with self._synthetic_env(), \
                patch("agy_task.spawn.run_headless_agy", return_value=0), \
                patch("agy_task.concurrency.check_spawn_concurrency", return_value=(True, None)), \
                self.assertRaises(SystemExit) as result:
            cmd_spawn(self._spawn_with("--group", "docs", "--ticket", "owner/repo#1", "--title", "Docs", "--agent", "opencode", "--model", "model-b"))
        self.assertEqual(result.exception.code, 0)
        data = json.loads((self.runs / "life" / "run.json").read_text())
        self.assertEqual(data["task_role"], "pr_writer")

    def test_explicit_architecture_reviewer_requires_strong_model(self) -> None:
        with self._synthetic_env(), \
                patch("agy_task.spawn.run_headless_agy") as worker, \
                contextlib.redirect_stderr(io.StringIO()) as error, \
                self.assertRaises(SystemExit) as result:
            cmd_spawn(self._spawn_with("--task-role", "architecture_reviewer",
                "--agent", "opencode", "--model", "model-b",
                "--ticket", "owner/repo#1", "--title", "Architecture"))
        self.assertEqual(result.exception.code, 2)
        self.assertIn("review_class strong", error.getvalue())
        worker.assert_not_called()
        self.assertFalse((self.runs / "life" / "run.json").exists())

    def test_review_seats_without_activity_id_share_one_activity(self) -> None:
        with self._synthetic_env(), \
                patch("agy_task.spawn.run_headless_agy", return_value=0), \
                patch("agy_task.concurrency.check_spawn_concurrency", return_value=(True, None)), \
                self.assertRaises(SystemExit) as first:
            cmd_spawn(self._spawn_with(
                "--group", "review", "--ticket", "owner/repo#1", "--title", "审查",
                "--review", "1/2", "--review-risk", "low", "--agent", "codex", "--model", "model-a",
                run_id="review-one",
            ))
        self.assertEqual(first.exception.code, 0)
        with self._synthetic_env(), \
                patch("agy_task.spawn.run_headless_agy", return_value=0), \
                patch("agy_task.concurrency.check_spawn_concurrency", return_value=(True, None)), \
                self.assertRaises(SystemExit) as second:
            cmd_spawn(self._spawn_with(
                "--group", "review", "--ticket", "owner/repo#1", "--title", "审查",
                "--review", "2/2", "--review-risk", "low", "--agent", "codex", "--model", "model-b",
                run_id="review-two",
            ))
        self.assertEqual(second.exception.code, 0)
        one = json.loads((self.runs / "review-one" / "run.json").read_text())
        two = json.loads((self.runs / "review-two" / "run.json").read_text())
        self.assertEqual(one["review_activity_id"], two["review_activity_id"])
        self.assertEqual(one["review_config_fingerprint"], two["review_config_fingerprint"])

    def _git(self, repo: Path, *args: str) -> str:
        res = subprocess.run(
            ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True,
        )
        return res.stdout.strip()

    def _review_risk_repo(self, risky: bool = True) -> tuple[Path, str]:
        repo = self.root / "risk-repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        self._git(repo, "config", "user.name", "tester")
        self._git(repo, "config", "user.email", "tester")
        (repo / "pyproject.toml").write_text(
            '[tool.coding-compass]\nhigh_risk_paths = ["db/migrations/"]\n'
            "issue_workflow_enabled = true\n",
            encoding="utf-8",
        )
        home = self.root / "home"
        config = home / ".config" / "compass" / "local.json"
        config.parent.mkdir(parents=True)
        config.write_text(json.dumps({
            "schema_version": 1,
            "board": {
                "directory": str(self.root / "board"),
                "ticket_repositories": {"#": "owner/repo"},
            },
        }), encoding="utf-8")
        self._git(repo, "add", "-A")
        self._git(repo, "commit", "-q", "-m", "base")
        self._git(repo, "checkout", "-q", "-B", "main")
        baseline = self._git(repo, "rev-parse", "HEAD")
        self._git(repo, "checkout", "-q", "-B", "feature")
        path, text = ("db/migrations/001.sql", "select 1;\n") if risky else ("docs/a.md", "# A\n")
        target = repo / path
        target.parent.mkdir(parents=True)
        target.write_text(text, encoding="utf-8")
        self._git(repo, "add", "-A")
        self._git(repo, "commit", "-q", "-m", "change")
        return repo, baseline

    def _review_risk_args(self, repo: Path, baseline: str | None, risk: str, run_id: str):
        brief = self.root / f"{run_id}.md"
        current = f"Baseline: {baseline}\n" if baseline else ""
        brief.write_text(
            "## Goal\nRisk\n## Why\nTest\n## Current state\n" + current
            + "## Completion criteria\n- done\n## Validation\nbreadth: smallest\n",
            encoding="utf-8",
        )
        return build_parser().parse_args([
            "spawn", "--id", run_id, "--brief", str(brief), "--cwd", str(repo),
            "--runs-dir", str(self.runs), "--why", "risk", "--no-account-check",
            "--no-brief-check", "--group", "review", "--ticket", "owner/repo#1",
            "--title", "审查", "--review", "1/2", "--review-risk", risk,
            "--agent", "codex", "--model", "model-a", "--foreground",
        ])

    def test_first_review_seat_refuses_risk_below_declared_high_risk_path(self) -> None:
        repo, baseline = self._review_risk_repo()
        home = self.root / "home"
        row_file = self.root / "board" / "data" / "rows" / "t1.json"
        with patch.dict(os.environ, {"HOME": str(home), "USERPROFILE": str(home)}):
            from agy_task.board_bridge import update_row
            update_row(
                [{"repo": "owner/repo", "number": 1}],
                {"status": "进行中", "stage": "写代码", "result": "ERROR"},
                cwd=repo,
            )
            before = row_file.read_text(encoding="utf-8")
            with self._synthetic_env(), \
                    patch("agy_task.spawn.run_headless_agy", return_value=0) as worker, \
                    patch("agy_task.concurrency.check_spawn_concurrency", return_value=(True, None)), \
                    contextlib.redirect_stderr(io.StringIO()) as error, \
                    self.assertRaises(SystemExit) as result:
                cmd_spawn(self._review_risk_args(repo, baseline, "low", "risk-low"))
            self.assertEqual(result.exception.code, 2)
            self.assertIn("effective risk high", error.getvalue())
            self.assertIn("db/migrations/001.sql", error.getvalue())
            worker.assert_not_called()
            self.assertFalse((self.runs / "risk-low" / "run.json").exists())
            self.assertEqual(row_file.read_text(encoding="utf-8"), before)

            with self._synthetic_env(), \
                    patch("agy_task.spawn.run_headless_agy", return_value=0), \
                    patch("agy_task.concurrency.check_spawn_concurrency", return_value=(True, None)), \
                    self.assertRaises(SystemExit) as result:
                cmd_spawn(self._review_risk_args(repo, baseline, "high", "risk-high"))
            self.assertEqual(result.exception.code, 0)
            data = json.loads((self.runs / "risk-high" / "run.json").read_text())
            self.assertEqual(data["review_snapshot"]["risk"], "high")

    def test_batch_review_seat_skips_opening_risk_gate(self) -> None:
        repo, baseline = self._review_risk_repo()
        with self._synthetic_env(), \
                patch("agy_task.spawn.run_headless_agy", return_value=0), \
                patch("agy_task.concurrency.check_spawn_concurrency", return_value=(True, None)), \
                self.assertRaises(SystemExit) as result:
            cmd_spawn(self._review_risk_args(repo, baseline, "low", "batch-risk-low"))
        self.assertEqual(result.exception.code, 0)
        data = json.loads((self.runs / "batch-risk-low" / "run.json").read_text())
        self.assertEqual(data["review_snapshot"]["risk"], "low")

    def test_first_review_seat_falls_back_to_merge_base_without_baseline(self) -> None:
        repo, _baseline = self._review_risk_repo()
        with self._synthetic_env(), \
                patch("agy_task.spawn.run_headless_agy", return_value=0) as worker, \
                patch("agy_task.concurrency.check_spawn_concurrency", return_value=(True, None)), \
                contextlib.redirect_stderr(io.StringIO()) as error, \
                self.assertRaises(SystemExit) as result:
            cmd_spawn(self._review_risk_args(repo, None, "low", "risk-no-baseline"))
        self.assertEqual(result.exception.code, 2)
        self.assertIn("effective risk high", error.getvalue())
        self.assertIn("db/migrations/001.sql", error.getvalue())
        worker.assert_not_called()
        self.assertFalse((self.runs / "risk-no-baseline" / "run.json").exists())

    def test_first_review_seat_allows_high_risk_without_baseline(self) -> None:
        repo, _baseline = self._review_risk_repo()
        with self._synthetic_env(), \
                patch("agy_task.spawn.run_headless_agy", return_value=0), \
                patch("agy_task.concurrency.check_spawn_concurrency", return_value=(True, None)), \
                self.assertRaises(SystemExit) as result:
            cmd_spawn(self._review_risk_args(repo, None, "high", "risk-high-no-baseline"))
        self.assertEqual(result.exception.code, 0)
        data = json.loads((self.runs / "risk-high-no-baseline" / "run.json").read_text())
        self.assertEqual(data["review_snapshot"]["risk"], "high")

    def test_first_review_seat_allows_docs_only_without_baseline(self) -> None:
        repo, _baseline = self._review_risk_repo(risky=False)
        with self._synthetic_env(), \
                patch("agy_task.spawn.run_headless_agy", return_value=0), \
                patch("agy_task.concurrency.check_spawn_concurrency", return_value=(True, None)), \
                self.assertRaises(SystemExit) as result:
            cmd_spawn(self._review_risk_args(repo, None, "low", "risk-docs-no-baseline"))
        self.assertEqual(result.exception.code, 0)
        data = json.loads((self.runs / "risk-docs-no-baseline" / "run.json").read_text())
        self.assertEqual(data["review_snapshot"]["risk"], "low")

    def test_later_review_seat_without_chief_is_refused_before_dispatch(self) -> None:
        with self._synthetic_env(), \
                patch("agy_task.spawn.run_headless_agy", return_value=0) as worker, \
                patch("agy_task.concurrency.check_spawn_concurrency", return_value=(True, None)), \
                contextlib.redirect_stderr(io.StringIO()) as error, \
                self.assertRaises(SystemExit) as result:
            cmd_spawn(self._spawn_with(
                "--group", "review", "--ticket", "owner/repo#2", "--title", "审查",
                "--review", "2/2", "--review-risk", "low", "--agent", "codex", "--model", "model-a",
                run_id="review-later",
            ))
        self.assertEqual(result.exception.code, 2)
        self.assertIn("no review activity", error.getvalue())
        worker.assert_not_called()
        self.assertFalse((self.runs / "review-later" / "run.json").exists())

    def _real_env(self):
        return patch.dict(
            "os.environ",
            {"AGY_TASK_AGENTS_CONFIG": "", "AGY_TASK_RUN_ID": "", "CODING_COMPASS_TEST": "1"},
        )

    def _write_config(self, cfg) -> Path:
        path = self.root / "agents.json"
        path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
        return path

    def test_manual_explicit_targets_infer_configured_role(self) -> None:
        cases = (
            ("man-worker", ("--agent", "opencode", "--model", "relay/deepseek-v4.1-flash-1214"), "worker"),
            ("man-doc", ("--agent", "agy"), "pr_writer"),
            ("man-card", ("--agent", "codex", "--model", "gpt-6.2-sol"), "card_writer"),
            ("smoke-card", ("--agent", "codex", "--model", "gpt-6.1-sol", "--group", "smoke"), "smoke"),
            ("smoke-agy", ("--agent", "agy", "--model", "gemini-3.8-flash-medium", "--group", "smoke"), "smoke"),
            ("smoke-pi", ("--agent", "pi", "--model", "claude-relay/claude-sonnet-5-5", "--group", "smoke"), "smoke"),
        )
        for run_id, target_args, expected in cases:
            with self.subTest(run_id=run_id), self._real_env(), \
                    patch("agy_task.spawn.run_headless_agy", return_value=0), \
                    patch("agy_task.concurrency.check_spawn_concurrency", return_value=(True, None)), \
                    self.assertRaises(SystemExit) as result:
                cmd_spawn(self._spawn_with(
                    *target_args, "--ticket", "owner/repo#1", "--title", "Manual", run_id=run_id,
                ))
            self.assertEqual(result.exception.code, 0)
            data = json.loads((self.runs / run_id / "run.json").read_text())
            self.assertEqual(data["task_role"], expected)
            (self.runs / run_id / "result.json").write_text('{"status":"SUCCESS"}', encoding="utf-8")

    def test_worker_role_inference_follows_config_after_target_change(self) -> None:
        from model_config_fixtures import build_model_config

        cfg = build_model_config()
        cfg["roles"]["worker"] = "opencode/model-b"
        with patch.dict("os.environ", {"AGY_TASK_AGENTS_CONFIG": str(self._write_config(cfg))}), \
                patch("agy_task.spawn.run_headless_agy", return_value=0), \
                patch("agy_task.concurrency.check_spawn_concurrency", return_value=(True, None)), \
                self.assertRaises(SystemExit) as result:
            cmd_spawn(self._spawn_with(
                "--agent", "opencode", "--model", "model-b",
                "--ticket", "owner/repo#1", "--title", "Manual",
            ))
        self.assertEqual(result.exception.code, 0)
        data = json.loads((self.runs / "life" / "run.json").read_text())
        self.assertEqual(data["task_role"], "worker")

    def test_legacy_doc_run_resumes_via_role_inference(self) -> None:
        run_dir = self.runs / "legacy-doc"
        (run_dir / "turns" / "001").mkdir(parents=True)
        run_json = run_dir / "run.json"
        run_json.write_text(json.dumps({
            "run_id": "legacy-doc", "agent": "agy", "model": "gemini-4-hydrogen-high",
            "backend": "agy", "group": None, "latest_status": "SUCCESS",
            "conversation_id": "cid-legacy", "cwd": str(self.root),
            "ticket_links": [{"repo": "owner/repo", "number": 1}],
        }), encoding="utf-8")
        result = {"status": "SUCCESS", "conversation_id": "cid-legacy"}
        (run_dir / "result.json").write_text(json.dumps(result), encoding="utf-8")
        (run_dir / "turns" / "001" / "result.json").write_text(json.dumps(result), encoding="utf-8")
        self._write_other_workspace_writer()
        brief = self.root / "brief.md"
        brief.write_text("## Goal\nRe-doc\n## Why\nT\n## Current state\nR\n"
                         "## Completion criteria\n- x\n## Validation\nx\n", encoding="utf-8")
        args = build_parser().parse_args([
            "resume", "--id", "legacy-doc", "--brief", str(brief), "--cwd", str(self.root),
            "--runs-dir", str(self.runs), "--why", "re-doc", "--no-account-check",
            "--foreground",
        ])
        with self._real_env(), patch("agy_task.spawn.run_headless_agy", return_value=0) as runner, \
                self.assertRaises(SystemExit) as result:
            cmd_resume(args)
        self.assertEqual(result.exception.code, 0)
        runner.assert_called_once()

    def test_legacy_review_run_resumes_without_activity_or_role_check(self) -> None:
        run_dir = self.runs / "legacy-review"
        (run_dir / "turns" / "001").mkdir(parents=True)
        run_json = run_dir / "run.json"
        run_json.write_text(json.dumps({
            "run_id": "legacy-review", "agent": "codex", "backend": "codex",
            "model": "gpt-6.2-sol", "group": "review", "latest_status": "SUCCESS",
            "conversation_id": "thread-legacy-review", "cwd": str(self.root),
            "ticket_links": [{"repo": "owner/repo", "number": 1}],
        }), encoding="utf-8")
        result = {"status": "SUCCESS", "conversation_id": "thread-legacy-review"}
        (run_dir / "result.json").write_text(json.dumps(result), encoding="utf-8")
        (run_dir / "turns" / "001" / "result.json").write_text(json.dumps(result), encoding="utf-8")
        self._write_other_workspace_writer()
        brief = self.root / "brief.md"
        brief.write_text("## Goal\nRe-review\n## Why\n续审：上一轮的结论不算数\n"
                         "## Current state\nR\n## Completion criteria\n- x\n"
                         "## Validation\nx\n", encoding="utf-8")
        args = build_parser().parse_args([
            "resume", "--id", "legacy-review", "--brief", str(brief), "--cwd", str(self.root),
            "--runs-dir", str(self.runs), "--why", "re-review", "--no-account-check",
            "--foreground",
        ])
        with self._real_env(), patch("agy_task.spawn.run_headless_agy", return_value=0) as runner, \
                self.assertRaises(SystemExit) as resumed:
            cmd_resume(args)
        self.assertEqual(resumed.exception.code, 0)
        runner.assert_called_once()
        self.assertEqual(runner.call_args.kwargs["task_role"], "reviewer")
        self.assertIn("## 审查附加要求", runner.call_args.kwargs["prompt"])
        self.assertFalse((self.runs / "_review_activities").exists())

    def test_new_run_resumes_with_saved_role_for_any_registered_model(self) -> None:
        run_dir = self.runs / "new-worker-run"
        (run_dir / "turns" / "001").mkdir(parents=True)
        run_json = run_dir / "run.json"
        run_json.write_text(json.dumps({
            "run_id": "new-worker-run", "agent": "agy", "backend": "agy",
            "model": "model-a", "group": None, "task_role": "worker",
            "latest_status": "SUCCESS", "conversation_id": "cid-new-worker",
            "cwd": str(self.root),
        }), encoding="utf-8")
        result = {"status": "SUCCESS", "conversation_id": "cid-new-worker"}
        (run_dir / "result.json").write_text(json.dumps(result), encoding="utf-8")
        (run_dir / "turns" / "001" / "result.json").write_text(json.dumps(result), encoding="utf-8")
        brief = self.root / "brief.md"
        brief.write_text("## Goal\nContinue\n## Why\nT\n## Current state\nR\n"
                         "## Completion criteria\n- x\n## Validation\nx\n", encoding="utf-8")
        args = build_parser().parse_args([
            "resume", "--id", "new-worker-run", "--brief", str(brief), "--cwd", str(self.root),
            "--runs-dir", str(self.runs), "--why", "continue", "--no-account-check",
            "--foreground",
        ])
        error = io.StringIO()
        with self._synthetic_env(), patch("agy_task.spawn.run_headless_agy", return_value=0) as runner, \
                contextlib.redirect_stderr(error), self.assertRaises(SystemExit) as resumed:
            cmd_resume(args)
        self.assertEqual(resumed.exception.code, 0)
        runner.assert_called_once()
        self.assertEqual(runner.call_args.kwargs["task_role"], "worker")

    def _write_other_workspace_writer(self) -> Path:
        other = self.runs / "other-writer"
        other.mkdir()
        (other / "run.json").write_text(json.dumps({
            "latest_status": "RUNNING", "task_role": "worker", "cwd": str(self.root),
        }), encoding="utf-8")
        return other

    def test_resume_workspace_conflict_skips_own_id_and_finished_writers(self) -> None:
        resume_dir = self.runs / "resume-me"
        resume_dir.mkdir(parents=True)
        saved = {
            "agent": "codex", "model": "model-a", "task_role": "worker",
            "latest_status": "RUNNING", "conversation_id": "thread-resume", "cwd": str(self.root),
        }
        run_json = resume_dir / "run.json"
        run_json.write_text(json.dumps(saved), encoding="utf-8")
        other = self._write_other_workspace_writer()
        args = build_parser().parse_args([
            "resume", "--id", "resume-me", "--brief", "continue work", "--why", "test",
            "--runs-dir", str(self.runs), "--no-account-check", "--no-guard",
            "--foreground",
        ])

        with self._synthetic_env(), patch("agy_task.spawn.run_headless_agy", return_value=0) as runner:
            before = run_json.read_bytes()
            with contextlib.redirect_stderr(io.StringIO()) as error, self.assertRaises(SystemExit) as refused:
                cmd_resume(args)
            self.assertEqual(refused.exception.code, 2)
            self.assertIn("Run 'other-writer'", error.getvalue())
            self.assertEqual(run_json.read_bytes(), before)
            runner.assert_not_called()

            (other / "result.json").write_text('{"status":"SUCCESS"}', encoding="utf-8")
            with self.assertRaises(SystemExit) as resumed:
                cmd_resume(args)
            self.assertEqual(resumed.exception.code, 0)
            runner.assert_called_once()

        def start_other_before_publication(cwd):
            (other / "result.json").unlink()
            return None, None, None

        with self._synthetic_env(), \
                patch("agy_task.runner.get_git_info", side_effect=start_other_before_publication), \
                contextlib.redirect_stderr(io.StringIO()) as error, self.assertRaises(SystemExit) as raced:
            cmd_resume(args)
        self.assertEqual(raced.exception.code, 2)
        self.assertIn("Run 'other-writer'", error.getvalue())
        self.assertEqual(run_json.read_bytes(), before)
        self.assertFalse((resume_dir / "turns" / "002").exists())

    def test_spawn_releases_workspace_file_lock_before_ticket_creation(self) -> None:
        import platform_ops

        def create_ticket(*args, **kwargs):
            [lock_path] = (self.runs / "_locks").glob("workspace-*.lock")
            with lock_path.open("a+b") as lock:
                self.assertTrue(platform_ops.lock_file(lock, blocking=False))
            raise RuntimeError("ticket creation failed")

        with self._synthetic_env(), \
                patch("agy_task.spawn.create_new_ticket_if_requested", side_effect=create_ticket), \
                patch("agy_task.spawn.run_headless_agy") as runner, \
                self.assertRaisesRegex(RuntimeError, "ticket creation failed"):
            cmd_spawn(self._spawn_with("--ticket", "owner/repo#1", "--title", "Life"))
        self.assertFalse((self.runs / "life" / "run.json").exists())
        runner.assert_not_called()

    def test_pre_review_group_skips_activity_and_formal_eligibility(self) -> None:
        with self._synthetic_env(), \
                patch("agy_task.spawn.run_headless_agy", return_value=0) as runner, \
                patch("agy_task.concurrency.check_spawn_concurrency", return_value=(True, None)), \
                self.assertRaises(SystemExit) as opencode_result:
            cmd_spawn(self._spawn_with(
                "--group", "review", "--ticket", "owner/repo#7", "--title", "预审",
                "--task-role", "pre_reviewer", "--agent", "opencode", "--model", "model-b",
                "--review-risk", "low", run_id="pre-opencode",
            ))
        self.assertEqual(opencode_result.exception.code, 0)
        runner.assert_called_once()
        self.assertFalse((self.runs / "_review_activities").exists())
        data = json.loads((self.runs / "pre-opencode" / "run.json").read_text())
        self.assertEqual(data["task_role"], "pre_reviewer")
        self.assertNotIn("review_snapshot", data)
        self.assertNotIn("review_sequence", data)

        with self._synthetic_env(), \
                patch("agy_task.spawn.run_headless_agy", return_value=0) as runner, \
                patch("agy_task.concurrency.check_spawn_concurrency", return_value=(True, None)), \
                self.assertRaises(SystemExit) as commandcode_result:
            cmd_spawn(self._spawn_with(
                "--group", "review", "--ticket", "owner/repo#7", "--title", "预审",
                "--task-role", "pre_reviewer", "--agent", "commandcode", "--model", "model-c",
                "--review-risk", "low", run_id="pre-commandcode",
            ))
        self.assertEqual(commandcode_result.exception.code, 0)
        runner.assert_called_once()
        self.assertFalse((self.runs / "_review_activities").exists())

        with self._synthetic_env(), \
                patch("agy_task.spawn.run_headless_agy", return_value=0), \
                patch("agy_task.concurrency.check_spawn_concurrency", return_value=(True, None)), \
                self.assertRaises(SystemExit) as plain_result:
            cmd_spawn(self._spawn_with(
                "--group", "review", "--ticket", "owner/repo#7", "--title", "预审",
                run_id="pre-plain",
            ))
        self.assertEqual(plain_result.exception.code, 2)
        self.assertFalse((self.runs / "pre-plain").exists())
        self.assertFalse((self.runs / "_review_activities").exists())

    def test_resume_review_run_reaches_check_reviews(self) -> None:
        head = "abc1234"

        def finish(run_id: str, turn: int, minute: int) -> None:
            turn_dir = self.runs / run_id / "turns" / f"{turn:03d}"
            turn_dir.mkdir(parents=True, exist_ok=True)
            result = {
                "status": "SUCCESS", "response": "VERDICT: PASS", "head_sha": head,
                "conversation_id": f"cid-{run_id}-{turn}",
                "started_at": f"2026-12-05T10:{minute:02d}:00+00:00",
                "ended_at": f"2026-12-05T10:{minute + 1:02d}:00+00:00",
            }
            (turn_dir / "result.json").write_text(json.dumps(result), encoding="utf-8")
            (self.runs / run_id / "result.json").write_text(json.dumps(result), encoding="utf-8")
            run_json = self.runs / run_id / "run.json"
            data = json.loads(run_json.read_text())
            data["conversation_id"] = f"cid-{run_id}-{turn}"
            data["latest_status"] = "SUCCESS"
            run_json.write_text(json.dumps(data), encoding="utf-8")

        for run_id, k, agent, model in (
            ("review-one", 1, "codex", "model-a"),
            ("review-two", 2, "opencode", "model-b"),
        ):
            with self._synthetic_env(), \
                    patch("agy_task.spawn.run_headless_agy", return_value=0), \
                    patch("agy_task.concurrency.check_spawn_concurrency", return_value=(True, None)), \
                    self.assertRaises(SystemExit) as result:
                cmd_spawn(self._spawn_with(
                    "--group", "review", "--ticket", "owner/repo#1", "--title", "审查",
                    "--review", f"{k}/2", "--review-risk", "low",
                    "--agent", agent, "--model", model, run_id=run_id,
                ))
            self.assertEqual(result.exception.code, 0)
            finish(run_id, 1, k)

        brief = self.root / "brief.md"
        brief.write_text("## Why\n续审：上一轮的结论不算数\n## Current state\ncontinue\n",
                         encoding="utf-8")
        resume_args = build_parser().parse_args([
            "resume", "--id", "review-one", "--brief", str(brief), "--cwd", str(self.root),
            "--runs-dir", str(self.runs), "--why", "re-review", "--no-account-check",
            "--foreground",
        ])
        with self._synthetic_env(), \
                patch("agy_task.spawn.run_headless_agy", return_value=0) as runner, \
                self.assertRaises(SystemExit) as resumed:
            cmd_resume(resume_args)
        self.assertEqual(resumed.exception.code, 0)
        runner.assert_called_once()
        finish("review-one", 2, 5)
        self.assertEqual(
            check_reviews(self.runs, ["review-one", "review-two"], risk="low", commit_sha=head),
            (True, ""),
        )

    def test_concurrency_refusal_hint_uses_actual_task_role(self) -> None:
        cases = (
            ("hint-card", ("--task-role", "card_writer", "--agent", "opencode", "--model", "relay/deepseek-v4.1-flash-1214"), "card_writer"),
            ("hint-pr", ("--task-role", "pr_writer", "--agent", "opencode", "--model", "relay/deepseek-v4.1-flash-1214"), "pr_writer"),
            ("hint-worker", ("--agent", "opencode", "--model", "relay/deepseek-v4.1-flash-1214"), "worker"),
        )
        for run_id, extra, expected in cases:
            with self.subTest(run_id=run_id), self._real_env(), \
                    patch("agy_task.concurrency.get_agent_limits", return_value={"max_parallel": 1}), \
                    patch("agy_task.concurrency.count_running_runs_by_agent", return_value=1), \
                    contextlib.redirect_stderr(io.StringIO()) as error, \
                    self.assertRaises(SystemExit) as result:
                cmd_spawn(self._spawn_with("--ticket", "owner/repo#1", "--title", "Hint", *extra, run_id=run_id))
            self.assertEqual(result.exception.code, 2)
            self.assertIn(f"--task-role {expected}", error.getvalue())

    def test_stop_removes_only_dead_hosts_matching_claim(self) -> None:
        for saved_token, claim_token, removed in (("mine", "mine", True), ("old", "new", False), (None, "legacy", False)):
            with self.subTest(saved_token=saved_token):
                run_id = str(saved_token)
                run_dir = self.runs / run_id
                turn = run_dir / "turns" / "001"
                turn.mkdir(parents=True)
                run_json = run_dir / "run.json"
                run_json.write_text(json.dumps({"host_pid": 123, "spawn_token": saved_token}))
                reserve_run(self.runs, run_id, claim_token)
                other = reserve_run(self.runs, run_id + "-other")
                with patch("agy_task.stop.is_pid_alive", return_value=False), contextlib.redirect_stdout(io.StringIO()):
                    self.assertTrue(stop_worker(run_id, self.runs))
                self.assertEqual(run_claim_path(self.runs, run_id).exists(), not removed)
                self.assertEqual(run_claim_path(self.runs, run_id + "-other").read_text(), other)
                self.assertEqual(json.loads(run_json.read_text())["latest_status"], "STOPPED")


if __name__ == "__main__":
    unittest.main()
