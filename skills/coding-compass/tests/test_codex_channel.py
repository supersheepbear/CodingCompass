"""Tests for the explicit codex official/relay channel option."""

import contextlib
import importlib
import io
import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

os.environ["CODING_COMPASS_TEST"] = "1"
os.environ.setdefault("AGY_TASK_BRIEF_CHECK", "0")

TESTS_DIR = Path(__file__).resolve().parent
SCRIPTS_DIR = TESTS_DIR.parent / "scripts"
for _path in (SCRIPTS_DIR, TESTS_DIR):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

fixture = importlib.import_module("test_codex_failover")
cli = importlib.import_module("agy_task.cli")
codex_failover = importlib.import_module("agy_task.codex_failover")
runner = importlib.import_module("agy_task.runner")
spawn = importlib.import_module("agy_task.spawn")


class CodexChannelTurnTest(unittest.TestCase):
    setUp = fixture.CodexFailoverTest.setUp
    tearDown = fixture.CodexFailoverTest.tearDown
    _accounts = fixture.CodexFailoverTest._accounts
    _env = fixture.CodexFailoverTest._env
    _records = fixture.CodexFailoverTest._records
    _running = fixture.CodexFailoverTest._running

    def _execute_channel(self, env, channel, run_json=None, timeout_sec=20.0,
                         current_cid=None, profile=None):
        backend = runner.get_backend("codex")
        processor = runner.StreamProcessor(
            task_id="t5", run_dir=self.tmp, output_dir=self.turn,
            cwd=self.workspace, backend=backend,
        )
        if run_json is None:
            run_json = self.tmp / "channel-run.json"
        data = {}
        try:
            data = json.loads(run_json.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        data["codex_channel"] = channel
        run_json.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        with mock.patch.dict(os.environ, env, clear=False):
            cmd = backend.build_cmd(
                prompt="中文任务" * 11000 + "\r\nB3-FINAL-SENTINEL", current_cid=current_cid,
                json_schema_file=None, timeout_sec=None, model="gpt-6.1-sol", effort=None,
                cwd=self.workspace, run_dir=self.tmp, turn_dir=self.turn, profile=profile,
                official=channel == "official",
            )
            outcome = codex_failover.execute_turn(
                active=True, agent="codex", cmd=cmd, cwd=self.workspace, env=env,
                processor=processor, stderr_file=self.turn / "stderr.txt",
                timeout_sec=timeout_sec, on_started=None, pid_file=None,
                resume_cid=current_cid, run_json_path=run_json, task_id="t5", runs_dir=self.runs,
                legacy=runner._execute_turn_proc,
                stdin_path=self.turn / "brief.md",
            )
        return outcome

    def test_auto_keeps_official_first(self):
        self._accounts([("a", "ws-1", 10, None), ("b", "ws-2", 20, None)])
        run_json = self.tmp / "run.json"
        run_json.write_text("{}", encoding="utf-8")
        outcome = self._execute_channel(self._env(), "auto", run_json=run_json)
        self.assertEqual(outcome.exit_code, 0)
        meta = json.loads(run_json.read_text(encoding="utf-8"))
        self.assertEqual(meta.get("provider"), "openai")
        records = self._records()
        self.assertEqual(len(records), 1)
        self.assertNotIn("-p", records[0]["args"])

    def test_auto_official_exhaustion_hands_off_to_new_relay_session(self):
        self._accounts([("a", "ws-1", 10, None)])
        run_json = self.tmp / "run.json"
        run_json.write_text("{}", encoding="utf-8")
        env = self._env(FAKE_CODEX_QUOTA_FIRST="1")
        outcome = self._execute_channel(env, "auto", run_json=run_json)
        self.assertEqual(outcome.exit_code, 0)
        records = self._raw_records()
        self.assertEqual(len(records), 2)
        self.assertNotIn("resume", records[0]["args"])
        self.assertNotIn("resume", records[1]["args"])
        self.assertEqual(records[1]["args"][:2], ["-p", "p-test"])
        sent = bytes.fromhex(records[1]["stdin_hex"]).decode("utf-8")
        self.assertIn("交接摘要", sent)
        meta = json.loads(run_json.read_text(encoding="utf-8"))
        self.assertEqual(meta.get("provider"), "custom")
        self.assertEqual(meta.get("profile"), "p-test")

    def test_official_only_does_not_fall_back_to_relay(self):
        self._accounts([("a", "ws-1", 100, None), ("b", "ws-2", 100, None)])
        run_json = self.tmp / "run.json"
        run_json.write_text("{}", encoding="utf-8")
        outcome = self._execute_channel(self._env(), "official", run_json=run_json)
        self.assertNotEqual(outcome.exit_code, 0)
        self.assertEqual(outcome.error, "official_channel_unavailable")
        self.assertEqual(self._records(), [])

    def test_relay_skips_official_and_uses_configured_profile(self):
        self._accounts([("a", "ws-1", 10, None)])
        run_json = self.tmp / "run.json"
        run_json.write_text("{}", encoding="utf-8")
        outcome = self._execute_channel(self._env(), "relay", run_json=run_json)
        self.assertEqual(outcome.exit_code, 0)
        meta = json.loads(run_json.read_text(encoding="utf-8"))
        self.assertEqual(meta.get("provider"), "custom")
        self.assertEqual(meta.get("profile"), "p-test")
        records = self._records()
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["args"][:2], ["-p", "p-test"])
        self.assertNotIn("model_provider=openai", records[0]["args"])

    def _raw_records(self):
        if not self.record.is_file():
            return []
        return [json.loads(line) for line in self.record.read_text(encoding="utf-8").splitlines() if line]

    def test_relay_resume_from_official_hands_off_to_new_session(self):
        self._accounts([("a", "ws-1", 10, None)])
        run_json = self.tmp / "run.json"
        run_json.write_text(json.dumps({
            "provider": "openai", "account": "acct_0123456789abcdef",
            "selected_login": "acct_1000000000000000",
        }), encoding="utf-8")
        outcome = self._execute_channel(
            self._env(), "relay", run_json=run_json, current_cid="official-thread",
        )
        self.assertEqual(outcome.exit_code, 0)
        records = self._raw_records()
        self.assertEqual(len(records), 1)
        self.assertNotIn("resume", records[0]["args"])
        self.assertEqual(records[0]["args"][:2], ["-p", "p-test"])
        sent = bytes.fromhex(records[0]["stdin_hex"]).decode("utf-8")
        self.assertIn("交接摘要", sent)
        self.assertIn("请接手下面的任务", sent)
        meta = json.loads(run_json.read_text(encoding="utf-8"))
        self.assertEqual(meta.get("profile"), "p-test")
        self.assertEqual(meta.get("conversation_id"), "thread-t5")

    def test_relay_resume_stays_on_same_relay_profile_and_conversation(self):
        self._accounts([("a", "ws-1", 10, None)])
        run_json = self.tmp / "run.json"
        run_json.write_text(json.dumps({
            "provider": "custom", "profile": "p-test", "account": "p-test",
            "selected_login": "acct_1000000000000000",
        }), encoding="utf-8")
        outcome = self._execute_channel(
            self._env(), "relay", run_json=run_json,
            current_cid="relay-thread", profile="p-test",
        )
        self.assertEqual(outcome.exit_code, 0)
        records = self._raw_records()
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["args"][:2], ["-p", "p-test"])
        self.assertIn("resume", records[0]["args"])
        self.assertIn("relay-thread", records[0]["args"])

    def test_relay_resume_failure_hands_off_to_new_relay_session(self):
        self._accounts([("a", "ws-1", 10, None)])
        run_json = self.tmp / "run.json"
        run_json.write_text(json.dumps({
            "provider": "custom", "profile": "p-test", "account": "p-test",
        }), encoding="utf-8")
        env = self._env(FAKE_CODEX_RELAY_RESUME_FAIL="1")
        outcome = self._execute_channel(
            env, "relay", run_json=run_json,
            current_cid="relay-thread", profile="p-test",
        )
        self.assertEqual(outcome.exit_code, 0)
        records = self._raw_records()
        self.assertEqual(len(records), 2)
        self.assertIn("resume", records[0]["args"])
        self.assertNotIn("resume", records[1]["args"])
        self.assertEqual(records[1]["args"][:2], ["-p", "p-test"])
        sent = bytes.fromhex(records[1]["stdin_hex"]).decode("utf-8")
        self.assertIn("交接摘要", sent)

    def test_relay_quota_failure_switches_to_next_profile(self):
        self._accounts([("a", "ws-1", 10, None)])
        run_json = self.tmp / "run.json"
        run_json.write_text("{}", encoding="utf-8")
        profiles = ["p1", "p2"]
        env = self._env(FAKE_CODEX_QUOTA_FIRST="1")
        with mock.patch("agy_task.agent_config.get_agent_limits",
                        return_value={"profiles": profiles, "max_per_profile": 2}):
            outcome = self._execute_channel(env, "relay", run_json=run_json)
        self.assertEqual(outcome.exit_code, 0)
        records = self._records()
        self.assertEqual(len(records), 2)
        self.assertEqual(records[0]["args"][:2], ["-p", "p1"])
        self.assertEqual(records[1]["args"][:2], ["-p", "p2"])
        self.assertNotIn("resume", records[0]["args"])
        self.assertNotIn("resume", records[1]["args"])
        meta = json.loads(run_json.read_text(encoding="utf-8"))
        self.assertEqual(meta.get("profile"), "p2")

    def test_relay_reports_empty_profile_list_with_official_account_metadata(self):
        run_json = self.tmp / "run.json"
        run_json.write_text(json.dumps({
            "provider": "openai", "account": "acct_0123456789abcdef",
            "selected_login": "acct_1000000000000000",
        }), encoding="utf-8")
        with mock.patch("agy_task.agent_config.get_agent_limits",
                        return_value={"profiles": [], "max_per_profile": 2}):
            outcome = self._execute_channel(
                self._env(), "relay", run_json=run_json, current_cid="official-thread",
            )
        self.assertEqual((outcome.exit_code, outcome.error), (127, "relay_capacity_full"))
        self.assertEqual(self._records(), [])

    def test_relay_reports_full_profile_pool(self):
        self._accounts([("a", "ws-1", 10, None)])
        self._running("relay-a", "p-test")
        self._running("relay-b", "p-test")
        outcome = self._execute_channel(self._env(), "relay")
        self.assertEqual((outcome.exit_code, outcome.error), (127, "relay_capacity_full"))
        self.assertEqual(self._records(), [])


