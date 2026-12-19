"""No-failover launch contract and bounded fallback traversal, with fake aswap run."""
import contextlib
import io
import json
import os
import subprocess
from types import SimpleNamespace
from unittest import mock

from test_account_pin import PinFixture
import test_account_pin_runner as runner_fixtures
from agy_task import account_pin as pin, accounts, agent_config, fallback, runner
from agy_task.backends.agy import AgyBackend


class NoFailoverRoutingTest(PinFixture):
    make_worker = runner_fixtures.PinRunnerTest.make_worker

    def run_case(self, model):
        task = f"case-{len(list(self.runs.glob('case-*')))}"
        with mock.patch.object(pin, "os", SimpleNamespace(name="posix", environ=os.environ)), \
                mock.patch.object(runner, "get_git_info", return_value=(None, None, None)), \
                mock.patch.object(AgyBackend, "post_turn"), \
                mock.patch.object(fallback, "record_decision"), \
                mock.patch.object(fallback, "notify_if_enabled"):
            code = runner.run_headless_agy(task, "do work", self.root, runs_dir=self.runs,
                                           guard=False, model=model)
        return code, self.runs / task

    def test_run_success_needs_no_running_account_marker_for_paid_or_free(self):
        self.make_worker()
        for model, email in (("paid", "paid@x"), ("free", "free@x")):
            with self.subTest(model=model):
                code, path = self.run_case(model)
                self.assertEqual(code, 0)
                result = json.loads((path / "result.json").read_text(encoding="utf-8"))
                self.assertEqual((result["status"], result["account"]), ("SUCCESS", email))
                self.assertNotIn("running on account", (path / "turns/001/stderr.txt").read_text())
        launches = [cmd for cmd in self.logs() if cmd[0] == "run"]
        self.assertEqual([cmd[1] for cmd in launches], ["paid@x", "free@x"])
        for cmd in launches:
            self.assertIn("--no-failover", cmd)
            self.assertNotIn("exec", cmd)
            self.assertNotIn("--max-hops", cmd)
            self.assertNotIn("--require-session", cmd)

    def test_signin_failure_refuses_before_worker_and_smoke_without_switching(self):
        marker = self.root / "worker-started"
        worker = self.root / "agy.py"
        worker.write_text(f"from pathlib import Path\nPath({str(marker)!r}).touch()\n", encoding="utf-8")
        os.environ["AGY_BIN"] = str(worker)
        self.state["run_failures"] = {"paid@x": "signin", "free@x": "signin"}
        self.state_save()
        for model in ("paid", "free"):
            with self.subTest(model=model), contextlib.redirect_stderr(io.StringIO()) as stderr:
                code, path = self.run_case(model)
                self.assertEqual(code, 1)
                result = json.loads((path / "result.json").read_text(encoding="utf-8"))
                self.assertIn("signin failed", result["error"])
                self.assertIn("signin failed", stderr.getvalue())
                self.assertFalse(marker.exists())
        with mock.patch.object(pin, "os", SimpleNamespace(name="posix", environ=os.environ)):
            with pin.smoke_account(["agy", "-p", "SMOKE-OK"], 1, self.runs) as cmd:
                result = subprocess.run(cmd, capture_output=True, text=True)
        self.assertEqual(result.returncode, 1)
        self.assertIn("signin failed", result.stderr)
        self.assertFalse(marker.exists())
        self.assertFalse(any(cmd[0] in ("switch", "exec") for cmd in self.logs()))
        self.assertFalse((self.runs / "_locks/account.lock").exists())

    def test_run_agy_quota_output_and_selected_account_status_trigger_fallback(self):
        self.make_worker()
        for evidence in ("stdout", "stderr", "limited", "exhausted"):
            with self.subTest(evidence=evidence):
                self.state["accounts"][0]["usageStatus"] = "ok"
                self.state["run_failures"] = {"paid@x": evidence}
                self.state_save()
                code, path = self.run_case("paid")
                self.assertEqual(code, 0)
                data = json.loads((path / "run.json").read_text(encoding="utf-8"))
                self.assertEqual(data["model"], "free")
                self.assertEqual(data["quota_fallbacks"][0]["from_model"], "paid")
                result = json.loads((path / "result.json").read_text(encoding="utf-8"))
                self.assertEqual(result["status"], "SUCCESS")
                launches = [cmd for cmd in self.logs() if cmd[0] == "run"][-2:]
                self.assertEqual([cmd[1] for cmd in launches], ["paid@x", "free@x"])
                self.assertTrue(all("--no-failover" in cmd for cmd in launches))

    def test_duplicate_worker_fallback_targets_are_rejected_by_configuration(self):
        self.cfg["roles"]["fallback_workers"] = ["agy/paid", "agy/free", "agy/paid"]
        self.cfg_save()
        self.assertTrue(any("fallback_workers" in error and "duplicate" in error
                            for error in agent_config.validate_agent_config(self.cfg)))
        with self.assertRaisesRegex(ValueError, "duplicate"):
            agent_config.load_agent_config(self.config)

    def test_duplicate_fallback_snapshot_exhausts_once_and_releases_lock(self):
        # Exercise runtime defense even if an old/unvalidated snapshot bypasses config validation.
        self.cfg["roles"]["fallback_workers"] = ["agy/paid", "agy/free", "agy/paid"]
        self.cfg["task_fallbacks"]["worker"] = ["agy/paid", "agy/free", "agy/paid"]
        path = self.runs / "bounded"
        turn = path / "turns/001"
        turn.mkdir(parents=True)
        run_json = path / "run.json"
        run_json.write_text(json.dumps({"account": "paid@x"}), encoding="utf-8")
        lock = accounts.AccountLock(self.runs, "bounded")
        payload = {"status": "ERROR", "error": "quota"}
        with mock.patch.object(fallback, "load_agent_config", return_value=self.cfg), \
                mock.patch.object(pin, "model_account", return_value="paid"), \
                mock.patch.object(pin, "select_account", side_effect=[
                    (False, "exhausted"), AssertionError("fallback traversal repeated a target")]) as select, \
                mock.patch.object(fallback, "_notify_quota"), \
                contextlib.redirect_stderr(io.StringIO()) as stderr:
            self.assertTrue(lock.acquire())
            try:
                result = fallback.handle_quota_exhaustion(
                    "bounded", path, self.runs, turn, 1, "agy", "paid", {}, payload,
                    AgyBackend(), account_lock=lock, current_account="paid@x", run_json_path=run_json)
            finally:
                lock.release()
        self.assertFalse(result[0])
        self.assertEqual([call.args[0] for call in select.call_args_list], ["free"])
        self.assertIn("fallback chain exhausted", stderr.getvalue())
        saved = json.loads((path / "result.json").read_text(encoding="utf-8"))
        self.assertEqual((saved["status"], saved["error"]), ("ERROR", "quota"))
        self.assertIn("fallback chain exhausted", saved["error_details"]["fallback_reason"])
        self.assertFalse((self.runs / "_locks/account.lock").exists())
