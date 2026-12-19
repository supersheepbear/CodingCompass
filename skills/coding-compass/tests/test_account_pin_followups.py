"""Second review boundaries: confirmed quota, Windows affinity and safe smoke routing."""
import json
import os
from types import SimpleNamespace
from unittest import mock

import test_account_pin as fixtures
import test_account_pin_runner as runner_fixtures
from agy_task import account_pin as pin, accounts, concurrency, fallback, runner
from agy_task.backends.agy import AgyBackend


class RoutingFollowups(fixtures.PinFixture):
    make_worker = runner_fixtures.PinRunnerTest.make_worker

    def run_case(self, evidence=None, *, tier=None, review=False, timed_out=False):
        self.make_worker()
        task = f"case-{len(list(self.runs.glob('case-*')))}"
        path = self.runs / task / "run.json"
        path.parent.mkdir()
        path.write_text(json.dumps({"group": "review" if review else "worker"}), encoding="utf-8")
        seen = []

        def execute(**kw):
            seen.append(kw["cmd"])
            kw["on_started"]()
            processor = kw["processor"]
            processor.conversation_id = "conversation"
            processor.last_response_text = "work attempted"
            first = len(seen) == 1
            if first and evidence in ("limited", "exhausted", "token_expired"):
                self.state["accounts"][0]["usageStatus"] = evidence
                self.state_save()
            if first and evidence == "stdout":
                processor.feed_line("aswap: account paid@x hit its quota")
            return SimpleNamespace(exit_code=1 if first else 0,
                                   timed_out=timed_out, error="model unavailable" if first else None,
                                   stderr="aswap: paid@x hit its quota" if first and evidence == "stderr" else "",
                                   error_details=None, recovered_errors=(), account=None)

        with mock.patch.object(pin, "os", SimpleNamespace(name="posix", environ=os.environ)), \
                mock.patch.object(AgyBackend, "post_turn"), \
                mock.patch.object(runner, "get_git_info", return_value=(None, None, None)), \
                mock.patch.object(runner.codex_failover, "execute_turn", side_effect=execute), \
                mock.patch.object(fallback, "record_decision"), \
                mock.patch.object(fallback, "notify_if_enabled") as notify, \
                mock.patch.object(fallback, "_notify_quota") as exhausted_notify:
            rc = runner.run_headless_agy(task, "do work", self.root, runs_dir=self.runs,
                                         guard=False, model="paid", tier=tier, effort="medium")
        data = json.loads(path.read_text(encoding="utf-8"))
        result = json.loads((path.parent / "result.json").read_text(encoding="utf-8"))
        return rc, seen, data, result, notify.call_count + exhausted_notify.call_count

    def test_fixed_ordinary_errors_do_not_fallback_label_quota_or_notify(self):
        for review in (False, True):
            with self.subTest(review=review):
                rc, seen, data, result, notifications = self.run_case(review=review)
                self.assertEqual((rc, len(seen), notifications), (1, 1, 0))
                self.assertEqual((data["model"], result["status"]), ("paid", "ERROR"))
                self.assertEqual(result["error"], "model unavailable")
                self.assertFalse(data.get("quota_fallbacks"))

    def test_fixed_ordinary_light_failure_keeps_conversation_and_retries_effort(self):
        rc, seen, data, result, notifications = self.run_case(tier="轻")
        self.assertEqual((rc, len(seen), notifications), (0, 2, 0))
        self.assertTrue(data["tier_retried"])
        self.assertEqual(data["model"], "paid")
        self.assertEqual(seen[1][seen[1].index("--effort") + 1], "high")
        self.assertEqual(seen[1][seen[1].index("--conversation") + 1], "conversation")
        self.assertEqual(result["status"], "SUCCESS")

    def test_aswap_stdout_stderr_and_limited_status_confirm_quota(self):
        for evidence in ("stdout", "stderr", "limited", "exhausted"):
            with self.subTest(evidence=evidence):
                self.state["accounts"][0]["usageStatus"] = "ok"
                self.state_save()
                rc, seen, data, result, notifications = self.run_case(evidence)
                self.assertEqual((rc, len(seen), notifications), (0, 2, 1))
                self.assertEqual(data["model"], "free")
                self.assertEqual(data["quota_fallbacks"][0]["from_model"], "paid")
                self.assertNotIn("--conversation", seen[1])

    def test_review_ordinary_failure_never_reaches_quota_error_marker(self):
        with mock.patch.object(fallback, "_mark_quota_error") as marker:
            self.run_case(review=True)
        marker.assert_not_called()

    def test_status_failures_and_other_accounts_are_not_quota_evidence(self):
        for reply in ((False, {}, "offline"), (True, None, ""), (True, {}, ""),
                      (True, {"accounts": [{"email": "other@x", "usageStatus": "limited"}]}, ""),
                      (True, {"accounts": [{"email": "paid@x", "usageStatus": "token_expired"}]}, "")):
            with mock.patch.object(accounts, "query_aswap_list", return_value=reply):
                self.assertFalse(pin.confirmed_quota(1, "paid@x", False))
        with mock.patch.object(accounts, "query_aswap_list", side_effect=TimeoutError):
            self.assertFalse(pin.confirmed_quota(1, "paid@x", False))
        with mock.patch.object(accounts, "query_aswap_list") as query:
            self.assertFalse(pin.confirmed_quota(0, "paid@x", True))
            self.assertFalse(pin.confirmed_quota(1, "paid@x", False, check_status=False))
        query.assert_not_called()

    def test_quota_probe_errors_and_assistant_text_do_not_confirm_quota(self):
        self.assertFalse(accounts.is_quota_exhausted("ERROR", 1, stderr_text="quota probe failed: offline"))
        for line in ("aswap: hit its quota", "aswap: hit the quota", "aswap: quota exceeded", "RESOURCE_EXHAUSTED"):
            processor = SimpleNamespace(conversation_id=None)
            AgyBackend().feed_stream_line(line, processor)
            self.assertTrue(processor.aswap_quota_exhausted, line)
        processor = SimpleNamespace(conversation_id=None)
        AgyBackend().feed_stream_line(json.dumps({"event": "result", "result": {
            "response": "The account hit its quota yesterday"}}), processor)
        self.assertFalse(getattr(processor, "aswap_quota_exhausted", False))

    def test_timeout_is_not_quota_even_if_status_is_limited(self):
        rc, seen, data, result, notifications = self.run_case("limited", timed_out=True)
        self.assertEqual((rc, len(seen), notifications), (1, 1, 0))
        self.assertEqual(result["status"], "TIMEOUT")
        self.assertFalse(data.get("quota_fallbacks"))

    def test_windows_filters_to_active_account_before_ranking_and_cap(self):
        for source in ("folder", "instance"):
            for model, email, cap in (("free", "free@x", 3), ("paid", "paid@x", 10)):
                for count in (1, cap - 1, cap):
                    with self.subTest(source=source, model=model, count=count):
                        runs = [{"agent": "agy", "account": email}] * count if source == "folder" else []
                        self.state["runningInstances"] = [{"email": email}] * count if source == "instance" else []
                        self.state_save()
                        with mock.patch.object(pin, "get_running_runs", return_value=runs):
                            ok, target = self.select(model, windows=True)
                        self.assertEqual(ok, count < cap, target)
                        if ok:
                            self.assertEqual(target, email)
                        else:
                            self.assertIn("limit", target)

    def test_hint_skips_models_fixed_to_same_unavailable_account(self):
        self.cfg["agents"]["agy"]["models"]["opus"] = {
            **self.cfg["agents"]["agy"]["models"]["paid"], "account": "PAID"}
        self.cfg["roles"]["fallback_workers"] = ["agy/paid", "agy/opus", "pi/backup"]
        self.cfg_save()
        for status in ("exhausted", "token_expired", "missing"):
            self.state["accounts"][0]["usageStatus"] = status
            self.state_save()
            with self.subTest(status=status):
                if status == "missing":
                    self.state["accounts"] = self.state["accounts"][1:]
                    self.state_save()
                error = self.select("paid")[1]
                self.assertIn("--agent pi --model backup", error)
                self.assertNotIn("--model opus", error)

    def test_unknown_resume_error_explains_explicit_bypass_or_new_run(self):
        path = self.runs / "legacy" / "run.json"
        path.parent.mkdir()
        path.write_text(json.dumps({"account": "unknown", "conversation_id": "kept"}))
        ok, error = pin.prepare_account("free", self.runs, "legacy", path, "kept")
        self.assertFalse(ok)
        self.assertIn("--no-account-check", error)
        self.assertIn("new run", error)

    def test_model_less_concurrency_uses_successor_account_guard(self):
        with mock.patch.object(pin, "select_account", return_value=(False, "no free accounts")) as select:
            self.assertEqual(concurrency.check_spawn_concurrency("agy", self.runs), (False, "no free accounts"))
        self.assertIsNone(select.call_args.args[0])

    def test_linux_smoke_excludes_paid_account_and_releases_lock_on_error(self):
        with mock.patch.object(pin, "os", SimpleNamespace(name="posix", environ=os.environ)):
            with self.assertRaisesRegex(RuntimeError, "smoke interrupted"):
                with pin.smoke_account(["python", "agy.py", "-p", "SMOKE-OK"], 2, self.runs) as cmd:
                    self.assertEqual(cmd[2:6], ["run", "free@x", "--no-failover", "--"])
                    self.assertEqual(cmd[6:], ["-p", "SMOKE-OK"])
                    self.assertNotIn("exec", cmd)
                    self.assertNotIn("--max-hops", cmd)
                    raise RuntimeError("smoke interrupted")
        self.assertFalse((self.runs / "_locks" / "account.lock").exists())

    def test_smoke_refuses_when_only_reserved_account_is_available(self):
        self.state["accounts"] = self.state["accounts"][:1]
        self.state_save()
        with self.assertRaisesRegex(RuntimeError, "free pool"):
            with pin.smoke_account(["agy", "-p", "SMOKE-OK"], 1, self.runs):
                self.fail("smoke must not start on the paid account")
        self.assertFalse((self.runs / "_locks" / "account.lock").exists())
