import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import importlib.util
from model_config_fixtures import build_model_config

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

try:
    from .helpers import create_fake_agy, create_fake_aswap, enable_aswap_config, with_model_pins, slow, spawn_cmd
except ImportError:
    from helpers import create_fake_agy, create_fake_aswap, enable_aswap_config, with_model_pins, slow, spawn_cmd

spec = importlib.util.spec_from_file_location("agy_task", SCRIPTS_DIR / "agy-task.py")
agy_task = importlib.util.module_from_spec(spec)
spec.loader.exec_module(agy_task)

from agy_task.spawn_checks import check_spawn_accounts


@slow
class TestAccountPreflight(unittest.TestCase):
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_acct_preflight_"))
        self.runs_dir = self.temp_dir / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.workspace = self.temp_dir / "workspace"
        self.workspace.mkdir(parents=True, exist_ok=True)

        self.aswap_state_file = self.temp_dir / "aswap_state.json"
        self.aswap_log_file = self.temp_dir / "aswap_log.json"
        self.agy_log_file = self.temp_dir / "agy_log.json"

        self._set_aswap_state(managed=True, email="user@example.com")

        self.fake_aswap = create_fake_aswap(
            self.temp_dir / "fake_aswap.py",
            self.aswap_state_file,
            self.aswap_log_file,
        )
        self.fake_agy = create_fake_agy(self.temp_dir / "fake_agy.py")

        self.orig_env = os.environ.copy()
        os.environ["AGY_TASK_AGENTS_CONFIG"] = str(enable_aswap_config(self.temp_dir))
        os.environ["AGY_TASK_ASWAP"] = str(self.fake_aswap)
        os.environ["AGY_BIN"] = str(self.fake_agy)
        os.environ["FAKE_AGY_LOG_FILE"] = str(self.agy_log_file)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.orig_env)
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def _set_aswap_state(self, **kwargs):
        data = {}
        if self.aswap_state_file.exists():
            try:
                data = json.loads(self.aswap_state_file.read_text(encoding="utf-8"))
            except Exception:
                pass
        data.update(kwargs)
        if "accounts" not in kwargs:
            email = data.get("email") if data.get("managed") else data.get("next_email")
            data["accounts"] = [{"email": email, "managed": True, "usageStatus": "ok"}] if email else []
        self.aswap_state_file.write_text(json.dumps({**data, "accounts": with_model_pins(data["accounts"])}), encoding="utf-8")

    def _get_aswap_logs(self):
        if self.aswap_log_file.exists():
            return json.loads(self.aswap_log_file.read_text(encoding="utf-8"))
        return []

    def _get_agy_logs(self):
        if self.agy_log_file.exists():
            return json.loads(self.agy_log_file.read_text(encoding="utf-8"))
        return []

    def test_preflight_managed_passes_without_switch(self):
        self._set_aswap_state(managed=True, email="managed@example.com")
        ok, account = agy_task.check_account_preflight(runs_dir=self.runs_dir)
        self.assertTrue(ok)
        self.assertEqual(account, "managed@example.com")
        logs = self._get_aswap_logs()
        self.assertTrue(any("status" in cmd for cmd in logs))
        self.assertFalse(any("switch" in cmd for cmd in logs))

    def test_preflight_unmanaged_switches_then_passes(self):
        self._set_aswap_state(
            managed=False,
            email="unmanaged@example.com",
            next_email="switched@example.com",
            next_managed=True,
        )
        ok, account = agy_task.check_account_preflight(runs_dir=self.runs_dir)
        self.assertTrue(ok)
        self.assertEqual(account, "switched@example.com")

        logs = self._get_aswap_logs()
        switch_cmds = [cmd for cmd in logs if "switch" in cmd]
        if os.name == "nt":
            self.assertEqual(switch_cmds, [["switch", "switched@example.com"]])
        else:
            self.assertEqual(switch_cmds, [])

    def test_empty_account_pool_refuses_spawn(self):
        self._set_aswap_state(
            managed=True,
            email="managed@example.com",
            switch_fail=True,
            accounts=[],
        )
        brief = self.workspace / "brief.md"
        brief.write_text(
            "## Goal\nTest\n## Current state\nInit\n## Completion criteria\n- ok\n## Validation\nbreadth: smallest\n",
            encoding="utf-8",
        )

        res = subprocess.run(
            spawn_cmd(
                model="gemini-3.8-flash-medium",
                id="worker-fail-switch",
                brief=brief,
                cwd=self.workspace,
                runs_dir=self.runs_dir,
                why="testing preflight failed switch",
                group="smoke",
            ),
            capture_output=True,
            text=True,
            env=os.environ,
        )
        self.assertEqual(res.returncode, 2, res.stderr)
        self.assertIn("free pool", res.stderr)
        self.assertEqual(len(self._get_agy_logs()), 0)

    def test_preflight_still_unmanaged_after_switch_stops(self):
        self._set_aswap_state(
            managed=False,
            email="unmanaged@example.com",
            next_managed=False,
        )
        ok, account = agy_task.check_account_preflight(runs_dir=self.runs_dir)
        self.assertFalse(ok)
        self.assertEqual(len(self._get_agy_logs()), 0)

    def test_missing_aswap_refuses_before_worker(self):
        os.environ["AGY_TASK_ASWAP"] = str(self.temp_dir / "nonexistent_aswap_exe")
        brief = self.workspace / "brief.md"
        brief.write_text(
            "## Goal\nTest\n## Current state\nInit\n## Completion criteria\n- ok\n## Validation\nbreadth: smallest\n",
            encoding="utf-8",
        )

        res = subprocess.run(
            spawn_cmd(
                model="gemini-3.8-flash-medium",
                id="worker-missing-aswap",
                brief=brief,
                cwd=self.workspace,
                runs_dir=self.runs_dir,
                why="testing missing aswap",
                group="smoke",
            ),
            capture_output=True,
            text=True,
            env=os.environ,
        )
        self.assertEqual(res.returncode, 2, res.stderr)
        self.assertIn("aswap executable not found", res.stderr)
        self.assertEqual(self._get_agy_logs(), [])

    def test_no_account_check_flag_skips_preflight(self):
        self._set_aswap_state(managed=False, switch_fail=True)
        brief = self.workspace / "brief.md"
        brief.write_text(
            "## Goal\nTest\n## Current state\nInit\n## Completion criteria\n- ok\n## Validation\nbreadth: smallest\n",
            encoding="utf-8",
        )

        res = subprocess.run(
            spawn_cmd(
                model="gemini-3.8-flash-medium",
                id="worker-no-check",
                brief=brief,
                cwd=self.workspace,
                runs_dir=self.runs_dir,
                why="testing no account check",
                no_account_check=True,
                group="smoke",
            ),
            capture_output=True,
            text=True,
            env=os.environ,
        )
        self.assertEqual(res.returncode, 0, f"Failed: {res.stderr}")
        self.assertEqual(len(self._get_aswap_logs()), 0)

    def test_missing_or_empty_accounts_queries_list_without_switching(self):
        for accounts in (None, []):
            status = {"managed": True, "email": "a", "runningInstances": ["a"] * 3}
            if accounts is not None:
                status["accounts"] = accounts
            listed = {"accounts": [{"email": "a", "usageStatus": "exhausted"}]}
            with (
                patch(
                    "agy_task.accounts.query_aswap_status",
                    return_value=(True, status, ""),
                ) as query,
                patch(
                    "agy_task.accounts.query_aswap_list",
                    return_value=(True, listed, ""),
                ) as listing,
                patch("agy_task.accounts.perform_aswap_switch") as switch,
                patch("agy_task.accounts.AccountLock") as lock,
            ):
                errors, warnings = check_spawn_accounts()
            self.assertEqual(len(errors), 1)
            self.assertEqual(warnings, [])
            query.assert_called_once_with(timeout=10.0)
            listing.assert_called_once()
            self.assertGreater(listing.call_args.kwargs["timeout"], 0)
            self.assertLessEqual(listing.call_args.kwargs["timeout"], 10.0)
            self.assertEqual(status["email"], "a")
            self.assertEqual(status["runningInstances"], ["a"] * 3)
            self.assertEqual(
                listed, {"accounts": [{"email": "a", "usageStatus": "exhausted"}]}
            )
            switch.assert_not_called()
            lock.assert_not_called()

    def test_available_account_does_not_select_switch_or_reject_busy_accounts(self):
        payload = {
            "accounts": [{"email": "a", "usageStatus": "ok"}],
            "runningInstances": ["a"] * 3,
        }
        with (
            patch(
                "agy_task.accounts.query_aswap_status", return_value=(True, payload, "")
            ),
            patch("agy_task.accounts.query_aswap_list") as listing,
            patch("agy_task.accounts.perform_aswap_switch") as switch,
            patch("agy_task.spawn_checks.subprocess.run") as process,
        ):
            self.assertEqual(check_spawn_accounts(), ([], []))
        listing.assert_not_called()
        switch.assert_not_called()
        process.assert_not_called()

    def test_list_errors_and_unknown_availability_warn_once(self):
        for result in (
            (False, {}, "offline\nretry"),
            (True, None, ""),
            (True, {"accounts": []}, ""),
            (True, {"accounts": [{"usageStatus": "unknown"}]}, ""),
        ):
            with (
                patch(
                    "agy_task.accounts.query_aswap_status", return_value=(True, {}, "")
                ),
                patch(
                    "agy_task.accounts.query_aswap_list", return_value=result
                ) as listing,
            ):
                errors, warnings = check_spawn_accounts()
            self.assertEqual(errors, [])
            self.assertEqual(len(warnings), 1)
            self.assertNotIn("\n", warnings[0])
            listing.assert_called_once()

    def test_quota_subprocess_timeout_kills_delayed_probe(self):
        probe = self.workspace / "delayed.py"
        marker = self.workspace / "late-write"
        probe.write_text(
            "import time\nfrom pathlib import Path\ntime.sleep(0.5)\n"
            + f"Path({str(marker)!r}).touch()\n",
            encoding="utf-8",
        )
        with (
            patch(
                "agy_task.accounts.get_aswap_cmd",
                return_value=[sys.executable, str(probe)],
            ),
            patch("agy_task.spawn_checks.PROBE_TIMEOUT", 0.2),
        ):
            errors, warnings = check_spawn_accounts()
        self.assertEqual(errors, [])
        self.assertEqual(
            warnings, ["Quota probe timed out; continuing without verification"]
        )
        time.sleep(0.6)
        self.assertFalse(marker.exists())

    def test_preflight_reads_configured_instance_limit(self):
        payload = {
            "email": "a",
            "managed": True,
            "runningInstances": ["a"] * 3,
            "accounts": with_model_pins([{"email": "a", "managed": True, "usageStatus": "ok"}]),
        }
        with (
            patch("agy_task.accounts.query_aswap_list", return_value=(True, payload, "")),
            patch(
                "agy_task.accounts.query_aswap_status", return_value=(True, payload, "")
            ),
            patch(
                "agy_task.account_pin.get_agent_limits",
                return_value={"max_parallel": 12, "max_per_account": 4},
            ),
            patch("agy_task.accounts.perform_aswap_switch") as switch,
        ):
            result = agy_task.check_account_preflight(runs_dir=self.runs_dir)
        self.assertEqual(result, (True, "a"))
        switch.assert_not_called()


