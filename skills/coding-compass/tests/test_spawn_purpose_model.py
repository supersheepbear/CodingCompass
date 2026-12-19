"""Unnamed dispatches pick the model registered for their purpose."""

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from agy_task import build_parser, cmd_spawn
from agy_task.spawn_checks import prepare_spawn

BRIEF = (
    "## Goal\nFix dispatch\n## Why\nAvoid wasted runs\n"
    "## Current state\nBaseline: 1e0e60d\n## Completion criteria\n- Done\n## Validation\nbreadth: smallest\n"
)


class PurposeModelResolutionTest(unittest.TestCase):
    """Unnamed dispatches pick the model registered for their purpose."""

    REPO_CONFIG = Path(__file__).resolve().parents[1] / "agents" / "agents.json"

    def setUp(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.cwd = Path(holder.name)
        self.home = self.cwd / "home"
        config_dir = self.home / ".config" / "compass"
        config_dir.mkdir(parents=True)
        (config_dir / "local.json").write_text(
            json.dumps({
                "schema_version": 1,
                "roles": {
                    "worker": "zcode/ds-flash-eco",
                    "investigation": "opencode/relay/deepseek-v4.1-flash-eco",
                },
            }),
            encoding="utf-8",
        )
        self._run_id = os.environ.pop("AGY_TASK_RUN_ID", None)
        self.addCleanup(self._restore_run_id)
        env = patch.dict(os.environ, {
            "HOME": str(self.home),
            "AGY_TASK_AGENTS_CONFIG": str(self.REPO_CONFIG),
        }, clear=False)
        env.start()
        self.addCleanup(env.stop)

    def _restore_run_id(self):
        if self._run_id is not None:
            os.environ["AGY_TASK_RUN_ID"] = self._run_id

    def _prepare(self, *, group=None, task_role=None, agent=None, model=None):
        path = self.cwd / "brief.md"
        path.write_text(BRIEF, encoding="utf-8")
        argv = [
            "spawn", "--id", "purpose", "--brief", str(path),
            "--cwd", str(self.cwd), "--why", "purpose routing",
        ]
        args = build_parser().parse_args(argv)
        args.runs_dir = str(self.cwd / "runs")
        args.group, args.task_role = group, task_role
        args.agent, args.model = agent, model
        return prepare_spawn(args)

    def _prepare_review(self, *, review, risk=None, ticket="owner/repo#567",
                        agent=None, model=None, replaces=None):
        path = self.cwd / "brief.md"
        path.write_text(BRIEF + "## Approved decisions\nnone\n", encoding="utf-8")
        argv = [
            "spawn", "--id", "purpose", "--brief", str(path),
            "--cwd", str(self.cwd), "--why", "review seat routing",
            "--group", "review", "--ticket", ticket, "--review", review,
        ]
        if risk:
            argv += ["--review-risk", risk]
        args = build_parser().parse_args(argv)
        args.runs_dir = str(self.cwd / "runs")
        args.agent, args.model = agent, model
        args.replaces_seat = replaces
        return prepare_spawn(args)

    def _spawn_review(self, run_id, *, review, risk=None, ticket="owner/repo#567",
                      agent=None, model=None, replaces=None, expect_code=0):
        path = self.cwd / "brief.md"
        path.write_text(BRIEF + "## Approved decisions\nnone\n", encoding="utf-8")
        argv = [
            "spawn", "--id", run_id, "--brief", str(path), "--cwd", str(self.cwd),
            "--runs-dir", str(self.cwd / "runs"), "--why", "review seat routing",
            "--group", "review", "--ticket", ticket, "--title", "审查",
            "--review", review, "--no-account-check", "--no-brief-check", "--foreground",
        ]
        if risk:
            argv += ["--review-risk", risk]
        if agent:
            argv += ["--agent", agent]
        if model:
            argv += ["--model", model]
        if replaces:
            argv += ["--replaces-seat", replaces]
        args = build_parser().parse_args(argv)
        captured = {}
        error = io.StringIO()

        def worker(**kwargs):
            captured.update(kwargs)
            return 0

        with (
            patch("agy_task.spawn.run_headless_agy", side_effect=worker),
            patch("agy_task.concurrency.check_spawn_concurrency", return_value=(True, None)),
            contextlib.redirect_stderr(error),
            self.assertRaises(SystemExit) as stopped,
        ):
            cmd_spawn(args)
        self.assertEqual(stopped.exception.code, expect_code)
        if expect_code != 0:
            return stopped.exception.code, error.getvalue()
        data = json.loads((self.cwd / "runs" / run_id / "run.json").read_text(encoding="utf-8"))
        return data, captured

    def test_review_seat_without_model_follows_lineup_position(self):
        medium = json.loads(self.REPO_CONFIG.read_text(encoding="utf-8"))["roles"]["round1_reviewers_medium"]
        first, first_kw = self._spawn_review("seat-one", review="1/3", risk="medium")
        self.assertEqual(f"{first['agent']}/{first['model']}", medium[0])
        self.assertEqual(first_kw["model"], medium[0].split("/", 1)[1])
        second, second_kw = self._spawn_review("seat-two", review="2/3")
        self.assertEqual(f"{second['agent']}/{second['model']}", medium[1])
        self.assertEqual(second_kw["model"], medium[1].split("/", 1)[1])

    def test_review_seat_without_model_uses_third_lineup_position(self):
        medium = json.loads(self.REPO_CONFIG.read_text(encoding="utf-8"))["roles"]["round1_reviewers_medium"]
        self._spawn_review("seat-first-three", review="1/3", risk="medium")
        third, third_kw = self._spawn_review("seat-third", review="3/3")
        self.assertEqual(f"{third['agent']}/{third['model']}", medium[2])
        self.assertEqual(third_kw["model"], medium[2].split("/", 1)[1])

    def test_unmodelled_review_count_must_match_lineup(self):
        code, error = self._spawn_review(
            "seat-too-many", review="1/5", risk="medium", expect_code=2
        )
        self.assertEqual(code, 2)
        self.assertIn("名单 3 席", error)
        self.assertIn("--review 1/5", error)
        self.assertFalse((self.cwd / "runs" / "_review_activities").exists())
        self.assertEqual(list((self.cwd / "runs" / "_review_activities").glob("*.json")), [])
        self.assertFalse((self.cwd / "runs" / "seat-too-many").exists())

    def test_review_seat_without_model_prefers_opened_snapshot(self):
        medium = json.loads(self.REPO_CONFIG.read_text(encoding="utf-8"))["roles"]["round1_reviewers_medium"]
        self._spawn_review("seat-snapshot", review="1/3", risk="medium")
        local_path = self.home / ".config" / "compass" / "local.json"
        local = json.loads(local_path.read_text(encoding="utf-8"))
        local["roles"]["round1_reviewers_medium"] = [medium[2], medium[1], medium[0]]
        local_path.write_text(json.dumps(local), encoding="utf-8")
        prepared = self._prepare_review(review="3/3")
        self.assertEqual(
            (prepared.agent, prepared.model), tuple(medium[2].split("/", 1))
        )

    def test_explicit_review_model_ignores_seat_lineup(self):
        data, captured = self._spawn_review(
            "seat-explicit-four", review="1/3", risk="medium",
            agent="codex", model="gpt-6.1-sol",
        )
        self.assertEqual(f"{data['agent']}/{data['model']}", "codex/gpt-6.1-sol")
        self.assertEqual(captured["model"], "gpt-6.1-sol")

    def test_explicit_review_model_rejects_wrong_seat_count(self):
        code, error = self._spawn_review(
            "seat-explicit-wrong", review="1/1", risk="low",
            agent="codex", model="gpt-6.1-sol", expect_code=2,
        )
        self.assertEqual(code, 2)
        self.assertIn("第 1 席应写共 2 席（low 档配置 2 席）", error)
        self.assertFalse((self.cwd / "runs" / "seat-explicit-wrong").exists())

    def test_replaces_seat_without_model_keeps_legacy_selection(self):
        prepared = self._prepare_review(
            review="1/2", risk="medium", replaces="codex/gpt-6.2-sol"
        )
        self.assertEqual((prepared.agent, prepared.model), ("zcode", "ds-flash-eco"))

    def _set_worker(self, target):
        local_path = self.home / ".config" / "compass" / "local.json"
        local = json.loads(local_path.read_text(encoding="utf-8"))
        local["roles"]["worker"] = target
        local_path.write_text(json.dumps(local), encoding="utf-8")

    def test_registered_seat_reopen_without_model_keeps_replacement(self):
        replacement = "codex/gpt-6.1-sol"
        basis = "codex/gpt-6.2-sol"
        self._set_worker(replacement)
        first, _ = self._spawn_review(
            "seat-replacement", review="1/3", risk="medium",
            agent="codex", model="gpt-6.1-sol", replaces=basis,
        )
        self.assertEqual(first.get("replaces_seat"), basis)
        run_dir = self.cwd / "runs" / "seat-replacement"
        run = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
        run["latest_status"] = "ERROR"
        (run_dir / "run.json").write_text(json.dumps(run), encoding="utf-8")
        (run_dir / "result.json").write_text(json.dumps({"status": "ERROR"}), encoding="utf-8")
        reopened, _ = self._spawn_review("seat-replacement-reopen", review="1/3")
        self.assertEqual(f"{reopened['agent']}/{reopened['model']}", replacement)
        self.assertEqual(reopened.get("replaces_seat"), basis)
        activity = json.loads(
            next((self.cwd / "runs" / "_review_activities").glob("*.json")).read_text(encoding="utf-8")
        )
        self.assertEqual(activity["attempts"][-1]["action"], "REOPEN")

    def test_purpose_uses_registered_role_model(self):
        cases = (
            ({"task_role": "pre_reviewer"}, "opencode", "relay/deepseek-v4.1-flash-1214", "pre_reviewer"),
            ({"group": "investigation"}, "opencode", "relay/deepseek-v4.1-flash-eco", "investigation"),
            ({"task_role": "pr_writer"}, "opencode", "relay/deepseek-v4.1-flash-1214", "pr_writer"),
            ({"task_role": "worker"}, "zcode", "ds-flash-eco", "worker"),
            ({}, "zcode", "ds-flash-eco", "worker"),
        )
        for options, agent, model, role in cases:
            with self.subTest(options=options):
                prepared = self._prepare(**options)
                self.assertEqual((prepared.agent, prepared.model), (agent, model))
                self.assertEqual(prepared.task_role, role)

    def test_card_writer_default_and_new_role_needs_explicit(self):
        prepared = self._prepare(task_role="card_writer")
        self.assertEqual((prepared.agent, prepared.model), ("opencode", "relay/deepseek-v4.1-flash-1214"))
        self.assertEqual(prepared.errors, [])
        explicit = self._prepare(task_role="worker_high_risk")
        self.assertEqual((explicit.agent, explicit.model), ("opencode", "relay/deepseek-v4.1-flash-1214"))
        self.assertEqual(explicit.task_role, "worker_high_risk")

    def test_named_agent_keeps_its_default_model(self):
        prepared = self._prepare(group="worker", agent="opencode")
        self.assertEqual(prepared.agent, "opencode")
        self.assertEqual(prepared.model, "relay/deepseek-v4.1-flash-1214")
        self.assertEqual(prepared.task_role, "worker")

    def test_explicit_architecture_reviewer_uses_registered_role_model(self):
        expected = json.loads(self.REPO_CONFIG.read_text(encoding="utf-8"))["roles"]["architecture_reviewer"]
        prepared = self._prepare(group="investigation", task_role="architecture_reviewer")
        self.assertEqual(f"{prepared.agent}/{prepared.model}", expected)
        self.assertEqual(prepared.task_role, "architecture_reviewer")
        self.assertEqual(prepared.errors, [])

    def test_explicit_reviewer_without_review_is_refused_before_dispatch(self):
        path = self.cwd / "brief.md"
        path.write_text(BRIEF, encoding="utf-8")
        argv = [
            "spawn", "--id", "reviewer-no-review", "--brief", str(path),
            "--cwd", str(self.cwd), "--runs-dir", str(self.cwd / "runs"),
            "--why", "reviewer probe", "--no-account-check", "--no-brief-check",
            "--group", "review", "--ticket", "owner/repo#1", "--title", "审查",
            "--task-role", "reviewer",
        ]
        args = build_parser().parse_args(argv)
        error = io.StringIO()
        with (
            patch("agy_task.spawn.run_headless_agy", return_value=0) as worker,
            patch("agy_task.spawn.create_new_ticket_if_requested", return_value=None),
            patch("agy_task.concurrency.check_spawn_concurrency", return_value=(True, None)),
            contextlib.redirect_stderr(error),
            self.assertRaises(SystemExit) as stopped,
        ):
            cmd_spawn(args)
        self.assertEqual(stopped.exception.code, 2)
        self.assertIn("TARGET_UNQUALIFIED", error.getvalue())
        self.assertIn("zcode/ds-flash-eco", error.getvalue())
        worker.assert_not_called()
        self.assertEqual(list((self.cwd / "runs" / "_review_activities").glob("*.json")), [])

    def test_review_group_architecture_reviewer_without_seat_is_refused_before_dispatch(self):
        path = self.cwd / "brief.md"
        path.write_text(BRIEF, encoding="utf-8")
        argv = [
            "spawn", "--id", "review-group-architecture", "--brief", str(path),
            "--cwd", str(self.cwd), "--runs-dir", str(self.cwd / "runs"),
            "--why", "architecture probe", "--no-account-check", "--no-brief-check",
            "--group", "review", "--ticket", "owner/repo#1", "--title", "审查",
            "--task-role", "architecture_reviewer",
        ]
        args = build_parser().parse_args(argv)
        error = io.StringIO()
        with (
            patch("agy_task.spawn.run_headless_agy", return_value=0) as worker,
            patch("agy_task.spawn.create_new_ticket_if_requested", return_value=None),
            patch("agy_task.concurrency.check_spawn_concurrency", return_value=(True, None)),
            contextlib.redirect_stderr(error),
            self.assertRaises(SystemExit) as stopped,
        ):
            cmd_spawn(args)
        self.assertEqual(stopped.exception.code, 2)
        self.assertIn("review_class strong", error.getvalue())
        self.assertIn("zcode/ds-flash-eco", error.getvalue())
        worker.assert_not_called()
        self.assertEqual(list((self.cwd / "runs" / "_review_activities").glob("*.json")), [])

    def test_explicit_empty_model_is_refused_before_run_record(self):
        path = self.cwd / "brief.md"
        path.write_text(BRIEF, encoding="utf-8")
        argv = [
            "spawn", "--id", "empty-model", "--brief", str(path),
            "--cwd", str(self.cwd), "--runs-dir", str(self.cwd / "runs"),
            "--why", "empty model probe", "--no-account-check", "--no-brief-check",
            "--group", "docs", "--ticket", "owner/repo#1", "--title", "Docs", "--model", "",
        ]
        args = build_parser().parse_args(argv)
        error = io.StringIO()
        with (
            patch("agy_task.spawn.run_headless_agy", return_value=0) as worker,
            patch("agy_task.spawn.create_new_ticket_if_requested", return_value=None),
            patch("agy_task.concurrency.check_spawn_concurrency", return_value=(True, None)),
            contextlib.redirect_stderr(error),
            self.assertRaises(SystemExit) as stopped,
        ):
            cmd_spawn(args)
        self.assertEqual(stopped.exception.code, 2)
        self.assertIn("Model ''", error.getvalue())
        worker.assert_not_called()
        self.assertFalse((self.cwd / "runs" / "empty-model" / "run.json").exists())


if __name__ == "__main__":
    unittest.main()
