"""Codex approval-policy failure retries once on the relay channel."""

import importlib
import json
import os
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

os.environ["CODING_COMPASS_TEST"] = "1"
os.environ.setdefault("AGY_TASK_BRIEF_CHECK", "0")
for _v in ("AGY_TASK_RUN_ID", "AGY_TASK_RUNS_DIR"):
    os.environ.pop(_v, None)

TESTS_DIR = Path(__file__).resolve().parent
SCRIPTS_DIR = TESTS_DIR.parent / "scripts"
for _path in (SCRIPTS_DIR, TESTS_DIR):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

fixture = importlib.import_module("test_codex_failover")
runner = importlib.import_module("agy_task.runner")

APPROVAL_ERROR = (
    "This thread is configured to ask a human for approval. "
    "codex exec immediately rejects approval requests."
)

FAKE_APPROVAL_CODEX = """#!/usr/bin/env python3
import json, os, sys, time
from pathlib import Path
mode = os.environ.get("FAKE_APPROVAL_MODE", "success")
args = sys.argv[1:]
sys.stdin.buffer.read()
record = Path(os.environ["FAKE_CODEX_RECORD"])
with record.open("a", encoding="utf-8") as handle:
    handle.write(json.dumps({"args": args, "relay": "-p" in args}) + "\\n")
count = len(record.read_text(encoding="utf-8").splitlines()) - 1
if count > 0 and os.environ.get("FAKE_APPROVAL_RETRY_SLEEP"):
    time.sleep(float(os.environ["FAKE_APPROVAL_RETRY_SLEEP"]))
out_file = None
for index, arg in enumerate(args):
    if arg in ("-o", "--output-last-message") and index + 1 < len(args):
        out_file = Path(args[index + 1])
        break
if mode in ("first", "event_first") and count > 0:
    mode = "success"
if mode == "event_first":
    print(json.dumps({"type": "item.completed", "item": {
        "id": "e1", "type": "error",
        "message": os.environ.get("FAKE_APPROVAL_ERROR", "approval error"),
    }}), flush=True)
    sys.exit(1)
if mode in ("first", "always"):
    sys.stderr.write(os.environ.get("FAKE_APPROVAL_ERROR", "approval error") + "\\n")
    sys.exit(1)
print(json.dumps({"type": "thread.started", "thread_id": "thread-approval"}))
if mode == "text":
    print(json.dumps({"type": "item.completed", "item": {
        "id": "i1", "type": "agent_message",
        "text": os.environ.get("FAKE_APPROVAL_ERROR", "approval error"),
    }}), flush=True)
    sys.exit(1)
reply = "Executing: probe | In scope: all | Out of scope: none | Validation: smallest | Authority: worker\\n\\n## Receipt\\n- Conclusion: completed"
print(json.dumps({"type": "item.completed", "item": {"id": "i1", "type": "agent_message", "text": reply}}))
print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 5}}))
if out_file:
    out_file.write_text(reply, encoding="utf-8")
sys.exit(0)
"""


