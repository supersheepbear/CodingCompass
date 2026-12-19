import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

AGY_TASK_PY = SCRIPTS_DIR / "agy-task.py"

try:
    from .helpers import spawn_cmd, create_fake_agy, create_fake_aswap, enable_aswap_config, with_model_pins, slow, use_temp_home
except ImportError:
    from helpers import spawn_cmd, create_fake_agy, create_fake_aswap, enable_aswap_config, with_model_pins, slow, use_temp_home


@slow
class TestAccountSpreading(unittest.TestCase):
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_acct_spread_"))
        self.runs_dir = self.temp_dir / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.workspace = self.temp_dir / "workspace"
        self.workspace.mkdir(parents=True, exist_ok=True)

        self.aswap_state_file = self.temp_dir / "aswap_state.json"
        self.aswap_log_file = self.temp_dir / "aswap_log.json"
        self.agy_log_file = self.temp_dir / "agy_log.json"

        self.fake_aswap = create_fake_aswap(
            self.temp_dir / "fake_aswap.py",
            self.aswap_state_file,
            self.aswap_log_file,
        )
        self.fake_agy = create_fake_agy(self.temp_dir / "fake_agy.py")

        self.orig_env = os.environ.copy()
        use_temp_home(self)
        os.environ["AGY_TASK_AGENTS_CONFIG"] = str(enable_aswap_config(self.temp_dir))
        os.environ["AGY_TASK_ASWAP"] = str(self.fake_aswap)
        os.environ["AGY_BIN"] = str(self.fake_agy)
        os.environ["FAKE_AGY_LOG_FILE"] = str(self.agy_log_file)
        os.environ["AGY_TASK_ACCOUNT_SETTLE"] = "0.05"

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
            emails = [data.get(key) for key in ("email", "next_email", "next_next_email")]
            data["accounts"] = [{"email": email, "managed": True, "usageStatus": "ok"}
                                for email in dict.fromkeys(emails) if email]
        self.aswap_state_file.write_text(json.dumps({**data, "accounts": with_model_pins(data["accounts"])}), encoding="utf-8")

    def _get_aswap_logs(self):
        if not self.aswap_log_file.exists():
            return []
        try:
            return json.loads(self.aswap_log_file.read_text(encoding="utf-8"))
        except Exception:
            return []

    def _run_spawn(self, run_id: str, extra_args: list[str] | None = None) -> subprocess.CompletedProcess:
        brief_file = self.workspace / f"brief_{run_id}.md"
        brief_file.write_text(
            "## Goal\nSpread test\n## Current state\nInit\n## Completion criteria\n- ok\n## Validation\nbreadth: smallest\n",
            encoding="utf-8",
        )
        cmd = spawn_cmd(
                model="gemini-3.8-flash-medium",
            id=run_id,
            brief=brief_file,
            cwd=self.workspace,
            runs_dir=self.runs_dir,
            why=f'testing account spreading for {run_id}',
            group='smoke',
            no_guard=True,
        )
        if extra_args:
            cmd.extend(extra_args)
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            env=os.environ,
        )

    def test_picks_unused_account_with_most_quota(self):
        """Picks the managed account with the most quota that no running instance is using."""
        accounts = [
            {"number": 1, "email": "busy@example.com", "managed": True, "quota": 100},
            {"number": 2, "email": "low_quota@example.com", "managed": True, "quota": 40},
            {"number": 3, "email": "high_quota@example.com", "managed": True, "quota": 85},
        ]
        running_instances = [
            {"accountNumber": 1, "account": "busy@example.com", "pid": 1234}
        ]
        self._set_aswap_state(
            managed=True,
            email="busy@example.com",
            accounts=accounts,
            running_instances=running_instances,
        )

        res = self._run_spawn("run-pick-high")
        self.assertEqual(res.returncode, 0, f"Spawn failed: {res.stderr}\n{res.stdout}")

        expected = "busy@example.com" if os.name == "nt" else "high_quota@example.com"
        # Windows shares the active account; Linux isolates the highest-quota unused one.
        logs = self._get_aswap_logs()
        switch_cmds = [cmd for cmd in logs if cmd[0] == ("switch" if os.name == "nt" else "run")]
        if os.name == "nt":
            self.assertEqual(switch_cmds, [], "Already active account needs no global switch")
        else:
            self.assertTrue(switch_cmds, "Expected per-task aswap run --no-failover")
            self.assertIn(expected, " ".join(switch_cmds[-1]))

        # Check run.json and result.json
        run_json = json.loads((self.runs_dir / "run-pick-high" / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(run_json.get("account"), expected)

        res_json = json.loads((self.runs_dir / "run-pick-high" / "result.json").read_text(encoding="utf-8"))
        self.assertEqual(res_json.get("account"), expected)

    def test_falls_back_when_all_accounts_are_in_use(self):
        """Falls back to current preflight behavior when every account is in use."""
        accounts = [
            {"number": 1, "email": "busy1@example.com", "managed": True, "quota": 90},
            {"number": 2, "email": "busy2@example.com", "managed": True, "quota": 80},
        ]
        running_instances = [
            {"accountNumber": 1, "account": "busy1@example.com", "pid": 101},
            {"accountNumber": 2, "account": "busy2@example.com", "pid": 102},
        ]
        self._set_aswap_state(
            managed=True,
            email="busy1@example.com",
            accounts=accounts,
            running_instances=running_instances,
        )

        res = self._run_spawn("run-fallback-all-used")
        if os.name == "nt" and running_instances:
            self.assertEqual(res.returncode, 2, res.stderr)
            return
        self.assertEqual(res.returncode, 0, f"Spawn failed: {res.stderr}\n{res.stdout}")

        # Active account was managed, so fallback kept busy1@example.com without forcing specific switch
        run_json = json.loads((self.runs_dir / "run-fallback-all-used" / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(run_json.get("account"), "busy1@example.com")

    def test_stale_lock_taken_over(self):
        """A lock older than 60s is taken over without hanging."""
        lock_dir = self.runs_dir / "_locks"
        lock_dir.mkdir(parents=True, exist_ok=True)
        lock_file = lock_dir / "account.lock"
        stale_time = time.time() - 75.0
        lock_payload = {"pid": 99999, "acquired_at": stale_time, "task_id": "dead-task"}
        lock_file.write_text(json.dumps(lock_payload), encoding="utf-8")
        os.utime(str(lock_file), (stale_time, stale_time))

        self._set_aswap_state(managed=True, email="stale_test@example.com")

        res = self._run_spawn("run-stale-lock")
        self.assertEqual(res.returncode, 0, f"Spawn failed: {res.stderr}\n{res.stdout}")

        # Lock file should have been released after settle
        self.assertFalse(lock_file.exists(), "Lock file should be released after spawn")

    def test_no_account_check_skips_locking_and_selection(self):
        """Flag --no-account-check skips account selection and locking."""
        lock_dir = self.runs_dir / "_locks"
        lock_file = lock_dir / "account.lock"

        # Even with an unmanaged or missing aswap state
        self._set_aswap_state(managed=False, switch_fail=True)

        res = self._run_spawn("run-no-acct-check", extra_args=["--no-account-check"])
        self.assertEqual(res.returncode, 0, f"Spawn failed: {res.stderr}\n{res.stdout}")
        self.assertFalse(lock_file.exists())

    def test_two_concurrent_spawns_serialize_on_lock(self):
        """Two concurrent spawns serialize on the lock (second waits for settle delay)."""
        import concurrent.futures

        accounts = [
            {"number": 1, "email": "acct1@example.com", "managed": True, "quota": 90},
            {"number": 2, "email": "acct2@example.com", "managed": True, "quota": 80},
        ]
        self._set_aswap_state(
            managed=True,
            email="acct1@example.com",
            accounts=accounts,
            running_instances=[],
        )

        # Use 0.2s settle delay
        os.environ["AGY_TASK_ACCOUNT_SETTLE"] = "0.2"
        second_workspace = self.temp_dir / "workspace-2"
        second_workspace.mkdir()

        t_start = time.time()
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
            f1 = executor.submit(self._run_spawn, "run-conc-1")
            # slight offset to ensure spawn 1 enters lock first
            time.sleep(0.02)
            f2 = executor.submit(self._run_spawn, "run-conc-2", ["--cwd", str(second_workspace)])

            r1 = f1.result()
            r2 = f2.result()

        elapsed = time.time() - t_start
        self.assertEqual(r1.returncode, 0, f"Run 1 failed: {r1.stderr}\n{r1.stdout}")
        self.assertEqual(r2.returncode, 0, f"Run 2 failed: {r2.stderr}\n{r2.stdout}")
        # Total elapsed time must be at least the settle delay (0.2s) because of serialization
        self.assertGreaterEqual(elapsed, 0.2)


if __name__ == "__main__":
    unittest.main()
