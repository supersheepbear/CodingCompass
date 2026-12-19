"""Tests for the codex-pick failover service used by compass codex turns."""

import contextlib
import json
import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone  # noqa: F401
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

os.environ["CODING_COMPASS_TEST"] = "1"
os.environ.setdefault("AGY_TASK_BRIEF_CHECK", "0")

TESTS_DIR = Path(__file__).resolve().parent
SKILLS_DIR = TESTS_DIR.parents[1]
SCRIPTS_DIR = TESTS_DIR.parent / "scripts"
FIXTURES_DIR = SKILLS_DIR / "software-development" / "codex-quota-failover" / "tests" / "fixtures"
for _path in (SCRIPTS_DIR, TESTS_DIR, FIXTURES_DIR):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from agy_task import codex_failover, runner  # noqa: E402
from fixtures import write_launcher  # noqa: E402
from helpers import slow  # noqa: E402


FAKE_CODEX = """#!/usr/bin/env python3
import json, os, sys
import time
from pathlib import Path
mode = os.environ.get("FAKE_CODEX_MODE", "success")
args = sys.argv[1:]
sys.stdout.reconfigure(encoding="utf-8")
sys.stderr.reconfigure(encoding="utf-8")
raw_input = b"" if mode == "no_read" else sys.stdin.buffer.read()
if mode == "silent" or os.environ.get("FAKE_CODEX_SILENT") == "1":
    time.sleep(10)
rec_path = os.environ.get("FAKE_CODEX_RECORD")
if rec_path:
    try:
        with open(rec_path, "a", encoding="utf-8") as f:
            f.write(json.dumps({"args": args, "stdin_hex": raw_input.hex(), "env_codex_home": os.environ.get("CODEX_HOME"), "api_key": os.environ.get("CODEX_API_KEY")}) + "\\n")
    except Exception:
        pass
count = len(Path(rec_path).read_text(encoding="utf-8").splitlines()) - 1 if rec_path else 0
out_file = None
for i, arg in enumerate(args):
    if arg in ("-o", "--output-last-message") and i + 1 < len(args):
        out_file = Path(args[i + 1])
        break
thread = "thread-t5"
thread_id = os.environ.get("FAKE_CODEX_THREAD_ID", thread)
if "resume" in args:
    idx = args.index("resume")
    if idx + 1 < len(args):
        thread_id = args[idx + 1]
if mode == "quota":
    sys.stderr.write("Error: 429 rate_limit_exceeded: You have exceeded your current quota.\\n")
    sys.exit(1)
if mode in ("chinese_error", "invalid_bytes"):
    sys.stderr.buffer.write("中文错误：无法读取文件 空格。".encode("utf-8") + (b"\\xff" if mode == "invalid_bytes" else b""))
    sys.exit(23)
if not (os.environ.get("FAKE_CODEX_NO_THREAD_FIRST") == "1" and count == 0):
    print(json.dumps({"type": "thread.started", "thread_id": thread_id}), flush=True)
if os.environ.get("FAKE_CODEX_QUOTA_FIRST") == "1" and count == 0:
    sys.stderr.write("Error: usage_limit_reached\\n")
    sys.exit(1)
if os.environ.get("FAKE_CODEX_BALANCE_FIRST") == "1" and count == 0:
    sys.stderr.write("HTTP 403: 预扣费额度失败，用户剩余额度 ¥0.05\\n")
    sys.exit(1)
if os.environ.get("FAKE_CODEX_RELAY_RESUME_FAIL") == "1" and "resume" in args:
    sys.stderr.write("invalid_encrypted_content\\n")
    sys.exit(1)
print(json.dumps({"type": "turn.started"}))
if mode == "with_full_suite":
    print(json.dumps({"type": "item.completed", "item": {"id": "item_cmd_1", "type": "command_execution", "command": "python -m unittest discover"}}))
conclusion = "blocked" if mode == "receipt_blocked" else "completed"
reply_text = f'''Executing: codex | In scope: all | Out of scope: none | Validation: smallest | Authority: worker

## Receipt
Conclusion: {conclusion}
Criteria:
- [x] hello created
full-suite runs: 0

## Summary for humans
Asked: 创建中文文件 空格
Why: test
Did: created hello
Result: success
Left: none'''
print(json.dumps({"type": "item.completed", "item": {"id": "item_msg_1", "type": "agent_message", "text": reply_text}}, ensure_ascii=False))
print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 1500, "cached_input_tokens": 1000, "output_tokens": 120}}))
if out_file:
    try:
        out_file.write_text(reply_text, encoding="utf-8")
    except Exception:
        pass
sys.exit(0)
"""


class CodexFailoverTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="test_codex_failover_")).resolve()
        self.workspace, self.home, self.auth_dir, self.runs, self.turn = (
            self.tmp / name for name in ("中文工作区 workspace", "中文账号 home", "auth", "中文输出 runs", "中文轮次 turn"))
        for folder in (self.workspace, self.home, self.auth_dir, self.runs, self.turn):
            folder.mkdir()
        self.child_temp = self.tmp / "中文临时 temp"
        self.child_temp.mkdir()
        self.record = self.tmp / "record.jsonl"
        self.quota_json = self.tmp / "quota.json"
        self.fake_codex = self.tmp / "fake_codex.py"
        self.fake_codex.write_text(FAKE_CODEX, encoding="utf-8")
        self.auth_launcher = write_launcher(self.tmp / "bin", "codex-auth", FIXTURES_DIR / "fake_codex_auth.py")
        self.brief = self.tmp / "中文任务 brief.md"
        self.brief.write_text("## Goal\ntest\n## Current state\ntest\n## Completion criteria\n- [ ] test\n## Validation\nbreadth: smallest\n", encoding="utf-8")
        profiles = mock.patch('agy_task.agent_config.get_agent_limits',
            return_value={'profiles': ['p-test'], 'max_per_profile': 2})
        profiles.start()
        self.addCleanup(profiles.stop)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _accounts(self, rows):
        codex_failover._api()
        from codex_pick import events
        salt = events.load_or_create_salt(self.home / "failover")
        accounts = []
        for login, workspace, primary, reset in rows:
            reference = events.redact_account(login, workspace, salt)
            (self.auth_dir / (reference + ".json")).write_text('{"tokens": {}}', encoding="utf-8")
            accounts.append({
                "account_key": f"{login}::{workspace}",
                "usage": {
                    "primary": {"used_percent": primary, "resets_at": reset},
                    "secondary": {"used_percent": 5, "resets_at": None},
                },
            })
        document = {"schema_version": 1, "command": "list", "accounts": accounts}
        self.quota_json.write_text(json.dumps(document), encoding="utf-8")

    def _env(self, **extra):
        env = {
            "PATH": os.environ.get("PATH", ""),
            "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
            "TEMP": str(self.child_temp),
            "TMP": str(self.child_temp),
            "CODEX_HOME": str(self.home),
            "CODEX_BIN": f"{sys.executable} {self.fake_codex}",
            "CODEX_PICK_CODEX_AUTH": str(self.auth_launcher),
            "CODEX_PICK_AUTH_DIR": str(self.auth_dir),
            "FAKE_CODEX_AUTH_JSON": str(self.quota_json),
            "FAKE_CODEX_RECORD": str(self.record),
            "FAKE_CODEX_THREAD_ID": "thread-t5",
            "CODEX_FAILOVER": "1",
            "CODEX_FAILOVER_FALLBACK_PROFILES": "p-test",
            "CODEX_API_KEY": "secret",
        }
        env.update(extra)
        return env

    def _records(self):
        if not self.record.is_file():
            return []
        records = [json.loads(line) for line in self.record.read_text(encoding="utf-8").splitlines() if line]
        if (self.turn / "brief.md").exists():
            brief = (self.turn / "brief.md").read_bytes()
            self.assertGreater(brief.decode("utf-8").count("中"), 10000)
            self.assertTrue(brief.endswith(b"B3-FINAL-SENTINEL"))
            for index, record in enumerate(records, 1):
                sent = bytes.fromhex(record["stdin_hex"])
                if index == 1:
                    self.assertTrue(sent.startswith(brief))
                if index == 1 or "resume" not in record["args"]:
                    self.assertEqual(sent.count(b"B3-FINAL-SENTINEL"), 1)
                else:
                    self.assertEqual(sent.decode("utf-8"), "继续。先检查已有进度，避免重复已完成的修改或外部操作，然后完成剩余工作。")
                self.assertEqual(record["args"][-1], "-")
                self.assertLess(sum(map(len, record["args"])), 10000)
                archive = self.turn / f"stdin-{index:03d}.md"
                self.assertEqual(sent, archive.read_bytes() if archive.exists() else brief)
                self.assertFalse(sent.startswith(b"\xef\xbb\xbf"))
        return records

    def _execute(self, env, resume_cid=None, run_json=None, setup_failure=False, timeout_sec=20.0,
                 pid_file=None, on_started=None):
        backend = runner.get_backend("codex")
        processor = runner.StreamProcessor(
            task_id="t5", run_dir=self.tmp, output_dir=self.turn,
            cwd=self.workspace, backend=backend,
        )
        with mock.patch.dict(os.environ, env, clear=False):
            cmd = backend.build_cmd(
                prompt="中文任务" * 11000 + "\r\nB3-FINAL-SENTINEL", current_cid=None, json_schema_file=None,
                timeout_sec=None, model="gpt-6.1-sol", effort=None,
                cwd=self.workspace, run_dir=self.tmp, turn_dir=self.turn, profile=None,
            )
            with mock.patch.object(codex_failover, "_run_service", side_effect=RuntimeError("setup failed")) if setup_failure else mock.patch.dict(os.environ, {}):
                outcome = codex_failover.execute_turn(
                    active=True, agent="codex", cmd=cmd, cwd=self.workspace, env=env,
                    processor=processor, stderr_file=self.turn / "stderr.txt",
                    timeout_sec=timeout_sec, on_started=on_started, pid_file=pid_file,
                    resume_cid=resume_cid, run_json_path=run_json, task_id="t5", runs_dir=self.runs,
                    legacy=runner._execute_turn_proc if setup_failure else lambda **kwargs: self.fail("legacy path used"),
                    stdin_path=self.turn / "brief.md",
                )
        return outcome, processor

    @slow
    def test_enabled_turn_uses_official_account(self):
        self._accounts([("a@example.com", "ws-1", 10, None), ("b@example.com", "ws-2", 20, None)])
        run_json = self.tmp / "run.json"
        run_json.write_text("{}", encoding="utf-8")
        outcome, processor = self._execute(self._env(), run_json=run_json)
        self.assertEqual(outcome.exit_code, 0)
        meta = json.loads(run_json.read_text(encoding="utf-8"))
        self.assertEqual(meta.get("provider"), "openai")
        self.assertEqual(meta.get("account"), outcome.account)
        self.assertEqual(meta.get("conversation_id"), "thread-t5")
        self.assertNotIn("profile", meta)
        self.assertTrue(outcome.account)
        self.assertEqual(processor.conversation_id, "thread-t5")
        reply = (self.turn / "last_message.txt").read_text(encoding="utf-8")
        self.assertIn("创建中文文件 空格", reply)
        self.assertEqual(processor.last_response_text, reply)
        stream = (self.turn / "stream.ndjson").read_text(encoding="utf-8")
        event = next(json.loads(line) for line in stream.splitlines() if "创建中文文件" in line)
        self.assertEqual(event["item"]["text"], reply)
        records = self._records()
        self.assertEqual(len(records), 1)
        args = records[0]["args"]
        self.assertIn("model_provider=openai", args)
        self.assertNotIn("-p", args)
        self.assertIsNone(records[0]["api_key"])
        worker_home = records[0]["env_codex_home"]
        self.assertNotEqual(worker_home, str(self.home))
        homes = self.home / "failover" / "state" / "homes"
        self.assertIn(str(homes), worker_home)
        self.assertEqual(list(homes.iterdir()), [])

    @slow
    def test_quota_failure_rotates_and_resumes_conversation(self):
        self._accounts([("a@example.com", "ws-1", 10, None), ("b@example.com", "ws-2", 20, None)])
        for cid in (None, "thread-b4-resume"):
            with self.subTest(cid=cid):
                self.record.unlink(missing_ok=True)
                outcome, _ = self._execute(self._env(FAKE_CODEX_QUOTA_FIRST="1"), resume_cid=cid)
                self.assertEqual(outcome.exit_code, 0)
                records = self._records()
                self.assertEqual(len(records), 2)
                self.assertIn("resume", records[1]["args"])
                self.assertIn(cid or "thread-t5", records[1]["args"])
                self.assertNotEqual(records[0]["env_codex_home"], records[1]["env_codex_home"])
                if cid:
                    self.assertIn(cid, records[0]["args"])

    @slow
    def test_balance_403_rotates_for_fresh_and_resume(self):
        self._accounts([("t@t", "ws-1", 10, None), ("u@u", "ws-2", 20, None)])
        for cid in (None, "thread-balance-resume"):
            with self.subTest(cid=cid):
                self.record.unlink(missing_ok=True)
                outcome, _ = self._execute(self._env(FAKE_CODEX_BALANCE_FIRST="1"), resume_cid=cid)
                self.assertEqual(outcome.exit_code, 0)
                records = self._records()
                self.assertEqual(len(records), 2)
                self.assertIn("resume", records[1]["args"])
                self.assertIn(cid or "thread-t5", records[1]["args"])
                self.assertNotEqual(records[0]["env_codex_home"], records[1]["env_codex_home"])

    @slow
    def test_exhausted_accounts_use_relay_profile(self):
        self._accounts([("a@example.com", "ws-1", 100, None), ("b@example.com", "ws-2", 100, None)])
        run_json = self.tmp / "run.json"
        run_json.write_text("{}", encoding="utf-8")
        outcome, _ = self._execute(self._env(), run_json=run_json)
        self.assertEqual(outcome.exit_code, 0)
        meta = json.loads(run_json.read_text(encoding="utf-8"))
        self.assertEqual(meta.get("provider"), "custom")
        self.assertEqual(meta.get("profile"), "p-test")
        self.assertEqual(meta.get("account"), "p-test")
        records = self._records()
        self.assertEqual(records[-1]["args"][:2], ["-p", "p-test"])
        self.assertEqual(records[-1]["env_codex_home"], str(self.home))
        self.assertNotIn("model_provider=openai", records[-1]["args"])

    def test_worker_high_risk_falls_back_while_codex_failover_is_active(self):
        from agy_task.agent_config import load_agent_config as real_load

        models = []

        def build_codex_cmd(**kwargs):
            models.append(("codex", kwargs["model"]))
            return ["fake-agent", "-"]

        def build_commandcode_cmd(**kwargs):
            models.append(("commandcode", kwargs["model"]))
            return ["fake-agent", "-"]

        def execute(**kwargs):
            kwargs["on_started"]()
            processor = kwargs["processor"]
            if processor.backend.name == "codex":
                return codex_failover.TurnOutcome(
                    1, stderr="HTTP 403: 预扣费额度失败，用户剩余额度 ¥0.05",
                )
            processor.conversation_id = "cid-wr-high"
            processor.last_response_text = "fallback done"
            return codex_failover.TurnOutcome(0, account="fallback-account")

        with (
            mock.patch.object(runner, "load_agent_config", side_effect=lambda *a, **k: real_load()),
            mock.patch("agy_task.fallback.load_agent_config", side_effect=lambda *a, **k: real_load()),
            mock.patch.object(runner.codex_failover, "build_targets", return_value=(True, None, None)),
            mock.patch.object(runner.codex_failover, "execute_turn", side_effect=execute),
            mock.patch.object(runner, "get_git_info", return_value=(None, None, None)),
            mock.patch("agy_task.backends.codex.CodexBackend.build_cmd", side_effect=build_codex_cmd),
            mock.patch("agy_task.backends.commandcode.CommandCodeBackend.build_cmd",
                       side_effect=build_commandcode_cmd),
            mock.patch("agy_task.backends.commandcode.auto_commit"),
            mock.patch("agy_task.fallback.notify_if_enabled"),
            mock.patch("agy_task.fallback.notify_quota_exhausted"),
        ):
            code = runner.run_headless_agy(
                "wr-high-failover", "prompt", self.workspace, runs_dir=self.runs,
                guard=False, no_account_check=True, agent="codex", model="gpt-6.2-sol",
                group="worker", task_role="worker_high_risk",
            )
        self.assertEqual(code, 0)
        self.assertEqual(
            models,
            [("codex", "gpt-6.2-sol"), ("commandcode", "deepseek/deepseek-v4.1-flash")],
        )
        meta = json.loads((self.runs / "wr-high-failover" / "run.json").read_text(encoding="utf-8"))
        self.assertEqual((meta["agent"], meta["model"]), ("commandcode", "deepseek/deepseek-v4.1-flash"))
        self.assertEqual(
            [(hop["to_agent"], hop["to_model"]) for hop in meta["quota_fallbacks"]],
            [("commandcode", "deepseek/deepseek-v4.1-flash")],
        )

    def _running(self, run_id, profile):
        folder = self.runs / run_id
        folder.mkdir(parents=True, exist_ok=True)
        document = {"run_id": run_id, "agent": "codex", "backend": "codex", "latest_status": "RUNNING", "profile": profile}
        (folder / "run.json").write_text(json.dumps(document), encoding="utf-8")


class CodexResumeHandoffTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="test_codex_handoff_")).resolve()
        self.workspace = self.tmp / "workspace"
        self.runs = self.tmp / "runs"
        self.workspace.mkdir()
        self.runs.mkdir()
        self.original_brief = "原始审查 brief ORIGINAL-BRIEF"
        self.resume_brief = "本轮续审 brief RESUME-BRIEF"
        self.calls = []
        self.prompts = []
        self.build_kwargs = []

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _prepare_run(self, run_id, agent="codex", model="gpt-6.2-sol", cid="old-cid",
                     group="smoke"):
        run_dir = self.runs / run_id
        (run_dir / "turns" / "001").mkdir(parents=True)
        (run_dir / "turns" / "001" / "brief.md").write_text(self.original_brief, encoding="utf-8")
        (run_dir / "run.json").write_text(json.dumps({
            "run_id": run_id, "agent": agent, "backend": agent, "model": model,
            "group": group, "latest_status": "SUCCESS", "conversation_id": cid,
            "profile": "old-profile", "account": "old-account", "selected_login": "acct_old",
        }), encoding="utf-8")
        return run_dir

    def _backend(self, agent):
        from agy_task.backends.base import WorkerBackend

        test = self

        class Backend(WorkerBackend):
            selected_account = None

            def setup_guard(self, *args, **kwargs):
                return None

            def get_env(self, *args, **kwargs):
                return {}

            def build_cmd(self, **kwargs):
                test.prompts.append(kwargs["prompt"])
                test.build_kwargs.append(kwargs)
                return ["fake-agent", "-"]

            def post_turn(self, *args, **kwargs):
                pass

            def finalize_stream(self, processor):
                pass

            def is_quota_exhausted(self, **kwargs):
                return False

            def is_model_unavailable(self, **kwargs):
                return False

            def handles_account_preflight(self):
                return False

        return Backend(agent)

    def _write_result(self, run_dir, turn, status, response=""):
        turn_dir = run_dir / "turns" / f"{turn:03d}"
        turn_dir.mkdir(parents=True, exist_ok=True)
        (turn_dir / "result.json").write_text(
            json.dumps({"status": status, "response": response}), encoding="utf-8",
        )

    def _run(self, run_id, *, agent="codex", cid="old-cid", turn=2, failures=1,
             failover=True, prior_results=None, group="smoke", second_error=None,
             patch_enabled=True, env=None, failure_stderr=None, failure_stream_line=None):
        run_dir = self._prepare_run(run_id, agent=agent, cid=cid, group=group) if cid else self.runs / run_id
        for prior_turn, status, response in prior_results or ():
            self._write_result(run_dir, prior_turn, status, response)

        def execute(**kwargs):
            self.calls.append(kwargs)
            processor = kwargs["processor"]
            index = len(self.calls)
            if index == 1:
                processor.conversation_id = cid or "old-cid"
            elif index > 1:
                processor.conversation_id = "new-cid"
            if index <= failures and failure_stream_line is not None:
                stream_file = getattr(processor, "stream_file", None)
                if stream_file:
                    Path(stream_file).write_text(failure_stream_line + "\n", encoding="utf-8")
            if index <= failures:
                if failure_stderr is not None:
                    unavailable = codex_failover._is_seat_unavailable(
                        failure_stderr, failure_stderr, processor, 1, False, stdout="",
                    )
                    error = codex_failover.UNAVAILABLE_RESUME_MSG if unavailable else None
                    stderr = failure_stderr
                else:
                    error = second_error if index == 2 and second_error is not None else codex_failover.UNAVAILABLE_RESUME_MSG
                    stderr = "quota"
                return SimpleNamespace(
                    exit_code=1, timed_out=False, error=error,
                    stderr=stderr, error_details=None, recovered_errors=(), account=None, profile=None,
                )
            processor.conversation_id = "new-cid"
            processor.last_response_text = "done"
            return SimpleNamespace(
                exit_code=0, timed_out=False, error=None, stderr="", error_details=None,
                recovered_errors=(), account="new-account", profile=None,
            )

        backend = self._backend(agent)
        patches = [
            mock.patch.object(runner, "get_backend", return_value=backend),
            mock.patch.object(runner.codex_failover, "execute_turn", side_effect=execute),
        ]
        if patch_enabled:
            patches.append(mock.patch.object(runner.codex_failover, "enabled", return_value=failover))
        with contextlib.ExitStack() as stack:
            for patch in patches:
                stack.enter_context(patch)
            if env:
                stack.enter_context(mock.patch.dict(os.environ, env, clear=False))
            code = runner.run_headless_agy(
                run_id, self.resume_brief, self.workspace, runs_dir=self.runs,
                guard=False, no_account_check=True, agent=agent, model="gpt-6.2-sol",
                resume_cid=cid, turn_num=turn, group=group,
            )
        return code, run_dir

    def test_seat_unavailable_signals_are_fixed_phrases(self):
        processor = codex_failover._NullProcessor()
        positives = (
            "unexpected status 429 Too Many Requests",
            "last status: 429 Too Many Requests",
            "429 Too Many Requests",
            "HTTP 429 Too Many Requests",
            "status: 429",
            "HTTP/1.1 429",
            "status 429",
            "HTTP 429 rate limit exceeded",
            "usage_limit_reached",
            "insufficient_quota",
            "rate_limit_exceeded",
            "out of credits",
            "no rollout found",
            "thread not found",
            "conversation not found",
            "HTTP 403: 预扣费额度失败，用户剩余额度 ¥0.05",
        )
        negatives = (
            "HTTP 403: authentication failed",
            "HTTP 403: permission denied",
            "unexpected status 503 Service Unavailable: req-123-429-456",
            "unexpected status 503 Service Unavailable: request id: 4290abc",
            "unexpected status 503 Service Unavailable: cf-ray: 8a1b-429-9f",
            "unexpected status 503 Service Unavailable: too many requests",
            "unrelated failure",
        )
        for message in positives:
            with self.subTest(expected="unavailable", message=message):
                self.assertTrue(codex_failover._is_seat_unavailable(
                    message, "", processor, 1, False, stdout=""))
        for message in negatives:
            with self.subTest(expected="available", message=message):
                self.assertFalse(codex_failover._is_seat_unavailable(
                    message, "", processor, 1, False, stdout=""))

    def test_resume_handoffs_once_with_original_brief_and_no_prior_receipt(self):
        code, run_dir = self._run("handoff", failures=1)
        self.assertEqual(code, 0)
        self.assertEqual(len(self.calls), 2)
        self.assertIsNone(self.calls[1]["resume_cid"])
        self.assertIsNone(self.build_kwargs[1]["profile"])
        prompt = self.prompts[1]
        self.assertTrue(prompt.startswith("【交接续做材料】\n原审查号额度用满，已换号续做"))
        self.assertIn(self.original_brief, prompt)
        self.assertIn("ERROR\n上一轮出错且没有回复", prompt)
        self.assertIn(self.resume_brief, prompt)
        self.assertEqual({kw["model"] for kw in self.build_kwargs}, {"gpt-6.2-sol"})
        self.assertEqual((run_dir / "turns" / "003" / "brief.md").read_text(encoding="utf-8"), prompt)
        data = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(len(data["seat_handoffs"]), 1)
        handoff = data["seat_handoffs"][0]
        self.assertEqual((handoff["from"], handoff["reason"], handoff["turn"]),
                         ("old-account", codex_failover.UNAVAILABLE_RESUME_MSG, 3))
        self.assertEqual(handoff["to"], "new-account")
        self.assertEqual(data["account"], "new-account")
        self.assertEqual(data["conversation_id"], "new-cid")
        self.assertNotIn("profile", data)
        self.assertNotIn("selected_login", data)

    def test_handoff_uses_failed_turn_status(self):
        code, run_dir = self._run(
            "handoff-prior", turn=3, failures=1,
            prior_results=[(2, "SUCCESS", "轮2成功回执 TURN2-PREVIOUS")],
        )
        self.assertEqual(code, 0)
        prompt = self.prompts[1]
        self.assertIn(self.original_brief, prompt)
        self.assertIn("ERROR\n上一轮出错且没有回复", prompt)
        self.assertNotIn("轮2成功回执 TURN2-PREVIOUS", prompt)
        self.assertIn(self.resume_brief, prompt)
        data = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(data["seat_handoffs"][0]["turn"], 4)
        self.assertEqual(data["seat_handoffs"][0]["to"], "new-account")

    def test_handoff_failure_after_handoff_reports_error_without_second_handoff(self):
        code, run_dir = self._run("handoff-twice", failures=2)
        self.assertEqual(code, 1)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual({kw["model"] for kw in self.build_kwargs}, {"gpt-6.2-sol"})
        data = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(len(data["seat_handoffs"]), 1)
        self.assertEqual(data["seat_handoffs"][0]["turn"], 3)
        self.assertFalse((run_dir / "turns" / "004").exists())
        results = sorted(p.parent.name for p in (run_dir / "turns").glob("*/result.json"))
        self.assertEqual(results, ["002", "003"])

    def test_balance_403_resume_handoffs_once_and_stops_after_handoff_failure(self):
        balance = "HTTP 403: 预扣费额度失败，用户剩余额度 ¥0.05"
        for run_id, failures, expected_code in (
            ("balance-handoff", 1, 0),
            ("balance-handoff-twice", 2, 1),
        ):
            with self.subTest(run_id=run_id):
                self.calls.clear()
                self.prompts.clear()
                self.build_kwargs.clear()
                code, run_dir = self._run(run_id, failures=failures, failure_stderr=balance)
                self.assertEqual(code, expected_code)
                self.assertEqual(len(self.calls), 2)
                data = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
                self.assertEqual(len(data["seat_handoffs"]), 1)
                self.assertEqual(data["seat_handoffs"][0]["reason"],
                                 codex_failover.UNAVAILABLE_RESUME_MSG)
                self.assertFalse((run_dir / "turns" / "004").exists())
                first = json.loads((run_dir / "turns" / "002" / "result.json").read_text(encoding="utf-8"))
                self.assertEqual(first.get("quota_message"),
                                 codex_failover.BALANCE_INSUFFICIENT_MSG)
                if expected_code:
                    last = json.loads((run_dir / "turns" / "003" / "result.json").read_text(encoding="utf-8"))
                    self.assertEqual(last.get("quota_message"),
                                     codex_failover.BALANCE_INSUFFICIENT_MSG)

    def test_balance_403_error_event_is_reported_without_body(self):
        balance = "HTTP 403: 预扣费额度失败，用户剩余额度 ¥0.05"
        event = json.dumps(
            {"type": "item.completed", "item": {"type": "error", "message": balance}},
            ensure_ascii=False,
        )
        code, run_dir = self._run(
            "balance-error-event", failures=1, failure_stderr="",
            failure_stream_line=event,
        )
        self.assertEqual(code, 1)
        result = json.loads((run_dir / "turns" / "002" / "result.json").read_text(encoding="utf-8"))
        self.assertEqual(result.get("quota_message"), codex_failover.BALANCE_INSUFFICIENT_MSG)

    def test_balance_text_in_tool_output_on_503_is_not_balance(self):
        balance = "HTTP 403: 预扣费额度失败，用户剩余额度 ¥0.05"
        tool_output = "\n".join((
            json.dumps(
                {
                    "type": "item.completed",
                    "item": {
                        "type": "command_execution",
                        "command": "cat old.log",
                        "aggregated_output": balance,
                        "exit_code": 0,
                        "status": "completed",
                    },
                },
                ensure_ascii=False,
            ),
            json.dumps(
                {
                    "type": "item.completed",
                    "item": {"type": "agent_message", "text": balance},
                },
                ensure_ascii=False,
            ),
        ))
        code, run_dir = self._run(
            "balance-tool-output-503", failures=2,
            second_error="503 service temporarily unavailable",
            failure_stream_line=tool_output,
        )
        self.assertEqual(code, 1)
        self.assertEqual(len(self.calls), 2)
        for turn in ("002", "003"):
            result = json.loads((run_dir / "turns" / turn / "result.json").read_text(encoding="utf-8"))
            self.assertEqual(result.get("status"), "ERROR")
            self.assertNotIn("quota_message", result)
        last = json.loads((run_dir / "turns" / "003" / "result.json").read_text(encoding="utf-8"))
        self.assertEqual(last.get("error"), "503 service temporarily unavailable")
        meta = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(len(meta["seat_handoffs"]), 1)

    def test_handoff_round_does_not_enter_model_fallback(self):
        with mock.patch.object(
                runner, "_apply_role_fallback",
                return_value=(True, "codex", "gpt-6.1-sol", "high")) as fallback:
            code, run_dir = self._run(
                "handoff-no-model-fallback", failures=2, group="roundtable",
                second_error="503 service temporarily unavailable",
            )
        self.assertEqual(code, 1)
        self.assertEqual(len(self.calls), 2)
        fallback.assert_not_called()
        self.assertEqual({kw["model"] for kw in self.build_kwargs}, {"gpt-6.2-sol"})
        self.assertFalse((run_dir / "turns" / "004").exists())

    def test_failover_disabled_does_not_handoff(self):
        code, run_dir = self._run(
            "failover-off", failures=1, failover=False, patch_enabled=False,
            env={"CODEX_FAILOVER": "0"},
        )
        self.assertEqual(code, 1)
        self.assertEqual(len(self.calls), 1)
        data = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
        self.assertFalse(data.get("seat_handoffs"))
        self.assertFalse((run_dir / "turns" / "003").exists())

    def test_non_codex_and_first_spawn_failures_do_not_handoff(self):
        for run_id, agent, cid, turn in (
            ("spawn-fail", "codex", None, 1),
            ("opencode-resume", "opencode", "oc-cid", 2),
        ):
            with self.subTest(agent=agent, cid=cid):
                self.calls.clear()
                self.prompts.clear()
                self.build_kwargs.clear()
                code, run_dir = self._run(run_id, agent=agent, cid=cid, turn=turn, failures=1)
                self.assertEqual(code, 1)
                self.assertEqual(len(self.calls), 1)
                data = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
                self.assertFalse(data.get("seat_handoffs"))
                self.assertFalse((run_dir / "turns" / "002" / "result.json").exists()
                                 if turn == 1 else (run_dir / "turns" / "003").exists())


if __name__ == "__main__":
    unittest.main()