class CodexApprovalRetryTest(unittest.TestCase):
    setUp = fixture.CodexFailoverTest.setUp
    tearDown = fixture.CodexFailoverTest.tearDown
    _accounts = fixture.CodexFailoverTest._accounts
    _env = fixture.CodexFailoverTest._env

    def setUp(self):
        fixture.CodexFailoverTest.setUp(self)
        self.fake_codex.write_text(FAKE_APPROVAL_CODEX, encoding="utf-8")
        self.fake_codex.chmod(0o755)

    def _records(self) -> list[dict]:
        if not self.record.is_file():
            return []
        return [json.loads(line) for line in self.record.read_text(encoding="utf-8").splitlines() if line]

    def _run(self, run_id: str, env: dict, *, channel: str | None = None) -> int:
        run_dir = self.runs / run_id
        if channel:
            run_dir.mkdir(parents=True, exist_ok=True)
            (run_dir / "run.json").write_text(json.dumps({
                "run_id": run_id, "codex_channel": channel,
            }), encoding="utf-8")
        return self._launch(run_id, env)

    def _launch(self, run_id: str, env: dict) -> int:
        with mock.patch.dict(os.environ, env, clear=False):
            return runner.run_headless_agy(
                run_id, "## Goal\nprobe\n## Why\napproval retry\n## Validation\nbreadth: smallest\n",
                self.workspace, runs_dir=self.runs, guard=False,
                no_account_check=True, agent="codex", model="gpt-6.2-sol", group="smoke",
            )

    def test_explicit_official_channel_does_not_switch_to_relay(self):
        self._accounts([("seat-a", "ws-1", 10, None), ("seat-b", "ws-2", 20, None)])
        env = self._env(
            FAKE_APPROVAL_MODE="event_first", FAKE_APPROVAL_ERROR=APPROVAL_ERROR,
            HOME=str(self.home), CODEX_FAILOVER="1", CODEX_FAILOVER_FALLBACK_PROFILES="p-test",
        )
        code = self._run("approval-official", env, channel="official")
        self.assertEqual(code, 1)
        records = self._records()
        self.assertEqual(len(records), 1)
        self.assertFalse(records[0]["relay"])
        run_dir = self.runs / "approval-official"
        meta = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(meta.get("codex_channel"), "official")
        self.assertFalse(meta.get("approval_fallbacks"))
        self.assertFalse((run_dir / "turns" / "002").exists())

    def test_stop_during_retry_leaves_single_turn_stopped(self):
        self._accounts([("seat-a", "ws-1", 10, None), ("seat-b", "ws-2", 20, None)])
        env = self._env(
            FAKE_APPROVAL_MODE="event_first", FAKE_APPROVAL_ERROR=APPROVAL_ERROR,
            FAKE_APPROVAL_RETRY_SLEEP="10", HOME=str(self.home),
            CODEX_FAILOVER="1", CODEX_FAILOVER_FALLBACK_PROFILES="p-test",
        )
        self.brief.write_text("## Goal\nprobe\n## Why\napproval stop\n", encoding="utf-8")
        argv = [
            sys.executable, str(SCRIPTS_DIR / "agy-task.py"), "spawn",
            "--id", "approval-stop", "--brief", str(self.brief),
            "--cwd", str(self.workspace), "--why", "approval stop",
            "--runs-dir", str(self.runs), "--agent", "codex",
            "--model", "gpt-6.2-sol", "--group", "smoke", "--no-guard",
        ]
        proc = subprocess.Popen(
            argv, cwd=str(self.workspace), env={**os.environ, **env},
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            deadline = time.monotonic() + 15
            while len(self._records()) < 2 and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertEqual(len(self._records()), 2)
            stopped = subprocess.run(
                [sys.executable, str(SCRIPTS_DIR / "agy-task.py"), "stop",
                 "--id", "approval-stop", "--runs-dir", str(self.runs),
                 "--why", "stop during approval retry"],
                cwd=str(self.workspace), env={**os.environ, **env},
                capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(stopped.returncode, 0, stopped.stderr)
            proc.communicate(timeout=15)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate()
        run_dir = self.runs / "approval-stop"
        result = json.loads((run_dir / "result.json").read_text(encoding="utf-8"))
        self.assertEqual(result.get("status"), "STOPPED")
        turn = json.loads((run_dir / "turns" / "001" / "result.json").read_text(encoding="utf-8"))
        self.assertEqual(turn.get("status"), "STOPPED")
        self.assertFalse((run_dir / "turns" / "002").exists())
        meta = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(meta.get("turn_count"), 1)

    def test_approval_error_retries_once_on_relay_then_succeeds(self):
        self._accounts([("seat-a", "ws-1", 10, None), ("seat-b", "ws-2", 20, None)])
        env = self._env(
            FAKE_APPROVAL_MODE="event_first", FAKE_APPROVAL_ERROR=APPROVAL_ERROR,
            HOME=str(self.home), CODEX_FAILOVER="1", CODEX_FAILOVER_FALLBACK_PROFILES="p-test",
        )
        code = self._run("approval-retry", env)
        self.assertEqual(code, 0)
        records = self._records()
        self.assertEqual(len(records), 2)
        self.assertFalse(records[0]["relay"])
        self.assertTrue(records[1]["relay"])
        run_dir = self.runs / "approval-retry"
        meta = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(meta.get("codex_channel"), "relay")
        self.assertEqual(len(meta.get("approval_fallbacks") or []), 1)
        self.assertEqual(meta["approval_fallbacks"][0]["reason"], "approval_error")
        result = json.loads((run_dir / "result.json").read_text(encoding="utf-8"))
        self.assertEqual(result.get("status"), "SUCCESS")
        self.assertEqual(len(result.get("approval_fallbacks") or []), 1)
        self.assertNotIn("approval", str(result.get("error") or ""))
        self.assertEqual(meta.get("turn_count"), 1)
        self.assertEqual(
            json.loads((run_dir / "turns" / "001" / "result.json").read_text(encoding="utf-8")).get("status"),
            "SUCCESS",
        )
        self.assertFalse((run_dir / "turns" / "002").exists())

    def test_approval_error_twice_reports_original_error_without_third_attempt(self):
        self._accounts([("seat-a", "ws-1", 10, None), ("seat-b", "ws-2", 20, None)])
        env = self._env(
            FAKE_APPROVAL_MODE="always", FAKE_APPROVAL_ERROR=APPROVAL_ERROR,
            HOME=str(self.home), CODEX_FAILOVER="1", CODEX_FAILOVER_FALLBACK_PROFILES="p-test",
        )
        code = self._run("approval-twice", env)
        self.assertEqual(code, 1)
        records = self._records()
        self.assertEqual(len(records), 2)
        self.assertTrue(records[1]["relay"])
        run_dir = self.runs / "approval-twice"
        result = json.loads((run_dir / "result.json").read_text(encoding="utf-8"))
        self.assertEqual(result.get("status"), "ERROR")
        self.assertIn("configured to ask a human for approval", result.get("error") or "")
        self.assertEqual(len(result.get("approval_fallbacks") or []), 1)
        meta = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(meta.get("latest_status"), "ERROR")
        self.assertEqual(meta.get("turn_count"), 1)
        self.assertEqual(
            json.loads((run_dir / "turns" / "001" / "result.json").read_text(encoding="utf-8")).get("status"),
            "ERROR",
        )
        self.assertFalse((run_dir / "turns" / "002").exists())

    def test_approval_sentence_in_assistant_text_only_does_not_retry(self):
        self._accounts([("seat-a", "ws-1", 10, None)])
        env = self._env(
            FAKE_APPROVAL_MODE="text", FAKE_APPROVAL_ERROR=APPROVAL_ERROR,
            HOME=str(self.home), CODEX_FAILOVER="1", CODEX_FAILOVER_FALLBACK_PROFILES="p-test",
        )
        code = self._run("approval-text", env)
        self.assertEqual(code, 1)
        self.assertEqual(len(self._records()), 1)
        run_dir = self.runs / "approval-text"
        meta = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
        self.assertNotEqual(meta.get("codex_channel"), "relay")
        self.assertFalse(meta.get("approval_fallbacks"))
        self.assertFalse((run_dir / "turns" / "002").exists())

    def test_relay_channel_failure_does_not_retry_again(self):
        self._accounts([("seat-a", "ws-1", 10, None)])
        env = self._env(
            FAKE_APPROVAL_MODE="always", FAKE_APPROVAL_ERROR=APPROVAL_ERROR,
            HOME=str(self.home), CODEX_FAILOVER="1", CODEX_FAILOVER_FALLBACK_PROFILES="p-test",
        )
        code = self._run("approval-relay", env, channel="relay")
        self.assertEqual(code, 1)
        records = self._records()
        self.assertEqual(len(records), 1)
        self.assertTrue(records[0]["relay"])
        run_dir = self.runs / "approval-relay"
        meta = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(meta.get("codex_channel"), "relay")
        self.assertFalse(meta.get("approval_fallbacks"))
        self.assertFalse((run_dir / "turns" / "002").exists())


if __name__ == "__main__":
    unittest.main()
