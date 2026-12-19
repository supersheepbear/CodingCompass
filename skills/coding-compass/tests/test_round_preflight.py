"""Tests for agy-task preflight --round (tool upgrades, smoke tests, rollback, account pick)."""
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
TESTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from agy_task import cli
from helpers import create_fake_aswap, enable_aswap_config, with_model_pins, slow, use_temp_home
from model_config_fixtures import build_model_config


@slow
class TestRoundPreflight(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ, {'CODEX_FAILOVER': '0'})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_round_pref_"))
        self.runs_dir = self.temp_dir / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.log_file = self.temp_dir / "tools_log.json"
        self.log_file.write_text("[]", encoding="utf-8")
        self.orig_env = os.environ.copy()
        use_temp_home(self)

        # Create fake tool scripts that log their invocations
        self.fake_tool_py = self.temp_dir / "fake_tool.py"
        self.fake_tool_py.write_text(f"""#!/usr/bin/env python3
import json, os, sys
from pathlib import Path

log_file = Path(r"{self.log_file}")
name = Path(sys.argv[0]).stem
args = sys.argv[1:]
entry = {{"tool": name, "args": args}}

try:
    data = json.loads(log_file.read_text(encoding="utf-8")) if log_file.exists() else []
except Exception:
    data = []
data.append(entry)
log_file.write_text(json.dumps(data), encoding="utf-8")

if "--version" in args:
    if name == "fake_codex":
        print("codex-cli 0.160.0")
    elif name == "fake_pi":
        print("1.2.0")
    else:
        print("1.4.0")
    sys.exit(0)

if "-h" in args or "--help" in args:
    print("usage: " + name)
    sys.exit(0)

# Check fail flags
if os.environ.get("FAIL_UPGRADE_" + name.upper()) == "1":
    if "update" in args or "i" in args:
        sys.stderr.write(name + " upgrade failure\\n")
        sys.exit(1)

if os.environ.get("FAIL_SMOKE_" + name.upper()) == "1":
    if "-p" in args or "exec" in args:
        sys.stderr.write(name + " smoke failure\\n")
        sys.exit(1)

sys.exit(0)
""", encoding="utf-8")

        self.fake_agy = self.temp_dir / "fake_agy.py"
        self.fake_pi = self.temp_dir / "fake_pi.py"
        self.fake_codex = self.temp_dir / "fake_codex.py"
        self.fake_npm = self.temp_dir / "fake_npm.py"

        shutil.copy(self.fake_tool_py, self.fake_agy)
        shutil.copy(self.fake_tool_py, self.fake_pi)
        shutil.copy(self.fake_tool_py, self.fake_codex)
        shutil.copy(self.fake_tool_py, self.fake_npm)

        os.environ["AGY_BIN"] = str(self.fake_agy)
        os.environ["PI_BIN"] = str(self.fake_pi)
        os.environ["CODEX_BIN"] = str(self.fake_codex)
        os.environ["NPM_BIN"] = str(self.fake_npm)

        self.aswap_state_file = self.temp_dir / "aswap_state.json"
        self.aswap_log_file = self.temp_dir / "aswap_log.json"
        self.fake_aswap = create_fake_aswap(self.temp_dir / "fake_aswap.py", self.aswap_state_file, self.aswap_log_file)
        os.environ["AGY_TASK_ASWAP"] = str(self.fake_aswap)
        os.environ["AGY_TASK_AGENTS_CONFIG"] = str(enable_aswap_config(self.temp_dir))
        self.aswap_state_file.write_text(json.dumps({
            "managed": True,
            "email": "primary@example.com",
            "accounts": with_model_pins([
                {"number": 1, "email": "primary@example.com", "managed": True, "quota": 90},
                {"number": 2, "email": "backup@example.com", "managed": True, "quota": 70},
            ]),
            "running_instances": [],
        }), encoding="utf-8")

        self.notify_log_file = self.temp_dir / "notify_log.json"
        self.notify_log_file.write_text("[]", encoding="utf-8")
        os.environ["AGY_TASK_NOTIFY_LOG"] = str(self.notify_log_file)

        os.environ["AGY_TASK_ACCOUNT_SETTLE"] = "0.05"
        os.environ["CODING_COMPASS_TEST"] = "1"
        os.environ["CODING_COMPASS_FAST"] = "1"

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.orig_env)
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def _get_logged_calls(self):
        if not self.log_file.exists():
            return []
        try:
            return json.loads(self.log_file.read_text(encoding="utf-8"))
        except Exception:
            return []

    def _get_logged_notifications(self):
        if not self.notify_log_file.exists():
            return []
        try:
            return json.loads(self.notify_log_file.read_text(encoding="utf-8"))
        except Exception:
            return []

    def test_round_preflight_upgrade_ok(self):
        """All upgrades succeed, all smokes pass, accounts refreshed and picked."""
        parser = cli.build_parser()
        args = parser.parse_args(["preflight", "--round", "--runs-dir", str(self.runs_dir)])

        with self.assertRaises(SystemExit) as ctx:
            cli.cmd_preflight(args)
        self.assertEqual(ctx.exception.code, 0)
        self.assertEqual(len(self._get_logged_notifications()), 0)

        calls = self._get_logged_calls()
        # Verify upgrades called
        upgrade_cmds = [(c["tool"], c["args"]) for c in calls if "update" in c["args"] or "i" in c["args"]]
        self.assertTrue(any(c[0] == "fake_agy" and "update" in c[1] for c in upgrade_cmds))
        self.assertTrue(any(c[0] == "fake_pi" and "update" in c[1] and "self" in c[1] for c in upgrade_cmds))
        self.assertTrue(any(c[0] == "fake_npm" and "@openai/codex@latest" in c[1] for c in upgrade_cmds))

        # Verify smokes called
        smoke_cmds = [(c["tool"], c["args"]) for c in calls if any("SMOKE-OK" in a for a in c["args"])]
        self.assertTrue(any(c[0] == "fake_agy" for c in smoke_cmds))
        self.assertTrue(any(c[0] == "fake_pi" for c in smoke_cmds))
        self.assertTrue(any(c[0] == "fake_codex" for c in smoke_cmds))

        # Verify aswap refresh called
        aswap_logs = json.loads(self.aswap_log_file.read_text(encoding="utf-8")) if self.aswap_log_file.exists() else []
        self.assertTrue(any("refresh" in cmd for cmd in aswap_logs), f"aswap logs: {aswap_logs}")

    def test_round_preflight_codex_smoke_fails_triggers_rollback_and_notify(self):
        """When codex smoke fails, rollback to recorded version (@openai/codex@0.160.0) and notify."""
        os.environ["FAIL_SMOKE_FAKE_CODEX"] = "1"

        parser = cli.build_parser()
        args = parser.parse_args(["preflight", "--round", "--runs-dir", str(self.runs_dir)])

        with self.assertRaises(SystemExit) as ctx:
            cli.cmd_preflight(args)
        self.assertNotEqual(ctx.exception.code, 0)
        notifs = self._get_logged_notifications()
        self.assertTrue(len(notifs) >= 1)
        self.assertEqual(notifs[0]["tool"], "codex")
        self.assertIn("0.160.0", notifs[0]["message"])

        # Verify rollback command: npm i -g @openai/codex@0.160.0
        calls = self._get_logged_calls()
        rollback_calls = [c for c in calls if c["tool"] == "fake_npm" and "@openai/codex@0.160.0" in c["args"]]
        self.assertTrue(len(rollback_calls) >= 1, f"Expected rollback call, got: {calls}")

    def test_a7_failed_agy_smoke_restores_backup_binary(self):
        """A7: When agy smoke fails, backup binary is restored."""
        os.environ["FAIL_SMOKE_FAKE_AGY"] = "1"
        orig_content = self.fake_agy.read_text(encoding="utf-8")

        parser = cli.build_parser()
        args = parser.parse_args(["preflight", "--round", "--runs-dir", str(self.runs_dir)])

        with self.assertRaises(SystemExit) as ctx:
            cli.cmd_preflight(args)
        self.assertNotEqual(ctx.exception.code, 0)
        notifs = self._get_logged_notifications()
        self.assertTrue(len(notifs) >= 1)
        self.assertEqual(notifs[0]["tool"], "agy")
        self.assertIn("还原", notifs[0]["message"])

        # Verify fake_agy binary was restored and backup removed
        self.assertEqual(self.fake_agy.read_text(encoding="utf-8"), orig_content)
        backup_file = self.fake_agy.with_name(self.fake_agy.name + ".bak")
        self.assertFalse(backup_file.exists())

    def test_a7_failed_pi_smoke_triggers_npm_pin_rollback(self):
        """A7: When pi smoke fails, npm install with pinned version is issued."""
        os.environ["FAIL_SMOKE_FAKE_PI"] = "1"

        parser = cli.build_parser()
        args = parser.parse_args(["preflight", "--round", "--runs-dir", str(self.runs_dir)])

        with self.assertRaises(SystemExit) as ctx:
            cli.cmd_preflight(args)
        self.assertNotEqual(ctx.exception.code, 0)
        notifs = self._get_logged_notifications()
        self.assertTrue(len(notifs) >= 1)
        self.assertEqual(notifs[0]["tool"], "pi")
        self.assertIn("@earendil-works/pi-coding-agent@1.2.0", notifs[0]["message"])

        # Verify npm rollback command: npm i -g @earendil-works/pi-coding-agent@1.2.0
        calls = self._get_logged_calls()
        rollback_calls = [c for c in calls if c["tool"] == "fake_npm" and "@earendil-works/pi-coding-agent@1.2.0" in c["args"]]
        self.assertTrue(len(rollback_calls) >= 1, f"Expected npm pin call for pi, got: {calls}")

    def test_linux_agy_smoke_uses_task_group_capture_only_on_linux(self):
        from types import SimpleNamespace
        from agy_task import round_preflight
        args = cli.build_parser().parse_args(["preflight", "--round", "--runs-dir", str(self.runs_dir)])
        for platform in ("linux", "win32"):
            with self.subTest(platform=platform), mock.patch.object(round_preflight.sys, "platform", platform), \
                    mock.patch.object(round_preflight, "capture_task", return_value=SimpleNamespace(returncode=0)) as capture:
                with self.assertRaises(SystemExit) as result:
                    cli.cmd_preflight(args)
                self.assertEqual(result.exception.code, 0)
                self.assertEqual(capture.call_count, int(platform == "linux"))
                if capture.called:
                    self.assertEqual(capture.call_args.kwargs["timeout"], 60.0)

    def test_f6_upgrade_or_refresh_failure_sets_nonzero_exit_code(self):
        """F6: Upgrade failures or aswap refresh/pick failures must set nonzero exit code."""
        # 1. Test upgrade failure: agy update fails, smoke passes
        os.environ["FAIL_UPGRADE_FAKE_AGY"] = "1"
        parser = cli.build_parser()
        args = parser.parse_args(["preflight", "--round", "--runs-dir", str(self.runs_dir)])

        with self.assertRaises(SystemExit) as ctx:
            cli.cmd_preflight(args)
        self.assertNotEqual(ctx.exception.code, 0, "Expected nonzero exit code when agy update fails")

        # 2. Test aswap refresh / account failure: switch fails and accounts unavailable
        os.environ.pop("FAIL_UPGRADE_FAKE_AGY", None)
        aswap_state = json.loads(self.aswap_state_file.read_text(encoding="utf-8"))
        aswap_state["accounts"] = []  # No managed accounts available
        aswap_state["managed"] = False
        aswap_state["switch_fail"] = True  # switch fails
        self.aswap_state_file.write_text(json.dumps(aswap_state), encoding="utf-8")

        with self.assertRaises(SystemExit) as ctx2:
            cli.cmd_preflight(args)
        self.assertNotEqual(ctx2.exception.code, 0, "Expected nonzero exit code when account preflight fails")


