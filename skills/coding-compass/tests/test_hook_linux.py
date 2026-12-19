"""Linux hook install and frozen-data paths shared by both platforms."""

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

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
HOOKS_DIR = Path(__file__).resolve().parent.parent / "user_hooks"
for folder in (SCRIPTS_DIR, HOOKS_DIR):
    if str(folder) not in sys.path:
        sys.path.insert(0, str(folder))

import guard  # noqa: E402
import install  # noqa: E402


class TestHookInstallPaths(unittest.TestCase):
    """Interpreter choice and the shared module copied next to the hooks."""

    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_hook_paths_"))
        self.home = self.temp_dir / "home"

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_hook_entry_uses_platform_interpreter(self):
        script = Path("/srv/user/u/.claude/hooks/guard.py")
        with mock.patch.object(install.platform_ops.sys, "platform", "linux"):
            entry = install.hook_entry(script, "*")
        self.assertEqual(entry["hooks"][0]["command"], 'python3 "/srv/user/u/.claude/hooks/guard.py"')
        with mock.patch.object(install.platform_ops.sys, "platform", "win32"):
            windows = install.hook_entry(Path("C:/Users/u/.claude/hooks/guard.py"), "*")
        self.assertEqual(windows["hooks"][0]["command"], 'python "C:/Users/u/.claude/hooks/guard.py"')

    def test_linux_install_writes_python3_and_is_idempotent(self):
        with mock.patch.object(install.platform_ops.sys, "platform", "linux"):
            self.assertTrue(install.install(self.home))
            self.assertEqual(install.install(self.home), [])
        hooks = self.home / ".claude" / "hooks"
        settings = json.loads((self.home / ".claude" / "settings.json").read_text(encoding="utf-8"))
        self.assertEqual(
            settings["hooks"]["PreToolUse"][0]["hooks"][0]["command"],
            f'python3 "{hooks.as_posix()}/guard.py"',
        )
        self.assertEqual(
            settings["hooks"]["SessionStart"][0]["matcher"],
            "startup|resume|compact|clear",
        )
        self.assertEqual(
            settings["hooks"]["SessionStart"][0]["hooks"][0]["command"],
            f'python3 "{hooks.as_posix()}/reread.py"',
        )
        self.assertEqual(settings["hooks"]["PostToolUse"][0]["matcher"], "*")

    def test_linux_reinstall_migrates_legacy_session_start_and_merges_matcher(self):
        base = (self.home / ".claude" / "hooks").as_posix()
        legacy = {"type": "command", "command": f'python "{base}/reread.py"', "timeout": 10}
        settings_path = self.home / ".claude" / "settings.json"
        settings_path.parent.mkdir(parents=True)
        settings_path.write_text(
            json.dumps({"hooks": {"SessionStart": [{"matcher": "compact", "hooks": [legacy]}]}}),
            encoding="utf-8",
        )
        with mock.patch.object(install.platform_ops.sys, "platform", "linux"):
            install.install(self.home)
            self.assertEqual(install.install(self.home), [])
        entries = json.loads(settings_path.read_text(encoding="utf-8"))["hooks"]["SessionStart"]
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["hooks"][0]["command"], f'python3 "{base}/reread.py"')
        for source in ("startup", "resume", "compact", "clear"):
            self.assertIn(source, entries[0]["matcher"].split("|"))

    def test_linux_reinstall_migrates_legacy_python_command(self):
        base = (self.home / ".claude" / "hooks").as_posix()
        legacy = {"type": "command", "command": f'python "{base}/guard.py"', "timeout": 20}
        settings_path = self.home / ".claude" / "settings.json"
        settings_path.parent.mkdir(parents=True)
        settings_path.write_text(
            json.dumps({"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [legacy]}]}}),
            encoding="utf-8",
        )
        with mock.patch.object(install.platform_ops.sys, "platform", "linux"):
            install.install(self.home)
        hooks = json.loads(settings_path.read_text(encoding="utf-8"))["hooks"]
        self.assertEqual(hooks["PreToolUse"][0]["hooks"][0]["command"], f'python3 "{base}/guard.py"')
        with mock.patch.object(install.platform_ops.sys, "platform", "linux"):
            self.assertEqual(install.install(self.home), [])

    def test_linux_reinstall_leaves_edited_and_foreign_commands(self):
        base = (self.home / ".claude" / "hooks").as_posix()
        edited = {"type": "command", "command": f'python -u "{base}/guard.py"', "timeout": 20}
        foreign = {"type": "command", "command": f'other-tool "{base}/guard.py"', "timeout": 20}
        settings_path = self.home / ".claude" / "settings.json"
        settings_path.parent.mkdir(parents=True)
        settings_path.write_text(
            json.dumps({"hooks": {"PreToolUse": [
                {"matcher": "Bash", "hooks": [edited]},
                {"matcher": "Read", "hooks": [foreign]},
            ]}}),
            encoding="utf-8",
        )
        with mock.patch.object(install.platform_ops.sys, "platform", "linux"):
            install.install(self.home)
        hooks = json.loads(settings_path.read_text(encoding="utf-8"))["hooks"]
        self.assertEqual(hooks["PreToolUse"], [
            {"matcher": "Bash", "hooks": [edited]},
            {"matcher": "Read", "hooks": [foreign]},
        ])

    def test_installer_copies_platform_ops_next_to_hooks(self):
        install.install(self.home)
        installed = self.home / ".claude" / "hooks" / "platform_ops.py"
        source = HOOKS_DIR.parent / "scripts" / "platform_ops.py"
        self.assertEqual(installed.read_bytes(), source.read_bytes())

    def test_installer_places_waiters_and_points_stop_at_them(self):
        install.install(self.home)
        bindir = self.home / ".local" / "bin"
        for name in install.SHELL_HOOKS:
            copied = bindir / name
            self.assertEqual(copied.read_bytes(), (HOOKS_DIR / name).read_bytes())
            self.assertTrue(os.access(copied, os.X_OK), name)
        settings = json.loads((self.home / ".claude" / "settings.json").read_text(encoding="utf-8"))
        commands = [h["command"] for e in settings["hooks"]["Stop"] for h in e["hooks"]]
        self.assertEqual(len(commands), 1)
        self.assertIn("compass-stop-guard", commands[0])
        self.assertTrue(install.names_script(commands[0], bindir / "compass-stop-guard", self.home))

    def test_reinstall_leaves_a_hand_written_stop_hook_alone(self):
        settings_path = self.home / ".claude" / "settings.json"
        settings_path.parent.mkdir(parents=True)
        settings_path.write_text(json.dumps({"hooks": {"Stop": [{"hooks": [
            {"type": "command", "command": "~/.local/bin/compass-stop-guard", "timeout": 30}
        ]}]}}), encoding="utf-8")
        install.install(self.home)
        hooks = json.loads(settings_path.read_text(encoding="utf-8"))["hooks"]["Stop"]
        self.assertEqual(hooks, [{"hooks": [
            {"type": "command", "command": "~/.local/bin/compass-stop-guard", "timeout": 30}
        ]}])

    def test_windows_install_skips_the_shell_waiters(self):
        settings_path = self.home / ".claude" / "settings.json"
        with mock.patch.object(install.platform_ops.sys, "platform", "win32"):
            install.install(self.home)
        self.assertFalse((self.home / ".local" / "bin" / install.STOP_GUARD).exists())
        settings = json.loads(settings_path.read_text(encoding="utf-8"))
        self.assertNotIn("Stop", settings.get("hooks", {}))

    def test_installed_guard_denies_linux_frozen_data(self):
        install.install(self.home, legacy_values={
            "schema_version": 1,
            "hooks": {"frozen_paths": ["/data/dataset", "/data/sample/v6", "/data/sample/v8"]},
        })
        event = {"tool_name": "Write", "tool_input": {"file_path": "/data/dataset/x.parquet"}}
        res = subprocess.run(
            [sys.executable, str(self.home / ".claude" / "hooks" / "guard.py")],
            input=json.dumps(event),
            capture_output=True,
            text=True,
            timeout=30,
            cwd=str(self.temp_dir),
            env={**os.environ, "HOME": str(self.home), "USERPROFILE": str(self.home),
                 "PYTHONPATH": ""},
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(
            json.loads(res.stdout)["hookSpecificOutput"]["permissionDecision"], "deny"
        )

    @unittest.skipIf(sys.platform == "win32", "POSIX FIFO required")
    def test_a7_skips_fifo_and_symlink_markers_without_blocking(self):
        state = self.home / ".claude" / "hooks" / "state"
        state.mkdir(parents=True)
        fifo = state / "s-fifo.reread"
        os.mkfifo(fifo)
        dangling = self.temp_dir / "should-not-exist"
        os.symlink(fifo, state / "s-sym-fifo.reread")
        os.symlink(dangling, state / "s-dangling.reread")
        env = {**os.environ, "HOME": str(self.home), "USERPROFILE": str(self.home), "COMPASS_REREAD_MINUTES": "1"}
        event = {"hook_event_name": "PreToolUse", "tool_name": "Bash",
                 "tool_input": {"command": "agy-task.py spawn"}}
        for sid in ("s-fifo", "s-sym-fifo", "s-dangling"):
            with self.subTest(sid=sid):
                t0 = time.monotonic()
                res = subprocess.run(
                    [sys.executable, str(HOOKS_DIR / "guard.py")],
                    input=json.dumps({**event, "session_id": sid}),
                    capture_output=True, text=True, env=env, timeout=1,
                )
                self.assertLess(time.monotonic() - t0, 1.0)
                self.assertEqual(res.returncode, 0, res.stderr)
                spec = json.loads(res.stdout)["hookSpecificOutput"]
                self.assertIn("Reminder (A7)", spec["additionalContext"])
                self.assertNotIn("permissionDecision", spec)
        self.assertFalse(dangling.exists())
        if os.geteuid() != 0:
            ro_home = self.temp_dir / "ro_home"
            ro_state = ro_home / ".claude" / "hooks" / "state"
            ro_state.mkdir(parents=True)
            ro_state.chmod(0o555)
            try:
                ro_env = {**os.environ, "HOME": str(ro_home), "USERPROFILE": str(ro_home)}
                for _ in range(2):
                    ro_res = subprocess.run(
                        [sys.executable, str(HOOKS_DIR / "guard.py")],
                        input=json.dumps({**event, "session_id": "s-ro"}),
                        capture_output=True, text=True, env=ro_env, timeout=5,
                    )
                    self.assertEqual(ro_res.returncode, 0, ro_res.stderr)
                    self.assertIn("Reminder (A7)", json.loads(ro_res.stdout)["hookSpecificOutput"]["additionalContext"])
            finally:
                ro_state.chmod(0o755)


class TestSessionScopedWaiters(unittest.TestCase):
    """Stop hook and watch-all only see the workers this session started."""

    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_scoped_wait_"))
        self.home = self.temp_dir / "home"
        self.runs = self.home / ".agent-runs"
        (self.home / ".claude" / "hooks").mkdir(parents=True)
        (self.home / ".local" / "bin").mkdir(parents=True)
        for name in install.SHELL_HOOKS:
            shutil.copy2(HOOKS_DIR / name, self.home / ".local" / "bin" / name)

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def make_run(self, run_id, session_id):
        """Write a RUNNING run.json owned by session_id."""
        folder = self.runs / run_id
        folder.mkdir(parents=True)
        (folder / "run.json").write_text(json.dumps({
            "run_id": run_id, "latest_status": "RUNNING", "parent_session_id": session_id,
        }), encoding="utf-8")

    def _hook_env(self, **extra):
        env = {k: v for k, v in os.environ.items() if k not in ("AGY_TASK_RUNS_DIR", "COMPASS_WATCH_RUNS_DIR")}
        env.update(HOME=str(self.home), PYTHONPATH=str(SCRIPTS_DIR), **extra)
        return env

    def stop(self, session_id, active=False, **extra):
        payload = {"session_id": session_id, "stop_hook_active": active}
        res = subprocess.run(
            ["bash", str(self.home / ".local" / "bin" / "compass-stop-guard")],
            input=json.dumps(payload), capture_output=True, text=True, timeout=30,
            env=self._hook_env(**extra),
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        return json.loads(res.stdout) if res.stdout.strip() else None

    def watch_all(self, session_id):
        """Return the worker ids watch-all would wait on, or its no-worker line."""
        script = self.home / ".local" / "bin" / "compass-watch-all"
        res = subprocess.run(
            ["bash", str(script), session_id], capture_output=True, text=True, timeout=30,
            env=self._hook_env(COMPASS_WATCH_ONCE="1"),
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        return res.stdout.splitlines()

    def write_ops_state(self, incidents):
        ops = self.temp_dir / "ops-state"
        ops.mkdir(exist_ok=True)
        (ops / "latest.json").write_text(
            json.dumps({"open_incidents": incidents}), encoding="utf-8"
        )
        return ops

    def run_watch_all(self, session_id, ops_dir=None, timeout=10, **extra):
        script = self.home / ".local" / "bin" / "compass-watch-all"
        env_extra = {"COMPASS_WATCH_POLL": "0.05", **extra}
        if ops_dir is not None:
            env_extra["COMPASS_OPS_STATE_DIR"] = str(ops_dir)
        return subprocess.run(
            ["bash", str(script), session_id], capture_output=True, text=True,
            timeout=timeout, env=self._hook_env(**env_extra),
        )

    def test_watch_all_alerts_on_new_ops_incident(self):
        self.make_run("mine", "this-session")
        summary = "prefetch failed " + "x" * 200
        ops = self.write_ops_state([{
            "key": "ops-key-1", "tier": "immediate", "summary": summary,
        }])
        res = self.run_watch_all("this-session", ops, COMPASS_WATCH_TIMEOUT="5")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn(
            f"[ops-alert] ops-key-1 immediate {summary[:150]}",
            res.stdout.splitlines(),
        )
        seen = json.loads(
            (self.home / ".local" / "state" / "compass" /
             "ops-alerts-seen-this-session.json").read_text(encoding="utf-8")
        )
        self.assertIn("ops-key-1", seen)

    def test_watch_all_does_not_repeat_seen_ops_incident(self):
        self.make_run("mine", "this-session")
        ops = self.write_ops_state([{
            "key": "ops-key-1", "tier": "immediate", "summary": "prefetch failed",
        }])
        first = self.run_watch_all("this-session", ops, COMPASS_WATCH_TIMEOUT="5")
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertIn("[ops-alert] ops-key-1 immediate prefetch failed", first.stdout)
        second = self.run_watch_all("this-session", ops, COMPASS_WATCH_TIMEOUT="0.5")
        self.assertEqual(second.returncode, 2, second.stderr)
        self.assertNotIn("[ops-alert]", second.stdout)
        self.assertIn("wait-exit=2", second.stdout)

    def test_watch_all_alerts_again_on_tier_escalation_not_downgrade(self):
        self.make_run("mine", "this-session")
        ops = self.write_ops_state([{
            "key": "ops-key-1", "tier": "daily", "summary": "daily alert",
        }])
        first = self.run_watch_all("this-session", ops, COMPASS_WATCH_TIMEOUT="5")
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertIn("[ops-alert] ops-key-1 daily daily alert", first.stdout)

        self.write_ops_state([{
            "key": "ops-key-1", "tier": "immediate", "summary": "escalated alert",
        }])
        upgraded = self.run_watch_all("this-session", ops, COMPASS_WATCH_TIMEOUT="5")
        self.assertEqual(upgraded.returncode, 0, upgraded.stderr)
        self.assertIn("[ops-alert] ops-key-1 immediate escalated alert", upgraded.stdout)

        self.write_ops_state([{
            "key": "ops-key-1", "tier": "daily", "summary": "downgraded alert",
        }])
        downgraded = self.run_watch_all("this-session", ops, COMPASS_WATCH_TIMEOUT="0.5")
        self.assertEqual(downgraded.returncode, 2, downgraded.stderr)
        self.assertNotIn("[ops-alert]", downgraded.stdout)

    def test_watch_all_reports_unread_receipt_before_ops_alert_in_same_round(self):
        self.make_run("mine", "this-session")
        ops = self.temp_dir / "ops-order"
        ops.mkdir()
        script = self.home / ".local" / "bin" / "compass-watch-all"
        proc = subprocess.Popen(
            ["bash", str(script), "this-session"], stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True,
            env=self._hook_env(
                COMPASS_WATCH_POLL="0.5", COMPASS_WATCH_TIMEOUT="5",
                COMPASS_OPS_STATE_DIR=str(ops),
            ),
        )
        try:
            first_line = proc.stdout.readline()
            self.assertIn("watching: mine", first_line)
            (self.runs / "mine" / "result.json").write_text(
                json.dumps({"status": "SUCCESS"}), encoding="utf-8"
            )
            (ops / "latest.json").write_text(json.dumps({"open_incidents": [{
                "key": "ops-key-1", "tier": "immediate", "summary": "same round",
            }]}), encoding="utf-8")
            rest, err = proc.communicate(timeout=10)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate()
        out = first_line + rest
        self.assertEqual(proc.returncode, 0, err)
        self.assertIn("[mine] SUCCESS", out)
        self.assertIn("[ops-alert] ops-key-1 immediate same round", out)
        self.assertLess(out.index("[mine]"), out.index("[ops-alert]"))

    def test_corrupt_ops_state_does_not_stop_worker_watch(self):
        self.make_run("mine", "this-session")
        ops = self.temp_dir / "ops-bad"
        ops.mkdir()
        (ops / "latest.json").write_text("{not json", encoding="utf-8")
        res = self.run_watch_all("this-session", ops, COMPASS_WATCH_ONCE="1")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(res.stdout.splitlines(), ["watching: mine"])

    def test_other_sessions_worker_does_not_block_this_one(self):
        self.make_run("mine", "this-session")
        self.make_run("theirs", "other-session")
        blocked = self.stop("this-session")
        self.assertEqual(blocked["decision"], "block")
        self.assertIn("mine", blocked["reason"])
        self.assertNotIn("theirs", blocked["reason"])

    def test_no_runs_for_this_session_lets_the_turn_end(self):
        self.make_run("theirs", "other-session")
        self.assertIsNone(self.stop("this-session"))

    def _fake_pgrep(self, line):
        bindir = self.temp_dir / "fake-bin"
        bindir.mkdir(exist_ok=True)
        script = bindir / "pgrep"
        script.write_text("#!/bin/sh\nprintf '%s\\n' \"$FAKE_PGREP_LINE\"\n", encoding="utf-8")
        script.chmod(0o755)
        return {"PATH": f"{bindir}:{os.environ.get('PATH', '')}", "FAKE_PGREP_LINE": line}

    def _spawn_waiter(self, session_id, *args):
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)", *args],
            env={**os.environ, "CLAUDE_CODE_SESSION_ID": session_id},
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        return proc

    def test_live_agy_task_wait_without_run_id_counts_as_waiter(self):
        self.make_run("mine", "this-session")
        proc = self._spawn_waiter("this-session", "agy-task.py", "wait")
        self.assertIsNone(self.stop(
            "this-session", **self._fake_pgrep(f"{proc.pid} python3 agy-task.py wait")
        ))

    def test_live_tail_pid_counts_as_waiter(self):
        self.make_run("mine", "this-session")
        proc = self._spawn_waiter("this-session", "tail", "-f", "log", "--pid", "424242")
        self.assertIsNone(self.stop(
            "this-session", **self._fake_pgrep(f"{proc.pid} tail -f log --pid 424242")
        ))

    def test_other_session_wait_does_not_let_this_session_end(self):
        self.make_run("mine", "this-session")
        proc = self._spawn_waiter("other-session", "agy-task.py", "wait")
        blocked = self.stop(
            "this-session", **self._fake_pgrep(f"{proc.pid} python3 agy-task.py wait")
        )
        self.assertEqual(blocked["decision"], "block")
        self.assertIn("mine", blocked["reason"])

    def test_watch_all_waits_only_on_this_sessions_workers(self):
        self.make_run("mine", "this-session")
        self.make_run("theirs", "other-session")
        lines = self.watch_all("this-session")
        self.assertEqual(lines, ["watching: mine"])

    def test_watch_all_reports_nothing_for_another_session(self):
        self.make_run("theirs", "other-session")
        lines = self.watch_all("this-session")
        self.assertTrue(lines[0].startswith("no running workers"))
        self.assertEqual(len(lines), 1)

    def test_source_watch_all_reads_configured_ops_dir(self):
        self.make_run("mine", "this-session")
        config = self.home / ".config" / "compass" / "local.json"
        config.parent.mkdir(parents=True)
        config.write_text(json.dumps({
            "schema_version": 1, "ops": {"state_dir": "~/ops-src"},
        }), encoding="utf-8")
        ops = self.home / "ops-src"
        ops.mkdir()
        (ops / "latest.json").write_text(json.dumps({"open_incidents": [{
            "key": "src-ops", "tier": "immediate", "summary": "source ops",
        }]}), encoding="utf-8")
        res = subprocess.run(
            ["bash", str(HOOKS_DIR / "compass-watch-all"), "this-session"],
            capture_output=True, text=True, timeout=30,
            env=self._hook_env(COMPASS_WATCH_ONCE="1"),
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("[ops-alert] src-ops immediate source ops", res.stdout)

    def test_installed_watch_all_reads_configured_ops_and_seen_dirs(self):
        install.install(self.home, legacy_values={
            "schema_version": 1,
            "hooks": {"frozen_paths": []},
            "ops": {"state_dir": "~/ops-cfg", "seen_dir": "~/seen-cfg"},
        })
        self.make_run("mine", "this-session")
        ops = self.home / "ops-cfg"
        ops.mkdir()
        (ops / "latest.json").write_text(json.dumps({"open_incidents": [{
            "key": "cfg-ops", "tier": "immediate", "summary": "configured ops",
        }]}), encoding="utf-8")
        res = self.run_watch_all("this-session", COMPASS_WATCH_TIMEOUT="5")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("[ops-alert] cfg-ops immediate configured ops", res.stdout)
        seen = json.loads(
            (self.home / "seen-cfg" / "ops-alerts-seen-this-session.json").read_text(encoding="utf-8")
        )
        self.assertIn("cfg-ops", seen)

    def test_installed_watch_all_broken_config_exits_two_once(self):
        install.install(self.home, legacy_values={
            "schema_version": 1, "hooks": {"frozen_paths": []},
        })
        (self.home / ".config" / "compass" / "local.json").write_text("{not json", encoding="utf-8")
        self.make_run("mine", "this-session")
        res = self.run_watch_all("this-session", COMPASS_WATCH_ONCE="1")
        self.assertEqual(res.returncode, 2, res.stderr)
        self.assertIn("local configuration error", res.stdout)


class TestGuardFrozenPaths(unittest.TestCase):
    """The frozen-data deny covers both D:/data and /data roots."""

    FROZEN_PATHS = ("/data/dataset", "/data/sample/v6", "/data/sample/v8",
                    "D:/data/dataset", "D:/data/sample/v6", "D:/data/sample/v8")

    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_guard_frozen_home_"))
        self.home = self.temp_dir / "home"
        config = self.home / ".config" / "compass" / "local.json"
        config.parent.mkdir(parents=True)
        config.write_text(json.dumps({"schema_version": 1, "hooks": {
            "frozen_paths": list(self.FROZEN_PATHS)}}), encoding="utf-8")

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def decision(self, result):
        return ((result or {}).get("hookSpecificOutput") or {}).get("permissionDecision")

    def write(self, path):
        return guard.decide({"tool_name": "Write", "tool_input": {"file_path": path}},
                            home=self.home)

    def test_linux_frozen_paths_denied(self):
        for path in ("/data/dataset/x.parquet", "/data/sample/v6/day.parquet", "/data/sample/v8/x"):
            with self.subTest(path=path):
                self.assertEqual(self.decision(self.write(path)), "deny")

    def test_lookalike_paths_not_denied_by_frozen_rule(self):
        for path in ("/data/sample/dev/x", "/srv/data/dataset/x", "/srv/user/u/data/dataset/x",
                     "C:/data/dataset/x"):
            with self.subTest(path=path):
                self.assertNotEqual(self.decision(self.write(path)), "deny")

    def test_live_sample_versions_not_denied(self):
        for path in ("/data/sample/v7/day.parquet", "/data/sample/v9/day.parquet",
                     "D:/data/sample/v7/day1", "D:/data/sample/v9/day1"):
            with self.subTest(path=path):
                self.assertNotEqual(self.decision(self.write(path)), "deny")
        for cmd in ("cp run.parquet /data/sample/v9/day1.parquet",
                    "rm -rf D:/data/sample/v7/day1"):
            with self.subTest(cmd=cmd):
                res = guard.decide({"tool_name": "Bash", "tool_input": {"command": cmd}},
                                   home=self.home)
                self.assertNotEqual(self.decision(res), "deny")

    def test_windows_frozen_paths_still_denied(self):
        for path in (r"D:\data\dataset\x.parquet", "D:/data/sample/v6/day1", "D:/data/sample/v8/day1"):
            with self.subTest(path=path):
                self.assertEqual(self.decision(self.write(path)), "deny")

    def test_bash_write_into_linux_frozen_data_denied(self):
        for cmd in ("cp run.parquet /data/sample/v6/day1.parquet",
                    "cp run.parquet /data/sample/v8/day1.parquet"):
            with self.subTest(cmd=cmd):
                result = guard.decide({"tool_name": "Bash", "tool_input": {"command": cmd}},
                                      home=self.home)
                self.assertEqual(self.decision(result), "deny")


class TestLocalHookConfig(unittest.TestCase):
    """The guard reads frozen paths and source roots from the local document."""

    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_local_hook_cfg_"))
        self.home = self.temp_dir / "home"
        self.config = self.home / ".config" / "compass" / "local.json"
        self.config.parent.mkdir(parents=True)

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def write_config(self, data):
        self.config.write_text(
            data if isinstance(data, str) else json.dumps(data), encoding="utf-8"
        )

    def decision(self, tool, **tool_input):
        result = guard.decide(
            {"tool_name": tool, "tool_input": tool_input}, home=self.home
        )
        return ((result or {}).get("hookSpecificOutput") or {}).get("permissionDecision")

    def test_configured_frozen_list_applies_and_explicit_empty_disables(self):
        self.write_config({"schema_version": 1, "hooks": {"frozen_paths": ["/srv/frozen"]}})
        self.assertEqual(self.decision("Write", file_path="/srv/frozen/x.parquet"), "deny")
        self.assertNotEqual(self.decision("Write", file_path="/data/dataset/x.parquet"), "deny")
        self.assertNotEqual(self.decision("Write", file_path="/srv/frozen-not/x"), "deny")
        self.write_config({"schema_version": 1, "hooks": {"frozen_paths": []}})
        self.assertNotEqual(self.decision("Write", file_path="/srv/frozen/x.parquet"), "deny")

    def test_windows_style_prefix_matches_both_separators(self):
        self.write_config({"schema_version": 1, "hooks": {"frozen_paths": ["D:/data/frozen"]}})
        self.assertEqual(self.decision("Write", file_path="D:\\data\\frozen\\x"), "deny")
        self.assertEqual(self.decision("Bash", command="cp x D:/data/frozen/y"), "deny")
        self.assertNotEqual(self.decision("Write", file_path="/data/frozen/x"), "deny")
        self.assertNotEqual(self.decision("Write", file_path="D:/data/frozen-not/x"), "deny")
        self.assertNotEqual(self.decision("Write", file_path="D:/data/frozen2/x"), "deny")
        self.assertNotEqual(self.decision("Bash", command='rm -rf "D:/data/frozen.bak"'), "deny")

    def test_frozen_prefix_boundary_covers_shell_separators_and_quotes(self):
        self.write_config({"schema_version": 1, "hooks": {"frozen_paths": ["/srv/frozen"]}})
        denied = (
            'rm -rf "/srv/frozen"',
            "rm -rf '/srv/frozen'",
            "rm -rf /srv/frozen && ls",
            "rm -rf /srv/frozen; ls",
            "rm -rf /srv/frozen | tee x",
            "rm -rf /srv/frozen",
            "rm -rf /srv/frozen x",
            "mv /srv/frozen /tmp",
            "cp x /srv/frozen/sub/file",
        )
        for command in denied:
            with self.subTest(command=command):
                self.assertEqual(self.decision("Bash", command=command), "deny")
        for command in ("rm -rf /srv/frozen2", "rm -rf /srv/frozen.bak",
                        "rm -rf /srv/frozen_backup", "rm -rf /srv/frozen-x"):
            with self.subTest(command=command):
                self.assertNotEqual(self.decision("Bash", command=command), "deny")
        for path, expected in (("/srv/frozen", "deny"), ("/srv/frozen/sub", "deny"),
                               ("/srv/frozen2", None), ("/srv/frozen.bak", None)):
            with self.subTest(path=path):
                result = guard.decide(
                    {"tool_name": "Write", "tool_input": {"file_path": path}}, home=self.home
                )
                decision = ((result or {}).get("hookSpecificOutput") or {}).get("permissionDecision")
                self.assertEqual(decision, expected)

    def test_missing_frozen_field_denies_writable_but_not_read(self):
        self.write_config({"schema_version": 1, "hooks": {}})
        for tool, extra in (("Write", {"file_path": "x"}), ("Bash", {"command": "echo hi"})):
            with self.subTest(tool=tool):
                self.assertEqual(self.decision(tool, **extra), "deny")
        self.assertIsNone(self.decision("Read", file_path="x"))

    def test_unconfigured_machine_has_no_project_path_defaults(self):
        for path in TestGuardFrozenPaths.FROZEN_PATHS:
            with self.subTest(path=path):
                self.assertIsNone(guard.decide(
                    {"tool_name": "Write", "tool_input": {"file_path": path + "/x"}},
                    home=self.home,
                ))
        self.assertIsNone(guard._g7_rule({}, self.home))

    def test_missing_shared_reader_blocks_writes_but_keeps_reads(self):
        with mock.patch.object(guard, "compass_local", None):
            self.assertEqual(self.decision("Write", file_path="x"), "deny")
            self.assertEqual(self.decision("Bash", command="echo hi"), "deny")
            self.assertIsNone(self.decision("Read", file_path="x"))

    def test_broken_config_denies_writes_once_but_read_continues(self):
        self.write_config("{not json")
        self.assertEqual(self.decision("Write", file_path="x"), "deny")
        self.assertEqual(self.decision("Bash", command="echo hi"), "deny")
        self.assertIsNone(self.decision("Read", file_path="x"))

    def test_supervisor_code_roots_replace_g7_source(self):
        self.write_config({"schema_version": 1, "hooks": {
            "frozen_paths": [], "supervisor_code_roots": ["/srv/code"]}})
        event = {"tool_name": "Write", "tool_input": {"file_path": "/srv/code/src/a.py"}}
        result = guard.decide(event, home=self.home)["hookSpecificOutput"]
        self.assertIn("Reminder (G7)", result["additionalContext"])
        event["tool_input"]["file_path"] = "/srv/other-code/src/a.py"
        self.assertIsNone(guard.decide(event, home=self.home))
        self.write_config({"schema_version": 1, "hooks": {"frozen_paths": []}})
        event["tool_input"]["file_path"] = "/srv/code/src/a.py"
        self.assertIsNone(guard.decide(event, home=self.home))

    def test_migration_writes_frozen_protection_for_both_run_modes(self):
        legacy = {"schema_version": 1, "hooks": {
            "frozen_paths": ["/srv/frozen"], "supervisor_code_roots": ["/srv/code"]}}
        install.install(self.home, legacy_values=legacy)
        self.assertEqual(
            json.loads(self.config.read_text(encoding="utf-8"))["hooks"]["frozen_paths"],
            ["/srv/frozen"],
        )
        event = {"tool_name": "Write", "tool_input": {"file_path": "/srv/frozen/x"}}
        env = {**os.environ, "HOME": str(self.home), "USERPROFILE": str(self.home), "PYTHONPATH": ""}
        installed = subprocess.run(
            [sys.executable, str(self.home / ".claude" / "hooks" / "guard.py")],
            input=json.dumps(event), capture_output=True, text=True, timeout=30, env=env,
        )
        self.assertEqual(installed.returncode, 0, installed.stderr)
        self.assertEqual(
            json.loads(installed.stdout)["hookSpecificOutput"]["permissionDecision"], "deny"
        )
        self.config.unlink()
        self.assertEqual(self.decision("Write", file_path="/srv/frozen/x"), "deny")
        self.assertIsNone(self.decision("Read", file_path="/srv/frozen/x"))
        source = guard.decide({"tool_name": "Write", "tool_input": {
            "file_path": "/srv/code/src/a.py"}}, home=self.home)
        self.assertIn("Reminder (G7)", source["hookSpecificOutput"]["additionalContext"])
        (self.config.parent / "legacy-local.json").unlink()
        self.assertEqual(self.decision("Write", file_path="/srv/other/x"), "deny")
        self.assertEqual(self.decision("Bash", command="echo hi"), "deny")
        self.assertIsNone(self.decision("Read", file_path="/srv/other/x"))


if __name__ == "__main__":
    unittest.main()
