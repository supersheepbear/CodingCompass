"""aswap slot boundaries, account shortages and configuration regressions; no real tools."""
import contextlib
import io
import json
import os
from types import SimpleNamespace
from unittest import mock

import test_account_pin as fixtures
import test_account_pin_runner as worker_fixtures
from agy_task import account_pin as pin, accounts, agent_config, concurrency, round_preflight, runner, fallback
from agy_task.backends.agy import AgyBackend


class AccountBoundaryTest(fixtures.PinFixture):
    make_worker = worker_fixtures.PinRunnerTest.make_worker

    def run_worker(self, model):
        with mock.patch.object(pin, "os", SimpleNamespace(name="posix")), \
                mock.patch.object(runner, "get_git_info", return_value=(None, None, None)):
            return runner.run_headless_agy("job", "do work", self.root, runs_dir=self.runs,
                                           guard=False, model=model, tier="轻")

    def test_legacy_wrapper_unexpected_marker_rejects_result_defensively(self):
        # A nonconforming/custom wrapper may still emit an exec-era marker.
        # This is defense after the fact, not the no-failover identity guarantee.
        for model, actual in (("paid", 2), ("free", 1)):
            with self.subTest(model=model):
                self.make_worker()
                self.state["legacy_reported_number"] = actual
                self.state_save()
                with mock.patch.object(AgyBackend, "post_turn") as commit, \
                        contextlib.redirect_stderr(io.StringIO()) as stderr:
                    self.assertEqual(self.run_worker(model=model), 1)
                    commit.assert_not_called()
                path = self.runs / "job"
                saved = json.loads((path / "run.json").read_text(encoding="utf-8"))
                result = json.loads((path / "result.json").read_text(encoding="utf-8"))
                expected = "paid@x" if model == "paid" else "free@x"
                self.assertEqual((saved["account"], saved["conversation_id"], saved["latest_status"]),
                                 (expected, None, "ERROR"))
                self.assertEqual((result["status"], result["exit_code"], result["error"]),
                                 ("ERROR", 1, "aswap_account_mismatch"))
                self.assertIsNone(result["conversation_id"])
                self.assertIn("aswap used an unexpected account", stderr.getvalue())
                self.assertIn(expected, stderr.getvalue())
                self.assertIn("aswap: running on account", result["error_details"]["stderr_tail"])
                self.assertEqual(len(list((path / "turns").iterdir())), 1)
                self.assertFalse((self.runs / "_locks" / "account.lock").exists())

    def test_linux_run_start_failure_exposes_stderr_for_fixed_and_free_accounts(self):
        reason = "Account is still unmanaged after aswap switch"
        source = self.fake.read_text(encoding="utf-8")
        source = source.replace('    rest = args[args.index("--") + 1:]',
                                '    print("early diagnostic\\n" * 20 + ' + repr(reason) +
                                ', file=sys.stderr)\n    sys.exit(1)\n'
                                '    rest = args[args.index("--") + 1:]')
        self.fake.write_text(source, encoding="utf-8")
        for model in ("paid", "free"):
            with self.subTest(model=model), contextlib.redirect_stderr(io.StringIO()) as stderr, \
                    mock.patch.object(AgyBackend, "post_turn"):
                self.assertEqual(self.run_worker(model), 1)
                for relative in ("result.json", "turns/001/result.json"):
                    result = json.loads((self.runs / "job" / relative).read_text(encoding="utf-8"))
                    self.assertEqual(result["status"], "ERROR")
                    self.assertIn(reason, result["error"])
                    self.assertLessEqual(len(result["error"].splitlines()), 10)
                self.assertIn(reason, stderr.getvalue())
                self.assertFalse((self.runs / "_locks" / "account.lock").exists())

    def test_error_reporting_preserves_existing_errors_and_windows_output(self):
        original = {"status": "ERROR", "error": "original_error",
                    "error_details": {"stage": "launch", "message": "original cause"}}
        payload = json.loads(json.dumps(original))
        with mock.patch.object(pin, "os", SimpleNamespace(name="posix")), \
                contextlib.redirect_stderr(io.StringIO()) as stderr:
            pin.report_turn_error(payload, "extra cause")
        self.assertEqual(payload["error"], "original_error")
        self.assertEqual(payload["error_details"]["stage"], "launch")
        self.assertEqual(payload["error_details"]["message"], "original cause")
        self.assertIn("original cause", stderr.getvalue())
        self.assertIn("extra cause", stderr.getvalue())
        for platform, status in (("nt", "ERROR"), ("posix", "SUCCESS"), ("posix", "TIMEOUT")):
            payload = {**original, "status": status}
            before = json.dumps(payload)
            with self.subTest(platform=platform, status=status), \
                    mock.patch.object(pin, "os", SimpleNamespace(name=platform)), \
                    contextlib.redirect_stderr(io.StringIO()) as stderr:
                pin.report_turn_error(payload, "extra cause")
            self.assertEqual(json.dumps(payload), before)
            self.assertEqual(stderr.getvalue(), "")

    def test_every_reported_slot_is_checked_even_if_final_slot_matches(self):
        processor = SimpleNamespace(conversation_id="wrong")
        for stderr, rejected in (("aswap: running on account 1 (paid)", False),
                                 ("aswap: running on account 1 (other@x)", True),
                                 ("aswap: running on account 2 (free)\n"
                                  "aswap: running on account 1 (paid)", True)):
            with self.subTest(stderr=stderr), mock.patch.object(pin, "os", SimpleNamespace(name="posix")):
                payload = {"status": "SUCCESS"}
                self.assertEqual(pin.reject_account_mismatch(processor, payload, stderr, "paid@x"), rejected)

    def test_linux_failover_clears_saved_cid_before_publishing_retry(self):
        path = self.root / "route.json"
        data = {"account": "free@x", "conversation_id": "old"}
        with mock.patch.object(fallback, "sys", SimpleNamespace(platform="linux")), \
                mock.patch.object(pin, "select_account", return_value=(True, "other@x")), \
                mock.patch.object(pin, "activate_account", return_value=(True, "other@x")):
            result = fallback.handle_quota_exhaustion(
                "job", self.root, self.runs, self.root, 1, "agy", "free", data, {}, AgyBackend(),
                current_account="free@x", current_cid=None, run_json_path=path)
        self.assertTrue(result[0])
        self.assertIsNone(json.loads(path.read_text(encoding="utf-8"))["conversation_id"])
        self.assertEqual(data["account"], "other@x")

    def test_missing_pinned_alias_refuses_free_pool_including_saved_free_resume(self):
        # Email alone cannot establish that this is the configured alias.
        self.state["accounts"][0].pop("alias")
        self.state_save()
        for recorded in (None, "free@x"):
            with self.subTest(recorded=recorded):
                ok, error = self.select(recorded=recorded)
                self.assertFalse(ok)
                self.assertIn("paid", error)
                self.assertIn("cannot safely exclude", error)
        self.assertFalse(any(a[0] in ("run", "switch") for a in self.logs()))

    def test_all_configured_pins_must_resolve(self):
        self.cfg["agents"]["agy"]["models"]["other-paid"] = {
            **self.cfg["agents"]["agy"]["models"]["paid"], "account": "absent"}
        self.cfg_save()
        self.assertIn("absent", self.select()[1])

    def test_windows_unknown_run_explains_unverified_account(self):
        for occupied in ({"agent": "agy", "account": "unknown"}, {"agent": "agy", "account": None}):
            with self.subTest(occupied=occupied), mock.patch.object(pin, "get_running_runs", return_value=[occupied]):
                ok, error = self.select(windows=True)
                self.assertFalse(ok)
                self.assertIn("未核对账号", error)
                self.assertNotIn("不同账号", error)

    def test_non_agy_model_account_is_invalid_configuration(self):
        self.cfg["agents"]["pi"]["models"]["backup"]["account"] = "paid"
        self.assertTrue(any("only supported" in error for error in agent_config.validate_agent_config(self.cfg)))

    def test_windows_or_same_account_retry_keeps_cid_and_linux_cross_account_restarts(self):
        for platform, target, expected in (("nt", "other@x", "old"),
                                           ("posix", "free@x", "old"), ("posix", "other@x", None)):
            with self.subTest(platform=platform, target=target), mock.patch.object(pin, "os", SimpleNamespace(name=platform)):
                cid, prompt = pin.account_retry_context("old", "continue", "full original brief", "free@x", target)
                self.assertEqual(cid, expected)
                self.assertEqual(prompt == "continue", expected is not None)
                if cid is None:
                    self.assertIn("full original brief", prompt)
                    self.assertIn("外部效果", prompt)

    def test_successor_guard_counts_runs_and_instances_without_legacy_counter(self):
        self.assertFalse(hasattr(concurrency, "count_running_runs_for_account"))
        self.state["accounts"] = self.state["accounts"][:2]
        self.state["runningInstances"] = [{"email": "free@x"}] * 3
        self.state_save()
        self.assertFalse(self.select()[0])
        self.state["runningInstances"] = []
        self.state_save()
        with mock.patch.object(pin, "get_running_runs", return_value=[{"agent": "agy", "account": "free@x"}] * 3):
            self.assertFalse(self.select()[0])

    def test_account_shortages_skip_smoke_without_rollback_or_notification(self):
        for reason in ("limited", "busy", "missing-aswap"):
            with self.subTest(reason=reason), contextlib.ExitStack() as stack:
                binary = self.root / "upgraded-agy"
                binary.write_text("old binary", encoding="utf-8")
                rows = [dict(a) for a in self.state["accounts"]]
                for row in rows[1:]:
                    row["usageStatus"] = "limited" if reason == "limited" else "ok"
                instances = [{"email": r["email"]} for r in rows[1:] for _ in range(3)] if reason == "busy" else []
                stack.enter_context(mock.patch.object(accounts, "query_aswap_list", return_value=(True, {"accounts": rows}, "")))
                stack.enter_context(mock.patch.object(accounts, "query_aswap_status", return_value=(True, {"runningInstances": instances}, "")))
                stack.enter_context(mock.patch.object(pin, "os", SimpleNamespace(name="posix")))
                if reason == "missing-aswap":
                    stack.enter_context(mock.patch.object(accounts, "get_aswap_cmd", return_value=None))
                stack.enter_context(mock.patch.object(round_preflight, "get_aswap_cmd", return_value=None))
                stack.enter_context(mock.patch.object(round_preflight, "get_tool_cmd", side_effect=lambda name: [name]))
                stack.enter_context(mock.patch.object(round_preflight, "locate_agy_binary", return_value=binary))
                stack.enter_context(mock.patch.object(round_preflight, "get_tool_version", return_value="1.0.0"))
                stack.enter_context(mock.patch.object(round_preflight.codex_failover, "enabled", return_value=False))
                def run(cmd, **kwargs):
                    if "update" in cmd:
                        binary.write_text("new binary", encoding="utf-8")
                    if "SMOKE-OK" in cmd and cmd[0] == "agy":
                        self.fail("agy smoke must not start without a safe account")
                    return SimpleNamespace(returncode=0)
                stack.enter_context(mock.patch.object(round_preflight.subprocess, "run", side_effect=run))
                notify = mock.Mock()
                output = stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
                round_preflight.run_round_preflight(SimpleNamespace(runs_dir=self.runs), notifier=notify)
                self.assertIn("SKIPPED (account unavailable:", output.getvalue())
                self.assertEqual(binary.read_text(encoding="utf-8"), "new binary")
                notify.assert_not_called()
                self.assertFalse(binary.with_name(binary.name + ".bak").exists())
                self.assertFalse((self.runs / "_locks" / "account.lock").exists())
