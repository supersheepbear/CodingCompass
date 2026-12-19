"""Tests for role-based quota fallback."""

import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest import mock

os.environ["CODING_COMPASS_TEST"] = "1"
os.environ.setdefault("AGY_TASK_BRIEF_CHECK", "0")
for _v in ("AGY_TASK_RUN_ID", "AGY_TASK_RUNS_DIR"):
    os.environ.pop(_v, None)

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
try:
    from .helpers import codex_first_agents_config, slow
except ImportError:
    from helpers import codex_first_agents_config, slow
from model_config_fixtures import build_model_config
from agy_task import agent_config as agent_config_module, cli, spawn  # noqa: E402
_REAL_LOAD_AGENT_CONFIG = agent_config_module.load_agent_config


def config_with_reviewer_fallback(config_path=None):
    cfg = _REAL_LOAD_AGENT_CONFIG(config_path)
    cfg["repair_policy"]["formal_reviewer_fixed"] = False
    cfg["roles"]["fallback_reviewers"] = [
        "agy/gemini-4-hydrogen-high",
        "opencode/relay/deepseek-v4.1-flash-eco",
        "commandcode/deepseek/deepseek-v4-flash-fast",
    ]
    cfg["task_fallbacks"]["reviewer"] = list(cfg["roles"]["fallback_reviewers"])
    return cfg


def config_review_sol_to_neon(config_path=None):
    cfg = _REAL_LOAD_AGENT_CONFIG(config_path)
    cfg["repair_policy"]["formal_reviewer_fixed"] = False
    cfg["roles"]["fallback_reviewers"] = [
        "codex/gpt-6.2-sol",
        "agy/gemini-4-neon-high",
    ]
    cfg["task_fallbacks"]["reviewer"] = list(cfg["roles"]["fallback_reviewers"])
    cfg["replacement_rules"] = {
        "codex/gpt-6.2-sol": {
            "agy/gemini-4-neon-high": {"allowed": True, "require_basis": False},
        },
    }
    return cfg


def config_with_empty_worker_fallback(config_path=None):
    cfg = _REAL_LOAD_AGENT_CONFIG(config_path)
    cfg["roles"]["fallback_workers"] = []
    cfg["task_fallbacks"]["worker"] = []
    cfg["task_fallbacks"]["worker_hard"] = []
    return cfg


def config_with_roundtable_fallback(config_path=None):
    cfg = _REAL_LOAD_AGENT_CONFIG(config_path)
    cfg["task_fallbacks"]["roundtable"] = [
        "codex/gpt-6.1-sol",
        "codex/gpt-6.2-sol",
        "agy/gemini-4-neon-high",
        "claude/claude-opus-5-5",
        "commandcode/deepseek/deepseek-v4.1-flash",
        "commandcode/deepseek/deepseek-v4-flash-fast",
    ]
    return cfg


