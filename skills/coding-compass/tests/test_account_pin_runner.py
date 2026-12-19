"""Runner/fallback integration with fake processes and commits disabled."""
import contextlib
import io
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

try:
    from .test_account_pin import PinFixture
except ImportError:
    from test_account_pin import PinFixture
from agy_task import account_pin as pin, fallback, runner
from agy_task.backends.agy import AgyBackend


class PinRunnerTest(PinFixture):
    def run_worker(self, model="paid", resume=None, turn=1):
        with mock.patch.object(pin, "os", SimpleNamespace(name="posix")), \
                mock.patch.object(AgyBackend, "post_turn"), \
                mock.patch.object(runner, "get_git_info", return_value=(None, None, None)):
            return runner.run_headless_agy("job", "do work", self.root, runs_dir=self.runs,
                                           guard=False, model=model, resume_cid=resume, turn_num=turn)

    def make_worker(self, quota=False):
        script = self.root / "agy.py"
        script.write_text('''import json, sys
args = sys.argv[1:]
cid = args[args.index("--conversation") + 1] if "--conversation" in args else "conversation"
print(json.dumps({"event": "init", "conversation_id": cid}))
print(json.dumps({"event": "result", "result": {"response": "done", "status": "SUCCESS"}}))
''', encoding="utf-8")
        os.environ["AGY_BIN"] = str(script)

    def test_runner_persists_selected_account_and_resume_run_keeps_it(self):
        self.make_worker()
        self.assertEqual(self.run_worker(), 0)
        run = self.runs / "job" / "run.json"
        data = json.loads(run.read_text(encoding="utf-8"))
        self.assertEqual(data["account"], "paid@x")
        self.assertEqual(data["conversation_id"], "conversation")
        self.assertEqual(self.run_worker(resume="conversation", turn=2), 0)
        runs = [args for args in self.logs() if args[0] == "run"]
        self.assertEqual([args[1] for args in runs], ["paid@x", "paid@x"])
        self.assertIn("--conversation", runs[-1])
        for args in runs:
            self.assertIn("--no-failover", args)
            self.assertNotIn("exec", args)
            self.assertNotIn("--max-hops", args)
        # A changed model policy refuses resume and preserves the original account/conversation.
        self.cfg["agents"]["agy"]["models"]["paid"]["account"] = "other"
        self.cfg_save()
        before = run.read_bytes()
        self.assertEqual(self.run_worker(resume="conversation", turn=3), 2)
        self.assertEqual(run.read_bytes(), before)
        data = json.loads(run.read_text(encoding="utf-8"))
        self.assertEqual((data["account"], data["conversation_id"]), ("paid@x", "conversation"))
        self.assertEqual(len([a for a in self.logs() if a[0] == "run"]), 2)
        self.assertFalse((self.runs / "_locks" / "account.lock").exists())

    def test_resume_unavailable_refuses_before_worker_and_preserves_account(self):
        self.make_worker()
        self.assertEqual(self.run_worker(), 0)
        before = sum(args[0] == "run" for args in self.logs())
        self.state["accounts"][0]["usageStatus"] = "expired"
        self.state_save()
        self.assertEqual(self.run_worker(resume="conversation", turn=2), 2)
        self.assertEqual(sum(args[0] == "run" for args in self.logs()), before)
        data = json.loads((self.runs / "job" / "run.json").read_text(encoding="utf-8"))
        self.assertEqual((data["account"], data["latest_status"]), ("paid@x", "SUCCESS"))

    def test_missing_resume_account_refuses(self):
        self.make_worker()
        self.assertEqual(self.run_worker(resume="external-cid"), 2)
        self.assertFalse(self.log_path.exists())

    def test_spawn_missing_pin_returns_two_and_releases_lock(self):
        self.cfg["agents"]["agy"]["models"]["paid"]["account"] = "missing"
        self.cfg_save()
        self.assertEqual(self.run_worker(), 2)
        self.assertFalse((self.runs / "_locks" / "account.lock").exists())

    def fallback_call(self, model="paid", data=None):
        data = data if data is not None else {}
        run_dir = self.runs / "job"
        turn_dir = run_dir / "turns" / "001"
        turn_dir.mkdir(parents=True, exist_ok=True)
        path = run_dir / "run.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return fallback.handle_quota_exhaustion(
            "job", run_dir, self.runs, turn_dir, 1, "agy", model, data, {}, AgyBackend(),
            current_account="paid@x" if model == "paid" else "free@x", current_cid="conversation",
            run_json_path=path)

    def test_pinned_quota_uses_role_fallback_without_switch(self):
        with mock.patch.object(fallback, "record_decision"), mock.patch.object(fallback, "notify_if_enabled"):
            data = {"agent": "agy", "account": "paid@x", "conversation_id": "conversation"}
            result = self.fallback_call(data=data)
        self.assertEqual(result[:3], (True, "agy", "free"))
        self.assertIsNone(data["conversation_id"])
        self.assertEqual(data["account"], "unknown")
        self.assertFalse(any(a[0] == "switch" for a in self.logs()))

    def test_free_quota_selects_only_another_free_account(self):
        data = {}
        with mock.patch.object(pin, "os", SimpleNamespace(name="posix")):
            result = self.fallback_call("free", data)
        self.assertTrue(result[0])
        self.assertEqual(data["account"], "other@x")
        self.assertEqual(data["account_switches"][0]["from"], "free@x")
        self.assertFalse(any(args[0] == "switch" for args in self.logs()))
        data = {"account_switches": [{}, {}]}
        with mock.patch.object(fallback, "_notify_quota"):
            self.assertFalse(self.fallback_call("free", data)[0])

    def test_free_quota_does_not_reuse_exhausted_or_pinned_accounts(self):
        data = {"account_switches": [{"from": "other@x"}]}
        with mock.patch.object(fallback, "_notify_quota"):
            self.assertFalse(self.fallback_call("free", data)[0])

    def test_route_write_is_verified_and_failed_write_prevents_retry(self):
        path = self.root / "route.json"
        pin.save_route(path, {"account": "other@x"})
        self.assertEqual(json.loads(path.read_text()), {"account": "other@x"})
        self.assertFalse(list(self.root.glob(".*.tmp")))
        with mock.patch.object(pin, "save_route", side_effect=OSError("disk full")), \
                mock.patch.object(pin, "os", SimpleNamespace(name="posix")):
            self.assertFalse(self.fallback_call("free")[0])

    def test_linux_free_quota_restarts_original_brief_on_another_free_account(self):
        self.make_worker()
        seen = []

        def execute(**kw):
            seen.append(kw["cmd"])
            kw["on_started"]()
            processor = kw["processor"]
            processor.conversation_id = "conversation"
            processor.last_response_text = "done"
            return SimpleNamespace(exit_code=1 if len(seen) == 1 else 0,
                                   timed_out=False, error="quota" if len(seen) == 1 else None,
                                   stderr="", error_details=None, recovered_errors=(), account=None)

        with mock.patch.object(runner.codex_failover, "execute_turn", side_effect=execute):
            self.assertEqual(self.run_worker(model="free"), 0)
        self.assertEqual([cmd[3] for cmd in seen], ["free@x", "other@x"])
        self.assertNotIn("--conversation", seen[-1])
        self.assertIn("do work", seen[-1][seen[-1].index("-p") + 1])
        self.assertIn("外部效果", seen[-1][seen[-1].index("-p") + 1])

    def test_linux_quota_switch_start_failure_persists_reason(self):
        reason = "Account is still unmanaged after aswap switch"
        seen = []

        def execute(**kw):
            seen.append(kw["cmd"])
            kw["on_started"]()
            kw["processor"].conversation_id = "conversation"
            return SimpleNamespace(exit_code=1, timed_out=False,
                                   error="quota" if len(seen) == 1 else None,
                                   stderr="" if len(seen) == 1 else reason,
                                   error_details=None, recovered_errors=(), account=None)

        with mock.patch.object(runner.codex_failover, "execute_turn", side_effect=execute), \
                contextlib.redirect_stderr(io.StringIO()) as stderr:
            self.assertEqual(self.run_worker(model="free"), 1)
        self.assertEqual([cmd[3] for cmd in seen], ["free@x", "other@x"])
        for relative in ("result.json", "turns/002/result.json"):
            result = json.loads((self.runs / "job" / relative).read_text(encoding="utf-8"))
            self.assertEqual((result["status"], result["account"]), ("ERROR", "other@x"))
            self.assertIn(reason, result["error"])
        self.assertIn(reason, stderr.getvalue())
        self.assertFalse((self.runs / "_locks" / "account.lock").exists())

    def test_fixed_quota_failure_enters_model_fallback_and_free_run(self):
        self.make_worker()
        seen = []

        def execute(**kw):
            seen.append(kw["cmd"])
            kw["on_started"]()
            processor = kw["processor"]
            processor.conversation_id = "conversation"
            processor.last_response_text = "done"
            return SimpleNamespace(exit_code=1 if len(seen) == 1 else 0,
                                   timed_out=False, error="quota exceeded" if len(seen) == 1 else None,
                                   stderr="", error_details=None, recovered_errors=(), account=None)

        with mock.patch.object(runner.codex_failover, "execute_turn", side_effect=execute), \
                mock.patch.object(fallback, "record_decision"), mock.patch.object(fallback, "notify_if_enabled"):
            self.assertEqual(self.run_worker(), 0)
        self.assertEqual([cmd[3] for cmd in seen], ["paid@x", "free@x"])
        self.assertNotIn("--conversation", seen[-1])

    def test_exception_and_interrupt_release_lock(self):
        self.make_worker()
        for error in (RuntimeError("failed launch"), KeyboardInterrupt()):
            with self.subTest(error=type(error).__name__), \
                    mock.patch.object(runner.codex_failover, "execute_turn", side_effect=error):
                if isinstance(error, KeyboardInterrupt):
                    with self.assertRaises(KeyboardInterrupt):
                        self.run_worker()
                else:
                    self.assertEqual(self.run_worker(), 1)
            self.assertFalse((self.runs / "_locks" / "account.lock").exists())

    def test_legacy_flash_on_paid_account_refuses_without_rerouting(self):
        self.make_worker()
        run = self.runs / "job" / "run.json"
        run.parent.mkdir()
        saved = {"account": "paid@x", "conversation_id": "conversation", "model": "free"}
        run.write_text(json.dumps(saved), encoding="utf-8")
        before = run.read_bytes()
        self.assertEqual(self.run_worker(model="free", resume="conversation", turn=2), 2)
        self.assertEqual(run.read_bytes(), before)
        data = json.loads(run.read_text(encoding="utf-8"))
        self.assertEqual({key: data[key] for key in saved}, saved)
        self.assertFalse(any(a[0] in ("run", "switch") for a in self.logs()))

    def test_missing_aswap_refuses_new_and_resumed_runs(self):
        self.make_worker()
        with mock.patch.dict(os.environ, {"AGY_TASK_ASWAP": str(self.root / "missing")}):
            self.assertEqual(self.run_worker(), 2)
            self.assertEqual(self.run_worker(resume="conversation", turn=2), 2)
        self.assertFalse(self.log_path.exists())
        self.assertFalse((self.runs / "_locks" / "account.lock").exists())

    def test_no_account_check_uses_plain_command_even_with_aswap_present(self):
        self.make_worker()
        with mock.patch.object(AgyBackend, "post_turn"):
            self.assertEqual(runner.run_headless_agy(
                "job", "do work", self.root, runs_dir=self.runs,
                guard=False, model="paid", no_account_check=True), 0)
        self.assertFalse(self.log_path.exists())

    def test_custom_chain_skips_exhausted_shared_account_even_with_stale_ok_status(self):
        from agy_task.backends.codex import CodexBackend
        self.cfg["agents"]["agy"]["models"]["same-account"] = dict(self.cfg["agents"]["agy"]["models"]["paid"])
        self.cfg["agents"]["codex"] = {"command": "codex", "max_parallel": 2,
                                      "models": {"backup": dict(self.cfg["agents"]["pi"]["models"]["backup"])}}
        self.cfg["roles"]["fallback_workers"] = ["agy/paid", "agy/same-account", "codex/backup"]
        self.cfg_save()
        seen = []

        def execute(**kw):
            seen.append(kw["agent"])
            kw["on_started"]()
            kw["processor"].conversation_id = "conversation"
            kw["processor"].last_response_text = "done"
            return SimpleNamespace(exit_code=1 if len(seen) == 1 else 0,
                                   timed_out=False, error="quota" if len(seen) == 1 else None,
                                   stderr="", error_details=None, recovered_errors=(), account=None)

        with mock.patch.dict(os.environ, {"CODEX_FAILOVER": "0"}), \
                mock.patch.object(pin, "select_account", wraps=pin.select_account) as select, \
                mock.patch.object(runner.codex_failover, "execute_turn", side_effect=execute), \
                mock.patch.object(CodexBackend, "build_cmd", return_value=["fake-codex"]), \
                mock.patch.object(CodexBackend, "post_turn"), \
                mock.patch.object(fallback, "record_decision"), mock.patch.object(fallback, "notify_if_enabled"):
            self.assertEqual(self.run_worker(model="paid"), 0)
        candidate_calls = [call for call in select.call_args_list if call.args[0] == "same-account"]
        self.assertEqual(len(candidate_calls), 1)
        self.assertEqual(candidate_calls[0].kwargs["exclude"], {"paid@x"})
        self.assertEqual(seen, ["agy", "codex"])
        data = json.loads((self.runs / "job" / "run.json").read_text(encoding="utf-8"))
        self.assertEqual((data["agent"], data["model"]), ("codex", "backup"))
        self.assertFalse(any(a[0] == "switch" for a in self.logs()))
