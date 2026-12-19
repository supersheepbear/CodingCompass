"""Resume brief preflight and detached startup through the public CLI."""

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS_DIR))
sys.path.insert(0, str(TESTS_DIR.parent / "scripts"))
from helpers import create_fake_agy, create_finished_run, wait_for_host_exit

CLI = TESTS_DIR.parent / "scripts" / "agy-task.py"


class ResumeDetachBriefTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.home, self.runs, self.ws = self.tmp / "home", self.tmp / "runs", self.tmp / "ws"
        self.home.mkdir()
        self.ws.mkdir()
        self.empty, self.missing, self.next = (self.tmp / name for name in ("empty.md", "missing.md", "next.md"))
        self.empty.write_text(" \n", encoding="utf-8")
        self.next.write_text("Continue\n", encoding="utf-8")
        self.fake = create_fake_agy(self.tmp / "fake_agy.py")
        self.env = os.environ.copy()
        for key in ("AGY_TASK_RUN_ID", "AGY_TASK_AGENTS_CONFIG", "CLAUDE_CODE_SESSION_ID"):
            self.env.pop(key, None)
        self.env.update(HOME=str(self.home), USERPROFILE=str(self.home), AGY_BIN=str(self.fake),
                        CODING_COMPASS_TEST="1", PYTHONIOENCODING="utf-8")

    def cli(self, *args, timeout=30):
        return subprocess.run([sys.executable, str(CLI), *args], env=self.env, cwd=self.tmp,
                              capture_output=True, text=True, encoding="utf-8", timeout=timeout)

    def finish_run(self, run_id):
        create_finished_run(self.runs, run_id)
        path = self.runs / run_id / "run.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        data.update(cwd=str(self.ws), agent="agy", model="claude-sonnet-5-5-high")
        path.write_text(json.dumps(data), encoding="utf-8")

    def wait_for_result(self, run_id, turn, timeout=30):
        path = self.runs / run_id / "turns" / f"{turn:03d}" / "result.json"
        deadline = time.monotonic() + timeout
        while not path.is_file() and time.monotonic() < deadline:
            time.sleep(0.02)
        return path.is_file()

    def test_resume_repair_round_prints_closeout_reminder(self):
        self.finish_run("r1")
        run_json = self.runs / "r1" / "run.json"
        data = json.loads(run_json.read_text(encoding="utf-8"))
        data.update({
            "group": "worker",
            "ticket_links": [{"repo": "owner/repo", "number": 93}],
            "created_at": "2026-10-25T10:12:00+00:00",
        })
        run_json.write_text(json.dumps(data), encoding="utf-8")
        turn1 = self.runs / "r1" / "turns" / "001" / "result.json"
        turn1.write_text(json.dumps({
            "status": "SUCCESS", "response": "first repair done",
            "started_at": "2026-10-25T10:12:00+00:00",
            "ended_at": "2026-10-25T10:20:00+00:00",
        }), encoding="utf-8")

        for name, start_at, end_at in (
            ("review1", "10:00", "10:10"),
            ("review2", "10:25", "10:35"),
        ):
            review = self.runs / name
            (review / "turns" / "001").mkdir(parents=True)
            (review / "run.json").write_text(json.dumps({
                "group": "review", "agent": "codex", "model": "gpt-6.2-sol",
                "ticket_links": [{"repo": "owner/repo", "number": 93}],
                "latest_status": "SUCCESS", "conversation_id": f"cid-{name}",
                "created_at": f"2026-10-25T{start_at}:00+00:00",
            }), encoding="utf-8")
            (review / "turns" / "001" / "result.json").write_text(json.dumps({
                "status": "SUCCESS", "response": "VERDICT: FAIL",
                "started_at": f"2026-10-25T{start_at}:00+00:00",
                "ended_at": f"2026-10-25T{end_at}:00+00:00",
            }), encoding="utf-8")

        brief = self.tmp / "repair-next.md"
        brief.write_text("继续修复。\n", encoding="utf-8")
        res = self.cli("resume", "--id", "r1", "--brief", str(brief), "--why", "t",
                       "--runs-dir", str(self.runs), "--no-account-check", "--no-guard", "--detach")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("若这次修的和上轮被打回的是同一处", res.stderr)
        self.assertIn("按收口规则先写判定矩阵再派修", res.stderr)
        self.assertTrue(self.wait_for_result("r1", 2))
        self.assertTrue(wait_for_host_exit(self.runs, "r1"))

    def test_spawn_new_run_repair_prints_closeout_reminder(self):
        for name, start_at, end_at in (
            ("review1", "10:00", "10:10"),
            ("review2", "10:25", "10:35"),
        ):
            review = self.runs / name
            (review / "turns" / "001").mkdir(parents=True)
            (review / "run.json").write_text(json.dumps({
                "group": "review", "agent": "codex", "model": "gpt-6.2-sol",
                "ticket_links": [{"repo": "owner/repo", "number": 93}],
                "latest_status": "SUCCESS", "conversation_id": f"cid-{name}",
                "created_at": f"2026-10-25T{start_at}:00+00:00",
            }), encoding="utf-8")
            (review / "turns" / "001" / "result.json").write_text(json.dumps({
                "status": "SUCCESS", "response": "VERDICT: FAIL",
                "started_at": f"2026-10-25T{start_at}:00+00:00",
                "ended_at": f"2026-10-25T{end_at}:00+00:00",
            }), encoding="utf-8")
        repair = self.runs / "repair1"
        (repair / "turns" / "001").mkdir(parents=True)
        (repair / "run.json").write_text(json.dumps({
            "group": "worker", "agent": "agy", "model": "claude-sonnet-5-5-high",
            "ticket_links": [{"repo": "owner/repo", "number": 93}],
            "latest_status": "SUCCESS", "conversation_id": "cid-repair1",
        }), encoding="utf-8")
        (repair / "turns" / "001" / "result.json").write_text(json.dumps({
            "status": "SUCCESS", "response": "first repair done",
            "started_at": "2026-10-25T10:12:00+00:00",
            "ended_at": "2026-10-25T10:20:00+00:00",
        }), encoding="utf-8")

        brief = self.tmp / "spawn-next.md"
        brief.write_text("继续修复。\n", encoding="utf-8")
        res = self.cli("spawn", "--id", "repair2", "--brief", str(brief), "--cwd", str(self.ws),
                       "--why", "t", "--runs-dir", str(self.runs), "--ticket", "owner/repo#93",
                       "--group", "worker", "--agent", "agy", "--model", "claude-sonnet-5-5-high",
                       "--no-account-check", "--no-guard", "--no-brief-check", "--timeout", "30s",
                       "--detach")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("若这次修的和上轮被打回的是同一处", res.stderr)
        self.assertTrue(self.wait_for_result("repair2", 1))
        self.assertTrue(wait_for_host_exit(self.runs, "repair2"))

    def test_spawn_refuses_missing_and_empty_brief_before_starting(self):
        for brief, reason in ((self.missing, "Brief file not found"), (self.empty, "Brief file is empty")):
            with self.subTest(brief=brief.name):
                res = self.cli("spawn", "--id", "s", "--brief", str(brief), "--cwd", str(self.ws),
                               "--why", "t", "--runs-dir", str(self.runs), "--agent", "agy",
                               "--model", "claude-sonnet-5-5-high", "--no-account-check",
                               "--no-guard", "--no-brief-check")
                self.assertEqual(res.returncode, 2, res.stderr)
                self.assertIn(reason, res.stderr)
                self.assertFalse((self.runs / "s").exists())

    def test_resume_refuses_missing_and_empty_brief_without_turn(self):
        self.finish_run("r1")
        for brief, reason in ((self.missing, "Brief file not found"), (self.empty, "Brief file is empty")):
            with self.subTest(brief=brief.name):
                res = self.cli("resume", "--id", "r1", "--brief", str(brief), "--why", "t",
                               "--runs-dir", str(self.runs), "--no-account-check", "--no-guard")
                self.assertEqual(res.returncode, 2, res.stderr)
                self.assertIn(reason, res.stderr)
                self.assertFalse((self.runs / "r1" / "turns" / "002").exists())

    def test_background_review_resume_without_template_leaves_run_dir_unchanged(self):
        self.finish_run("rv")
        run_dir = self.runs / "rv"
        run_json = run_dir / "run.json"
        data = json.loads(run_json.read_text(encoding="utf-8"))
        data.update({
            "group": "review",
            "task_role": "reviewer",
            "review_sequence": {"k": 1, "m": 1},
        })
        run_json.write_text(json.dumps(data), encoding="utf-8")
        before = {path.relative_to(run_dir) for path in run_dir.rglob("*")}
        brief = self.tmp / "missing-template.md"
        brief.write_text("## Goal\nRetry review\n## Why\ncontinue\n", encoding="utf-8")
        res = self.cli("resume", "--id", "rv", "--brief", str(brief), "--why", "t",
                       "--runs-dir", str(self.runs), "--no-account-check", "--no-guard")
        self.assertEqual(res.returncode, 2, res.stderr)
        self.assertIn("worker-brief-header.md", res.stderr)
        after = {path.relative_to(run_dir) for path in run_dir.rglob("*")}
        self.assertEqual(after, before)
        self.assertFalse((run_dir / "host.log").exists())
        self.assertFalse((run_dir / "resume.request.json").exists())

    def test_resume_workspace_guard_covers_opencode_read_only_and_writers(self):
        def running(run_id, *, agent, task_role, cwd):
            path = self.runs / run_id
            path.mkdir(parents=True)
            (path / "run.json").write_text(json.dumps({
                "run_id": run_id, "agent": agent, "task_role": task_role,
                "latest_status": "RUNNING", "cwd": str(cwd),
            }), encoding="utf-8")

        def finished(run_id, *, agent, model, task_role):
            self.finish_run(run_id)
            path = self.runs / run_id / "run.json"
            data = json.loads(path.read_text(encoding="utf-8"))
            data.update(agent=agent, model=model, task_role=task_role, cwd=str(self.ws))
            path.write_text(json.dumps(data), encoding="utf-8")

        def resume(run_id):
            return self.cli("resume", "--id", run_id, "--brief", str(self.next), "--why", "t",
                            "--runs-dir", str(self.runs), "--no-account-check", "--no-guard", "--detach")

        finished("pr", agent="opencode", model="relay/deepseek-v4.1-flash-1214", task_role="pr_writer")
        running("busy-worker", agent="codex", task_role="worker", cwd=self.ws)
        res = resume("pr")
        self.assertEqual(res.returncode, 2, res.stderr)
        self.assertIn("Run 'busy-worker'", res.stderr)
        self.assertFalse((self.runs / "pr" / "turns" / "002").exists())

        finished("worker", agent="agy", model="claude-sonnet-5-5-high", task_role="worker")
        running("busy-pr", agent="opencode", task_role="pr_writer", cwd=self.ws)
        (self.runs / "busy-worker" / "run.json").unlink()
        res = resume("worker")
        self.assertEqual(res.returncode, 2, res.stderr)
        self.assertIn("Run 'busy-pr'", res.stderr)

        data = json.loads((self.runs / "busy-pr" / "run.json").read_text(encoding="utf-8"))
        data["cwd"] = str(self.tmp / "elsewhere")
        (self.runs / "busy-pr" / "run.json").write_text(json.dumps(data), encoding="utf-8")
        res = resume("worker")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertTrue(wait_for_host_exit(self.runs, "worker"))

    def test_resume_detach_prints_started_turn(self):
        self.finish_run("r1")
        res = self.cli("resume", "--id", "r1", "--brief", str(self.next), "--why", "t",
                       "--runs-dir", str(self.runs), "--no-account-check", "--no-guard", "--detach")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("[r1] turn 2 started; log:", res.stdout)
        self.assertTrue(wait_for_host_exit(self.runs, "r1"))

    def test_resume_detach_reports_prestart_failure(self):
        run = self.runs / "r2"
        run.mkdir(parents=True)
        (run / "run.json").write_text(json.dumps({
            "run_id": "r2", "backend": "agy", "agent": "agy",
            "model": "claude-sonnet-5-5-high", "turn_count": 1,
            "latest_status": "SUCCESS", "cwd": str(self.ws)}), encoding="utf-8")
        res = self.cli("resume", "--id", "r2", "--brief", str(self.next), "--why", "t",
                       "--runs-dir", str(self.runs), "--no-account-check", "--no-guard", "--detach")
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("conversation_id not found", res.stderr)
        self.assertFalse((run / "turns" / "002").exists())

    def test_resume_detach_fails_when_worker_never_starts(self):
        self.finish_run("r3")
        self.env["AGY_BIN"] = str(self.tmp / "missing-agy")
        res = self.cli("resume", "--id", "r3", "--brief", str(self.next), "--why", "t",
                       "--runs-dir", str(self.runs), "--no-account-check", "--no-guard", "--detach")
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("did not start the worker", res.stderr)
        self.assertIn("No such file or directory", res.stderr)
        self.assertFalse((self.runs / "r3" / "turns" / "002" / "pid").exists())
        self.assertTrue(wait_for_host_exit(self.runs, "r3"))

    def test_resume_detach_waits_for_account_lock_before_reporting(self):
        self.finish_run("r4")
        lock = self.runs / "_locks" / "account.lock"
        lock.parent.mkdir()
        lock.write_text(json.dumps({"pid": os.getpid(), "task_id": "holder"}), encoding="utf-8")
        self.addCleanup(lock.unlink, missing_ok=True)
        self.env["AGY_TASK_RESUME_START_TIMEOUT"] = "0.3"
        res = self.cli("resume", "--id", "r4", "--brief", str(self.next), "--why", "t",
                       "--runs-dir", str(self.runs), "--no-account-check", "--no-guard", "--detach")
        self.assertEqual(res.returncode, 1, res.stderr)
        self.assertIn("still not started", res.stderr)
        self.assertIn("status", res.stderr)
        self.assertNotIn("still waiting to start", res.stdout)
        lock.unlink(missing_ok=True)
        self.assertTrue(wait_for_host_exit(self.runs, "r4"))

    def test_resume_detach_rejects_wrapper_pid_when_sandbox_launch_fails(self):
        self.finish_run("r5")
        path = self.runs / "r5" / "run.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        data.update(agent="opencode", backend="opencode", model="relay/deepseek-v4.1-flash-eco")
        path.write_text(json.dumps(data), encoding="utf-8")
        (self.ws / ".coding-compass.toml").write_text(
            f"read_only_dirs = [{json.dumps(str(self.ws))}]\n", encoding="utf-8")
        bindir = self.tmp / "bin"
        bindir.mkdir()
        bwrap = bindir / "bwrap"
        bwrap.write_text("#!/bin/sh\necho 'bwrap: Failed to mount test directory: Permission denied' >&2\nexit 1\n", encoding="utf-8")
        bwrap.chmod(0o755)
        self.env.update(
            PATH=f"{bindir}{os.pathsep}{self.env['PATH']}",
            OPENCODE_BIN="opencode",
            AGY_TASK_RESUME_PID_GRACE_SEC="60",
        )
        res = self.cli("resume", "--id", "r5", "--brief", str(self.next), "--why", "t",
                       "--runs-dir", str(self.runs), "--no-account-check", "--no-guard", "--detach",
                       timeout=60)
        try:
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("Failed to mount test directory", res.stderr)
        finally:
            self.assertTrue(wait_for_host_exit(self.runs, "r5", timeout=60))

    def test_resume_accepts_path_shaped_inline_brief(self):
        for i, text in enumerate(("更新README.md", "修复src/agy_task/detach.py")):
            self.finish_run(f"in{i}")
            res = self.cli("resume", "--id", f"in{i}", "--brief", text, "--why", "t",
                           "--runs-dir", str(self.runs), "--no-account-check", "--no-guard",
                           "--foreground")
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertTrue((self.runs / f"in{i}" / "turns" / "002").is_dir())

    def test_spawn_allow_dir_reaches_worker_guard_env(self):
        import contextlib
        import io
        from unittest import mock
        from agy_task import build_parser
        from agy_task.spawn import cmd_spawn

        approved = self.tmp / "approved-card"
        approved.mkdir()
        brief = self.tmp / "spawn-allow.md"
        brief.write_text(
            "## Goal\nRead card\n## Current state\nBaseline: d8483ab\n"
            "## Completion criteria\n- done\n## Validation\nbreadth: smallest\n",
            encoding="utf-8",
        )
        args = build_parser().parse_args([
            "spawn", "--id", "allow-1", "--brief", str(brief), "--cwd", str(self.ws),
            "--why", "allow dir test", "--runs-dir", str(self.runs), "--group", "smoke",
            "--agent", "agy", "--model", "claude-sonnet-5-5-high",
            "--allow-dir", str(approved), "--no-account-check", "--no-guard",
            "--no-brief-check", "--timeout", "30s", "--foreground",
        ])
        with (
            mock.patch.dict(os.environ, {"AGY_GUARD_ALLOWED_DIRS": ""}),
            mock.patch("agy_task.spawn.run_headless_agy", return_value=0) as worker,
            mock.patch("agy_task.concurrency.check_spawn_concurrency", return_value=(True, None)),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            with self.assertRaises(SystemExit) as result:
                cmd_spawn(args)
            allowed = os.environ["AGY_GUARD_ALLOWED_DIRS"]
        self.assertEqual(result.exception.code, 0)
        self.assertIn(str(approved.resolve()), allowed)
        worker.assert_called_once()

    def test_resume_runs_in_background_by_default(self):
        self.finish_run("r6")
        res = self.cli("resume", "--id", "r6", "--brief", str(self.next), "--why", "t",
                       "--runs-dir", str(self.runs), "--no-account-check", "--no-guard")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("[r6] turn 2 started; log:", res.stdout)
        self.assertTrue(wait_for_host_exit(self.runs, "r6"))

    def test_resume_foreground_waits_for_the_turn(self):
        self.finish_run("r7")
        res = self.cli("resume", "--id", "r7", "--brief", str(self.next), "--why", "t",
                       "--runs-dir", str(self.runs), "--no-account-check", "--no-guard",
                       "--foreground")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertNotIn("turn 2 started", res.stdout)
        self.assertTrue(self.wait_for_result("r7", 2))

    def test_resume_background_error_ignores_old_log(self):
        self.finish_run("r8")
        (self.runs / "r8" / "host.log").write_text(
            "old launch: agy-task.py spawn --id r8-old-new --cwd /old\n", encoding="utf-8"
        )
        changed = self.tmp / "changed.md"
        changed.write_text("## Goal\nWrite a new report\n", encoding="utf-8")
        res = self.cli("resume", "--id", "r8", "--brief", str(changed), "--why", "t",
                       "--runs-dir", str(self.runs), "--no-account-check", "--no-guard")
        self.assertNotEqual(res.returncode, 0, res.stderr)
        self.assertIn("not dispatched", res.stderr)
        self.assertNotIn("r8-old-new", res.stderr)

    def test_finish_writer_resume_waits_in_foreground(self):
        from unittest import mock
        from agy_task.commands import finish_cmd

        seen = {}

        def fake_run(argv, cwd, timeout):
            seen["argv"] = argv
            return 0

        body = self.tmp / "body.md"
        body.write_text("body", encoding="utf-8")
        with (
            mock.patch.object(finish_cmd, "_head_sha", return_value="abcdef1"),
            mock.patch.object(finish_cmd, "_run_command", side_effect=fake_run),
        ):
            rc = finish_cmd._resume_writer(
                "writer-run5", body, [("PR body", "fix")], self.ws, self.runs
            )
        self.assertEqual(rc, 0)
        self.assertIn("--foreground", seen["argv"])

    def test_review_resume_brief_uses_paths_and_diff_not_old_full_texts(self):
        self.finish_run("rv")
        run_json = self.runs / "rv" / "run.json"
        data = json.loads(run_json.read_text(encoding="utf-8"))
        data.update({
            "group": "review", "task_role": "reviewer",
            "review_sequence": {"k": 1, "m": 1},
        })
        run_json.write_text(json.dumps(data), encoding="utf-8")
        (self.runs / "rv" / "turns" / "001" / "brief.md").write_text(
            "## Goal\nReview again\n## Why\nOriginal review body\n", encoding="utf-8"
        )
        brief = self.tmp / "review-next.md"
        brief.write_text(
            "## Goal\nReview again\n## Why\n续审：上一轮的结论不算数\n"
            "## Current state\nReady\n## Completion criteria\n- Checked\n"
            "## Validation\nbreadth: smallest\n",
            encoding="utf-8",
        )
        res = self.cli("resume", "--id", "rv", "--brief", str(brief), "--why", "re-review",
                       "--runs-dir", str(self.runs), "--no-account-check", "--no-guard",
                       "--foreground")
        self.assertEqual(res.returncode, 0, res.stderr)
        prompt = (self.runs / "rv" / "turns" / "002" / "brief.md").read_text(encoding="utf-8")
        prev_copy = self.ws / "resume-turn-002-previous-result.json"
        rule_copy = self.ws / "resume-turn-002-review-verdict.md"
        self.assertIn(prev_copy.as_posix(), prompt)
        self.assertIn(rule_copy.as_posix(), prompt)
        self.assertIn("Reply 1", prev_copy.read_text(encoding="utf-8"))
        self.assertTrue(rule_copy.read_text(encoding="utf-8").strip())
        self.assertNotIn("对抗式回归审查", prompt)
        self.assertNotIn("每条问题必须标明按项目真实使用路径分的档位", prompt)
        self.assertNotIn("Reply 1", prompt)
        self.assertNotIn("Original review body", prompt)

    def test_resume_detach_rejects_unsafe_run_id_before_writing(self):
        self.runs.mkdir()
        outside = self.tmp / "evil"
        outside.mkdir()
        request = outside / "resume.request.json"
        request.write_text("IMPORTANT USER FILE", encoding="utf-8")
        res = self.cli("resume", "--id", "../evil", "--brief", str(self.next), "--why", "t",
                       "--runs-dir", str(self.runs), "--no-account-check", "--no-guard", "--detach")
        self.assertEqual(res.returncode, 2, res.stderr)
        self.assertEqual(request.read_text(encoding="utf-8"), "IMPORTANT USER FILE")
        self.assertFalse((outside / "host.log").exists())