def create_mock_pi_cli(dest_path: Path) -> Path:
    dest = Path(dest_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    code = """#!/usr/bin/env python3
import json
import os
from pathlib import Path
import sys

args = sys.argv[1:]
rec_path = os.environ.get("MOCK_PI_RECORD")
if rec_path:
    try:
        with open(rec_path, "a", encoding="utf-8") as f:
            f.write(json.dumps({"args": args}) + "\\n")
    except Exception:
        pass

# Check invocation count
counter_file = os.environ.get("MOCK_PI_COUNTER")
count = 0
if counter_file and os.path.exists(counter_file):
    try:
        count = int(Path(counter_file).read_text().strip())
    except Exception:
        count = 0
count += 1
if counter_file:
    Path(counter_file).write_text(str(count))

mode = os.environ.get("MOCK_PI_MODE", "fallback_then_succeed")
if mode == "fallback_then_succeed":
    if count == 1:
        sys.stderr.write("Error: 429 rate limit exceeded quota\\n")
        sys.exit(1)
elif mode == "always_quota":
    sys.stderr.write("Error: 429 rate limit exceeded quota\\n")
    sys.exit(1)

print(json.dumps({"type": "session", "version": 3, "id": "01a15080-644a-7622-8d27-458da05c1685"}))
reply_text = \"\"\"Executing: pi | In scope: all | Out of scope: none | Validation: smallest | Authority: worker

## Receipt
Conclusion: completed
Criteria:
- [x] hello created
full-suite runs: 0

## Summary for humans
Asked: test
Why: test
Did: test
Result: success
Left: none\"\"\"

print(json.dumps({
    "type": "message_end",
    "message": {
        "role": "assistant",
        "content": [{"type": "text", "text": reply_text}],
        "usage": {"input": 50, "output": 25},
        "stopReason": "stop"
    }
}))
print(json.dumps({"type": "turn_end", "message": {"role": "assistant"}}))
print(json.dumps({"type": "agent_settled", "aborted": False}))
sys.exit(0)
"""
    dest.write_text(code, encoding="utf-8")
    return dest


def create_mock_agy_cli(dest_path: Path) -> Path:
    dest = Path(dest_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    code = """#!/usr/bin/env python3
import json
import os
import sys

record = os.environ.get("MOCK_AGY_RECORD")
if record:
    with open(record, "w", encoding="utf-8") as f:
        json.dump(sys.argv[1:], f)
print(json.dumps({"event": "init", "conversation_id": "conv-agy-fallback-123"}))
reply_text = \"\"\"Executing: agy | In scope: all | Out of scope: none | Validation: smallest | Authority: worker

## Receipt
Conclusion: completed
Criteria:
- [x] hello created
full-suite runs: 0

## Summary for humans
Asked: test
Why: test
Did: test
Result: success
Left: none\"\"\"

print(json.dumps({
    "event": "result",
    "result": {
        "status": "SUCCESS",
        "response": reply_text,
        "num_turns": 1,
        "usage": {"input_tokens": 60, "output_tokens": 30}
    }
}))
sys.exit(0)
"""
    dest.write_text(code, encoding="utf-8")
    return dest


class QuotaFallbackTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ, {'CODEX_FAILOVER': '0'})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_fallback_")).resolve()
        self.runs_dir = self.temp_dir / "runs"
        self.runs_dir.mkdir(parents=True)
        self.workspace_dir = self.temp_dir / "workspace"
        self.workspace_dir.mkdir(parents=True)
        self.brief_file = self.temp_dir / "brief.md"
        self.brief_file.write_text(
            "## Goal\\ntest\\n## Current state\\ntest\\n## Completion criteria\\n- [ ] test\\n## Validation\\nbreadth: smallest\\n"
        )
        self.mock_pi = create_mock_pi_cli(self.temp_dir / "bin" / "mock_pi.py")
        self.mock_agy = create_mock_agy_cli(self.temp_dir / "bin" / "mock_agy.py")
        self.record_file = self.temp_dir / "mock_pi_record.jsonl"
        self.counter_file = self.temp_dir / "mock_pi_counter.txt"

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    @slow
    def test_quota_fallback_picks_configured_worker_and_notifies(self):
        from test_codex_backend import create_fake_codex_script
        codex = create_fake_codex_script(self.temp_dir / "fake_codex.py")
        env = {
            "CODEX_BIN": f"{sys.executable} {codex}", "FAKE_CODEX_MODE": "quota",
            "PI_BIN": f"{sys.executable} {self.mock_pi.resolve()}",
            "AGY_BIN": str(self.mock_agy.resolve()),
            "MOCK_PI_RECORD": str(self.record_file),
            "MOCK_PI_COUNTER": str(self.counter_file),
            "MOCK_PI_MODE": "fallback_then_succeed",
            "AGY_TASK_AGENTS_CONFIG": str(codex_first_agents_config(self.temp_dir)),
        }
        parser = cli.build_parser()
        args = parser.parse_args([
            "spawn", "--id", "fallback-run-1", "--brief", str(self.brief_file),
            "--cwd", str(self.workspace_dir), "--why", "test fallback",
            "--runs-dir", str(self.runs_dir), "--agent", "codex", "--model", "model-a",
            "--group", "smoke", "--task-role", "worker", "--foreground",
        ])

        with mock.patch.dict(os.environ, env):
            with mock.patch("agy_task.fallback.notify_if_enabled") as mock_notify:
                with self.assertRaises(SystemExit) as ctx:
                    cli.cmd_spawn(args)
                self.assertEqual(ctx.exception.code, 0)

                # Check notification was sent with ("额度用完", "额度用完，已换成 ...")
                mock_notify.assert_called()
                notify_args = mock_notify.call_args[0]
                self.assertIn("额度用完", notify_args[0])
                self.assertIn("额度用完，已换成", notify_args[1])

        # Verify decision recorded in _plans/<sid>/decisions.jsonl
        plans_dir = self.runs_dir / "_plans"
        decisions_files = list(plans_dir.glob("*/decisions.jsonl"))
        self.assertTrue(len(decisions_files) > 0)
        content = decisions_files[0].read_text(encoding="utf-8")
        decisions = [json.loads(line) for line in content.splitlines() if line]
        fallback_notes = [d for d in decisions if d.get("kind") == "note" and "quota fallback" in d.get("why", "").lower()]
        self.assertEqual(len(fallback_notes), 1)

        # Check result is SUCCESS
        res = json.loads((self.runs_dir / "fallback-run-1" / "result.json").read_text(encoding="utf-8"))
        self.assertEqual(res.get("status"), "SUCCESS")

    @slow
    def test_quota_no_fallback_qualifies_stops_with_error_and_notifies(self):
        single_config = build_model_config()
        single_config["agents"]["pi"]["models"]["solo-model"] = {
            "channel": "test", "effort": "high", "role": "worker", "bench": "test",
            "task_roles": ["smoke"], "review_class": "none", "review_identity": None,
            "executor_note_roles": [], "network": True, "account_tier": None,
            "anonymous_tokens": [],
        }
        single_config["task_fallbacks"]["smoke"] = []
        single_config["smoke_targets"]["pi"] = "pi/solo-model"
        cfg_path = self.temp_dir / "agents_solo.json"
        cfg_path.write_text(json.dumps(single_config), encoding="utf-8")

        env = {
            "PI_BIN": f"{sys.executable} {self.mock_pi.resolve()}",
            "MOCK_PI_RECORD": str(self.record_file),
            "MOCK_PI_COUNTER": str(self.counter_file),
            "MOCK_PI_MODE": "always_quota",
            "AGY_TASK_AGENTS_CONFIG": str(cfg_path),
        }
        parser = cli.build_parser()
        args = parser.parse_args([
            "spawn", "--id", "no-fallback-run", "--brief", str(self.brief_file),
            "--cwd", str(self.workspace_dir), "--why", "test no fallback",
            "--runs-dir", str(self.runs_dir), "--agent", "pi", "--model", "solo-model",
            "--group", "smoke", "--foreground",
        ])

        with mock.patch.dict(os.environ, env):
            with mock.patch("agy_task.fallback.notify_quota_exhausted") as mock_notify_exhausted:
                with self.assertRaises(SystemExit) as ctx:
                    cli.cmd_spawn(args)
                self.assertNotEqual(ctx.exception.code, 0)
                mock_notify_exhausted.assert_called_once()

        res = json.loads((self.runs_dir / "no-fallback-run" / "result.json").read_text(encoding="utf-8"))
        self.assertEqual(res.get("status"), "ERROR")
        self.assertEqual(res.get("error"), "quota")

    def test_fixed_reviewer_does_not_switch_but_worker_can(self):
        from agy_task.agent_config import load_agent_config
        from agy_task.fallback import find_qualifying_fallback_model as find
        roles = load_agent_config()["roles"]
        self.assertIsNone(find(*roles["reviewer"].split("/", 1), group="review"))
        self.assertEqual(find(*roles["worker"].split("/", 1), group="worker")[:2],
                         ("commandcode", "deepseek/deepseek-v4.1-flash"))
        self.assertEqual(find(*roles["worker_hard"].split("/", 1), group="worker")[:2],
                         ("commandcode", "deepseek/deepseek-v4.1-flash"))
        self.assertIsNone(find("opencode", "relay/deepseek-v4.1-flash-eco", group="review"))
        self.assertEqual(
            find("opencode", "relay/deepseek-v4.1-flash-eco", group="investigation")[:2],
            ("commandcode", "deepseek/deepseek-v4.1-flash"),
        )

    def test_pr_writer_model_unavailable_without_accounts_stops_without_deepseek(self):
        from agy_task.fallback import find_qualifying_fallback_model as find
        from agy_task.fallback import handle_model_unavailable
        self.assertIsNone(find("agy", "gemini-4-hydrogen-high", group="smoke"))
        run_dir = self.runs_dir / "pr-writer-unavailable"
        run_dir.mkdir()
        run_data = {"group": "smoke"}
        with mock.patch("agy_task.fallback.is_aswap_enabled", return_value=False), \
                mock.patch("agy_task.fallback.notify_if_enabled") as notify:
            action, new_agent, new_model, _, _ = handle_model_unavailable(
                "pr-writer-unavailable", run_dir, self.runs_dir, None, 1,
                "agy", "gemini-4-hydrogen-high", run_data, {"status": "ERROR"},
                no_account_check=True,
            )
        self.assertEqual((action, new_agent, new_model),
                         ("give_up", "agy", "gemini-4-hydrogen-high"))
        self.assertFalse(run_data.get("quota_fallbacks"))
        notify.assert_not_called()

    def test_worker_opencode_unavailable_still_falls_back_to_commandcode(self):
        from agy_task.fallback import handle_model_unavailable
        run_dir = self.runs_dir / "worker-unavailable"
        run_dir.mkdir()
        run_data = {"group": "worker"}
        with mock.patch("agy_task.fallback.is_aswap_enabled", return_value=False), \
                mock.patch("agy_task.fallback.notify_if_enabled"):
            action, new_agent, new_model, _, _ = handle_model_unavailable(
                "worker-unavailable", run_dir, self.runs_dir, None, 1,
                "opencode", "relay/deepseek-v4.1-flash-1214", run_data, {"status": "ERROR"},
                no_account_check=True,
            )
        self.assertEqual((action, new_agent, new_model),
                         ("fallback", "commandcode", "deepseek/deepseek-v4.1-flash"))
        self.assertEqual((run_data["agent"], run_data["model"]),
                         ("commandcode", "deepseek/deepseek-v4.1-flash"))

    def test_spawn_hints_share_worker_target_judgment(self):
        from agy_task import concurrency
        from agy_task.account_pin import select_account
        from agy_task.agent_config import load_agent_config
        from agy_task.spawn_checks import check_spawn_accounts

        exhausted = {"managed": True, "email": "a@x", "accounts": [
            {"email": "a@x", "alias": "a", "managed": True, "usageStatus": "exhausted"},
        ]}
        pins = sorted({m["account"] for m in load_agent_config()["agents"]["agy"]["models"].values()
                       if m.get("account")})
        rows = [{"number": i, "email": f"{pin}@pinned", "alias": pin,
                 "managed": True, "usageStatus": "ok"} for i, pin in enumerate(pins, 1)]
        rows.append({"number": len(rows) + 1, "email": "a@x", "alias": "a",
                     "managed": True, "usageStatus": "ok"})

        def capacity(agent, model):
            with mock.patch.object(concurrency, "get_agent_limits", return_value={"max_parallel": 1}), \
                    mock.patch.object(concurrency, "count_running_runs_by_agent", return_value=1):
                return concurrency.check_spawn_concurrency(
                    agent, self.runs_dir, no_account_check=True, model=model)[1]

        def quota(agent, model):
            with mock.patch("agy_task.accounts.query_aswap_status", return_value=(True, exhausted, "")), \
                    mock.patch("agy_task.accounts.query_aswap_list", return_value=(True, exhausted, "")):
                return check_spawn_accounts(agent, None, model)[0][0]

        def unsupported(agent, model):
            with mock.patch("agy_task.account_pin.test_account_bypass", return_value=False), \
                    mock.patch("agy_task.accounts.get_aswap_cmd", return_value=["aswap"]), \
                    mock.patch("agy_task.accounts.query_aswap_list",
                               return_value=(True, {"accounts": rows}, "")), \
                    mock.patch("agy_task.accounts.get_unavailable_accounts_for_model",
                               return_value={"a@x"}), \
                    mock.patch("agy_task.account_pin.get_agent_limits",
                               return_value={"max_per_account": 3, "max_parallel": 12}), \
                    mock.patch("agy_task.account_pin.get_running_runs", return_value=[]):
                ok, reason = select_account(model, self.runs_dir)
            self.assertFalse(ok)
            return str(reason)

        entries = {"capacity": capacity, "quota": quota, "unsupported": unsupported}
        hint = "Try --agent commandcode --model deepseek/deepseek-v4.1-flash --task-role worker."
        for name, agent, model, expect_hint in (
            ("capacity", "agy", "gemini-4-hydrogen-high", False),
            ("capacity", "opencode", "relay/deepseek-v4.1-flash-1214", True),
            ("quota", "agy", "gemini-4-hydrogen-high", False),
            ("quota", "opencode", "relay/deepseek-v4.1-flash-1214", True),
            ("unsupported", "agy", "gemini-4-hydrogen-high", False),
        ):
            with self.subTest(entry=name, model=model):
                message = entries[name](agent, model)
                if expect_hint:
                    self.assertIn(hint, message)
                else:
                    self.assertNotIn("commandcode", message)

    @mock.patch("agy_task.fallback.load_agent_config", new=config_with_reviewer_fallback)
    def test_fallback_walks_worker_and_reviewer_order(self):
        from agy_task.fallback import find_qualifying_fallback_model as find
        roles = config_with_reviewer_fallback()["roles"]
        worker_tail = (
            roles["fallback_workers"][roles["fallback_workers"].index(roles["worker"]) + 1:]
            if roles["worker"] in roles["fallback_workers"]
            else roles["fallback_workers"]
        )
        worker_chain = [roles["worker"], *worker_tail]
        reviewer_chain = [roles["reviewer"], *roles["fallback_reviewers"]]
        for group, chain in ((None, worker_chain), ("worker", worker_chain), ("review", reviewer_chain)):
            with self.subTest(group=group, start=chain[0]):
                current = chain[0]
                for expected in chain[1:]:
                    result = find(*current.split("/", 1), group=group)
                    self.assertEqual(f"{result[0]}/{result[1]}", expected)
                    current = expected
                self.assertIsNone(find(*current.split("/", 1), group=group))
        self.assertIsNone(find("agy", "gemini-4-carbon-medium", group="worker"))

    @mock.patch("agy_task.fallback.load_agent_config", new=config_with_reviewer_fallback)
    def test_quota_handler_walks_both_fallbacks(self):
        from agy_task.fallback import handle_quota_exhaustion
        from agy_task.backends import get_backend
        roles = config_with_reviewer_fallback()["roles"]
        worker_fallbacks = (
            roles["fallback_workers"][roles["fallback_workers"].index(roles["worker"]) + 1:]
            if roles["worker"] in roles["fallback_workers"]
            else roles["fallback_workers"]
        )
        chains = [
            ("worker", roles["worker"].split("/", 1), worker_fallbacks),
            ("review", roles["reviewer"].split("/", 1), roles["fallback_reviewers"]),
        ]
        with mock.patch("agy_task.fallback.notify_if_enabled"), mock.patch("agy_task.fallback.notify_quota_exhausted"):
            for group, (agent, model), expected_chain in chains:
                data = {"group": group}
                for expected in (tuple(target.split("/", 1)) for target in expected_chain):
                    result = handle_quota_exhaustion("chain", self.temp_dir, self.runs_dir,
                        self.temp_dir, 1, agent, model, data, {}, get_backend("pi"), no_account_check=True)
                    self.assertTrue(result[0])
                    agent, model = result[1:3]
                    self.assertEqual((agent, model), expected)
                result = handle_quota_exhaustion("chain", self.temp_dir, self.runs_dir,
                    self.temp_dir, 1, agent, model, data, {}, get_backend("pi"), no_account_check=True)
                self.assertFalse(result[0])

    @slow
    def test_reviewer_non_quota_error_does_not_fallback(self):
        from test_codex_backend import create_fake_codex_script
        from agy_task.runner import run_headless_agy
        codex = create_fake_codex_script(self.temp_dir / "fake_codex.py")
        codex.write_text("import sys; sys.stderr.write('invalid request'); sys.exit(2)", encoding="utf-8")
        run = self.runs_dir / "review-error"
        run.mkdir()
        (run / "run.json").write_text(json.dumps({"group": "review"}), encoding="utf-8")
        with mock.patch.dict(os.environ, {"CODEX_BIN": f"{sys.executable} {codex}"}):
            rc = run_headless_agy("review-error", "Review this", self.workspace_dir,
                runs_dir=self.runs_dir, agent="codex", model="gpt-6.1-sol", guard=False,
                no_account_check=True)
        self.assertNotEqual(rc, 0)
        data = json.loads((self.runs_dir / "review-error/run.json").read_text(encoding="utf-8"))
        self.assertEqual(data["agent"], "codex")
        self.assertFalse(data.get("quota_fallbacks"))

    @slow
    def test_codex_quota_starts_fresh_agy_with_full_brief(self):
        from test_codex_backend import create_fake_codex_script
        from agy_task.runner import run_headless_agy
        codex = create_fake_codex_script(self.temp_dir / "fake_codex.py")
        # Quota can arrive after the source backend has already opened a conversation.
        code = codex.read_text(encoding="utf-8").replace(
            'if mode == "quota":',
            'if mode == "quota":\n    print(json.dumps({"type": "thread.started", "thread_id": thread_id}))')
        codex.write_text(code, encoding="utf-8")
        record = self.temp_dir / "agy_args.json"
        env = {"CODEX_BIN": f"{sys.executable} {codex}", "FAKE_CODEX_MODE": "quota",
               "AGY_BIN": str(self.mock_agy), "MOCK_AGY_RECORD": str(record),
               "AGY_TASK_AGENTS_CONFIG": str(codex_first_agents_config(self.temp_dir))}
        brief = "Original full brief: implement the complete requested feature."
        with mock.patch.dict(os.environ, env), mock.patch("agy_task.fallback.notify_if_enabled"):
            rc = run_headless_agy("codex-fallback", brief, self.workspace_dir,
                                  runs_dir=self.runs_dir, agent="codex", model="model-a",
                                  effort="medium", guard=False, no_account_check=True,
                                  profile="synthetic-p1")
        self.assertEqual(rc, 0)
        argv = json.loads(record.read_text(encoding="utf-8"))
        self.assertNotIn("--conversation", argv)
        self.assertIn(brief, argv[argv.index("-p") + 1])
        run_dir = self.runs_dir / "codex-fallback"
        self.assertEqual((run_dir / "turns/002/brief.md").read_text(encoding="utf-8"), brief)
        data = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(data["conversation_id"], "conv-agy-fallback-123")
        self.assertEqual(data["backend"], "agy")
        self.assertNotIn("profile", data)

    def test_opencode_key_switch_keeps_review_turns_from_disk(self):
        from agy_task.fallback import _try_opencode_key_switch
        from test_opencode_backend import create_fake_odkey_script

        pool_dir = self.temp_dir / "pool_review"
        pool_dir.mkdir()
        for name in ("k1", "k2"):
            (pool_dir / f"{name}.key").write_text(f"sk-fake-{name}-111111", encoding="utf-8")
        fake_odkey = create_fake_odkey_script(self.temp_dir / "fake_odkey_review.py")
        run_dir = self.runs_dir / "review-key-switch"
        turn_dir = run_dir / "turns" / "002"
        turn_dir.mkdir(parents=True)
        (run_dir / "opencode-key-label.txt").write_text("k1", encoding="utf-8")
        (turn_dir / "stderr.txt").write_text("APIError (402): insufficient_balance quota exhausted", encoding="utf-8")
        run_json = run_dir / "run.json"
        run_json.write_text(json.dumps({
            "latest_status": "RUNNING",
            "review_turns": [{"turn": 1}, {"turn": 2}],
            "opencode_key_switches": [],
        }), encoding="utf-8")
        stale_run_data = {"opencode_key_switches": [], "conversation_id": "old"}
        with mock.patch.dict(os.environ, {
            "ODKEY_BIN": str(fake_odkey), "ODKEY_DIR": str(pool_dir),
        }):
            retry, _ = _try_opencode_key_switch(
                "review-key-switch", run_dir, self.runs_dir, turn_dir, 2,
                stale_run_data, {"error": "insufficient_balance quota exhausted"}, run_json,
            )
        self.assertTrue(retry)
        saved = json.loads(run_json.read_text(encoding="utf-8"))
        self.assertEqual([item["turn"] for item in saved["review_turns"]], [1, 2])
        self.assertEqual(saved["latest_status"], "RUNNING")
        self.assertEqual(saved["opencode_key_switches"][-1]["from_label"], "k1")

    def test_opencode_key_switch_marks_result_as_rerun_in_progress(self):
        from agy_task.backends import get_backend
        from agy_task.fallback import handle_quota_exhaustion
        from test_opencode_backend import create_fake_odkey_script

        pool_dir = self.temp_dir / "pool_note"
        pool_dir.mkdir()
        for name in ("k1", "k2"):
            (pool_dir / f"{name}.key").write_text(f"sk-fake-{name}-111111", encoding="utf-8")
        fake_odkey = create_fake_odkey_script(self.temp_dir / "fake_odkey_note.py")
        run_dir = self.runs_dir / "note-key-switch"
        turn_dir = run_dir / "turns" / "001"
        turn_dir.mkdir(parents=True)
        (run_dir / "opencode-key-label.txt").write_text("k1", encoding="utf-8")
        (turn_dir / "stderr.txt").write_text(
            "APIError (402): insufficient_balance quota exhausted", encoding="utf-8")
        (turn_dir / "result.json").write_text(json.dumps({
            "status": "ERROR", "error": "insufficient_balance quota exhausted",
        }), encoding="utf-8")
        run_data = {"group": "worker", "opencode_key_switches": []}
        with mock.patch.dict(os.environ, {
            "ODKEY_BIN": str(fake_odkey), "ODKEY_DIR": str(pool_dir),
        }):
            retry, new_agent, new_model, _ = handle_quota_exhaustion(
                "note-key-switch", run_dir, self.runs_dir, turn_dir, 1,
                "opencode", "relay/deepseek-v4.1-flash-eco", run_data,
                {"error": "insufficient_balance quota exhausted"}, get_backend("opencode"),
                no_account_check=True, run_json_path=run_dir / "run.json",
            )
        self.assertEqual(
            (retry, new_agent, new_model),
            (True, "opencode", "relay/deepseek-v4.1-flash-eco"),
        )
        for result_path in (turn_dir / "result.json", run_dir / "result.json"):
            saved = json.loads(result_path.read_text(encoding="utf-8"))
            self.assertTrue(saved["quota_key_switched"])
            self.assertIn("额度用完，已换下一把钥匙重跑，运行仍在继续", saved["error"])

    def test_opencode_key_switch_rotates_in_order_then_falls_back(self):
        from agy_task.backends import get_backend
        from agy_task.fallback import handle_quota_exhaustion
        from test_opencode_backend import create_fake_odkey_script

        pool_dir = self.temp_dir / "pool_order"
        pool_dir.mkdir()
        for name in ("a", "b", "c"):
            (pool_dir / f"{name}.key").write_text(f"sk-fake-{name}-111111", encoding="utf-8")

        fake_odkey = create_fake_odkey_script(self.temp_dir / "fake_odkey.py")
        backend = get_backend("opencode")
        run_dir = self.runs_dir / "order-run"
        run_dir.mkdir()
        label_file = run_dir / "opencode-key-label.txt"
        run_data = {"group": "worker"}
        used_labels = []

        with (
            mock.patch.dict(os.environ, {
                "OPENCODE_BIN": "opencode",
                "ODKEY_BIN": str(fake_odkey),
                "ODKEY_DIR": str(pool_dir),
            }),
            mock.patch("agy_task.fallback.notify_if_enabled") as mock_notify,
        ):
            # Turn 1: build_cmd picks a -> fails quota -> fallback peeks (does NOT mutate b/c last_used)
            backend.build_cmd("prompt", None, None, None, "relay/deepseek-v4.1-flash-1214", None, self.workspace_dir, run_dir, run_dir)
            self.assertEqual(label_file.read_text(encoding="utf-8"), "a")
            used_labels.append(label_file.read_text(encoding="utf-8"))
            r1 = handle_quota_exhaustion(
                "order-run", run_dir, self.runs_dir, run_dir, 1,
                "opencode", "relay/deepseek-v4.1-flash-1214", run_data,
                {"error": "opencode: quota exhausted: 429 quota"}, backend, no_account_check=True,
            )
            self.assertEqual(r1[:3], (True, "opencode", "relay/deepseek-v4.1-flash-1214"))
            state_after_r1 = json.loads((pool_dir / "state.json").read_text(encoding="utf-8"))
            # Catch double-pick bug: fallback must not stamp last_used on b or c.
            self.assertNotIn("last_used", state_after_r1.get("b", {}))
            self.assertNotIn("last_used", state_after_r1.get("c", {}))
            self.assertNotIn("to_label", run_data["opencode_key_switches"][-1])

            # Turn 2: build_cmd picks b (not c!) -> fails quota -> retries opencode
            backend.build_cmd("prompt", None, None, None, "relay/deepseek-v4.1-flash-1214", None, self.workspace_dir, run_dir, run_dir)
            self.assertEqual(label_file.read_text(encoding="utf-8"), "b")
            used_labels.append(label_file.read_text(encoding="utf-8"))
            r2 = handle_quota_exhaustion(
                "order-run", run_dir, self.runs_dir, run_dir, 2,
                "opencode", "relay/deepseek-v4.1-flash-1214", run_data,
                {"error": "opencode: quota exhausted: 429 quota"}, backend, no_account_check=True,
            )
            self.assertEqual(r2[:3], (True, "opencode", "relay/deepseek-v4.1-flash-1214"))

            # Turn 3: build_cmd picks c -> fails quota -> all cooled -> falls back to commandcode
            backend.build_cmd("prompt", None, None, None, "relay/deepseek-v4.1-flash-1214", None, self.workspace_dir, run_dir, run_dir)
            self.assertEqual(label_file.read_text(encoding="utf-8"), "c")
            used_labels.append(label_file.read_text(encoding="utf-8"))
            r3 = handle_quota_exhaustion(
                "order-run", run_dir, self.runs_dir, run_dir, 3,
                "opencode", "relay/deepseek-v4.1-flash-1214", run_data,
                {"error": "opencode: quota exhausted: 429 quota"}, backend, no_account_check=True,
            )
            self.assertEqual(r3[:2], (True, "commandcode"))
            self.assertIn("全部密钥冷却", mock_notify.call_args[0][1])

        self.assertEqual(used_labels, ["a", "b", "c"])
        decisions_files = list((self.runs_dir / "_plans").glob("*/decisions.jsonl"))
        self.assertTrue(decisions_files)
        self.assertIn("全部密钥冷却", decisions_files[0].read_text(encoding="utf-8"))

    def test_opencode_key_switch_rotates_all_ten_keys_then_falls_back(self):
        import subprocess
        from agy_task.runner import run_headless_agy
        from test_opencode_backend import create_fake_odkey_script

        pool_dir = self.temp_dir / "pool_ten"
        pool_dir.mkdir()
        expected_labels = [f"k{i:02d}" for i in range(10)]
        for name in expected_labels:
            (pool_dir / f"{name}.key").write_text(f"sk-fake-{name}-111111", encoding="utf-8")

        fake_odkey = create_fake_odkey_script(self.temp_dir / "fake_odkey_ten.py")
        subprocess.run(["git", "init"], cwd=self.workspace_dir, check=True, capture_output=True)
        run_dir = self.runs_dir / "ten-key-run"
        agents = []
        used_labels = []

        def fake_execute(**kwargs):
            kwargs["on_started"]()
            agent = kwargs["processor"].backend.name
            agents.append(agent)
            if agent == "opencode":
                used_labels.append((run_dir / "opencode-key-label.txt").read_text(encoding="utf-8").strip())
                kwargs["processor"].feed_line(json.dumps({
                    "type": "error", "sessionID": "ses_oc",
                    "error": {"name": "APIError", "data": {"statusCode": 429, "message": "quota exhausted"}},
                }))
                return 1, False, None, ""
            kwargs["processor"].feed_line(json.dumps({
                "type": "result", "sessionId": "cc_ok", "subtype": "success", "finalText": "done",
            }))
            return 0, False, None, ""

        with (
            mock.patch.dict(os.environ, {
                "OPENCODE_BIN": "opencode",
                "ODKEY_BIN": str(fake_odkey),
                "ODKEY_DIR": str(pool_dir),
            }),
            mock.patch("agy_task.runner._execute_turn_proc", side_effect=fake_execute),
            mock.patch("agy_task.runner.get_git_info", return_value=(None, None, None)),
            mock.patch("agy_task.backends.opencode.auto_commit"),
            mock.patch("agy_task.backends.commandcode.auto_commit"),
            mock.patch("agy_task.fallback.notify_if_enabled") as mock_notify,
        ):
            rc = run_headless_agy(
                "ten-key-run", "prompt", self.workspace_dir, runs_dir=self.runs_dir,
                agent="opencode", model="relay/deepseek-v4.1-flash-1214", effort="high",
                guard=True, no_account_check=True,
            )

        self.assertEqual(rc, 0)
        self.assertEqual(used_labels, expected_labels)
        self.assertEqual(agents, ["opencode"] * 10 + ["commandcode"])
        state = json.loads((pool_dir / "state.json").read_text(encoding="utf-8"))
        for name in expected_labels:
            self.assertIn("cooldown_until", state.get(name, {}))
        self.assertIn("全部密钥冷却", mock_notify.call_args[0][1])

    def test_opencode_mark_failure_same_peek_falls_back_without_loop(self):
        import subprocess
        from agy_task.runner import run_headless_agy

        pool_dir = self.temp_dir / "pool_stuck"
        pool_dir.mkdir()
        key_path = (pool_dir / "k1.key").resolve()
        key_path.write_text("sk-fake-k1-111111", encoding="utf-8")

        stuck_odkey = self.temp_dir / "stuck_odkey.py"
        stuck_odkey.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, sys\n"
            "from pathlib import Path\n"
            "args = sys.argv[1:]\n"
            "if args and args[0] == 'pick':\n"
            "    kf = str((Path(os.environ['ODKEY_DIR']) / 'k1.key').resolve())\n"
            "    print(json.dumps({'label': 'k1', 'key_file': kf}))\n"
            "    sys.exit(0)\n"
            "sys.exit(1)\n",
            encoding="utf-8",
        )
        stuck_odkey.chmod(0o755)
        subprocess.run(["git", "init"], cwd=self.workspace_dir, check=True, capture_output=True)
        agents = []

        def fake_execute(**kwargs):
            kwargs["on_started"]()
            agent = kwargs["processor"].backend.name
            agents.append(agent)
            if len(agents) > 4:
                raise AssertionError("infinite opencode retry loop detected")
            if agent == "opencode":
                kwargs["processor"].feed_line(json.dumps({
                    "type": "error", "sessionID": "ses_oc",
                    "error": {"name": "APIError", "data": {"statusCode": 429, "message": "quota exhausted"}},
                }))
                return 1, False, None, ""
            kwargs["processor"].feed_line(json.dumps({
                "type": "result", "sessionId": "cc_ok", "subtype": "success", "finalText": "done",
            }))
            return 0, False, None, ""

        with (
            mock.patch.dict(os.environ, {
                "OPENCODE_BIN": "opencode",
                "ODKEY_BIN": str(stuck_odkey),
                "ODKEY_DIR": str(pool_dir),
            }),
            mock.patch("agy_task.runner._execute_turn_proc", side_effect=fake_execute),
            mock.patch("agy_task.runner.get_git_info", return_value=(None, None, None)),
            mock.patch("agy_task.backends.opencode.auto_commit"),
            mock.patch("agy_task.backends.commandcode.auto_commit"),
            mock.patch("agy_task.fallback.notify_if_enabled") as mock_notify,
        ):
            rc = run_headless_agy(
                "stuck-mark-run", "prompt", self.workspace_dir, runs_dir=self.runs_dir,
                agent="opencode", model="relay/deepseek-v4.1-flash-1214", effort="high",
                guard=True, no_account_check=True,
            )

        self.assertEqual(rc, 0)
        self.assertEqual(agents, ["opencode", "commandcode"])
        self.assertNotIn("全部密钥冷却", mock_notify.call_args[0][1])
        self.assertIn("额度用完", mock_notify.call_args[0][1])

    def test_opencode_mark_failure_two_keys_falls_back_without_loop(self):
        import subprocess
        from agy_task.runner import run_headless_agy

        pool_dir = self.temp_dir / "pool_markfail_two"
        pool_dir.mkdir()
        for name in ("k1", "k2"):
            (pool_dir / f"{name}.key").write_text(f"sk-fake-{name}-111111", encoding="utf-8")

        calls_log = self.temp_dir / "markfail_calls.jsonl"
        markfail_odkey = self.temp_dir / "markfail_odkey.py"
        markfail_odkey.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, sys\n"
            "from pathlib import Path\n"
            "d = Path(os.environ['ODKEY_DIR'])\n"
            "sp = d / 'state.json'\n"
            "state = json.loads(sp.read_text(encoding='utf-8')) if sp.is_file() else {'seq': 0, 'used': {}}\n"
            "args = sys.argv[1:]\n"
            "with open(os.environ['ODKEY_CALLS_LOG'], 'a', encoding='utf-8') as lf:\n"
            "    lf.write(json.dumps(args) + '\\n')\n"
            "if args and args[0] == 'pick':\n"
            "    labels = sorted(p.stem for p in d.glob('*.key') if p.is_file())\n"
            "    used = state['used']\n"
            "    chosen = min(labels, key=lambda l: (used.get(l, 0), l))\n"
            "    if '--peek' not in args:\n"
            "        state['seq'] += 1\n"
            "        used[chosen] = state['seq']\n"
            "        sp.write_text(json.dumps(state), encoding='utf-8')\n"
            "    print(json.dumps({'label': chosen, 'key_file': str((d / f'{chosen}.key').resolve())}))\n"
            "    sys.exit(0)\n"
            "sys.exit(1)\n",
            encoding="utf-8",
        )
        markfail_odkey.chmod(0o755)
        subprocess.run(["git", "init"], cwd=self.workspace_dir, check=True, capture_output=True)
        agents = []

        def fake_execute(**kwargs):
            kwargs["on_started"]()
            agent = kwargs["processor"].backend.name
            agents.append(agent)
            if len(agents) > 4:
                raise AssertionError("infinite opencode retry loop detected")
            if agent == "opencode":
                kwargs["processor"].feed_line(json.dumps({
                    "type": "error", "sessionID": "ses_oc",
                    "error": {"name": "APIError", "data": {"statusCode": 429, "message": "quota exhausted"}},
                }))
                return 1, False, None, ""
            kwargs["processor"].feed_line(json.dumps({
                "type": "result", "sessionId": "cc_ok", "subtype": "success", "finalText": "done",
            }))
            return 0, False, None, ""

        with (
            mock.patch.dict(os.environ, {
                "OPENCODE_BIN": "opencode",
                "ODKEY_BIN": str(markfail_odkey),
                "ODKEY_DIR": str(pool_dir),
                "ODKEY_CALLS_LOG": str(calls_log),
            }),
            mock.patch("agy_task.runner._execute_turn_proc", side_effect=fake_execute),
            mock.patch("agy_task.runner.get_git_info", return_value=(None, None, None)),
            mock.patch("agy_task.backends.opencode.auto_commit"),
            mock.patch("agy_task.backends.commandcode.auto_commit"),
            mock.patch("agy_task.fallback.notify_if_enabled") as mock_notify,
        ):
            rc = run_headless_agy(
                "markfail-two-run", "prompt", self.workspace_dir, runs_dir=self.runs_dir,
                agent="opencode", model="relay/deepseek-v4.1-flash-1214", effort="high",
                guard=True, no_account_check=True,
            )

        self.assertEqual(rc, 0)
        self.assertEqual(agents, ["opencode", "commandcode"])
        self.assertNotIn("全部密钥冷却", mock_notify.call_args[0][1])
        self.assertIn("额度用完", mock_notify.call_args[0][1])
        odkey_calls = [json.loads(line) for line in calls_log.read_text(encoding="utf-8").splitlines() if line]
        self.assertFalse(any("--peek" in call for call in odkey_calls))

    def test_opencode_multiline_stderr_warning_then_quota_still_switches_key(self):
        import subprocess
        from agy_task.runner import run_headless_agy
        from test_opencode_backend import create_fake_odkey_script

        pool_dir = self.temp_dir / "pool_stderr"
        pool_dir.mkdir()
        for name in ("k1", "k2"):
            (pool_dir / f"{name}.key").write_text(f"sk-fake-{name}-111111", encoding="utf-8")

        fake_odkey = create_fake_odkey_script(self.temp_dir / "fake_odkey_stderr.py")
        subprocess.run(["git", "init"], cwd=self.workspace_dir, check=True, capture_output=True)
        run_dir = self.runs_dir / "stderr-quota-run"
        agents = []
        used_labels = []

        def fake_execute(**kwargs):
            kwargs["on_started"]()
            agent = kwargs["processor"].backend.name
            agents.append(agent)
            label = (run_dir / "opencode-key-label.txt").read_text(encoding="utf-8").strip()
            used_labels.append(label)
            if len(agents) == 1:
                stderr_text = "warning: config option X deprecated\nError: insufficient balance for account\n"
                Path(kwargs["stderr_file"]).write_text(stderr_text, encoding="utf-8")
                return 1, False, None, stderr_text
            kwargs["processor"].feed_line(json.dumps({
                "type": "text", "sessionID": "ses_ok", "part": {"type": "text", "text": "done"},
            }))
            return 0, False, None, ""

        with (
            mock.patch.dict(os.environ, {
                "OPENCODE_BIN": "opencode",
                "ODKEY_BIN": str(fake_odkey),
                "ODKEY_DIR": str(pool_dir),
            }),
            mock.patch("agy_task.runner._execute_turn_proc", side_effect=fake_execute),
            mock.patch("agy_task.runner.get_git_info", return_value=(None, None, None)),
            mock.patch("agy_task.backends.opencode.auto_commit"),
            mock.patch("agy_task.fallback.notify_if_enabled"),
        ):
            rc = run_headless_agy(
                "stderr-quota-run", "prompt", self.workspace_dir, runs_dir=self.runs_dir,
                agent="opencode", model="relay/deepseek-v4.1-flash-eco", effort="high",
                guard=True, no_account_check=True,
            )

        self.assertEqual(rc, 0)
        self.assertEqual(agents, ["opencode", "opencode"])
        self.assertEqual(used_labels, ["k1", "k2"])
        turn1_res = json.loads((run_dir / "turns/001/result.json").read_text(encoding="utf-8"))
        self.assertIn("warning: config option X deprecated", turn1_res["error"])
        state = json.loads((pool_dir / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(state.get("k1", {}).get("reason"), "quota")
        self.assertIn("cooldown_until", state.get("k1", {}))

    @mock.patch("agy_task.fallback.load_agent_config", new=config_with_empty_worker_fallback)
    def test_empty_fallback_chain_has_no_hidden_candidates(self):
        from agy_task.fallback import find_qualifying_fallback_model as find
        from agy_task.fallback import iter_fallback_models

        cfg = config_with_empty_worker_fallback()
        worker = cfg["roles"]["worker"]
        self.assertEqual(
            list(iter_fallback_models(*worker.split("/", 1), group="worker")),
            [],
        )
        self.assertIsNone(find(*worker.split("/", 1), group="worker"))
        with mock.patch("agy_task.agent_config.load_agent_config", new=config_with_empty_worker_fallback):
            from agy_task.agent_config import spawn_fallback_hint

            self.assertEqual(spawn_fallback_hint(*worker.split("/", 1), task_role="worker"), "")

    @mock.patch("agy_task.fallback.load_agent_config", new=config_with_roundtable_fallback)
    def test_roundtable_strong_fallback_swaps_neon_and_sol_never_hydrogen(self):
        from agy_task.fallback import _apply_role_fallback, iter_fallback_models

        neon_fb = [(ag, mo) for ag, mo, _ in iter_fallback_models("agy", "gemini-4-neon-high", group="roundtable")]
        sol_fb = [(ag, mo) for ag, mo, _ in iter_fallback_models("codex", "gpt-6.1-sol", group="roundtable")]
        opus = ("claude", "claude-opus-5-5")
        self.assertEqual(neon_fb, [("codex", "gpt-6.1-sol"), ("codex", "gpt-6.2-sol"), opus])
        self.assertEqual(sol_fb, [("codex", "gpt-6.2-sol"), ("agy", "gemini-4-neon-high"), opus])
        self.assertNotIn(("agy", "gemini-4-hydrogen-high"), neon_fb + sol_fb)

        # Once Neon fell back through Sol 6.1 -> Sol 6.2 -> Opus, Opus failing stops instead of looping back to Neon.
        run_dir = self.runs_dir / "rt-loop-stop"
        turn_dir = run_dir / "turns" / "002"
        turn_dir.mkdir(parents=True, exist_ok=True)
        run_json = run_dir / "run.json"
        run_data = {
            "run_id": "rt-loop-stop",
            "group": "roundtable",
            "agent": "claude",
            "model": "claude-opus-5-5",
            "quota_fallbacks": [
                {"from_agent": "agy", "from_model": "gemini-4-neon-high", "to_agent": "codex", "to_model": "gpt-6.1-sol"},
                {"from_agent": "codex", "from_model": "gpt-6.1-sol", "to_agent": "codex", "to_model": "gpt-6.2-sol"},
                {"from_agent": "codex", "from_model": "gpt-6.2-sol", "to_agent": "claude", "to_model": "claude-opus-5-5"},
            ],
        }
        run_json.write_text(json.dumps(run_data), encoding="utf-8")
        with mock.patch("agy_task.fallback.notify_if_enabled"), mock.patch("agy_task.fallback.notify_quota_exhausted"):
            ok, *_ = _apply_role_fallback(
                "rt-loop-stop", run_dir, self.runs_dir, turn_dir, 2, "claude", "claude-opus-5-5",
                run_data, {"status": "ERROR"}, no_account_check=True, run_json_path=run_json,
            )
        self.assertFalse(ok)

    @mock.patch("agy_task.fallback.load_agent_config", new=config_with_roundtable_fallback)
    def test_roundtable_deepseek_swaps_only_commandcode_and_never_strong(self):
        from agy_task.fallback import iter_fallback_models

        eco_fb = [
            (ag, mo)
            for ag, mo, _ in iter_fallback_models(
                "opencode", "relay/deepseek-v4.1-flash-eco", group="roundtable"
            )
        ]
        self.assertEqual(
            eco_fb,
            [
                ("commandcode", "deepseek/deepseek-v4.1-flash"),
                ("commandcode", "deepseek/deepseek-v4-flash-fast"),
            ],
        )
        sol_fb = [
            (ag, mo)
            for ag, mo, _ in iter_fallback_models(
                "codex", "gpt-6.1-sol", group="roundtable"
            )
        ]
        self.assertNotIn(("commandcode", "deepseek/deepseek-v4.1-flash"), sol_fb)
        self.assertNotIn(("commandcode", "deepseek/deepseek-v4-flash-fast"), sol_fb)

    def test_review_auto_handoff_rebuilds_brief_for_new_target(self):
        import agy_task.runner as runner_mod
        from agy_task.briefs import (
            append_brief_tail,
            get_deepseek_intern_note,
            get_review_verdict_rule,
        )
        from agy_task.codex_failover import TurnOutcome
        from agy_task.review_snapshot import build_review_snapshot

        cfg = config_review_sol_to_neon()
        snapshot = build_review_snapshot(cfg, "high", "act-brief")
        run_id = "review-brief-sol"
        run_dir = self.runs_dir / run_id
        run_dir.mkdir()
        run_data = {
            "run_id": run_id,
            "agent": "codex",
            "backend": "codex",
            "model": "gpt-6.2-sol",
            "latest_status": "ERROR",
            "task_role": "reviewer",
            "review_activity_id": "act-brief",
            "review_config_fingerprint": snapshot["config_fingerprint"],
            "review_snapshot": snapshot,
            "review_sequence": {"k": 1, "m": 1},
            "model_config_version": 2,
            "group": "review",
            "created_at": "2026-12-05T00:00:00+00:00",
            "cwd": str(self.workspace_dir),
        }
        (run_dir / "run.json").write_text(json.dumps(run_data), encoding="utf-8")
        base_brief = (
            "## Goal\nReview the change\n## Current state\nHEAD\n"
            "## Completion criteria\n- verdict\n## Validation\nbreadth: smallest\n"
        )
        old_brief = append_brief_tail(
            base_brief,
            agent="opencode",
            model="relay/deepseek-v4.1-flash-eco",
            group="review",
            task_role="reviewer",
        )
        self.assertIn(get_deepseek_intern_note(), old_brief)
        captured: dict = {}

        def fake_execute(**kwargs):
            kwargs["on_started"]()
            return TurnOutcome(1, stderr="429 rate limit exceeded quota")

        def fake_run(*args, **kwargs):
            captured.update(kwargs)
            return 0

        real_run = runner_mod.run_headless_agy
        with mock.patch("agy_task.fallback.load_agent_config", new=config_review_sol_to_neon), \
                mock.patch("agy_task.agent_config.load_agent_config", new=config_review_sol_to_neon), \
                mock.patch.object(runner_mod, "run_headless_agy", side_effect=fake_run), \
                mock.patch("agy_task.runner.handle_quota_exhaustion", return_value=(False, "codex", "gpt-6.2-sol", "high")), \
                mock.patch("agy_task.codex_failover.build_targets", side_effect=lambda ag, env, cid, prof, *_: (False, cid, prof)), \
                mock.patch("agy_task.codex_failover.execute_turn", side_effect=fake_execute), \
                mock.patch("agy_task.runner.get_git_info", return_value=(None, None, None)), \
                mock.patch("agy_task.backends.codex.CodexBackend.build_cmd", return_value=["codex", "exec", "prompt"]), \
                mock.patch("agy_task.fallback.notify_if_enabled"):
            rc = real_run(
                run_id, old_brief, self.workspace_dir,
                runs_dir=self.runs_dir, agent="codex", model="gpt-6.2-sol",
                effort="high", guard=False, no_account_check=True, group="review",
                task_role="reviewer", review_snapshot=snapshot,
                ticket_links=[{"repo": "owner/repo", "number": 901}],
            )
        self.assertEqual(rc, 0)
        self.assertEqual((captured.get("agent"), captured.get("model")),
                         ("agy", "gemini-4-neon-high"))
        new_brief = captured["prompt"]
        self.assertEqual(new_brief.count(get_review_verdict_rule()), 1)
        self.assertNotIn(get_deepseek_intern_note(), new_brief)
        meta = json.loads(
            (self.runs_dir / "review-brief-sol-agy-gemini-4-neon-high" / "run.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual((meta["agent"], meta["model"]), ("agy", "gemini-4-neon-high"))

    @mock.patch("agy_task.fallback.load_agent_config", new=config_with_roundtable_fallback)
    def test_roundtable_neon_aswap_exhausted_falls_back_to_sol_and_sol_to_neon(self):
        from agy_task.backends import get_backend
        from agy_task.fallback import handle_quota_exhaustion
        from agy_task.runner import run_headless_agy
        from agy_task.codex_failover import TurnOutcome

        # 1) Neon quota exhausted with aswap enabled and no accounts left -> tries Sol.
        run_dir = self.runs_dir / "rt-neon-aswap-exhausted"
        turn_dir = run_dir / "turns" / "001"
        turn_dir.mkdir(parents=True, exist_ok=True)
        run_json = run_dir / "run.json"
        run_data = {
            "run_id": "rt-neon-aswap-exhausted",
            "group": "roundtable",
            "agent": "agy",
            "model": "gemini-4-neon-high",
        }
        run_json.write_text(json.dumps(run_data), encoding="utf-8")
        with mock.patch("agy_task.fallback.is_aswap_enabled", return_value=True), \
                mock.patch("agy_task.backends.agy.is_aswap_enabled", return_value=True), \
                mock.patch("agy_task.account_pin.model_account", return_value=None), \
                mock.patch("agy_task.account_pin.select_account", return_value=(False, "all accounts exhausted")), \
                mock.patch("agy_task.fallback.notify_if_enabled"), \
                mock.patch("agy_task.fallback.notify_quota_exhausted"):
            retry, new_agent, new_model, _ = handle_quota_exhaustion(
                "rt-neon-aswap-exhausted", run_dir, self.runs_dir, turn_dir, 1,
                "agy", "gemini-4-neon-high", run_data, {"status": "ERROR"},
                get_backend("agy"), no_account_check=False,
                current_account="acct1@x", run_json_path=run_json,
            )
        self.assertEqual((retry, new_agent, new_model), (True, "codex", "gpt-6.1-sol"))

        # 1b) Neon with aswap enabled and account switch limit (2) reached -> still tries Sol.
        run_data_lim = {
            "run_id": "rt-neon-aswap-limit",
            "group": "roundtable",
            "agent": "agy",
            "model": "gemini-4-neon-high",
            "account_switches": [{"from": "a1"}, {"from": "a2"}],
        }
        with mock.patch("agy_task.fallback.is_aswap_enabled", return_value=True), \
                mock.patch("agy_task.backends.agy.is_aswap_enabled", return_value=True), \
                mock.patch("agy_task.account_pin.model_account", return_value=None), \
                mock.patch("agy_task.fallback.notify_if_enabled"), \
                mock.patch("agy_task.fallback.notify_quota_exhausted"):
            retry, new_agent, new_model, _ = handle_quota_exhaustion(
                "rt-neon-aswap-limit", run_dir, self.runs_dir, turn_dir, 3,
                "agy", "gemini-4-neon-high", run_data_lim, {"status": "ERROR"},
                get_backend("agy"), no_account_check=False,
                current_account="acct3@x", run_json_path=run_json,
            )
        self.assertEqual((retry, new_agent, new_model), (True, "codex", "gpt-6.1-sol"))

        # 2) Sol 6.1 quota exhausted -> tries Sol 6.2 first, then Neon in roundtable.
        calls = []
        def fake_execute(**kwargs):
            agent = kwargs["agent"]
            calls.append(agent)
            if agent == "codex":
                return TurnOutcome(1, stderr="429 rate limit exceeded quota")
            kwargs["processor"].feed_line(json.dumps({"event": "init", "conversation_id": "cid-neon-fb"}))
            kwargs["processor"].feed_line(json.dumps({
                "event": "result",
                "result": {"status": "SUCCESS", "response": "Neon fallback answer"},
            }))
            return TurnOutcome(0)

        with mock.patch("agy_task.codex_failover.build_targets", side_effect=lambda ag, env, cid, prof, *_: (ag == "codex", None if ag == "codex" else cid, None if ag == "codex" else prof)), \
                mock.patch("agy_task.codex_failover.execute_turn", side_effect=fake_execute), \
                mock.patch("agy_task.runner.get_git_info", return_value=(None, None, None)), \
                mock.patch("agy_task.backends.codex.CodexBackend.build_cmd", return_value=["codex", "exec", "prompt"]), \
                mock.patch("agy_task.backends.agy.AgyBackend.build_cmd", return_value=["agy", "-p", "prompt"]), \
                mock.patch("agy_task.fallback.notify_if_enabled"):
            rc = run_headless_agy(
                "rt-sol-to-neon", "Roundtable prompt", self.workspace_dir,
                runs_dir=self.runs_dir, agent="codex", model="gpt-6.1-sol",
                effort="high", guard=False, no_account_check=True, group="roundtable",
            )
        self.assertEqual(rc, 0)
        self.assertEqual(calls, ["codex", "codex", "agy"])
        meta = json.loads((self.runs_dir / "rt-sol-to-neon" / "run.json").read_text(encoding="utf-8"))
        self.assertEqual((meta["agent"], meta["model"]), ("agy", "gemini-4-neon-high"))
        self.assertEqual([(h["to_agent"], h["to_model"]) for h in meta["quota_fallbacks"]],
                         [("codex", "gpt-6.2-sol"), ("agy", "gemini-4-neon-high")])

    @mock.patch("agy_task.fallback.load_agent_config", new=config_with_roundtable_fallback)
    def test_roundtable_deepseek_ordinary_error_stays_error(self):
        from agy_task.runner import run_headless_agy

        agents = []

        def fake_execute(**kwargs):
            kwargs["on_started"]()
            agents.append(kwargs["processor"].backend.name)
            return 1, False, None, "unexpected parser crash"

        cfg_patches = [
            mock.patch("agy_task.runner.load_agent_config", new=config_with_roundtable_fallback),
            mock.patch("agy_task.runner._execute_turn_proc", side_effect=fake_execute),
            mock.patch("agy_task.runner.get_git_info", return_value=(None, None, None)),
            mock.patch("agy_task.backends.opencode.OpenCodeBackend.build_cmd", return_value=["opencode"]),
            mock.patch("agy_task.fallback.notify_if_enabled"),
        ]
        for p in cfg_patches:
            p.start()
            self.addCleanup(p.stop)
        rc = run_headless_agy(
            "rt-ds-service-error", "prompt", self.workspace_dir,
            runs_dir=self.runs_dir, agent="opencode", model="relay/deepseek-v4.1-flash-eco",
            effort="high", guard=False, no_account_check=True, group="roundtable",
        )
        self.assertNotEqual(rc, 0)
        self.assertEqual(agents, ["opencode"])
        meta = json.loads((self.runs_dir / "rt-ds-service-error" / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["latest_status"], "ERROR")
        self.assertEqual((meta["agent"], meta["model"]), ("opencode", "relay/deepseek-v4.1-flash-eco"))

    @mock.patch("agy_task.fallback.load_agent_config", new=config_with_roundtable_fallback)
    def test_roundtable_sol_503_switches_to_another_strong_model(self):
        from agy_task.runner import run_headless_agy

        agents = []

        def fake_execute(**kwargs):
            kwargs["on_started"]()
            agents.append(kwargs["processor"].backend.name)
            if len(agents) == 1:
                return 1, False, None, "503 Service Unavailable"
            return 0, False, None, ""

        with (
            mock.patch("agy_task.runner.load_agent_config", new=config_with_roundtable_fallback),
            mock.patch("agy_task.runner._execute_turn_proc", side_effect=fake_execute),
            mock.patch("agy_task.runner.get_git_info", return_value=(None, None, None)),
            mock.patch("agy_task.codex_failover.build_targets",
                       side_effect=lambda ag, env, cid, prof, *_: (False, cid, prof)),
            mock.patch("agy_task.backends.codex.CodexBackend.build_cmd", return_value=["codex", "exec", "prompt"]),
            mock.patch("agy_task.fallback.notify_if_enabled"),
        ):
            rc = run_headless_agy(
                "rt-sol-service-error", "prompt", self.workspace_dir,
                runs_dir=self.runs_dir, agent="codex", model="gpt-6.1-sol",
                effort="high", guard=False, no_account_check=True, group="roundtable",
            )
        self.assertEqual(rc, 0)
        self.assertEqual(agents, ["codex", "codex"])
        meta = json.loads((self.runs_dir / "rt-sol-service-error" / "run.json").read_text(encoding="utf-8"))
        self.assertEqual((meta["agent"], meta["model"]), ("codex", "gpt-6.2-sol"))
        self.assertEqual([(h["to_agent"], h["to_model"]) for h in meta["quota_fallbacks"]],
                         [("codex", "gpt-6.2-sol")])
        fallback_brief = (
            self.runs_dir / "rt-sol-service-error" / "turns" / "002" / "brief.md"
        ).read_text(encoding="utf-8")
        self.assertEqual(fallback_brief, "prompt")
        self.assertNotIn("Reply contract:", fallback_brief)

    def test_fallback_cross_agent_rebuilds_executor_note_once(self):
        from agy_task.briefs import append_brief_tail, get_deepseek_intern_note
        from agy_task.runner import _fallback_target_prompt

        base = "## Goal\ntest\n## Current state\ntest\n## Completion criteria\n- test\n## Validation\nbreadth: smallest\n"
        old_brief = append_brief_tail(
            base, agent="opencode", model="relay/deepseek-v4.1-flash-eco",
            group="investigation", task_role=None,
        )
        note = get_deepseek_intern_note()
        self.assertEqual(old_brief.count(note), 1)
        options = {
            "reply_contract": True, "review_verdict": True,
            "deepseek_note": True, "human_speak_note": True,
        }
        rebuilt = _fallback_target_prompt(
            old_brief, agent="commandcode", model="deepseek/deepseek-v4.1-flash",
            group="investigation", task_role=None, options=options,
        )
        self.assertEqual(rebuilt.count(note), 1)
        self.assertNotIn(note + "\n\n" + note, rebuilt)

    def test_fallback_without_brief_tail_options_keeps_old_prompt(self):
        from agy_task.runner import _fallback_target_prompt

        base = "## Goal\ninvestigate\n## Current state\nHEAD\n## Completion criteria\n- report\n## Validation\nbreadth: smallest\n"
        self.assertEqual(_fallback_target_prompt(
            base, agent="commandcode", model="deepseek/deepseek-v4.1-flash",
            group="investigation", task_role=None, options=None,
        ), base)

    def test_fallback_real_run_to_commandcode_gains_executor_note_once(self):
        from agy_task.briefs import get_deepseek_intern_note
        from agy_task.runner import run_headless_agy

        base = "## Goal\ninvestigate\n## Current state\nHEAD\n## Completion criteria\n- report\n## Validation\nbreadth: smallest\n"
        note = get_deepseek_intern_note()
        self.assertNotIn(note, base)
        run_dir = self.runs_dir / "investigation-fallback"
        run_dir.mkdir()
        options = {
            "reply_contract": True, "review_verdict": True,
            "deepseek_note": True, "human_speak_note": True,
        }
        (run_dir / "run.json").write_text(json.dumps({
            "run_id": "investigation-fallback", "group": "investigation",
            "brief_tail_options": options,
        }), encoding="utf-8")
        calls = []

        def fake_execute(**kwargs):
            kwargs["on_started"]()
            calls.append(kwargs["processor"].backend.name)
            if kwargs["processor"].backend.name == "agy":
                return 1, False, "--effort is not supported for model", "--effort is not supported for model"
            return 0, False, None, ""

        with (
            mock.patch("agy_task.runner._execute_turn_proc", side_effect=fake_execute),
            mock.patch("agy_task.runner.get_git_info", return_value=(None, None, None)),
            mock.patch("agy_task.backends.agy.AgyBackend.build_cmd", return_value=["agy"]),
            mock.patch("agy_task.backends.commandcode.CommandCodeBackend.build_cmd",
                       return_value=["commandcode"]),
            mock.patch("agy_task.fallback.notify_if_enabled"),
        ):
            rc = run_headless_agy(
                "investigation-fallback", base, self.workspace_dir,
                runs_dir=self.runs_dir, agent="agy", model="gemini-4-hydrogen-high",
                effort="high", guard=False, no_account_check=True, group="investigation",
            )
        self.assertEqual(rc, 0)
        self.assertEqual(calls, ["agy", "commandcode"])
        brief = (run_dir / "turns" / "002" / "brief.md").read_text(encoding="utf-8")
        self.assertEqual(brief.count(note), 1)

    def test_fallback_old_run_without_options_keeps_old_prompt(self):
        from agy_task.runner import run_headless_agy

        base = "## Goal\ninvestigate\n## Current state\nHEAD\n## Completion criteria\n- report\n## Validation\nbreadth: smallest\n"
        run_dir = self.runs_dir / "old-investigation"
        run_dir.mkdir()
        (run_dir / "run.json").write_text(json.dumps({
            "run_id": "old-investigation", "group": "investigation",
        }), encoding="utf-8")
        calls = []

        def fake_execute(**kwargs):
            kwargs["on_started"]()
            calls.append(kwargs["processor"].backend.name)
            if kwargs["processor"].backend.name == "agy":
                return 1, False, "--effort is not supported for model", "--effort is not supported for model"
            return 0, False, None, ""

        with (
            mock.patch("agy_task.runner._execute_turn_proc", side_effect=fake_execute),
            mock.patch("agy_task.runner.get_git_info", return_value=(None, None, None)),
            mock.patch("agy_task.backends.agy.AgyBackend.build_cmd", return_value=["agy"]),
            mock.patch("agy_task.backends.commandcode.CommandCodeBackend.build_cmd",
                       return_value=["commandcode"]),
            mock.patch("agy_task.fallback.notify_if_enabled"),
        ):
            rc = run_headless_agy(
                "old-investigation", base, self.workspace_dir,
                runs_dir=self.runs_dir, agent="agy", model="gemini-4-hydrogen-high",
                effort="high", guard=False, no_account_check=True, group="investigation",
            )
        self.assertEqual(rc, 0)
        self.assertEqual(calls, ["agy", "commandcode"])
        brief = (run_dir / "turns" / "002" / "brief.md").read_text(encoding="utf-8")
        self.assertEqual(brief, base)

    def _spawn_opencode_quota_fallback(self, run_id: str, *spawn_options: str) -> Path:
        import subprocess

        from test_opencode_backend import create_fake_odkey_script

        from agy_task import cmd_spawn
        from agy_task.cli import build_parser

        pool_dir = self.temp_dir / "pool_flags"
        pool_dir.mkdir()
        (pool_dir / "k1.key").write_text("sk-fake-k1-111111", encoding="utf-8")
        fake_odkey = create_fake_odkey_script(self.temp_dir / "fake_odkey_flags.py")
        subprocess.run(["git", "init"], cwd=self.workspace_dir, check=True, capture_output=True)
        brief_path = self.temp_dir / "brief_flags.md"
        base = "## Goal\ninvestigate\n## Current state\nHEAD\n## Completion criteria\n- report\n## Validation\nbreadth: smallest\n"
        brief_path.write_text(base, encoding="utf-8")
        calls = []

        def fake_execute(**kwargs):
            kwargs["on_started"]()
            agent = kwargs["processor"].backend.name
            calls.append(agent)
            if agent == "opencode":
                kwargs["processor"].feed_line(json.dumps({
                    "type": "error", "sessionID": "ses_oc",
                    "error": {"name": "APIError", "data": {"statusCode": 429, "message": "quota exhausted"}},
                }))
                return 1, False, None, ""
            kwargs["processor"].feed_line(json.dumps({
                "type": "result", "sessionId": "cc_ok", "subtype": "success", "finalText": "done",
            }))
            return 0, False, None, ""

        args = build_parser().parse_args([
            "spawn", "--id", run_id, "--brief", str(brief_path),
            "--cwd", str(self.workspace_dir), "--runs-dir", str(self.runs_dir),
            "--why", "fallback test",
            "--agent", "opencode", "--model", "relay/deepseek-v4.1-flash-1214",
            "--title", "fallback", "--no-brief-check", "--no-account-check", *spawn_options, "--foreground",
        ])
        with (
            mock.patch.dict(os.environ, {
                "OPENCODE_BIN": "opencode", "ODKEY_BIN": str(fake_odkey),
                "ODKEY_DIR": str(pool_dir),
            }),
            mock.patch("agy_task.runner._execute_turn_proc", side_effect=fake_execute),
            mock.patch("agy_task.runner.get_git_info", return_value=(None, None, None)),
            mock.patch("agy_task.backends.opencode.auto_commit"),
            mock.patch("agy_task.backends.commandcode.auto_commit"),
            mock.patch("agy_task.concurrency.check_spawn_concurrency", return_value=(True, "")),
            mock.patch("agy_task.fallback.notify_if_enabled"),
            self.assertRaises(SystemExit) as result,
        ):
            cmd_spawn(args)
        self.assertEqual(result.exception.code, 0)
        self.assertEqual(calls, ["opencode", "commandcode"])
        return self.runs_dir / run_id

    def test_spawn_flags_stay_off_after_opencode_quota_fallback(self):
        from agy_task.briefs import get_deepseek_intern_note

        run_dir = self._spawn_opencode_quota_fallback(
            "flags-fallback", "--group", "investigation", "--no-deepseek-note", "--no-reply-contract",
        )
        data = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(data["brief_tail_options"], {
            "reply_contract": False, "review_verdict": True,
            "deepseek_note": False, "human_speak_note": True,
        })
        fallback_brief = (
            run_dir / "turns" / "002" / "brief.md"
        ).read_text(encoding="utf-8")
        self.assertNotIn(get_deepseek_intern_note(), fallback_brief)
        self.assertNotIn("Reply contract:", fallback_brief)

    def test_worker_header_and_notes_survive_opencode_quota_fallback(self) -> None:
        from agy_task.briefs import (
            get_deepseek_intern_note,
            get_human_speak_note,
            get_reply_contract,
        )

        run_dir = self._spawn_opencode_quota_fallback(
            "worker-fallback", "--task-role", "worker", "--ticket", "owner/repo#1",
        )
        original = (run_dir / "turns/001/brief.md").read_text(encoding="utf-8")
        retry = (run_dir / "turns/002/brief.md").read_text(encoding="utf-8")
        for part in (
            "Fresh implementation session.",
            get_human_speak_note(),
            get_reply_contract(),
            get_deepseek_intern_note(),
        ):
            with self.subTest(part=part.splitlines()[0]):
                self.assertEqual(retry.count(part), 1)
        self.assertEqual(retry, original)

    def test_codex_quota_fallback_appends_missing_deepseek_note(self) -> None:
        from agy_task.briefs import (
            get_deepseek_intern_note,
            get_human_speak_note,
            get_reply_contract,
        )
        from agy_task.runner import _execute_turn_proc
        from test_codex_backend import create_fake_codex_script

        codex = create_fake_codex_script(self.temp_dir / "fake_codex.py")
        config = _REAL_LOAD_AGENT_CONFIG()
        config["roles"]["worker"] = "codex/gpt-6.1-sol"
        config_file = self.temp_dir / "codex-first.json"
        config_file.write_text(json.dumps(config), encoding="utf-8")
        args = cli.build_parser().parse_args([
            "spawn", "--id", "codex-deepseek", "--brief", str(self.brief_file),
            "--cwd", str(self.workspace_dir), "--runs-dir", str(self.runs_dir),
            "--why", "test codex fallback", "--title", "Fallback",
            "--agent", "codex", "--model", "gpt-6.1-sol", "--task-role", "worker",
            "--ticket", "owner/repo#1", "--no-account-check", "--no-guard", "--foreground",
        ])

        sent: list[str] = []

        def execute(**kwargs):
            if kwargs["processor"].backend.name != "commandcode":
                return _execute_turn_proc(**kwargs)
            sent.append(kwargs["cmd"][-1])
            kwargs["on_started"]()
            kwargs["processor"].feed_line(json.dumps({
                "type": "result", "sessionId": "cc_ok", "subtype": "success", "finalText": "done",
            }))
            return 0, False, None, ""

        with (
            mock.patch.dict(os.environ, {
                "CODEX_BIN": f"{sys.executable} {codex}", "FAKE_CODEX_MODE": "quota",
                "AGY_TASK_AGENTS_CONFIG": str(config_file),
            }),
            mock.patch("agy_task.runner._execute_turn_proc", side_effect=execute),
            mock.patch("agy_task.fallback.notify_if_enabled"),
            mock.patch("agy_task.concurrency.check_spawn_concurrency", return_value=(True, None)),
            self.assertRaises(SystemExit) as result,
        ):
            cli.cmd_spawn(args)
        self.assertEqual(result.exception.code, 0)
        run = self.runs_dir / "codex-deepseek"
        original = (run / "turns/001/brief.md").read_text(encoding="utf-8")
        retry = (run / "turns/002/brief.md").read_text(encoding="utf-8")
        note = get_deepseek_intern_note()
        self.assertNotIn(note, original)
        self.assertEqual(sent, [original.rstrip() + "\n\n" + note + "\n"])
        for part in (
            "Fresh implementation session.",
            get_human_speak_note(),
            get_reply_contract(),
            note,
        ):
            with self.subTest(part=part.splitlines()[0]):
                self.assertEqual(retry.count(part), 1)
        record = json.loads((run / "run.json").read_text(encoding="utf-8"))
        body = self.brief_file.read_text(encoding="utf-8")
        self.assertTrue(original[record["brief_body_offset"]:].startswith(body))
        self.assertTrue(retry[record["brief_body_offsets"]["2"]:].startswith(body))

if __name__ == "__main__":
    unittest.main()
