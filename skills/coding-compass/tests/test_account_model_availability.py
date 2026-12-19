"""Offline tests for model-aware agy account selection, 24h cache, and fallback."""
import contextlib
import importlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

TESTS_DIR = Path(__file__).resolve().parent
SCRIPTS_DIR = TESTS_DIR.parent / "scripts"
for _p in (SCRIPTS_DIR, TESTS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

importlib.import_module("helpers")  # installs suite_guard before imports
pin = importlib.import_module("agy_task.account_pin")
accounts = importlib.import_module("agy_task.accounts")
runner = importlib.import_module("agy_task.runner")
AgyBackend = importlib.import_module("agy_task.backends.agy").AgyBackend


def _write_fake_aswap(dest: Path, state_path: Path, log_path: Path) -> Path:
    dest.write_text(
        f"""import json, os, subprocess, sys
from pathlib import Path
state_path = Path(r"{state_path.resolve()}")
log_path = Path(r"{log_path.resolve()}")
args = sys.argv[1:]
logs = json.loads(log_path.read_text(encoding="utf-8")) if log_path.exists() else []
logs.append(args)
log_path.write_text(json.dumps(logs), encoding="utf-8")
state = json.loads(state_path.read_text(encoding="utf-8"))
if args[0] == "list":
    print(json.dumps({{"accounts": state["accounts"], "runningInstances": state.get("runningInstances", [])}}))
elif args[0] == "status":
    active = next((a for a in state["accounts"] if a.get("active")), state["accounts"][0] if state["accounts"] else {{}})
    print(json.dumps({{"managed": True, "email": active.get("email", "unknown"), "backend": "wincred",
                       "runningInstances": state.get("runningInstances", [])}}))
elif args[0] == "switch":
    target = str(args[1]).strip().lower()
    for a in state["accounts"]:
        keys = {{str(a.get(k, "")).strip().lower() for k in ("email", "alias", "number") if a.get(k) is not None}}
        a["active"] = target in keys
    state_path.write_text(json.dumps(state), encoding="utf-8")
elif args[0] == "run":
    rest = args[args.index("--") + 1:]
    agy_bin = os.environ["AGY_BIN"]
    env = dict(os.environ, FAKE_AGY_ACCOUNT=args[1])
    sys.exit(subprocess.call([sys.executable, agy_bin, *rest], env=env))
else:
    sys.exit(2)
""",
        encoding="utf-8",
    )
    return dest


def _write_fake_agy(dest: Path, state_path: Path, agy_log: Path) -> Path:
    dest.write_text(
        f"""import json, os, sys
from pathlib import Path
state = json.loads(Path(r"{state_path.resolve()}").read_text(encoding="utf-8"))
log_path = Path(r"{agy_log.resolve()}")
args = sys.argv[1:]
model = args[args.index("--model") + 1] if "--model" in args else ""
active = os.environ.get("FAKE_AGY_ACCOUNT") or next(
    (a["email"] for a in state["accounts"] if a.get("active")), "unknown"
)
logs = json.loads(log_path.read_text(encoding="utf-8")) if log_path.exists() else []
logs.append({{"account": active, "model": model}})
log_path.write_text(json.dumps(logs), encoding="utf-8")
if len(logs) > 20:
    print(json.dumps({{"event": "result", "result": {{
        "status": "ERROR", "response": "", "error": "too many quota retries", "num_turns": 0,
    }}}}))
    sys.exit(1)
acct_cfg = next((a for a in state["accounts"] if a["email"] == active), {{}})
if acct_cfg.get("quota_error"):
    msg = ("RESOURCE_EXHAUSTED (code 429): Individual quota reached. Resets in 0s"
           if acct_cfg.get("quota_error") == "no_reset" else
           "RESOURCE_EXHAUSTED (code 429): Individual quota reached for Gemini. Resets in ~167h")
    sys.stderr.write(msg + "\\n")
    print(json.dumps({{"event": "result", "result": {{
        "conversation_id": f"cid-{{active}}-{{model}}",
        "status": "ERROR", "response": "", "error": msg, "num_turns": 0,
    }}}}))
    sys.exit(1)
supported = acct_cfg.get("supported_models")
if supported is not None and model not in supported:
    mode = acct_cfg.get("error_mode", "effort")
    if mode == "known":
        msg = f'error: invalid model selection (--model "{{model}}" --effort ""): model {{model}} is not recognized as a known model or custom model in settings'
    else:
        msg = f'error: invalid model selection (--model "{{model}}" --effort "high"): --effort is not supported for model "{{model}}"'
    sys.stderr.write(msg + "\\n")
    print(json.dumps({{"event": "result", "result": {{"conversation_id": "", "status": "ERROR", "response": "", "error": msg, "num_turns": 0}}}}))
    sys.exit(1)
print(json.dumps({{"event": "init", "conversation_id": f"cid-{{active}}-{{model}}"}}))
print(json.dumps({{"event": "result", "result": {{
    "conversation_id": f"cid-{{active}}-{{model}}",
    "status": "SUCCESS",
    "response": f"ok from {{active}} on {{model}}\\n## Receipt\\n- Conclusion: completed",
    "num_turns": 1,
}}}}))
""",
        encoding="utf-8",
    )
    return dest


class ModelAvailabilityTest(unittest.TestCase):
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="agy-model-avail-"))
        self.addCleanup(lambda: shutil.rmtree(self.temp_dir, ignore_errors=True))
        self.runs_dir = self.temp_dir / "runs"
        self.runs_dir.mkdir(parents=True)
        self.workspace = self.temp_dir / "ws"
        self.workspace.mkdir(parents=True)
        self.state_path = self.temp_dir / "aswap_state.json"
        self.aswap_log = self.temp_dir / "aswap_log.json"
        self.agy_log = self.temp_dir / "agy_log.json"
        self.cfg_path = self.temp_dir / "agents.json"

        def model(role, task_roles, review_class, tier, *, identity=None):
            return {"channel": "test", "effort": "high", "role": role, "bench": "test",
                    "task_roles": list(task_roles), "review_class": review_class,
                    "review_identity": identity, "executor_note_roles": [],
                    "network": False, "account_tier": tier, "anonymous_tokens": []}

        self.cfg = {
            "schema_version": 2,
            "roles": {
                "worker": "agy/gemini-4-hydrogen-high",
                "worker_hard": "agy/gemini-4-neon-high",
                "reviewer": "agy/gemini-4-neon-high",
                "round1_reviewers": ["agy/gemini-4-neon-high"],
                "fallback_workers": [
                    "agy/gemini-4-neon-high",
                    "agy/gemini-4-hydrogen-high",
                ],
                "fallback_reviewers": [],
                "strong_models": ["agy/gemini-4-neon-high"],
            },
            "call_aliases": {},
            "replacement_rules": {},
            "task_fallbacks": {
                "worker": ["agy/gemini-4-neon-high", "agy/gemini-4-hydrogen-high"],
                "worker_hard": ["agy/gemini-4-neon-high", "agy/gemini-4-hydrogen-high"],
                "investigation": ["agy/gemini-4-neon-high", "agy/gemini-4-hydrogen-high"],
                "reviewer": [],
                "repair_diagnose": ["agy/gemini-4-hydrogen-high"],
                "repair_synthesis": ["agy/gemini-4-neon-high"],
            },
            "smoke_targets": {"agy": "agy/gemini-4-hydrogen-high", "codex": "codex/smoke",
                              "pi": "pi/smoke"},
            "repair_diagnosis": {
                "seats": ["agy/gemini-4-hydrogen-high", "agy/gemini-4-hydrogen-high",
                          "agy/gemini-4-hydrogen-high"],
                "synthesis": "agy/gemini-4-neon-high",
            },
            "legacy_review_policy": {"baseline_sha": "1" * 40, "config_fingerprint": "2" * 64},
            "repair_policy": {
                "mode": "convergence", "hard_cap_rounds": 8, "hard_cap_hours": 3,
                "extended_cap_rounds": 16, "extended_cap_hours": 6,
                "formal_reviewer_fixed": True,
            },
            "agents": {
                "agy": {
                    "command": "agy",
                    "default_model": "gemini-4-hydrogen-high",
                    "use_aswap": False,
                    "max_parallel": 12,
                    "max_per_account": 6,
                    "models": {
                        "gemini-4-neon-high": model(
                            "worker and reviewer",
                            ("worker", "worker_hard", "reviewer", "repair_synthesis", "investigation"),
                            "strong", "premium", identity="agy/strong"),
                        "gemini-4-hydrogen-high": model(
                            "worker and smoke",
                            ("worker", "worker_hard", "smoke", "repair_diagnose", "investigation"),
                            "none", "cheap"),
                    },
                },
                "codex": {"command": "codex", "default_model": "smoke", "max_parallel": 2,
                          "models": {"smoke": model(
                              "smoke", ("smoke", "investigation", "repair_diagnose"), "none", None)}},
                "pi": {"command": "pi", "default_model": "smoke", "max_parallel": 2,
                       "models": {"smoke": model(
                           "smoke", ("smoke", "investigation", "repair_diagnose"), "none", None)}},
            },
        }
        self._save_cfg()
        self.home = self.temp_dir / "home"
        (self.home / ".config" / "compass").mkdir(parents=True, exist_ok=True)
        (self.home / ".config" / "compass" / "local.json").write_text(json.dumps({
            "schema_version": 1,
            "accounts": {"premium_accounts": ["paid-main@example.test", "paid-alt@example.test"]},
        }), encoding="utf-8")
        self.fake_aswap = _write_fake_aswap(self.temp_dir / "fake_aswap.py", self.state_path, self.aswap_log)
        self.fake_agy = _write_fake_agy(self.temp_dir / "fake_agy.py", self.state_path, self.agy_log)
        self.env_patch = mock.patch.dict(
            os.environ,
            {
                "CODING_COMPASS_TEST": "1",
                "HOME": str(self.home),
                "AGY_TASK_ASWAP": str(self.fake_aswap),
                "AGY_BIN": str(self.fake_agy),
                "AGY_TASK_AGENTS_CONFIG": str(self.cfg_path),
                "AGY_TASK_ACCOUNT_SETTLE": "0",
                "AGY_TASK_BRIEF_CHECK": "0",
            },
        )
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)

    def _save_cfg(self):
        self.cfg_path.write_text(json.dumps(self.cfg), encoding="utf-8")

    def _save_accounts(self, accts):
        self.state_path.write_text(json.dumps({"accounts": accts}), encoding="utf-8")

    def _acct(self, number, email, used_pct, supported, *, active=False, error_mode="effort"):
        return {
            "number": number,
            "email": email,
            "alias": email.split("@")[0],
            "active": active,
            "usageStatus": "ok",
            "managed": True,
            "supported_models": supported,
            "error_mode": error_mode,
            "usage": {"gemini-5h": {"usedPct": used_pct}, "gemini-weekly": {"usedPct": 10.0}},
        }

    def _run(self, task_id, model="gemini-4-neon-high", group="worker"):
        with mock.patch.object(AgyBackend, "post_turn"), \
                mock.patch.object(runner, "get_git_info", return_value=(None, None, None)):
            return runner.run_headless_agy(
                task_id, "implement feature", self.workspace, runs_dir=self.runs_dir,
                guard=False, model=model, effort="high", group=group,
            )

    def test_error_detection_and_24h_ttl_expiration(self):
        self.assertTrue(accounts.is_model_unavailable(
            "ERROR", 1, stderr_text='error: --effort is not supported for model "gemini-4-neon-high"',
        ))
        self.assertTrue(accounts.is_model_unavailable(
            "ERROR", 1, result_payload={"error": "model gemini-4-neon-high is not recognized as a known model"},
        ))
        self.assertFalse(accounts.is_model_unavailable(
            "SUCCESS", 0, stderr_text="--effort is not supported for model",
        ))
        self.assertFalse(accounts.is_model_unavailable(
            "ERROR", 1, result_payload={"status": "ERROR", "response": "--effort is not supported for model"},
        ))

        t0 = 1_700_000_000.0
        accounts.record_model_unavailable("paid-main@example.test", "gemini-4-neon-high", runs_dir=self.runs_dir, now=t0)
        self.assertIn("paid-main@example.test", accounts.get_unavailable_accounts_for_model(
            "gemini-4-neon-high", runs_dir=self.runs_dir, now=t0 + 23 * 3600,
        ))
        self.assertEqual(accounts.get_unavailable_accounts_for_model(
            "gemini-4-hydrogen-high", runs_dir=self.runs_dir, now=t0 + 60,
        ), set())
        self.assertEqual(accounts.get_unavailable_accounts_for_model(
            "gemini-4-neon-high", runs_dir=self.runs_dir, now=t0 + 24 * 3600 + 1,
        ), set())

        # Expired 24h entry allows pick_best_account to select the account again.
        self._save_accounts([
            self._acct(2, "paid-main@example.test", 5.0, ["gemini-4-neon-high"], active=True),
            self._acct(13, "paid-alt@example.test", 50.0, ["gemini-4-neon-high"]),
        ])
        with mock.patch("agy_task.model_availability.time.time", return_value=t0 + 23 * 3600):
            self.assertEqual(accounts.pick_best_account("gemini-4-neon-high", runs_dir=self.runs_dir), "paid-alt@example.test")
        with mock.patch("agy_task.model_availability.time.time", return_value=t0 + 24 * 3600 + 1):
            self.assertEqual(accounts.pick_best_account("gemini-4-neon-high", runs_dir=self.runs_dir), "paid-main@example.test")

    def test_one_account_lacks_model_skips_to_next_and_caches_for_future_runs(self):
        # Premium tier has two accounts: paid-main lacks Neon (lowest quota), paid-alt has Neon.
        self._save_accounts([
            self._acct(2, "paid-main@example.test", 5.0, ["gemini-4-hydrogen-high"], active=True, error_mode="effort"),
            self._acct(13, "paid-alt@example.test", 30.0, ["gemini-4-neon-high", "gemini-4-hydrogen-high"]),
        ])
        rc1 = self._run("job-one-missing")
        self.assertEqual(rc1, 0)
        agy_calls = json.loads(self.agy_log.read_text(encoding="utf-8"))
        self.assertEqual(agy_calls, [
            {"account": "paid-main@example.test", "model": "gemini-4-neon-high"},
            {"account": "paid-alt@example.test", "model": "gemini-4-neon-high"},
        ])
        run_data = json.loads((self.runs_dir / "job-one-missing" / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(run_data["account"], "paid-alt@example.test")
        self.assertEqual(run_data["account_switches"][0]["reason"], "model_unavailable")
        self.assertEqual(run_data["account_switches"][0]["from"], "paid-main@example.test")
        self.assertEqual(run_data["account_switches"][0]["to"], "paid-alt@example.test")

        # Second run within 24h skips paid-main upfront without a failed launch.
        self.agy_log.unlink()
        rc2 = self._run("job-cached-skip")
        self.assertEqual(rc2, 0)
        agy_calls2 = json.loads(self.agy_log.read_text(encoding="utf-8"))
        self.assertEqual(agy_calls2, [
            {"account": "paid-alt@example.test", "model": "gemini-4-neon-high"},
        ])

    def test_all_accounts_lack_model_falls_back_via_roles_and_reports_in_run_json_and_receipt(self):
        # Neither premium account has Neon (one reports --effort, one reports unknown model), both have Hydrogen.
        self._save_accounts([
            self._acct(2, "paid-main@example.test", 5.0, ["gemini-4-hydrogen-high"], active=True, error_mode="effort"),
            self._acct(13, "paid-alt@example.test", 10.0, ["gemini-4-hydrogen-high"], error_mode="known"),
            self._acct(3, "third@example.test", 20.0, ["gemini-4-hydrogen-high"]),
        ])
        rc = self._run("job-all-missing")
        self.assertEqual(rc, 0)
        run_data = json.loads((self.runs_dir / "job-all-missing" / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(run_data["agent"], "agy")
        self.assertEqual(run_data["model"], "gemini-4-hydrogen-high")
        self.assertEqual(run_data["quota_fallbacks"][0]["from_model"], "gemini-4-neon-high")
        self.assertEqual(run_data["quota_fallbacks"][0]["to_model"], "gemini-4-hydrogen-high")
        self.assertEqual(run_data["quota_fallbacks"][0]["reason"], "model_unavailable")

        result_data = json.loads((self.runs_dir / "job-all-missing" / "result.json").read_text(encoding="utf-8"))
        self.assertEqual(result_data["status"], "SUCCESS")
        self.assertEqual(result_data["fallbacks"][0]["to_model"], "gemini-4-hydrogen-high")

        proc = subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "agy-task.py"), "receipt", "--id", "job-all-missing", "--runs-dir", str(self.runs_dir)],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("fallback: agy/gemini-4-neon-high -> agy/gemini-4-hydrogen-high (model_unavailable)", proc.stdout)

        # Warm cache: next Neon run falls back immediately without launching Neon on any account.
        self.agy_log.unlink()
        rc2 = self._run("job-warm-fallback")
        self.assertEqual(rc2, 0)
        agy_calls2 = json.loads(self.agy_log.read_text(encoding="utf-8"))
        self.assertTrue(all(c["model"] == "gemini-4-hydrogen-high" for c in agy_calls2), agy_calls2)

        # Warm cache + exhausted fallback (fixed reviewer) fails cleanly and releases lock.
        rc_rev = self._run("job-warm-review-exhausted", group="review")
        self.assertEqual(rc_rev, 1)
        rev_res = json.loads((self.runs_dir / "job-warm-review-exhausted" / "result.json").read_text(encoding="utf-8"))
        self.assertEqual(rev_res["status"], "ERROR")
        self.assertFalse((self.runs_dir / "_locks" / "account.lock").exists())

    def test_normal_case_succeeds_first_try_without_switches_or_cache(self):
        self._save_accounts([
            self._acct(2, "paid-main@example.test", 5.0, ["gemini-4-neon-high", "gemini-4-hydrogen-high"], active=True),
            self._acct(13, "paid-alt@example.test", 20.0, ["gemini-4-neon-high", "gemini-4-hydrogen-high"]),
        ])
        rc = self._run("job-normal")
        self.assertEqual(rc, 0)
        run_data = json.loads((self.runs_dir / "job-normal" / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(run_data["account"], "paid-main@example.test")
        self.assertEqual(run_data["account_switches"], [])
        self.assertFalse(run_data.get("quota_fallbacks"))
        self.assertEqual(accounts.get_unavailable_accounts_for_model("gemini-4-neon-high", runs_dir=self.runs_dir), set())

    def test_quota_429_switches_to_next_account_and_succeeds(self):
        first = self._acct(11, "cheap-a@example.test", 5.0, ["gemini-4-hydrogen-high"], active=True)
        first["quota_error"] = True
        second = self._acct(12, "cheap-b@example.test", 50.0, ["gemini-4-hydrogen-high"])
        self._save_accounts([first, second])
        rc = self._run("job-quota-switch", model="gemini-4-hydrogen-high", group="smoke")
        self.assertEqual(rc, 0)
        agy_calls = json.loads(self.agy_log.read_text(encoding="utf-8"))
        self.assertEqual([c["account"] for c in agy_calls],
                         ["cheap-a@example.test", "cheap-b@example.test"])
        run_data = json.loads((self.runs_dir / "job-quota-switch" / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(run_data["account"], "cheap-b@example.test")
        self.assertEqual(run_data["account_switches"][0]["reason"], "quota_exhausted")
        self.assertEqual(run_data["account_switches"][0]["from"], "cheap-a@example.test")
        self.assertEqual(run_data["account_switches"][0]["to"], "cheap-b@example.test")
        self.assertIn("cheap-a@example.test",
                      accounts.get_unavailable_accounts_for_model(
                          "gemini-4-hydrogen-high", runs_dir=self.runs_dir))

    def test_next_pick_skips_quota_exhausted_account_until_reset(self):
        first = self._acct(11, "cheap-a@example.test", 5.0, ["gemini-4-hydrogen-high"], active=True)
        first["quota_error"] = True
        second = self._acct(12, "cheap-b@example.test", 50.0, ["gemini-4-hydrogen-high"])
        self._save_accounts([first, second])
        self.assertEqual(self._run("job-quota-next", model="gemini-4-hydrogen-high", group="smoke"), 0)
        state = json.loads(self.state_path.read_text(encoding="utf-8"))
        for row in state["accounts"]:
            row["active"] = row["email"] == "cheap-a@example.test"
            row["usage"]["gemini-5h"]["usedPct"] = 1.0 if row["active"] else 50.0
        self.state_path.write_text(json.dumps(state), encoding="utf-8")
        with contextlib.redirect_stderr(io.StringIO()):
            chosen = accounts.pick_best_account("gemini-4-hydrogen-high", runs_dir=self.runs_dir)
        self.assertEqual(chosen, "cheap-b@example.test")
        now = time.time()
        self.assertIn("cheap-a@example.test", accounts.get_unavailable_accounts_for_model(
            "gemini-4-hydrogen-high", runs_dir=self.runs_dir, now=now + 30 * 3600))
        self.assertNotIn("cheap-a@example.test", accounts.get_unavailable_accounts_for_model(
            "gemini-4-hydrogen-high", runs_dir=self.runs_dir, now=now + 168 * 3600))

    def test_all_accounts_quota_exhausted_reports_fallback_chain_exhausted(self):
        first = self._acct(11, "cheap-a@example.test", 5.0, ["gemini-4-hydrogen-high"], active=True)
        second = self._acct(12, "cheap-b@example.test", 50.0, ["gemini-4-hydrogen-high"])
        first["quota_error"] = True
        second["quota_error"] = True
        self._save_accounts([first, second])
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            rc = self._run("job-quota-all", model="gemini-4-hydrogen-high", group="smoke")
        self.assertNotEqual(rc, 0)
        self.assertIn("Quota fallback chain exhausted", stderr.getvalue())
        agy_calls = json.loads(self.agy_log.read_text(encoding="utf-8"))
        self.assertEqual([c["account"] for c in agy_calls],
                         ["cheap-a@example.test", "cheap-b@example.test"])
        result = json.loads((self.runs_dir / "job-quota-all" / "result.json").read_text(encoding="utf-8"))
        self.assertEqual(result["status"], "ERROR")
        self.assertIn("Quota fallback chain exhausted", result["error_details"]["fallback_reason"])

    def test_quota_429_without_reset_time_skips_exhausted_account(self):
        first = self._acct(11, "cheap-a@example.test", 5.0, ["gemini-4-hydrogen-high"], active=True)
        first["quota_error"] = "no_reset"
        second = self._acct(12, "cheap-b@example.test", 50.0, ["gemini-4-hydrogen-high"])
        self._save_accounts([first, second])
        rc = self._run("job-quota-no-reset", model="gemini-4-hydrogen-high", group="smoke")
        self.assertEqual(rc, 0)
        agy_calls = json.loads(self.agy_log.read_text(encoding="utf-8"))
        self.assertEqual([c["account"] for c in agy_calls],
                         ["cheap-a@example.test", "cheap-b@example.test"])

        self.agy_log.unlink()
        first["quota_error"] = "no_reset"
        second["quota_error"] = "no_reset"
        first["active"] = True
        self._save_accounts([first, second])
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            rc_all = self._run("job-quota-no-reset-all", model="gemini-4-hydrogen-high", group="smoke")
        self.assertNotEqual(rc_all, 0)
        self.assertIn("Quota fallback chain exhausted", stderr.getvalue())
        agy_calls_all = json.loads(self.agy_log.read_text(encoding="utf-8"))
        self.assertEqual([c["account"] for c in agy_calls_all],
                         ["cheap-a@example.test", "cheap-b@example.test"])

    def test_use_aswap_true_retries_and_falls_back_when_all_accounts_lack_model(self):
        self.cfg["agents"]["agy"]["use_aswap"] = True
        self._save_cfg()
        self._save_accounts([
            self._acct(1, "paid-main@example.test", 5.0, ["gemini-4-hydrogen-high"], active=True, error_mode="effort"),
            self._acct(2, "paid-alt@example.test", 20.0, ["gemini-4-hydrogen-high"], error_mode="known"),
        ])
        with mock.patch.object(pin, "os", type("OS", (), {"name": "posix", "environ": os.environ})()):
            rc = self._run("job-aswap-true", model="gemini-4-neon-high")
        self.assertEqual(rc, 0)
        run_data = json.loads((self.runs_dir / "job-aswap-true" / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(run_data["model"], "gemini-4-hydrogen-high")
        self.assertEqual(run_data["quota_fallbacks"][0]["reason"], "model_unavailable")
        self.assertEqual(len(run_data["account_switches"]), 1)

        # Exhausted fallback (fixed reviewer) returns error cleanly and releases lock.
        rc_rev = self._run("job-aswap-review", model="gemini-4-neon-high", group="review")
        self.assertEqual(rc_rev, 2)
        self.assertFalse((self.runs_dir / "_locks" / "account.lock").exists())

        # Warm cache with use_aswap=True: spawn concurrency allows entry when fallback exists.
        brief = self.workspace / "brief.md"
        brief.write_text("## Goal\nTest\n## Why\nTest\n", encoding="utf-8")
        proc = subprocess.run(
            [
                sys.executable, str(SCRIPTS_DIR / "agy-task.py"), "spawn",
                "--id", "job-aswap-spawn-warm", "--brief", str(brief), "--cwd", str(self.workspace),
                "--runs-dir", str(self.runs_dir), "--why", "warm cache fallback",
                "--agent", "agy", "--model", "gemini-4-neon-high", "--group", "investigation", "--no-guard",
            ],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        spawn_run = json.loads((self.runs_dir / "job-aswap-spawn-warm" / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(spawn_run["model"], "gemini-4-hydrogen-high")


if __name__ == "__main__":
    unittest.main()
