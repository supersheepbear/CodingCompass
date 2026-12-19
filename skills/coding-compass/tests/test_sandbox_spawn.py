"""Spawn-side sandbox note, host preparation, and whole-module review hint."""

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
sys.path.insert(0, str(Path(__file__).resolve().parent))

from agy_task import build_parser, cmd_spawn
from agy_task.briefs import get_sandbox_limits_note
from agy_task.spawn_checks import prepare_spawn
from model_config_fixtures import build_model_config

BRIEF = (
    "## Goal\nFix dispatch\n## Why\nAvoid wasted runs\n"
    "## Current state\nBaseline: 1e0e60d\n## Completion criteria\n- Done\n"
    "## Approved decisions\nnone\n## Validation\nbreadth: smallest\n"
)
WHOLE = BRIEF.replace("breadth: smallest", "breadth: smallest\n跑 `python3 -m pytest tests/live`")
SINGLE = BRIEF.replace(
    "breadth: smallest", "breadth: smallest\n跑 `python3 -m pytest tests/test_one.py`"
)
REPO_CONFIG = Path(__file__).resolve().parents[1] / "agents" / "agents.json"


class SandboxSpawnTest(unittest.TestCase):
    def setUp(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.cwd = Path(holder.name)
        self.home = self.cwd / "home"
        self.home.mkdir()
        self.runs = self.cwd / "runs"
        self.brief = self.cwd / "brief.md"
        self.enterContext(
            patch.dict(
                os.environ,
                {"HOME": str(self.home), "CODING_COMPASS_TEST": "1"},
                clear=False,
            )
        )
        self._run_id = os.environ.pop("AGY_TASK_RUN_ID", None)
        if self._run_id is not None:
            self.addCleanup(os.environ.__setitem__, "AGY_TASK_RUN_ID", self._run_id)

    def _declare(self, command):
        (self.cwd / ".coding-compass.toml").write_text(
            f"host_prepare_command = {json.dumps(command)}\n", encoding="utf-8"
        )

    def _patch_spawn(self, worker):
        return (
            patch("agy_task.spawn.run_headless_agy", side_effect=worker),
            patch("agy_task.concurrency.check_spawn_concurrency", return_value=(True, "")),
            patch("agy_task.spawn.workspace_conflict", return_value=None),
            patch("agy_task.concurrency.workspace_conflict", return_value=None),
            patch("agy_task.ticket_rule.fetch_issue_title", return_value="Ticket title"),
            patch("agy_task.ticket_rule.lookup_spec", return_value=None),
        )

    def _spawn_worker(self, run_id, *, agent, group="worker", ticket="owner/repo#1"):
        self.brief.write_text(BRIEF, encoding="utf-8")
        argv = [
            "spawn", "--id", run_id, "--brief", str(self.brief), "--cwd", str(self.cwd),
            "--runs-dir", str(self.runs), "--why", "sandbox spawn probe",
            "--agent", agent, "--group", group, "--no-account-check", "--no-brief-check",
            "--foreground",
        ]
        if ticket:
            argv += ["--ticket", ticket, "--title", "work"]
        args = build_parser().parse_args(argv)
        captured = {}
        error = io.StringIO()

        def worker(**kwargs):
            captured.update(kwargs)
            return 0

        patchers = self._patch_spawn(worker)
        with patchers[0], patchers[1], patchers[2], patchers[3], patchers[4], patchers[5], \
                contextlib.redirect_stderr(error):
            try:
                cmd_spawn(args)
            except SystemExit as exc:
                code = exc.code
            else:
                code = None
        return code, error.getvalue(), captured

    def _review_spawn(self, run_id, text, *, review, ticket, risk=None):
        self.brief.write_text(text, encoding="utf-8")
        argv = [
            "spawn", "--id", run_id, "--brief", str(self.brief), "--cwd", str(self.cwd),
            "--runs-dir", str(self.runs), "--why", "review test hint probe",
            "--group", "review", "--ticket", ticket, "--title", "审查",
            "--review", review, "--agent", "opencode", "--model", "model-b",
            "--no-account-check", "--no-brief-check", "--foreground",
        ]
        if risk:
            argv += ["--review-risk", risk]
        args = build_parser().parse_args(argv)
        error = io.StringIO()
        patchers = self._patch_spawn(lambda **kwargs: 0)
        with patchers[0], patchers[1], patchers[2], patchers[3], patchers[4], patchers[5], \
                contextlib.redirect_stderr(error):
            try:
                cmd_spawn(args)
            except SystemExit as exc:
                code = exc.code
            else:
                code = None
        return code, error.getvalue()

    def _write_seat_brief(self, run_id, text):
        turn = self.runs / run_id / "turns" / "001"
        turn.mkdir(parents=True)
        (turn / "brief.md").write_text(text, encoding="utf-8")

    def test_sandbox_note_appears_for_codex_opencode_and_claude_only(self):
        note = get_sandbox_limits_note()
        with patch.dict(os.environ, {"AGY_TASK_AGENTS_CONFIG": str(REPO_CONFIG)}, clear=False):
            for agent, present in (
                ("codex", True), ("opencode", True), ("claude", True), ("agy", False),
            ):
                with self.subTest(agent=agent):
                    self.brief.write_text(BRIEF, encoding="utf-8")
                    args = build_parser().parse_args([
                        "spawn", "--id", f"note-{agent}", "--brief", str(self.brief),
                        "--cwd", str(self.cwd), "--why", "sandbox note probe",
                        "--agent", agent, "--task-role", "worker",
                    ])
                    prepared = prepare_spawn(args)
                    self.assertEqual(prepared.errors, [])
                    self.assertEqual(note in prepared.prompt, present)
        self.assertIn("uv sync", note)
        self.assertIn("git worktree add", note)
        self.assertIn("UDP", note)
        self.assertIn("Temp dir:", note)

    def test_host_prepare_runs_only_for_sandboxed_writable_tasks(self):
        marker = self.cwd / "ran"
        self._declare("touch ran")
        code, error, worker = self._spawn_worker("host-ok", agent="opencode")
        self.assertEqual(code, 0, error)
        self.assertTrue(marker.exists())
        self.assertTrue(worker)

        marker.unlink()
        self._declare("exit 3")
        code, error, worker = self._spawn_worker("host-fail", agent="opencode")
        self.assertEqual(code, 2)
        self.assertIn("host_prepare_command failed: 3", error)
        self.assertFalse(worker)
        self.assertFalse(marker.exists())

        self._declare("touch ran")
        code, error, worker = self._spawn_worker("host-agy", agent="agy")
        self.assertEqual(code, 0, error)
        self.assertTrue(worker)
        self.assertFalse(marker.exists())

        code, error, worker = self._spawn_worker(
            "host-read", agent="opencode", group="investigation", ticket=None
        )
        self.assertEqual(code, 0, error)
        self.assertTrue(worker)
        self.assertFalse(marker.exists())

    def test_host_prepare_runs_before_preflight(self):
        config = self.cwd / ".coding-compass.toml"
        ready = self.cwd / "ready"
        config.write_text(
            'host_prepare_command = "touch ready"\n'
            'preflight_command = "test -f ready"\n',
            encoding="utf-8",
        )
        code, error, worker = self._spawn_worker("order-ok", agent="opencode")
        self.assertEqual(code, 0, error)
        self.assertTrue(ready.exists())
        self.assertTrue(worker)

        ready.unlink()
        preflight_marker = self.cwd / "preflight-ran"
        config.write_text(
            'host_prepare_command = "exit 3"\n'
            'preflight_command = "touch preflight-ran"\n',
            encoding="utf-8",
        )
        code, error, worker = self._spawn_worker("order-bad", agent="opencode")
        self.assertEqual(code, 2)
        self.assertIn("host_prepare_command failed: 3", error)
        self.assertFalse(worker)
        self.assertFalse(preflight_marker.exists())

    def test_detach_parent_prepares_before_preflight(self):
        config = self.cwd / ".coding-compass.toml"
        ready = self.cwd / "ready"
        config.write_text(
            'host_prepare_command = "touch ready"\n'
            'preflight_command = "test -f ready"\n',
            encoding="utf-8",
        )
        self.brief.write_text(BRIEF, encoding="utf-8")
        args = build_parser().parse_args([
            "spawn", "--id", "detach-prepare", "--brief", str(self.brief),
            "--cwd", str(self.cwd), "--runs-dir", str(self.runs),
            "--why", "detach host prepare probe", "--agent", "opencode",
            "--group", "worker", "--ticket", "owner/repo#3", "--title", "work",
            "--no-account-check", "--no-brief-check", "--detach",
        ])
        error = io.StringIO()
        patchers = self._patch_spawn(lambda **kwargs: 0)
        with patchers[0], patchers[1], patchers[2], patchers[3], patchers[4], \
                patchers[5], patch(
                    "agy_task.detach.dispatch_spawn", side_effect=SystemExit(0)
                ), contextlib.redirect_stderr(error):
            try:
                cmd_spawn(args)
            except SystemExit as exc:
                code = exc.code
            else:
                code = None
        self.assertEqual(code, 0, error.getvalue())
        self.assertTrue(ready.exists())
        self.assertNotIn("preflight_command failed", error.getvalue())

    def test_background_host_skips_host_prepare(self):
        config = self.cwd / ".coding-compass.toml"
        marker = self.cwd / "host-ran"
        config.write_text(
            'host_prepare_command = "touch host-ran"\npreflight_command = "true"\n',
            encoding="utf-8",
        )
        self.brief.write_text(BRIEF, encoding="utf-8")
        args = build_parser().parse_args([
            "spawn", "--id", "host-only", "--brief", str(self.brief),
            "--cwd", str(self.cwd), "--why", "host prepare skip probe",
            "--agent", "opencode", "--group", "worker",
        ])
        args._host_claim = True
        prepared = prepare_spawn(args)
        self.assertEqual(prepared.errors, [])
        self.assertFalse(marker.exists())

    def test_whole_module_hint_warns_only_when_another_seat_has_one(self):
        config = Path(self.cwd) / "agents.json"
        config.write_text(json.dumps(build_model_config()), encoding="utf-8")
        with patch.dict(os.environ, {"AGY_TASK_AGENTS_CONFIG": str(config)}, clear=False):
            code, error = self._review_spawn(
                "hint-first", WHOLE, review="1/2", ticket="owner/repo#1", risk="low"
            )
            self.assertEqual(code, 0, error)
            self.assertNotIn("整组测试只安排一席", error)
            self._write_seat_brief("hint-first", WHOLE)

            code, error = self._review_spawn(
                "hint-second", WHOLE, review="2/2", ticket="owner/repo#1"
            )
            self.assertEqual(code, 0, error)
            self.assertIn("整组测试只安排一席", error)

            code, error = self._review_spawn(
                "hint-file-first", SINGLE, review="1/2", ticket="owner/repo#2", risk="low"
            )
            self.assertEqual(code, 0, error)
            self._write_seat_brief("hint-file-first", SINGLE)

            code, error = self._review_spawn(
                "hint-file-second", WHOLE, review="2/2", ticket="owner/repo#2"
            )
            self.assertEqual(code, 0, error)
            self.assertNotIn("整组测试只安排一席", error)

    def test_detach_parent_prints_whole_module_hint(self):
        config = Path(self.cwd) / "agents.json"
        config.write_text(json.dumps(build_model_config()), encoding="utf-8")
        with patch.dict(os.environ, {"AGY_TASK_AGENTS_CONFIG": str(config)}, clear=False):
            code, error = self._review_spawn(
                "detach-first", WHOLE, review="1/2", ticket="owner/repo#9", risk="low"
            )
            self.assertEqual(code, 0, error)
            self._write_seat_brief("detach-first", WHOLE)
            self.brief.write_text(WHOLE, encoding="utf-8")
            args = build_parser().parse_args([
                "spawn", "--id", "detach-second", "--brief", str(self.brief),
                "--cwd", str(self.cwd), "--runs-dir", str(self.runs),
                "--why", "detach review test hint", "--group", "review",
                "--ticket", "owner/repo#9", "--title", "审查", "--review", "2/2",
                "--agent", "opencode", "--model", "model-b",
                "--no-account-check", "--no-brief-check", "--detach",
            ])
            error = io.StringIO()
            patchers = self._patch_spawn(lambda **kwargs: 0)
            with patchers[0], patchers[1], patchers[2], patchers[3], patchers[4], \
                    patchers[5], patch(
                        "agy_task.detach.dispatch_spawn", side_effect=SystemExit(0)
                    ), contextlib.redirect_stderr(error):
                try:
                    cmd_spawn(args)
                except SystemExit as exc:
                    code = exc.code
                else:
                    code = None
            self.assertEqual(code, 0, error.getvalue())
            self.assertIn("整组测试只安排一席", error.getvalue())


if __name__ == "__main__":
    unittest.main()
