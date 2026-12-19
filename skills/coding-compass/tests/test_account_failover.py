import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

try:
    from .helpers import spawn_cmd, create_fake_agy, create_fake_aswap, enable_aswap_config, with_model_pins, slow, use_temp_home
except ImportError:
    from helpers import spawn_cmd, create_fake_agy, create_fake_aswap, enable_aswap_config, with_model_pins, slow, use_temp_home

import importlib.util

spec = importlib.util.spec_from_file_location("agy_task", SCRIPTS_DIR / "agy-task.py")
agy_task = importlib.util.module_from_spec(spec)
spec.loader.exec_module(agy_task)


VALID_BRIEF = (
    "## Goal\nFailover\n## Current state\nInit\n"
    "## Completion criteria\n- ok\n## Validation\nbreadth: smallest\n"
)


@slow
class TestAccountFailover(unittest.TestCase):
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_acct_failover_"))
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
        use_temp_home(self)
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
            emails = [data.get(key) for key in ("email", "next_email", "next_next_email")]
            data["accounts"] = [{"email": email, "managed": True, "usageStatus": "ok"}
                                for email in dict.fromkeys(emails) if email]
        self.aswap_state_file.write_text(json.dumps({**data, "accounts": with_model_pins(data["accounts"])}), encoding="utf-8")

    def _get_aswap_logs(self):
        if self.aswap_log_file.exists():
            return json.loads(self.aswap_log_file.read_text(encoding="utf-8"))
        return []

    def _get_agy_logs(self):
        if self.agy_log_file.exists():
            return json.loads(self.agy_log_file.read_text(encoding="utf-8"))
        return []

    def test_transient_429_does_not_switch(self):
        os.environ["FAKE_AGY_MODE"] = "bare_429"
        self._set_aswap_state(managed=True, email="user@example.com")
        brief = self.workspace / "brief.md"
        brief.write_text(VALID_BRIEF, encoding="utf-8")

        res = subprocess.run(
            spawn_cmd(
                model="gemini-3.8-flash-medium",
                id='worker-429',
                brief=brief,
                cwd=self.workspace,
                runs_dir=self.runs_dir,
                why='test 429 failover',
                group='smoke',
            ),
            capture_output=True,
            text=True,
            env=os.environ,
        )
        self.assertNotEqual(res.returncode, 0)
        logs = self._get_aswap_logs()
        self.assertFalse(any("switch" in cmd for cmd in logs))

    def test_quota_exhaustion_switches_and_resumes_same_conversation(self):
        os.environ["FAKE_AGY_MODE"] = "exhaustion_once"
        self._set_aswap_state(
            managed=True,
            email="acct1@example.com",
            next_email="acct2@example.com",
            next_managed=True,
        )
        brief = self.workspace / "brief.md"
        brief.write_text(VALID_BRIEF, encoding="utf-8")

        res = subprocess.run(
            spawn_cmd(
                model="gemini-3.8-flash-medium",
                id='worker-exhaust-recover',
                brief=brief,
                cwd=self.workspace,
                runs_dir=self.runs_dir,
                why='test quota recover',
                group='smoke',
            ),
            capture_output=True,
            text=True,
            env=os.environ,
        )
        self.assertEqual(res.returncode, 0, f"Expected success after resume, got: {res.stderr}\n{res.stdout}")

        aswap_logs = self._get_aswap_logs()
        switch_cmds = [cmd for cmd in aswap_logs if cmd[0] == ("switch" if os.name == "nt" else "run")]
        if os.name != "nt":
            switch_cmds = switch_cmds[1:]
        self.assertEqual(len(switch_cmds), 1)

        agy_logs = self._get_agy_logs()
        self.assertEqual(len(agy_logs), 2)
        if os.name == "nt":
            self.assertIn("--conversation", agy_logs[1])
            conv_idx = agy_logs[1].index("--conversation")
            self.assertEqual(agy_logs[1][conv_idx + 1], "conv-fake-1")
        else:
            self.assertNotIn("--conversation", agy_logs[1])
            self.assertIn(VALID_BRIEF, agy_logs[1][agy_logs[1].index("-p") + 1])

        run_folder = self.runs_dir / "worker-exhaust-recover"
        t1_res = json.loads((run_folder / "turns" / "001" / "result.json").read_text(encoding="utf-8"))
        t2_res = json.loads((run_folder / "turns" / "002" / "result.json").read_text(encoding="utf-8"))
        top_res = json.loads((run_folder / "result.json").read_text(encoding="utf-8"))

        self.assertEqual(t1_res.get("account"), "acct1@example.com")
        self.assertEqual(t1_res.get("status"), "ERROR")
        self.assertEqual(t2_res.get("account"), "acct2@example.com")
        self.assertEqual(t2_res.get("status"), "SUCCESS")
        self.assertEqual(top_res.get("account"), "acct2@example.com")
        self.assertEqual(top_res.get("status"), "SUCCESS")

    def test_two_switch_limit_enforced(self):
        os.environ["FAKE_AGY_MODE"] = "exhaustion_always"
        self._set_aswap_state(
            managed=True,
            email="acct1@example.com",
            next_email="acct2@example.com",
            next_next_email="acct3@example.com",
            next_managed=True,
        )
        brief = self.workspace / "brief.md"
        brief.write_text(VALID_BRIEF, encoding="utf-8")

        res = subprocess.run(
            spawn_cmd(
                model="gemini-3.8-flash-medium",
                id='worker-limit',
                brief=brief,
                cwd=self.workspace,
                runs_dir=self.runs_dir,
                why='test limit switch',
                group='smoke',
            ),
            capture_output=True,
            text=True,
            env=os.environ,
        )
        self.assertNotEqual(res.returncode, 0)

        aswap_logs = self._get_aswap_logs()
        switch_cmds = [cmd for cmd in aswap_logs if cmd[0] == ("switch" if os.name == "nt" else "run")]
        if os.name != "nt":
            switch_cmds = switch_cmds[1:]
        self.assertEqual(len(switch_cmds), 2)

    def test_status_command_displays_account(self):
        run_dir = self.runs_dir / "worker-status-acct"
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "run.json").write_text(
            json.dumps({
                "run_id": "worker-status-acct",
                "latest_status": "SUCCESS",
                "account": "user@test.org",
                "turn_count": 1,
            }),
            encoding="utf-8",
        )
        (run_dir / "result.json").write_text(
            json.dumps({
                "status": "SUCCESS",
                "exit_code": 0,
                "duration": 1.5,
                "account": "user@test.org",
            }),
            encoding="utf-8",
        )

        res = subprocess.run(
            [
                sys.executable,
                str(SCRIPTS_DIR / "agy-task.py"),
                "status",
                "--id",
                "worker-status-acct",
                "--runs-dir",
                str(self.runs_dir),
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(res.returncode, 0)
        self.assertIn("account: user@test.org", res.stdout)

    def test_status_id_shows_account_per_turn(self):
        run_dir = self.runs_dir / "worker-status-multiturn"
        (run_dir / "turns" / "001").mkdir(parents=True, exist_ok=True)
        (run_dir / "turns" / "002").mkdir(parents=True, exist_ok=True)
        (run_dir / "run.json").write_text(
            json.dumps({
                "run_id": "worker-status-multiturn",
                "latest_status": "SUCCESS",
                "account": "acct2@test.org",
                "turn_count": 2,
            }),
            encoding="utf-8",
        )
        (run_dir / "turns" / "001" / "result.json").write_text(
            json.dumps({
                "status": "ERROR",
                "exit_code": 1,
                "duration": 1.0,
                "account": "acct1@test.org",
            }),
            encoding="utf-8",
        )
        (run_dir / "turns" / "002" / "result.json").write_text(
            json.dumps({
                "status": "SUCCESS",
                "exit_code": 0,
                "duration": 2.0,
                "account": "acct2@test.org",
            }),
            encoding="utf-8",
        )
        (run_dir / "result.json").write_text(
            json.dumps({
                "status": "SUCCESS",
                "exit_code": 0,
                "duration": 2.0,
                "account": "acct2@test.org",
            }),
            encoding="utf-8",
        )

        res = subprocess.run(
            [
                sys.executable,
                str(SCRIPTS_DIR / "agy-task.py"),
                "status",
                "--id",
                "worker-status-multiturn",
                "--runs-dir",
                str(self.runs_dir),
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(res.returncode, 0)
        lines = [line.strip() for line in res.stdout.strip().splitlines() if line.strip()]
        self.assertTrue(any("turns: 2" in line and "account: acct2@test.org" in line for line in lines))
        self.assertTrue(any("turn 1: account: acct1@test.org" in line for line in lines), f"Lines: {lines}")
        self.assertTrue(any("turn 2: account: acct2@test.org" in line for line in lines), f"Lines: {lines}")

    def test_quota_exhaustion_switch_to_unmanaged_fails_clearly(self):
        os.environ["FAKE_AGY_MODE"] = "exhaustion_once"
        self._set_aswap_state(
            managed=True,
            email="acct1@example.com",
            next_email="acct2@example.com",
            next_managed=False,
        )
        brief = self.workspace / "brief.md"
        brief.write_text(VALID_BRIEF, encoding="utf-8")

        res = subprocess.run(
            spawn_cmd(
                model="gemini-3.8-flash-medium",
                id='worker-exhaust-unmanaged',
                brief=brief,
                cwd=self.workspace,
                runs_dir=self.runs_dir,
                why='test exhaust unmanaged',
                group='smoke',
            ),
            capture_output=True,
            text=True,
            env=os.environ,
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("Account is still unmanaged after aswap switch", res.stderr)


if __name__ == "__main__":
    unittest.main()
