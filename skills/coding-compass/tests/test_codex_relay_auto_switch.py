"""Tests for default auto relay switching on relay failures."""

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

import test_codex_failover as fixture  # noqa: E402
from helpers import slow  # noqa: E402


class CodexRelayAutoSwitchTest(unittest.TestCase):
    setUp = fixture.CodexFailoverTest.setUp
    tearDown = fixture.CodexFailoverTest.tearDown
    _accounts = fixture.CodexFailoverTest._accounts
    _env = fixture.CodexFailoverTest._env
    _execute = fixture.CodexFailoverTest._execute
    _records = fixture.CodexFailoverTest._records

    def _execute_balance_failure(self, failed_profiles, thread_first=False):
        fake = self.tmp / "relay_balance_codex.py"
        fake.write_text("""#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
raw_input = sys.stdin.buffer.read()
rec_path = os.environ.get("FAKE_CODEX_RECORD")
if rec_path:
    with open(rec_path, "a", encoding="utf-8") as f:
        f.write(json.dumps({"args": args, "stdin_hex": raw_input.hex()}) + "\\n")
profile = args[args.index("-p") + 1] if "-p" in args else None
failed = {item for item in os.environ.get("FAKE_RELAY_BALANCE_FAIL", "").split(",") if item}
thread_id = "thread-relay-" + (profile or "official")
if profile in failed:
    if os.environ.get("FAKE_RELAY_THREAD_FIRST") == "1":
        print(json.dumps({"type": "thread.started", "thread_id": thread_id}), flush=True)
    sys.stderr.write('unexpected status 403 Forbidden: {"code":"INSUFFICIENT_BALANCE","message":"Your account has an insufficient balance."}\\n')
    sys.exit(1)
print(json.dumps({"type": "thread.started", "thread_id": thread_id}), flush=True)
print(json.dumps({"type": "item.completed", "item": {"id": "m", "type": "agent_message", "text": "relay ok on " + str(profile)}}, ensure_ascii=False), flush=True)
print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 1, "cached_input_tokens": 0, "output_tokens": 1}}), flush=True)
""", encoding="utf-8")
        self._accounts([("acct-a", "ws-1", 100, None), ("acct-b", "ws-2", 100, None)])
        env = self._env(
            CODEX_BIN=f"{sys.executable} {fake}",
            CODEX_FAILOVER_FALLBACK_PROFILES="p1,p2",
            CODEX_FAILOVER_WAIT_MINUTES="0",
            AGY_TASK_AUTO_COMMIT="0",
            FAKE_RELAY_BALANCE_FAIL=failed_profiles,
            FAKE_RELAY_THREAD_FIRST="1" if thread_first else "0",
        )
        env["HOME"] = str(self.home)
        env["USERPROFILE"] = str(self.home)
        run_json = self.tmp / "run.json"
        run_json.write_text("{}", encoding="utf-8")
        limits = {"profiles": ["p1", "p2"], "max_per_profile": 2}
        with mock.patch("agy_task.agent_config.get_agent_limits", return_value=limits):
            outcome, _ = self._execute(env, run_json=run_json)
        profiles = [record["args"][record["args"].index("-p") + 1]
                    if "-p" in record["args"] else None for record in self._records()]
        return outcome, profiles, json.loads(run_json.read_text(encoding="utf-8"))

    @slow
    def test_default_auto_switches_relay_on_balance_failure(self):
        outcome, profiles, meta = self._execute_balance_failure("p1")
        self.assertEqual((outcome.exit_code, profiles, meta.get("profile"), meta.get("provider")),
                         (0, ["p1", "p2"], "p2", "custom"))

    @slow
    def test_default_auto_switches_relay_after_thread_started_failure(self):
        outcome, profiles, meta = self._execute_balance_failure("p1", thread_first=True)
        self.assertEqual((outcome.exit_code, profiles, meta.get("profile"), meta.get("provider")),
                         (0, ["p1", "p2"], "p2", "custom"))

    @slow
    def test_default_auto_stops_when_all_relays_fail(self):
        outcome, profiles, _ = self._execute_balance_failure("p1,p2", thread_first=True)
        self.assertNotEqual(outcome.exit_code, 0)
        self.assertEqual(profiles, ["p1", "p2"])


if __name__ == "__main__":
    unittest.main()
