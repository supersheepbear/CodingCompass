"""Boundary tests for relay resume slots, handoff deadline, and official availability."""

import contextlib
import importlib
import io
import json
import os
import sys
import threading
import time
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
turn_cases = importlib.import_module("test_codex_channel")
cli = importlib.import_module("agy_task.cli")
codex_failover = importlib.import_module("agy_task.codex_failover")
spawn = importlib.import_module("agy_task.spawn")

TIMEOUT_FAKE = """#!/usr/bin/env python3
import json, os, sys
import time
from pathlib import Path
args = sys.argv[1:]
raw = sys.stdin.buffer.read()
record = os.environ.get("FAKE_CODEX_RECORD")
if record:
    with open(record, "a", encoding="utf-8") as handle:
        handle.write(json.dumps({"args": args, "stdin_hex": raw.hex()}) + "\\n")
out_file = None
for index, arg in enumerate(args):
    if arg in ("-o", "--output-last-message") and index + 1 < len(args):
        out_file = Path(args[index + 1])
thread = "thread-timeout"
if "resume" in args:
    at = args.index("resume")
    if at + 1 < len(args):
        thread = args[at + 1]
print(json.dumps({"type": "thread.started", "thread_id": thread}), flush=True)
if "resume" in args:
    time.sleep(float(os.environ.get("FAKE_RESUME_SLEEP", "0")))
    sys.stderr.write("invalid_encrypted_content\\n")
    sys.exit(1)
time.sleep(float(os.environ.get("FAKE_NEW_SLEEP", "0")))
if out_file:
    out_file.write_text("done", encoding="utf-8")
sys.exit(0)
"""


