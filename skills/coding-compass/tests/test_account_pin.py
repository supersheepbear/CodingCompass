"""Account routing uses a temporary configuration and a fake aswap, never real logins."""
import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
from agy_task import account_pin as pin, accounts, agent_config, concurrency
from agy_task.backends.agy import AgyBackend


class PinFixture(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="agy-pin-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

        def model(role, task_roles, review_class, tier, *, identity=None, effort="high"):
            return {"channel": "test", "effort": effort, "role": role, "bench": "test",
                    "task_roles": list(task_roles), "review_class": review_class,
                    "review_identity": identity, "executor_note_roles": [],
                    "network": False, "account_tier": tier, "anonymous_tokens": []}

        worker_roles = ("worker", "worker_hard", "smoke", "investigation")
        worker_fallbacks = ["agy/paid", "agy/free", "pi/backup"]
        self.cfg = {
            "schema_version": 2,
            "roles": {"worker": "agy/free", "worker_hard": "agy/paid", "reviewer": "pi/backup",
                      "round1_reviewers": ["pi/backup"],
                      "fallback_workers": worker_fallbacks,
                      "fallback_reviewers": ["pi/backup"],
                      "strong_models": ["pi/backup"]},
            "call_aliases": {},
            "replacement_rules": {},
            "task_fallbacks": {
                "worker": list(worker_fallbacks),
                "worker_hard": list(worker_fallbacks),
                "reviewer": ["pi/backup"],
                "repair_diagnose": ["pi/backup"],
                "repair_synthesis": ["pi/backup"],
            },
            "smoke_targets": {"agy": "agy/free", "codex": "codex/smoke", "pi": "pi/backup"},
            "repair_diagnosis": {
                "seats": ["pi/backup", "pi/backup", "codex/smoke"],
                "synthesis": "pi/backup",
            },
            "legacy_review_policy": {"baseline_sha": "1" * 40, "config_fingerprint": "2" * 64},
            "agents": {
                "agy": {"command": "agy", "default_model": "free", "max_parallel": 12,
                        "use_aswap": True, "max_per_account": 3, "pinned_max_per_account": 10,
                        "models": {
                            "paid": {**model("worker", worker_roles, "none", "premium"), "account": "paid"},
                            "free": model("worker", worker_roles, "none", "cheap"),
                        }},
                "pi": {"command": "pi", "default_model": "backup", "max_parallel": 2,
                       "models": {"backup": model(
                           "reviewer", ("worker", "worker_hard", "reviewer", "smoke", "investigation",
                                        "repair_diagnose", "repair_synthesis"),
                           "strong", None, identity="pi/strong")}},
                "codex": {"command": "codex", "default_model": "smoke", "max_parallel": 2,
                          "models": {"smoke": model(
                              "smoke", ("smoke", "investigation", "repair_diagnose", "repair_synthesis"),
                              "none", None)}},
            },
        }
        self.home = self.root / "home"
        self.local_config = self.home / ".config" / "compass" / "local.json"
        self.local_config.parent.mkdir(parents=True, exist_ok=True)
        self.set_premium(["paid@x"])
        home_patch = mock.patch.dict(os.environ, {"HOME": str(self.home)})
        home_patch.start()
        self.addCleanup(home_patch.stop)
        self.config = self.root / "agents.json"
        self.state_path = self.root / "state.json"
        self.log_path = self.root / "log.jsonl"
        self.cfg_save()
        self.state = {"email": "free@x", "managed": True, "accounts": [
            {"number": 1, "email": "paid@x", "alias": "paid", "usageStatus": "ok", "quota": 100},
            {"number": 2, "email": "free@x", "alias": "free", "usageStatus": "ok", "quota": 60},
            {"number": 3, "email": "other@x", "alias": "other", "usageStatus": "ok", "quota": 40}]}
        self.state_save()
        self.fake = self.root / "aswap.py"
        self.fake.write_text('''import json, os, subprocess, sys
from pathlib import Path
state_path = Path(STATE)
state = json.loads(state_path.read_text(encoding="utf-8"))
args = sys.argv[1:]
with Path(LOG).open("a", encoding="utf-8") as log:
    log.write(json.dumps(args) + "\\n")
if args[0] == "list":
    print(json.dumps({"accounts": state["accounts"]}))
elif args[0] == "status":
    print(json.dumps(state))
elif args[0] == "switch":
    state["email"] = state.get("switch_actual", args[1])
    state_path.write_text(json.dumps(state), encoding="utf-8")
elif args[0] == "run":
    if "--no-failover" not in args or "--max-hops" in args or "--require-session" in args:
        sys.exit(2)
    rest = args[args.index("--") + 1:]
    if rest and not rest[0].startswith("-"):
        sys.stderr.write("Error: unexpected argument \\"" + rest[0] + "\\"\\n")
        sys.exit(2)
    agy_bin = os.environ.get("AGY_BIN") or "agy"
    launcher = [sys.executable, agy_bin] if agy_bin.endswith(".py") else [agy_bin]
    row = next(a for a in state["accounts"] if args[1] in [a.get("email"), a.get("alias")])
    failure = state.get("run_failures", {}).get(row["email"])
    if failure:
        if failure in ("limited", "exhausted"):
            row["usageStatus"] = failure
            state_path.write_text(json.dumps(state), encoding="utf-8")
        message = "429 RESOURCE_EXHAUSTED" if failure in ("stdout", "stderr") else "signin failed" if failure == "signin" else "model unavailable"
        print(message, file=sys.stdout if failure == "stdout" else sys.stderr, flush=True)
        sys.exit(1)
    # Only defensive legacy-wrapper tests inject a marker; real run emits none.
    number = state.get("legacy_reported_number")
    if number is not None:
        print("aswap: running on account " + str(number) + " (" + args[1] + ")", file=sys.stderr, flush=True)
    sys.exit(subprocess.call(launcher + rest))
else:
    sys.exit(2)
'''.replace("STATE", repr(str(self.state_path))).replace("LOG", repr(str(self.log_path))), encoding="utf-8")
        env = {"CODING_COMPASS_TEST": "1", "AGY_TASK_ASWAP": str(self.fake),
               "AGY_TASK_AGENTS_CONFIG": str(self.config), "AGY_TASK_ACCOUNT_SETTLE": "0"}
        patch = mock.patch.dict(os.environ, env)
        patch.start()
        self.addCleanup(patch.stop)
        self.runs = self.root / "runs"
        self.runs.mkdir()

    def set_premium(self, accounts: list[str]) -> None:
        self.local_config.write_text(json.dumps({
            "schema_version": 1,
            "accounts": {"premium_accounts": accounts},
        }), encoding="utf-8")

    def cfg_save(self):
        # Legacy account tests mutate one policy list at a time; keep the schema-2
        # projections consistent so the fixture still exercises the intended routing.
        cfg = self.cfg
        agents = cfg.setdefault("agents", {})
        for tool, info in agents.items():
            models = info.get("models") or {}
            if models and not info.get("default_model"):
                info["default_model"] = next(iter(models))
        roles = cfg.setdefault("roles", {})
        task_fallbacks = cfg.setdefault("task_fallbacks", {})
        for task_role, legacy_role in (("worker", "fallback_workers"),
                                       ("worker_hard", "fallback_workers"),
                                       ("reviewer", "fallback_reviewers")):
            if legacy_role in roles:
                task_fallbacks[task_role] = list(roles[legacy_role])
        strong = [f"{tool}/{model}" for tool, info in agents.items()
                  for model, attrs in (info.get("models") or {}).items()
                  if isinstance(attrs, dict) and attrs.get("review_class") == "strong"]
        if strong:
            roles["strong_models"] = strong

        def exists(target):
            if not isinstance(target, str) or "/" not in target:
                return False
            tool, model = target.split("/", 1)
            return isinstance(agents.get(tool, {}).get("models", {}).get(model), dict)

        def first_target(role, tool=None):
            for name, info in agents.items():
                if tool is not None and name != tool:
                    continue
                for model, attrs in (info.get("models") or {}).items():
                    if isinstance(attrs, dict) and role in (attrs.get("task_roles") or []):
                        return f"{name}/{model}"
            return None

        smoke = cfg.setdefault("smoke_targets", {})
        for tool, target in list(smoke.items()):
            if not exists(target) or "smoke" not in (agents.get(target.split("/", 1)[0], {}).get("models", {}).get(target.split("/", 1)[1], {}).get("task_roles") or []):
                smoke[tool] = first_target("smoke", tool) or target
        diagnosis = cfg.get("repair_diagnosis")
        if isinstance(diagnosis, dict):
            seats = diagnosis.get("seats")
            if isinstance(seats, list) and len(seats) == 3:
                diagnosis["seats"] = [seat if exists(seat) else (first_target("repair_diagnose") or seat)
                                      for seat in seats]
            synthesis = diagnosis.get("synthesis")
            if synthesis and not exists(synthesis):
                diagnosis["synthesis"] = first_target("repair_synthesis") or synthesis
        self.config.write_text(json.dumps(cfg), encoding="utf-8")

    def state_save(self):
        self.state_path.write_text(json.dumps(self.state), encoding="utf-8")

    def select(self, model="free", **kw):
        return pin.select_account(model, self.runs, windows=kw.pop("windows", False), **kw)

    def logs(self):
        return [json.loads(line) for line in self.log_path.read_text().splitlines()]


class AccountPinTest(PinFixture):
    def test_pin_alias_email_and_number_and_free_exclusion(self):
        for identity in ("paid", "PAID@X", "1"):
            with self.subTest(identity=identity):
                self.cfg["agents"]["agy"]["models"]["paid"]["account"] = identity
                self.cfg_save()
                self.assertEqual(self.select("paid"), (True, "paid@x"))
                self.assertEqual(self.select(), (True, "free@x"))
        self.assertFalse(any(args[0] == "switch" for args in self.logs()))

    def test_missing_bad_status_and_empty_free_pool(self):
        self.state["accounts"][0]["usageStatus"] = "expired"
        self.state_save()
        ok, error = self.select("paid")
        self.assertFalse(ok)
        self.assertIn("expired", error)
        self.assertIn("--agent agy --model free", error)
        self.state["accounts"] = self.state["accounts"][1:]
        self.state_save()
        self.assertIn("not found", self.select("paid")[1])
        self.state["accounts"] = []
        self.state_save()
        self.assertIn("free pool", self.select()[1])

    def test_pinned_token_expired_refuses_with_manual_refresh_guidance(self):
        self.state["accounts"][0]["usageStatus"] = "token_expired"
        self.state_save()
        ok, error = self.select("paid")
        self.assertFalse(ok)
        self.assertIn("token_expired", error)
        self.assertIn("aswap refresh paid", error)
        self.assertIn("no other agy worker", error)
        self.assertFalse(any(args[0] in ("switch", "run", "refresh") for args in self.logs()))

    def test_free_pool_excludes_all_model_pins_and_unusable_accounts(self):
        self.cfg["agents"]["agy"]["models"]["another"] = {
            **self.cfg["agents"]["agy"]["models"]["paid"], "account": "other@x"}
        self.cfg_save()
        self.state["accounts"][1]["usageStatus"] = "exhausted"
        self.state_save()
        self.assertFalse(self.select()[0])

    def test_limits_ten_and_three_and_custom_caps(self):
        for model, email, cap in (("paid", "paid@x", 10), ("free", "free@x", 3)):
            self.state["accounts"] = [a for a in self.state["accounts"] if a["email"] != "other@x"]
            for count in (cap - 1, cap):
                with self.subTest(model=model, count=count):
                    self.state["runningInstances"] = [{"email": email}] * count
                    self.state_save()
                    self.assertEqual(self.select(model)[0], count < cap)
        self.cfg["agents"]["agy"]["pinned_max_per_account"] = 2
        self.cfg_save()
        self.state["runningInstances"] = [{"accountNumber": 1}] * 2
        self.state_save()
        self.assertFalse(self.select("paid")[0])

    def test_counts_folders_and_quota_ranking_and_total_limit(self):
        runs = [{"agent": "agy", "account": "free@x"}] * 2
        with mock.patch.object(pin, "get_running_runs", return_value=runs):
            self.assertEqual(self.select(), (True, "other@x"))
        self.cfg["agents"]["agy"]["max_parallel"] = 2
        self.cfg_save()
        with mock.patch.object(pin, "get_running_runs", return_value=runs):
            self.assertIn("maximum parallel", self.select("paid")[1])

    def test_windows_refuses_mixing_but_allows_same_account(self):
        for source in ("folder", "instance"):
            runs = [{"agent": "agy", "account": "paid@x"}] if source == "folder" else []
            self.state["runningInstances"] = [{"accountNumber": 1, "account": "paid@x [paid]"}] if source == "instance" else []
            self.state_save()
            with mock.patch.object(pin, "get_running_runs", return_value=runs):
                self.assertIn("Windows 一次只能用一个账号", self.select(windows=True)[1])
                self.assertEqual(self.select("paid", windows=True), (True, "paid@x"))

    def test_secret_service_keeps_existing_account_and_never_switches(self):
        self.state["backend"] = "secret-service"
        self.state["runningInstances"] = [{"email": "other@x"}]
        self.state_save()
        with mock.patch.object(pin, "get_running_runs", return_value=[]):
            self.assertEqual(self.select(), (True, "other@x"))
        self.assertFalse(any(args[0] == "switch" for args in self.logs()))

    def test_secret_service_full_account_refuses_instead_of_switching(self):
        self.state["backend"] = "secret-service"
        self.state["runningInstances"] = [{"email": "other@x"}] * 3
        self.state_save()
        with mock.patch.object(pin, "get_running_runs", return_value=[]):
            ok, error = self.select()
        self.assertFalse(ok)
        self.assertIn("secret-service", error)
        self.assertIn("一次只能用一个账号", error)
        self.assertIn("limit 3", error)
        self.assertFalse(any(args[0] in ("switch", "run") for args in self.logs()))

    def test_other_backend_still_spreads_to_free_account(self):
        self.state["backend"] = "wincred"
        self.state["runningInstances"] = [{"email": "other@x"}]
        self.state_save()
        with mock.patch.object(pin, "get_running_runs", return_value=[]):
            self.assertEqual(self.select(), (True, "free@x"))

    def test_windows_activation_verifies_actual_account(self):
        self.assertEqual(pin.activate_account("paid@x", windows=True), (True, "paid@x"))
        self.state["switch_actual"] = "wrong@x"
        self.state_save()
        ok, error = pin.activate_account("paid@x", windows=True)
        self.assertFalse(ok)
        self.assertIn("did not activate", error)

    def test_resume_keeps_recorded_account_and_refuses_missing_or_unusable(self):
        self.assertEqual(self.select(recorded="other"), (True, "other@x"))
        self.assertIn("conflicts", self.select("paid", recorded="other@x")[1])
        self.assertIn("conflicts", self.select(recorded="paid@x")[1])
        self.assertIn("not found", self.select(recorded="deleted")[1])
        self.state["accounts"][2]["usageStatus"] = "expired"
        self.state_save()
        self.assertIn("expired", self.select(recorded="other@x")[1])

    def test_unknown_usage_and_unmanaged_pin_refuse(self):
        self.state["accounts"][0].pop("usageStatus")
        self.state_save()
        self.assertIn("unknown", self.select("paid")[1])
        self.state["accounts"][0]["managed"] = False
        self.state_save()
        self.assertIn("unmanaged", self.select("paid")[1])

    def test_generic_preflight_with_pins_uses_free_pool(self):
        with mock.patch.object(pin, "os", SimpleNamespace(name="posix", environ=os.environ)):
            self.assertEqual(accounts.check_account_preflight(runs_dir=self.runs), (True, "free@x"))

    def test_query_failure_is_a_refusal_with_fallback(self):
        with mock.patch.object(accounts, "query_aswap_list", return_value=(False, {}, "bad JSON")):
            self.assertIn("bad JSON", self.select("paid")[1])
        with mock.patch.object(accounts, "query_aswap_status", return_value=(False, {}, "status failed")):
            self.assertIn("status failed", self.select("paid")[1])

    def test_concurrency_uses_model_routing(self):
        self.state["accounts"] = self.state["accounts"][:1]
        self.state_save()
        self.assertTrue(concurrency.check_spawn_concurrency("agy", self.runs, model="paid")[0])
        self.assertFalse(concurrency.check_spawn_concurrency("agy", self.runs, model="free")[0])

    def test_account_tier_filters_premium_and_keeps_cheap_fallback(self):
        paid = copy.deepcopy(self.cfg["agents"]["agy"]["models"]["paid"])
        paid.pop("account")
        paid["account_tier"] = "premium"
        self.cfg["agents"]["agy"]["models"]["premium-free"] = paid
        self.cfg_save()
        self.set_premium(["paid@x", "premium2@x"])
        self.state["accounts"] = [a for a in self.state["accounts"] if a["email"] != "paid@x"]
        self.state["accounts"].append({"number": 1, "email": "paid@x", "alias": "paid",
                                       "usageStatus": "ok", "quota": 100})
        self.state_save()
        ok, error = self.select("premium-free")
        self.assertFalse(ok)
        self.assertIn("premium", error)
        self.state["accounts"].append({"number": 4, "email": "premium2@x", "alias": "premium2",
                                       "usageStatus": "ok", "quota": 80})
        self.state_save()
        self.assertEqual(self.select("premium-free"), (True, "premium2@x"))
        self.state["accounts"] = [a for a in self.state["accounts"] if a["email"] in ("paid@x", "premium2@x")]
        self.state_save()
        self.assertEqual(self.select("free"), (True, "premium2@x"))

    def test_cheap_model_borrows_idle_premium_when_cheap_accounts_are_full(self):
        self.set_premium(["paid@x", "premium2@x"])
        self.state["accounts"].append({"number": 4, "email": "premium2@x", "alias": "premium2",
                                       "usageStatus": "ok", "quota": 80})
        self.state["runningInstances"] = (["free@x"] * 3) + (["other@x"] * 3)
        self.state_save()
        self.assertEqual(self.select("free"), (True, "premium2@x"))

    def test_premium_model_still_refuses_when_only_cheap_accounts_are_idle(self):
        premium_free = copy.deepcopy(self.cfg["agents"]["agy"]["models"]["free"])
        premium_free["account_tier"] = "premium"
        self.cfg["agents"]["agy"]["models"]["premium-free"] = premium_free
        self.cfg_save()
        self.set_premium(["paid@x"])
        self.state_save()
        ok, error = self.select("premium-free")
        self.assertFalse(ok)
        self.assertIn("premium", error)

    def test_model_without_account_tier_is_refused(self):
        no_tier = copy.deepcopy(self.cfg["agents"]["agy"]["models"]["paid"])
        no_tier.pop("account_tier")
        self.cfg["agents"]["agy"]["models"]["no-tier"] = no_tier
        self.cfg_save()
        with self.assertRaisesRegex(ValueError, "account_tier"):
            self.select("no-tier")

    def test_config_accepts_new_keys_and_rejects_bad_values(self):
        self.assertEqual(agent_config.validate_agent_config(self.cfg), [])
        for value in ("", "  ", 1, None, False):
            cfg = copy.deepcopy(self.cfg)
            cfg["agents"]["agy"]["models"]["paid"]["account"] = value
            self.assertTrue(any("account" in e for e in agent_config.validate_agent_config(cfg)))
        for value in (0, -1, True, "6", 1.5, None):
            cfg = copy.deepcopy(self.cfg)
            cfg["agents"]["agy"]["pinned_max_per_account"] = value
            self.assertTrue(any("positive integer" in e for e in agent_config.validate_agent_config(cfg)))

    def test_no_aswap_refuses_except_explicit_bypasses(self):
        with mock.patch.dict(os.environ, {"AGY_TASK_ASWAP": str(self.root / "missing")}):
            self.assertFalse(self.select("paid")[0])
            with self.assertRaisesRegex(RuntimeError, "aswap executable not found"):
                pin.wrap_command(["agy"], self.root, 1)
            self.assertEqual(pin.wrap_command(["agy"], self.root, 1, bypass=True), ["agy"])
        with mock.patch.dict(os.environ):
            os.environ.pop("AGY_TASK_ASWAP", None)
            self.assertEqual(self.select("paid"), (True, "unknown"))
            with mock.patch.object(accounts, "get_aswap_cmd", return_value=None):
                os.environ.pop("CODING_COMPASS_TEST", None)
                self.assertFalse(self.select("paid")[0])
                with self.assertRaises(RuntimeError):
                    pin.wrap_command(["agy"], self.root, 1)

    def test_posix_run_disables_all_failover_and_accepts_non_json_preamble(self):
        (self.root / "run.json").write_text(json.dumps({"account": "paid@x"}))
        with mock.patch.object(pin, "os", SimpleNamespace(name="posix", environ=os.environ)):
            cmd = pin.wrap_command([sys.executable, "-c", 'print(123)'], self.root, 0)
        self.assertEqual(cmd[2:6], ["run", "paid@x", "--no-failover", "--"])
        self.assertNotIn("exec", cmd)
        self.assertNotIn("--max-hops", cmd)
        self.assertNotIn("--require-session", cmd)
        with mock.patch.object(pin, "os", SimpleNamespace(name="nt")):
            self.assertEqual(pin.wrap_command(["agy"], self.root, 1), ["agy"])
        processor = SimpleNamespace(conversation_id=None, last_response_text="", result_data={})
        backend = AgyBackend()
        backend.feed_stream_line("aswap: running on account 1 (paid@x)", processor)
        backend.feed_stream_line('{"event":"init","conversation_id":"kept"}', processor)
        backend.feed_stream_line('{"event":"result","result":{"response":"done"}}', processor)
        self.assertEqual((processor.conversation_id, processor.last_response_text), ("kept", "done"))

    def test_wrap_drops_launcher_before_aswap_run(self):
        worker = self.root / "agy.py"
        worker.write_text('import sys\nprint("worker", sys.argv[1:])\n', encoding="utf-8")
        (self.root / "run.json").write_text(json.dumps({"account": "paid@x"}))
        for launcher in (["agy-launcher-sentinel"], [sys.executable, str(self.root / "agy_script.py")]):
            with self.subTest(launcher=launcher):
                with mock.patch("agy_task.backends.agy._locate_agy_cmd", return_value=list(launcher)), \
                        mock.patch.object(pin, "os", SimpleNamespace(name="posix", environ=os.environ)):
                    cmd = AgyBackend().build_cmd("do work", None, None, None, "paid", None,
                                                 self.root, self.root, self.root)
                tail = cmd[cmd.index("--") + 1:]
                self.assertEqual(tail[0], "--output-format")
                for part in launcher:
                    self.assertNotIn(part, tail)
                with mock.patch.dict(os.environ, {"AGY_BIN": str(worker)}):
                    proc = subprocess.run(cmd, capture_output=True, text=True)
                self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_free_pool_diagnostics_exclude_reserved_accounts_and_distinguish_busy(self):
        self.state["accounts"][0]["usageStatus"] = "expired"
        self.state["accounts"][1]["usageStatus"] = "token_expired"
        self.state["accounts"][2]["usageStatus"] = "no_login"
        self.state_save()
        error = self.select()[1]
        self.assertIn("2 agy account(s) not usable", error)
        self.assertIn("token_expired", error)
        self.assertIn("no_login", error)
        self.assertIn("aswap refresh", error)
        self.assertIn("sign in with agy", error)
        self.assertIn("aswap add", error)
        self.assertNotIn("status: expired", error)
        self.state["accounts"][2]["usageStatus"] = "ok"
        self.state["runningInstances"] = ["other@x"] * 3
        self.state_save()
        error = self.select()[1]
        self.assertIn("1 agy account(s) not usable (status: token_expired)", error)
        self.assertIn("1 account(s) at the limit of 3 running runs per account", error)
        self.state["accounts"][1]["usageStatus"] = "ok"
        self.state["runningInstances"] += ["free@x"] * 3
        self.state_save()
        self.assertIn("All accounts have reached the limit of 3", self.select()[1])