class R2AccountTierPublicTest(unittest.TestCase):
    def _env(self, root, config, fake):
        return {**os.environ, "CODING_COMPASS_TEST": "1", "AGY_TASK_ACCOUNT_SETTLE": "0",
                "AGY_TASK_AGENTS_CONFIG": str(config), "AGY_TASK_ASWAP": str(fake),
                "AGY_TASK_RUNS_DIR": str(root / "runs")}

    def test_generic_preflight_selects_free_pool_through_public_cli(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "runs").mkdir()
            config = enable_aswap_config(root)
            state_file = root / "aswap_state.json"
            log_file = root / "aswap_log.json"
            state_file.write_text(json.dumps({"managed": True, "email": "free@x", "runningInstances": [],
                                              "accounts": with_model_pins([
                                                  {"number": 1, "email": "free@x", "managed": True, "usageStatus": "ok"}
                                              ])}), encoding="utf-8")
            fake = create_fake_aswap(root / "fake_aswap.py", state_file, log_file)
            proc = subprocess.run(
                [sys.executable, str(SCRIPTS_DIR / "agy-task.py"), "preflight"],
                capture_output=True, text=True, env=self._env(root, config, fake), check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("free@x", proc.stdout)

    def test_concrete_model_without_account_tier_is_refused_by_public_spawn(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "runs").mkdir()
            config = enable_aswap_config(root, use_aswap=False)
            cfg = build_model_config()
            cfg["agents"]["agy"]["use_aswap"] = False
            clone = dict(cfg["agents"]["agy"]["models"]["model-c"])
            clone.pop("account_tier")
            cfg["agents"]["agy"]["models"]["model-no-tier"] = clone
            config.write_text(json.dumps(cfg), encoding="utf-8")
            state_file = root / "aswap_state.json"
            log_file = root / "aswap_log.json"
            state_file.write_text(json.dumps({"managed": True, "email": "free@x", "runningInstances": [],
                                              "accounts": with_model_pins([])}), encoding="utf-8")
            fake = create_fake_aswap(root / "fake_aswap.py", state_file, log_file)
            brief = root / "brief.md"
            brief.write_text(
                "## Goal\nTest\n## Current state\nInit\n## Completion criteria\n- ok\n## Validation\nbreadth: smallest\n",
                encoding="utf-8",
            )
            proc = subprocess.run(
                [sys.executable, str(SCRIPTS_DIR / "agy-task.py"), "spawn", "--id", "no-tier",
                 "--brief", str(brief), "--cwd", str(root), "--runs-dir", str(root / "runs"),
                 "--why", "account tier refusal", "--agent", "agy", "--model", "model-no-tier"],
                capture_output=True, text=True, env=self._env(root, config, fake), check=False,
            )
            self.assertEqual(proc.returncode, 2, proc.stderr)
            self.assertIn("account_tier", proc.stderr)
            self.assertFalse(log_file.exists() and any(cmd[:1] in (["run"], ["switch"]) for cmd in json.loads(log_file.read_text())))


if __name__ == "__main__":
    unittest.main()