class CodexChannelCliTest(unittest.TestCase):
    setUp = fixture.CodexFailoverTest.setUp
    tearDown = fixture.CodexFailoverTest.tearDown

    def _local_channel(self, value):
        config = self.home / ".config" / "compass" / "local.json"
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(json.dumps({"schema_version": 1, "codex_channel": value}), encoding="utf-8")
        return mock.patch.dict(os.environ, {"HOME": str(self.home), "USERPROFILE": str(self.home)})

    def test_spawn_uses_local_default_and_explicit_channel_wins(self):
        parser = cli.build_parser()
        cases = (("relay-default", None, "relay"), ("official-explicit", "official", "official"))
        with self._local_channel("relay"):
            for task_id, explicit, expected in cases:
                cwd = self.workspace / task_id
                cwd.mkdir()
                args = parser.parse_args([
                    "spawn", "--id", task_id, "--brief", str(self.brief),
                    "--cwd", str(cwd), "--why", "channel default",
                    "--runs-dir", str(self.runs), "--agent", "codex", "--group", "smoke",
                    "--timeout", "10m", "--foreground",
                    *(["--codex-channel", explicit] if explicit else []),
                ])
                with self.subTest(case=task_id), \
                        mock.patch("agy_task.codex_failover.enabled", return_value=True), \
                        mock.patch("agy_task.spawn.run_headless_agy", return_value=0):
                    with self.assertRaises(SystemExit) as ctx:
                        spawn.cmd_spawn(args)
                self.assertEqual(ctx.exception.code, 0)
                data = json.loads((self.runs / task_id / "run.json").read_text(encoding="utf-8"))
                self.assertEqual(data["codex_channel"], expected)

    def test_invalid_local_channel_reports_field_and_exits_two(self):
        args = cli.build_parser().parse_args([
            "spawn", "--id", "bad-local-channel", "--brief", str(self.brief),
            "--cwd", str(self.workspace), "--why", "channel default",
            "--runs-dir", str(self.runs), "--agent", "codex", "--group", "smoke",
        ])
        stderr = io.StringIO()
        with self._local_channel("bogus"), \
                mock.patch("agy_task.spawn.run_headless_agy") as run, \
                contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit) as ctx:
            spawn.cmd_spawn(args)
        self.assertEqual(ctx.exception.code, 2)
        self.assertIn("codex_channel must be auto, official, or relay", stderr.getvalue())
        run.assert_not_called()

    def test_resume_uses_local_channel_when_record_has_none(self):
        run_dir = self.runs / "local-channel-resume"
        run_dir.mkdir()
        (run_dir / "run.json").write_text(json.dumps({
            "agent": "codex", "model": "gpt-6.1-sol", "conversation_id": "thread-local",
            "cwd": str(self.workspace), "group": "smoke",
        }), encoding="utf-8")
        args = cli.build_parser().parse_args([
            "resume", "--id", "local-channel-resume", "--brief", "continue",
            "--why", "local channel", "--runs-dir", str(self.runs), "--timeout", "10m",
            "--foreground",
        ])
        with self._local_channel("relay"), \
                mock.patch("agy_task.spawn.run_headless_agy", return_value=0), \
                self.assertRaises(SystemExit) as ctx:
            spawn.cmd_resume(args)
        self.assertEqual(ctx.exception.code, 0)
        data = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(data["codex_channel"], "relay")

    def test_spawn_rejects_unknown_channel_value(self):
        args = cli.build_parser().parse_args([
            "spawn", "--id", "bad-channel", "--brief", str(self.brief),
            "--cwd", str(self.workspace), "--why", "channel test",
            "--runs-dir", str(self.runs), "--agent", "codex", "--group", "smoke",
            "--codex-channel", "bogus",
        ])
        stderr = io.StringIO()
        with mock.patch("agy_task.spawn.run_headless_agy") as run, \
                contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit) as ctx:
            spawn.cmd_spawn(args)
        self.assertEqual(ctx.exception.code, 2)
        self.assertIn("--codex-channel must be auto, official, or relay", stderr.getvalue())
        run.assert_not_called()

    def test_spawn_rejects_channel_for_other_agent(self):
        parser = cli.build_parser()
        args = parser.parse_args([
            "spawn", "--id", "non-codex", "--brief", str(self.brief),
            "--cwd", str(self.workspace), "--why", "channel test",
            "--runs-dir", str(self.runs), "--agent", "pi", "--group", "smoke",
            "--codex-channel", "relay",
        ])
        stderr = io.StringIO()
        with mock.patch("agy_task.spawn.run_headless_agy") as run, \
                contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit) as ctx:
            spawn.cmd_spawn(args)
        self.assertEqual(ctx.exception.code, 2)
        self.assertIn("--codex-channel only applies to codex", stderr.getvalue())
        run.assert_not_called()

    def test_resume_rejects_channel_for_other_agent(self):
        run_dir = self.runs / "non-codex-resume"
        run_dir.mkdir()
        (run_dir / "run.json").write_text(json.dumps({
            "agent": "agy", "model": "gemini-3.8-flash-high",
            "conversation_id": "thread-agy", "cwd": str(self.workspace),
        }), encoding="utf-8")
        args = cli.build_parser().parse_args([
            "resume", "--id", "non-codex-resume", "--brief", "continue",
            "--why", "channel test", "--runs-dir", str(self.runs),
            "--timeout", "10m", "--codex-channel", "official", "--foreground",
        ])
        stderr = io.StringIO()
        with mock.patch("agy_task.spawn.run_headless_agy") as run, \
                contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit) as ctx:
            spawn.cmd_resume(args)
        self.assertEqual(ctx.exception.code, 2)
        self.assertIn("--codex-channel only applies to codex", stderr.getvalue())
        run.assert_not_called()

    def test_resume_inherits_and_overrides_channel(self):
        run_dir = self.runs / "channel-run"
        (run_dir / "turns" / "001").mkdir(parents=True)
        (run_dir / "turns" / "001" / "brief.md").write_text("## Goal\nold\n", encoding="utf-8")
        run_json = run_dir / "run.json"
        run_json.write_text(json.dumps({
            "agent": "codex", "backend": "codex", "model": "gpt-6.1-sol",
            "conversation_id": "thread-channel", "cwd": str(self.workspace),
            "group": "smoke", "codex_channel": "relay",
        }), encoding="utf-8")
        parser = cli.build_parser()
        inherited = parser.parse_args([
            "resume", "--id", "channel-run", "--brief", "continue",
            "--why", "inherit", "--runs-dir", str(self.runs), "--timeout", "10m",
            "--foreground",
        ])
        with mock.patch("agy_task.spawn.run_headless_agy", return_value=0) as run, \
                self.assertRaises(SystemExit) as ctx:
            spawn.cmd_resume(inherited)
        self.assertEqual(ctx.exception.code, 0)
        run.assert_called_once()
        self.assertEqual(json.loads(run_json.read_text(encoding="utf-8"))["codex_channel"], "relay")

        overridden = parser.parse_args([
            "resume", "--id", "channel-run", "--brief", "continue",
            "--why", "override", "--runs-dir", str(self.runs), "--timeout", "10m",
            "--codex-channel", "official", "--foreground",
        ])
        with mock.patch("agy_task.spawn.run_headless_agy", return_value=0) as run, \
                self.assertRaises(SystemExit) as ctx:
            spawn.cmd_resume(overridden)
        self.assertEqual(ctx.exception.code, 0)
        run.assert_called_once()
        self.assertEqual(json.loads(run_json.read_text(encoding="utf-8"))["codex_channel"], "official")

    def test_spawn_and_resume_warn_when_timeout_missing(self):
        parser = cli.build_parser()
        args = parser.parse_args([
            "spawn", "--id", "no-timeout", "--brief", str(self.brief),
            "--cwd", str(self.workspace), "--why", "warning test",
            "--runs-dir", str(self.runs), "--agent", "codex", "--group", "smoke",
        ])
        stderr = io.StringIO()
        with mock.patch.dict(os.environ, {"CODEX_FAILOVER": "1"}), \
                mock.patch("agy_task.codex_failover.enabled", return_value=True), \
                mock.patch("agy_task.spawn.run_headless_agy", return_value=0), \
                contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit) as ctx:
            spawn.cmd_spawn(args)
        self.assertEqual(ctx.exception.code, 0)
        self.assertIn("--timeout not set", stderr.getvalue())

        resume_workspace = self.tmp / "resume workspace"
        resume_workspace.mkdir()
        run_dir = self.runs / "resume-no-timeout"
        run_dir.mkdir()
        (run_dir / "run.json").write_text(json.dumps({
            "agent": "codex", "model": "gpt-6.1-sol", "conversation_id": "thread-1",
            "cwd": str(resume_workspace), "group": "smoke",
        }), encoding="utf-8")
        resume = parser.parse_args([
            "resume", "--id", "resume-no-timeout", "--brief", "continue",
            "--why", "warning test", "--runs-dir", str(self.runs),
            "--foreground",
        ])
        stderr = io.StringIO()
        with mock.patch("agy_task.spawn.run_headless_agy", return_value=0), \
                contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit) as ctx:
            spawn.cmd_resume(resume)
        self.assertEqual(ctx.exception.code, 0)
        self.assertIn("--timeout not set", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