class CodexChannelResumeTest(unittest.TestCase):
    setUp = fixture.CodexFailoverTest.setUp
    tearDown = fixture.CodexFailoverTest.tearDown
    _accounts = fixture.CodexFailoverTest._accounts
    _env = fixture.CodexFailoverTest._env
    _running = fixture.CodexFailoverTest._running
    _execute_channel = turn_cases.CodexChannelTurnTest._execute_channel
    _raw_records = turn_cases.CodexChannelTurnTest._raw_records

    def _relay_run(self, profile="p-test"):
        run_json = self.tmp / "run.json"
        run_json.write_text(json.dumps({
            "provider": "custom", "profile": profile, "account": profile,
        }), encoding="utf-8")
        return run_json

    def test_relay_resume_full_profile_hands_off_to_other_relay(self):
        self._accounts([("a", "ws-1", 10, None)])
        self._running("busy-1", "p1")
        self._running("busy-2", "p1")
        run_json = self._relay_run("p1")
        profiles = ["p1", "p2"]
        with mock.patch("agy_task.agent_config.get_agent_limits",
                        return_value={"profiles": profiles, "max_per_profile": 2}):
            outcome = self._execute_channel(
                self._env(), "relay", run_json=run_json,
                current_cid="relay-thread", profile="p1",
            )
        self.assertEqual(outcome.exit_code, 0)
        records = self._raw_records()
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["args"][:2], ["-p", "p2"])
        self.assertNotIn("resume", records[0]["args"])

    def test_relay_resume_removed_profile_uses_configured_relay(self):
        self._accounts([("a", "ws-1", 10, None)])
        run_json = self._relay_run("old-relay")
        with mock.patch("agy_task.agent_config.get_agent_limits",
                        return_value={"profiles": ["p-other"], "max_per_profile": 2}):
            outcome = self._execute_channel(
                self._env(), "relay", run_json=run_json,
                current_cid="relay-thread", profile="old-relay",
            )
        self.assertEqual(outcome.exit_code, 0)
        records = self._raw_records()
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["args"][:2], ["-p", "p-other"])
        self.assertNotIn("resume", records[0]["args"])

    def test_relay_resume_without_any_slot_is_a_clear_error(self):
        self._accounts([("a", "ws-1", 10, None)])
        self._running("busy-1", "p1")
        self._running("busy-2", "p1")
        run_json = self._relay_run("p1")
        with mock.patch("agy_task.agent_config.get_agent_limits",
                        return_value={"profiles": ["p1"], "max_per_profile": 2}):
            outcome = self._execute_channel(
                self._env(), "relay", run_json=run_json,
                current_cid="relay-thread", profile="p1",
            )
        self.assertEqual((outcome.exit_code, outcome.error), (127, "relay_capacity_full"))
        self.assertEqual(self._raw_records(), [])

    def test_relay_handoff_uses_remaining_timeout(self):
        self.fake_codex.write_text(TIMEOUT_FAKE, encoding="utf-8")
        self._accounts([("a", "ws-1", 10, None)])
        run_json = self._relay_run()
        timeout_sec = 5.0
        resume_sleep = 1.0
        env = self._env(FAKE_RESUME_SLEEP=str(resume_sleep), FAKE_NEW_SLEEP="6.0")
        handoff_timeouts = []
        real_run_service = codex_failover._run_service
        def record_handoff_timeout(cmd, cwd, env, processor, stderr_file, timeout_sec, *args, **kwargs):
            handoff_timeouts.append(timeout_sec)
            return real_run_service(cmd, cwd, env, processor, stderr_file, timeout_sec, *args, **kwargs)
        with mock.patch.object(codex_failover, "_run_service", side_effect=record_handoff_timeout):
            outcome = self._execute_channel(
                env, "relay", run_json=run_json,
                current_cid="relay-thread", profile="p-test", timeout_sec=timeout_sec,
            )
        self.assertTrue(outcome.timed_out)
        self.assertEqual(outcome.exit_code, 124)
        records = self._raw_records()
        self.assertEqual(len(records), 2)
        self.assertIn("resume", records[0]["args"])
        self.assertNotIn("resume", records[1]["args"])
        self.assertEqual(len(handoff_timeouts), 1)
        self.assertGreater(handoff_timeouts[0], 0)
        self.assertLessEqual(handoff_timeouts[0], timeout_sec - resume_sleep + 0.3)

    def test_relay_resume_lock_wait_past_deadline_times_out_without_launch(self):
        from agy_task.accounts import AccountLock
        self._accounts([("a", "ws-1", 10, None)])
        run_json = self._relay_run()
        lock = AccountLock(self.runs / "_relay", "holder")
        self.assertTrue(lock.acquire(timeout=0))
        self.addCleanup(lock.release)

        def release_later():
            time.sleep(1.3)
            lock.release()

        thread = threading.Thread(target=release_later)
        thread.start()
        try:
            outcome = self._execute_channel(
                self._env(), "relay", run_json=run_json,
                current_cid="relay-thread", profile="p-test", timeout_sec=1.1,
            )
        finally:
            thread.join()
        self.assertTrue(outcome.timed_out)
        self.assertEqual(outcome.exit_code, 124)
        self.assertEqual(self._raw_records(), [])

    def test_official_with_accounts_pins_official_provider(self):
        self._accounts([("a", "ws-1", 10, None)])
        run_json = self.tmp / "run.json"
        run_json.write_text("{}", encoding="utf-8")
        outcome = self._execute_channel(self._env(), "official", run_json=run_json)
        self.assertEqual(outcome.exit_code, 0)
        records = self._raw_records()
        self.assertEqual(len(records), 1)
        self.assertIn("model_provider=openai", records[0]["args"])
        self.assertNotIn("-p", records[0]["args"])
        self.assertEqual(json.loads(run_json.read_text(encoding="utf-8")).get("provider"), "openai")

    def test_official_missing_quota_tool_still_pins_official_provider(self):
        self._accounts([])
        run_json = self.tmp / "run.json"
        run_json.write_text("{}", encoding="utf-8")
        env = self._env(CODEX_PICK_CODEX_AUTH=str(self.tmp / "missing-auth"))
        outcome = self._execute_channel(env, "official", run_json=run_json)
        self.assertEqual(outcome.exit_code, 0)
        records = self._raw_records()
        self.assertEqual(len(records), 1)
        self.assertIn("model_provider=openai", records[0]["args"])
        self.assertNotIn("-p", records[0]["args"])

    def test_official_preflight_failure_does_not_create_ticket(self):
        body = self.tmp / "ticket-body.md"
        body.write_text("## 结果\n给人看的正文。\n", encoding="utf-8")
        args = cli.build_parser().parse_args([
            "spawn", "--id", "no-ticket-on-refusal", "--brief", str(self.brief),
            "--cwd", str(self.workspace), "--why", "channel preflight",
            "--runs-dir", str(self.runs), "--agent", "codex", "--group", "smoke",
            "--timeout", "10m", "--codex-channel", "official",
            "--new-ticket", "拒绝时不建工单", "--ticket-body", str(body),
        ])
        stderr = io.StringIO()
        with mock.patch.dict(os.environ, {"CODEX_FAILOVER": "0"}), \
                mock.patch("agy_task.spawn.create_new_ticket_if_requested") as create, \
                mock.patch("agy_task.spawn.run_headless_agy") as run, \
                contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit) as ctx:
            spawn.cmd_spawn(args)
        self.assertEqual(ctx.exception.code, 2)
        self.assertIn("official_channel_requires_failover", stderr.getvalue())
        create.assert_not_called()
        run.assert_not_called()

    def test_official_requires_failover_service(self):
        run_json = self.tmp / "run.json"
        run_json.write_text("{}", encoding="utf-8")
        outcome = self._execute_channel(
            self._env(CODEX_FAILOVER="0"), "official", run_json=run_json,
        )
        self.assertEqual((outcome.exit_code, outcome.error),
                         (2, "official_channel_requires_failover"))
        self.assertEqual(self._raw_records(), [])

    def test_official_service_setup_failure_does_not_start_relay(self):
        codex_failover._api()
        import codex_pick
        self._accounts([("a", "ws-1", 10, None)])
        run_json = self.tmp / "run.json"
        run_json.write_text("{}", encoding="utf-8")
        with mock.patch.object(codex_pick, "create_service", side_effect=OSError("boom")):
            outcome = self._execute_channel(
                self._env(), "official", run_json=run_json,
            )
        self.assertEqual((outcome.exit_code, outcome.error),
                         (2, "official_channel_service_failed"))
        self.assertEqual(self._raw_records(), [])
        self.assertNotIn("provider", json.loads(run_json.read_text(encoding="utf-8")))


if __name__ == "__main__":
    unittest.main()
