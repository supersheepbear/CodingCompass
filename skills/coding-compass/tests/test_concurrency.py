"""Tests for concurrency limits (agy 16 total, 3 per account; codex 2; pi 2)."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
TESTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from agy_task import agent_config, cli, concurrency, spawn
from agy_task.accounts import check_account_preflight
from helpers import create_fake_agy, create_fake_aswap, enable_aswap_config, with_model_pins, slow


@slow
class TestConcurrencyLimits(unittest.TestCase):
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_concurrency_"))
        self.runs_dir = self.temp_dir / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.workspace = self.temp_dir / "workspace"
        self.workspace.mkdir(parents=True, exist_ok=True)
        self.brief_file = self.workspace / "brief.md"
        self.brief_file.write_text("## Goal\nConcurrency test\n## Current state\nInit\n## Completion criteria\n- ok\n## Validation\nbreadth: smallest\n", encoding="utf-8")
        self.orig_env = os.environ.copy()
        config_path = enable_aswap_config(self.temp_dir)
        config = json.loads(config_path.read_text(encoding="utf-8"))
        agy = config["agents"]["agy"]
        agy["max_parallel"] = 16
        agy["max_per_account"] = 6
        free_cheap = dict(agy["models"]["model-c"])
        free_cheap.pop("account", None)
        agy["models"]["model-free-cheap"] = free_cheap
        config["smoke_targets"]["agy"] = "agy/model-free-cheap"
        config_path.write_text(json.dumps(config, ensure_ascii=False), encoding="utf-8")
        os.environ["AGY_TASK_AGENTS_CONFIG"] = str(config_path)
        self.fake_agy = create_fake_agy(self.temp_dir / "fake_agy.py")
        os.environ["AGY_BIN"] = str(self.fake_agy)
        os.environ["AGY_TASK_ACCOUNT_SETTLE"] = "0.05"
        os.environ["CODING_COMPASS_TEST"] = "1"
        os.environ["CODING_COMPASS_FAST"] = "1"

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.orig_env)
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def _use_temp_home(self, **sections):
        home = self.temp_dir / "home"
        config = home / ".config" / "compass" / "local.json"
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(json.dumps({"schema_version": 1, **sections}), encoding="utf-8")
        os.environ["HOME"] = str(home)
        os.environ["USERPROFILE"] = str(home)
        return home

    def _create_run(self, run_id: str, agent: str, account: str | None = None, finished: bool = False, status: str = "RUNNING"):
        r_dir = self.runs_dir / run_id
        r_dir.mkdir(parents=True, exist_ok=True)
        run_data = {"run_id": run_id, "agent": agent, "backend": agent, "latest_status": "SUCCESS" if finished else status, "account": account}
        (r_dir / "run.json").write_text(json.dumps(run_data), encoding="utf-8")
        if finished:
            (r_dir / "result.json").write_text(json.dumps({"status": "SUCCESS", "account": account}), encoding="utf-8")

    @mock.patch("agy_task.concurrency.get_agent_limits", new=lambda *a, **kw: {"max_parallel": 2})
    def test_codex_max_parallel_enforced(self):
        self._create_run("codex-1", agent="codex")
        self._create_run("codex-2", agent="codex")
        self._create_run("codex-fin", agent="codex", finished=True)

        parser = cli.build_parser()
        args = parser.parse_args(["spawn", "--id", "codex-3", "--brief", str(self.brief_file), "--cwd", str(self.workspace), "--why", "testing codex limit", "--runs-dir", str(self.runs_dir), "--agent", "codex", "--group", "smoke", "--foreground"])
        with mock.patch("sys.stderr.write") as mock_err:
            with self.assertRaises(SystemExit) as ctx:
                spawn.cmd_spawn(args)
            self.assertEqual(ctx.exception.code, 2)
            err_text = "".join(call.args[0] for call in mock_err.call_args_list)
            self.assertIn("codex", err_text.lower())
            self.assertIn("maximum parallel limit", err_text.lower())
            self.assertIn("2", err_text)

    @mock.patch("agy_task.concurrency.get_agent_limits", new=lambda *a, **kw: {"max_parallel": 2})
    def test_pi_max_parallel_enforced(self):
        self._create_run("pi-1", agent="pi")
        self._create_run("pi-2", agent="pi")

        parser = cli.build_parser()
        args = parser.parse_args(["spawn", "--id", "pi-3", "--brief", str(self.brief_file), "--cwd", str(self.workspace), "--why", "testing pi limit", "--runs-dir", str(self.runs_dir), "--agent", "pi", "--group", "smoke", "--foreground"])
        with mock.patch("sys.stderr.write") as mock_err:
            with self.assertRaises(SystemExit) as ctx:
                spawn.cmd_spawn(args)
            self.assertEqual(ctx.exception.code, 2)
            err_text = "".join(call.args[0] for call in mock_err.call_args_list)
            self.assertIn("pi", err_text.lower())
            self.assertIn("maximum parallel limit", err_text.lower())
            self.assertIn("2", err_text)

    def test_agy_max_parallel_16_enforced(self):
        for i in range(16):
            self._create_run(f"agy-{i}", agent="agy", account=f"acct{i % 6}@example.com")

        parser = cli.build_parser()
        args = parser.parse_args(["spawn", "--id", "agy-17", "--brief", str(self.brief_file), "--cwd", str(self.workspace), "--why", "testing agy 16 limit", "--runs-dir", str(self.runs_dir), "--agent", "agy", "--model", "model-free-cheap", "--group", "smoke", "--foreground"])
        with mock.patch("sys.stderr.write") as mock_err:
            with self.assertRaises(SystemExit) as ctx:
                spawn.cmd_spawn(args)
            self.assertEqual(ctx.exception.code, 2)
            err_text = "".join(call.args[0] for call in mock_err.call_args_list)
            self.assertIn("agy", err_text.lower())
            self.assertIn("maximum parallel limit", err_text.lower())
            self.assertIn("16", err_text)

    def test_account_pick_respects_3_per_account(self):
        self._use_temp_home(accounts={"premium_accounts": []})
        # 3 accounts: acct1 has highest quota (100) but 3 running runs; acct2 has quota 80 and 0 running runs.
        accounts = [{"number": i, "email": f"acct{i}@example.com", "managed": True, "quota": q} for i, q in [(1, 100), (2, 80), (3, 60)]]
        self._create_run("run-a1", agent="agy", account="acct1@example.com")
        self._create_run("run-a2", agent="agy", account="acct1@example.com")
        self._create_run("run-a3", agent="agy", account="acct1@example.com")
        self._create_run("run-c1", agent="agy", account="acct3@example.com")

        aswap_state_file = self.temp_dir / "aswap_state.json"
        aswap_log_file = self.temp_dir / "aswap_log.json"
        fake_aswap = create_fake_aswap(self.temp_dir / "fake_aswap.py", aswap_state_file, aswap_log_file)
        os.environ["AGY_TASK_ASWAP"] = str(fake_aswap)
        aswap_state_file.write_text(json.dumps({
            "managed": True,
            "email": "acct1@example.com",
            "accounts": with_model_pins(accounts),
            "running_instances": [],
        }), encoding="utf-8")

        # Mixed accounts are supported on Linux; Windows correctly refuses mixing.
        from types import SimpleNamespace
        with mock.patch("agy_task.account_pin.os", SimpleNamespace(name="posix", environ=os.environ)):
            ok, picked = check_account_preflight(runs_dir=self.runs_dir)
        self.assertTrue(ok)
        # acct1 has 3 running runs, so acct2 must be picked (quota 80, 0 running)
        self.assertEqual(picked, "acct2@example.com")

    def test_spawn_refuses_when_all_accounts_reach_limit(self):
        self._use_temp_home(accounts={"premium_accounts": []})
        # 2 accounts, each at max_per_account (6) running runs (12 total, under 16, but accounts full)
        accounts = [{"number": 1, "email": "acct1@example.com", "managed": True, "quota": 100}, {"number": 2, "email": "acct2@example.com", "managed": True, "quota": 80}]
        for i in range(6):
            self._create_run(f"run-a{i}", agent="agy", account="acct1@example.com")
            self._create_run(f"run-b{i}", agent="agy", account="acct2@example.com")

        aswap_state_file = self.temp_dir / "aswap_state.json"
        aswap_log_file = self.temp_dir / "aswap_log.json"
        fake_aswap = create_fake_aswap(self.temp_dir / "fake_aswap.py", aswap_state_file, aswap_log_file)
        os.environ["AGY_TASK_ASWAP"] = str(fake_aswap)
        aswap_state_file.write_text(json.dumps({
            "managed": True,
            "email": "acct1@example.com",
            "accounts": with_model_pins(accounts),
            "running_instances": [],
        }), encoding="utf-8")

        parser = cli.build_parser()
        args = parser.parse_args([
            "spawn", "--id", "agy-new", "--brief", str(self.brief_file),
            "--cwd", str(self.workspace), "--why", "testing accounts full",
            "--runs-dir", str(self.runs_dir), "--agent", "agy", "--model", "model-free-cheap", "--group", "smoke", "--foreground",
        ])
        # Exercise the per-account cap without the Windows mixed-account refusal masking it.
        from types import SimpleNamespace
        with mock.patch("agy_task.account_pin.os", SimpleNamespace(name="posix", environ=os.environ)), \
                mock.patch("sys.stderr.write") as mock_err:
            with self.assertRaises(SystemExit) as ctx:
                spawn.cmd_spawn(args)
            self.assertEqual(ctx.exception.code, 2)
            err_text = "".join(call.args[0] for call in mock_err.call_args_list)
            self.assertTrue("per-account limit" in err_text.lower() or "limit" in err_text.lower(), err_text)
            self.assertIn("6", err_text)

    def test_f1_resumed_run_counted_in_concurrency(self):
        """F1: Resumed run (has top-level result.json from turn 1, but turn 2 is running) is counted."""
        r_dir = self.runs_dir / "resumed-run"
        r_dir.mkdir(parents=True, exist_ok=True)
        (r_dir / "result.json").write_text(json.dumps({"status": "SUCCESS"}), encoding="utf-8")
        turns_dir = r_dir / "turns"
        turn1 = turns_dir / "001"
        turn1.mkdir(parents=True, exist_ok=True)
        (turn1 / "result.json").write_text(json.dumps({"status": "SUCCESS"}), encoding="utf-8")

        turn2 = turns_dir / "002"
        turn2.mkdir(parents=True, exist_ok=True)
        run_data = {
            "run_id": "resumed-run",
            "agent": "codex",
            "backend": "codex",
            "turn_count": 2,
            "latest_status": "RUNNING",
        }
        (r_dir / "run.json").write_text(json.dumps(run_data), encoding="utf-8")

        from agy_task.concurrency import count_running_runs_by_agent
        self.assertEqual(count_running_runs_by_agent("codex", self.runs_dir), 1)

    @mock.patch("agy_task.concurrency.get_agent_limits", new=lambda *a, **kw: {"max_parallel": 2})
    def test_f2_codex_pi_concurrent_spawn_serialized_by_lock(self):
        """F2: Codex/pi spawn serializes check and creation with lock to prevent race beyond limit."""
        import threading
        import time

        self._create_run("codex-1", agent="codex")

        gate_file = self.temp_dir / "codex_gate.txt"
        gate_file.write_text("wait", encoding="utf-8")

        fake_codex = self.temp_dir / "fake_codex.py"
        fake_codex.write_text(f"""#!/usr/bin/env python3