class SmokeTargetConfigTest(unittest.TestCase):
    def _config(self):
        cfg = build_model_config()
        agy_model = dict(cfg["agents"]["agy"]["models"]["model-c"])
        agy_model["task_roles"] = ["smoke", "investigation", "repair_diagnose"]
        cfg["agents"]["agy"]["models"]["model-b"] = agy_model
        cfg["agents"]["codex"]["models"]["model-b"]["task_roles"].append("smoke")
        cfg["smoke_targets"] = {"agy": "agy/model-b", "codex": "codex/model-b", "pi": "pi/model-smoke"}
        return cfg

    def test_smoke_commands_use_configured_targets(self):
        from agy_task import round_preflight
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "agents.json"
            path.write_text(json.dumps(self._config()), encoding="utf-8")
            home = Path(temp) / "home"
            local = home / ".config" / "compass" / "local.json"
            local.parent.mkdir(parents=True)
            local.write_text(json.dumps({"schema_version": 1, "agents": {
                "codex": {"models": {"model-b": {"effort": "low"}}},
                "agy": {"models": {"model-b": {"effort": "low"}}},
                "pi": {"models": {"model-smoke": {"effort": "max"}}},
            }}), encoding="utf-8")
            with mock.patch.dict(os.environ, {"AGY_TASK_AGENTS_CONFIG": str(path), "HOME": str(home)}):
                models = round_preflight.resolve_smoke_targets()
                checks = round_preflight.build_smoke_checks(
                    ["agy"], ["codex"], ["pi"], models)
        self.assertEqual({tool: value["model"] for tool, value in models.items()},
                         {"agy": "model-b", "codex": "model-b", "pi": "model-smoke"})
        self.assertIn('model_reasoning_effort="low"', dict(checks)["codex"])
        self.assertEqual(dict(checks)["agy"][-2:], ["--effort", "low"])
        self.assertEqual(dict(checks)["pi"][-2:], ["--thinking", "max"])
        by_tool = {tool: argv for tool, argv in checks}
        self.assertEqual(by_tool["agy"][by_tool["agy"].index("--model") + 1], "model-b")
        self.assertEqual(by_tool["codex"][by_tool["codex"].index("-m") + 1], "model-b")
        self.assertEqual(by_tool["pi"][by_tool["pi"].index("--model") + 1], "model-smoke")

    def test_missing_smoke_targets_refuses_before_tool_calls(self):
        from agy_task import round_preflight
        cfg = self._config()
        del cfg["smoke_targets"]
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "agents.json"
            path.write_text(json.dumps(cfg), encoding="utf-8")
            with mock.patch.dict(os.environ, {"AGY_TASK_AGENTS_CONFIG": str(path)}), \
                    mock.patch.object(round_preflight, "get_tool_cmd") as tools, \
                    mock.patch.object(round_preflight, "get_tool_version") as versions:
                rc = round_preflight.run_round_preflight(SimpleNamespace(runs_dir=Path(temp) / "runs"))
        self.assertEqual(rc, 1)
        tools.assert_not_called()
        versions.assert_not_called()


if __name__ == "__main__":
    unittest.main()