import sys, time
from pathlib import Path
if "--version" in sys.argv:
    print("0.160.0")
    sys.exit(0)
if sys.argv[-1:] == ["-"]:
    sys.stdin.buffer.read()
for i, arg in enumerate(sys.argv):
    if arg == "-o" and i + 1 < len(sys.argv):
        with open(sys.argv[i+1], "w", encoding="utf-8") as f:
            f.write("OK")
gate = Path(r"{gate_file.resolve()}")
start = time.time()
while gate.exists() and (time.time() - start < 10.0):
    time.sleep(0.02)
sys.exit(0)
""", encoding="utf-8")
        os.environ["CODEX_BIN"] = f"{sys.executable} {fake_codex}"

        parser = cli.build_parser()
        args2 = parser.parse_args([
            "spawn", "--id", "codex-2", "--brief", str(self.brief_file),
            "--cwd", str(self.workspace), "--why", "second codex",
            "--runs-dir", str(self.runs_dir), "--agent", "codex", "--group", "smoke", "--foreground",
        ])

        results = {}

        def run_spawn2():
            try:
                spawn.cmd_spawn(args2)
                results["spawn2"] = 0
            except SystemExit as e:
                results["spawn2"] = e.code

        t2 = threading.Thread(target=run_spawn2)
        t2.start()

        # Wait until codex-2 has started its turn and is running
        for _ in range(50):
            time.sleep(0.05)
            r2_pid = self.runs_dir / "codex-2" / "turns" / "001" / "pid"
            if r2_pid.is_file():
                break

        # Now codex-1 and codex-2 are both running (limit 2 reached).
        # Spawning codex-3 MUST be rejected with exit code 2!
        args3 = parser.parse_args([
            "spawn", "--id", "codex-3", "--brief", str(self.brief_file),
            "--cwd", str(self.workspace), "--why", "third codex over limit",
            "--runs-dir", str(self.runs_dir), "--agent", "codex", "--group", "smoke", "--foreground",
        ])
        with mock.patch("sys.stderr.write") as mock_err:
            with self.assertRaises(SystemExit) as ctx3:
                spawn.cmd_spawn(args3)
            self.assertEqual(ctx3.exception.code, 2)
            err_text = "".join(call.args[0] for call in mock_err.call_args_list)
            self.assertIn("maximum parallel limit", err_text.lower())

        # Release gate for codex-2
        gate_file.unlink(missing_ok=True)
        t2.join(timeout=10.0)
        self.assertEqual(results.get("spawn2"), 0)

    def test_f3_sixteenth_agy_run_does_not_count_itself(self):
        """F3: When 15 agy runs are running, spawning the 16th run does not count itself in check_account_preflight."""
        self._use_temp_home(accounts={"premium_accounts": []})
        accounts = [{"number": i, "email": f"a{i}@example.com", "managed": True, "quota": 100 - i * 10} for i in range(1, 7)]
        for i in range(3):
            for a in ("a1", "a2", "a3"):
                self._create_run(f"{a}-{i}", agent="agy", account=f"{a}@example.com")
        for i in range(2):
            for a in ("a4", "a5", "a6"):
                self._create_run(f"{a}-{i}", agent="agy", account=f"{a}@example.com")

        aswap_state_file = self.temp_dir / "aswap_state.json"
        aswap_log_file = self.temp_dir / "aswap_log.json"
        fake_aswap = create_fake_aswap(self.temp_dir / "fake_aswap.py", aswap_state_file, aswap_log_file)
        os.environ["AGY_TASK_ASWAP"] = str(fake_aswap)
        aswap_state_file.write_text(json.dumps({
            "managed": True,
            "email": "a6@example.com",
            "accounts": with_model_pins(accounts),
            "running_instances": [],
        }), encoding="utf-8")

        parser = cli.build_parser()
        args = parser.parse_args([
            "spawn", "--id", "agy-16", "--brief", str(self.brief_file),
            "--cwd", str(self.workspace), "--why", "16th run spawn",
            "--runs-dir", str(self.runs_dir), "--agent", "agy", "--model", "model-free-cheap", "--group", "smoke", "--foreground",
        ])
        with self.assertRaises(SystemExit) as ctx:
            spawn.cmd_spawn(args)
        self.assertEqual(ctx.exception.code, 2 if os.name == "nt" else 0)

    def test_f4_failed_before_start_folder_not_counted_forever(self):
        """F4: Run folder left by spawn that failed before start is not counted as running."""
        r_dir = self.runs_dir / "failed-spawn"
        r_dir.mkdir(parents=True, exist_ok=True)
        init_data = {
            "agent": "agy",
            "backend": "agy",
            "model": "gemini-3.8-flash-high",
            "effort": "high",
        }
        (r_dir / "run.json").write_text(json.dumps(init_data), encoding="utf-8")

        from agy_task.concurrency import count_running_runs_by_agent
        self.assertEqual(count_running_runs_by_agent("agy", self.runs_dir), 0)

    def test_a2_running_run_without_pid_and_old_mtime_not_counted_fresh_counted(self):
        """A2: RUNNING run without pid: old mtime is marked interrupted / not counted; fresh is counted."""
        import time
        from agy_task.concurrency import count_running_runs_by_agent

        old_dir = self.runs_dir / "old-run"
        old_dir.mkdir(parents=True, exist_ok=True)
        old_json = old_dir / "run.json"
        old_json.write_text(json.dumps({
            "run_id": "old-run",
            "agent": "agy",
            "backend": "agy",
            "latest_status": "RUNNING",
        }), encoding="utf-8")
        old_time = time.time() - 300.0
        os.utime(old_json, (old_time, old_time))

        fresh_dir = self.runs_dir / "fresh-run"
        fresh_dir.mkdir(parents=True, exist_ok=True)
        fresh_json = fresh_dir / "run.json"
        fresh_json.write_text(json.dumps({
            "run_id": "fresh-run",
            "agent": "agy",
            "backend": "agy",
            "latest_status": "RUNNING",
        }), encoding="utf-8")

        os.environ["AGY_TASK_STALE_STREAM_SEC"] = "60.0"

        # Concurrency should count ONLY fresh-run (1), not old-run (0)
        self.assertEqual(count_running_runs_by_agent("agy", self.runs_dir), 1)

        old_data = json.loads(old_json.read_text(encoding="utf-8"))
        self.assertEqual(old_data.get("latest_status"), "INTERRUPTED")


class CodexProfileSelectionTest(unittest.TestCase):
    """Real profile selection through get_agent_limits and check_spawn_concurrency."""

    def setUp(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.root = Path(holder.name)
        self.runs = self.root / "runs"
        self.runs.mkdir()
        self.home = self.root / "home"
        self.home.mkdir()
        self.codex_home = self.root / "codex"
        self.codex_home.mkdir()

    def local(self, profiles):
        config_dir = self.home / ".config" / "compass"
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / "local.json").write_text(json.dumps({
            "schema_version": 1,
            "agents": {"codex": {"profiles": profiles, "max_per_profile": 1}},
        }), encoding="utf-8")

    def legacy(self, profiles):
        (self.codex_home / "failover.toml").write_text(
            f"fallback_profiles = {json.dumps(profiles)}\n", encoding="utf-8")

    def running(self, run_id, profile):
        run_dir = self.runs / run_id
        run_dir.mkdir()
        (run_dir / "run.json").write_text(json.dumps({
            "run_id": run_id, "agent": "codex", "backend": "codex",
            "latest_status": "RUNNING", "profile": profile,
        }), encoding="utf-8")

    def check(self, **env):
        base = {"HOME": str(self.home), "CODEX_HOME": str(self.codex_home),
                "CODING_COMPASS_TEST": "1", "CODEX_FAILOVER": "0"}
        base.update(env)
        with mock.patch.dict(os.environ, base, clear=False):
            if "CODEX_FAILOVER_FALLBACK_PROFILES" not in env:
                os.environ.pop("CODEX_FAILOVER_FALLBACK_PROFILES", None)
            return concurrency.check_spawn_concurrency("codex", runs_dir=self.runs)

    def test_local_profiles_select_without_mocking_limits(self):
        self.local(["local-a", "local-b"])
        self.running("codex-1", "local-a")
        self.assertEqual(self.check(), (True, "local-b"))

    def test_all_local_profiles_full_refuses(self):
        self.local(["local-a"])
        self.running("codex-1", "local-a")
        ok, message = self.check()
        self.assertFalse(ok)
        self.assertIn("per-profile limit", message)

    def test_explicit_empty_local_profiles_do_not_select_legacy(self):
        self.local([])
        self.legacy(["legacy-a"])
        self.assertEqual(self.check(), (True, ""))

    def test_environment_nonempty_override_reaches_the_real_selector(self):
        self.local(["local-a"])
        self.assertEqual(self.check(CODEX_FAILOVER_FALLBACK_PROFILES="env-a,env-b"),
                         (True, "env-a"))

    def test_legacy_file_selects_when_local_list_is_absent(self):
        self.legacy(["legacy-a", "legacy-b"])
        self.assertEqual(self.check(), (True, "legacy-a"))


if __name__ == "__main__":
    unittest.main()
