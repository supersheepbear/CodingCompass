"""OpenCode backend contract tests; all mutable state lives in TEMP."""
from concurrent.futures import ThreadPoolExecutor
import contextlib
from datetime import datetime, timedelta, timezone
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from agy_task import build_parser, cmd_spawn
from agy_task.backends import get_backend
from agy_task.backends.opencode import _locate_opencode_cmd, build_opencode_permissions
from agy_task.stream import StreamProcessor

try:
    from .helpers import slow
except ImportError:
    from helpers import slow


def create_fake_odkey_script(dest: Path) -> Path:
    """Create a self-contained fake odkey CLI in a temp dir for portable tests."""
    script = """#!/usr/bin/env python3
import json, os, sys, time
from pathlib import Path

keys_dir = Path(os.environ["ODKEY_DIR"])
state_path = keys_dir / "state.json"
state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.is_file() else {}
args = sys.argv[1:]
now = time.time()

if args and args[0] == "pick":
    labels = sorted(p.stem for p in keys_dir.glob("*.key") if p.is_file())
    avail = [l for l in labels if not (state.get(l, {}).get("cooldown_until", 0) > now)]
    if not avail:
        print(json.dumps({"label": None}))
        sys.exit(3)
    chosen = min(avail, key=lambda l: (float(state.get(l, {}).get("last_used", 0.0)), l))
    if "--peek" not in args:
        state.setdefault(chosen, {})["last_used"] = now
        state_path.write_text(json.dumps(state), encoding="utf-8")
    print(json.dumps({"label": chosen, "key_file": str((keys_dir / f"{chosen}.key").resolve())}))
    sys.exit(0)

if len(args) >= 4 and args[0] == "mark" and args[2] == "--reason":
    label, reason = args[1], args[3]
    hours = int(args[args.index("--hours") + 1]) if "--hours" in args else 5
    entry = state.setdefault(label, {})
    entry["reason"] = reason
    entry["cooldown_hours"] = hours
    if reason != "busy":
        entry["cooldown_until"] = now + (hours * 3600 if reason == "quota" else 24 * 3600)
    state_path.write_text(json.dumps(state), encoding="utf-8")
    sys.exit(0)

sys.exit(1)
"""
    dest.write_text(script, encoding="utf-8")
    dest.chmod(0o755)
    return dest


class OpenCodeBackendTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve() / "workspace"
        self.root.mkdir()
        self.runs = self.root.parent / "runs"
        self.runs.mkdir()
        self.temp_dir = self.root.parent / "oc-temp"
        self.temp_dir.mkdir()
        self.odkey_dir = self.root.parent / "odkey-empty"
        env = mock.patch.dict(os.environ, OPENCODE_BIN="opencode", ODKEY_DIR=str(self.odkey_dir), AGY_GUARD_ALLOWED_DIRS="")
        env.start()
        self.addCleanup(env.stop)
        transcript = mock.patch("agy_task.stream.read_last_assistant_message", return_value=None)
        transcript.start()
        self.addCleanup(transcript.stop)

    def test_fresh_and_resume_command_and_effort_mapping(self):
        backend = get_backend("opencode")
        prompt = f"Temp dir: {self.temp_dir}/\nread README.md"
        directories = [self.root.parent / "market data", self.root.parent / "quotes"]
        for directory in directories:
            directory.mkdir()
        config = self.root / ".coding-compass.toml"
        config.write_text(f"read_only_dirs = {json.dumps([d.as_posix() for d in directories])}\n", encoding="utf-8")
        sandbox = ["/usr/bin/bwrap", "--die-with-parent", "--unshare-pid", "--dev-bind", "/", "/", "--proc", "/proc"]
        for directory in directories:
            sandbox.extend(("--ro-bind", str(directory), str(directory)))
        sandbox.append("--")
        cfg_file = self.runs / "opencode-config.json"
        first_permissions = None
        for cid in (None, "ses_abc123"):
            with mock.patch.object(sys, "platform", "linux"), mock.patch("shutil.which", return_value=sandbox[0]):
                cmd = backend.build_cmd(prompt, cid, None, None, "relay/deepseek-v4.1-flash-eco", "medium", self.root, self.runs, self.runs)
            self.assertEqual(cmd[:len(sandbox)], sandbox)
            cmd = cmd[len(sandbox):]
            permissions = json.loads(cfg_file.read_text(encoding="utf-8"))["permission"]
            self.assertEqual(Path(cmd[0]).name, "opencode")
            self.assertEqual(cmd[1], "run")
            self.assertIn(prompt, cmd[2])
            self.assertIn("do not run git commit", cmd[2])
            self.assertEqual(cmd[cmd.index("-m") + 1], "relay/deepseek-v4.1-flash-eco")
            self.assertEqual(cmd[cmd.index("--format") + 1], "json")
            self.assertEqual(cmd[cmd.index("--dir") + 1], str(self.root))
            self.assertIn("--auto", cmd)
            self.assertIn("--pure", cmd)
            self.assertNotIn("--thinking", cmd)
            self.assertEqual(cmd[cmd.index("--variant") + 1], "high")
            if cid:
                self.assertEqual(cmd[cmd.index("-s") + 1], cid)
                self.assertEqual(permissions, first_permissions)
            else:
                self.assertNotIn("-s", cmd)
                first_permissions = permissions
            for directory in directories:
                for suffix in ("/*", "/**"):
                    self.assertEqual(permissions["external_directory"][directory.as_posix() + suffix], "allow")
            self.assertEqual(permissions["edit"], build_opencode_permissions(self.root, [self.temp_dir])["edit"])
        config.unlink()
        for effort, expected in ((None, "high"), ("", "high"), ("medium", "high"), ("xhigh", "max"), ("low", "low")):
            cmd = backend.build_cmd("prompt", None, None, None, "m", effort, self.root, self.runs, self.runs)
            self.assertEqual(cmd[cmd.index("--variant") + 1], expected)

    @unittest.skipUnless(sys.platform.startswith("linux") and shutil.which("bwrap"), "bubblewrap is unavailable")
    def test_bwrap_worker_reads_data_and_cannot_write_it(self):
        data_dir = self.root / "data"
        data_dir.mkdir()
        nested = data_dir / "nested"
        nested.mkdir()
        market_file = nested / "prices.txt"
        market_file.write_text("prices\n", encoding="utf-8")
        alias = self.root.parent / "market data"
        alias.symlink_to(data_dir, target_is_directory=True)
        (self.root / ".coding-compass.toml").write_text(
            f"read_only_dirs = [{json.dumps(str(alias))}]\n", encoding="utf-8",
        )
        backend = get_backend("opencode")
        cmd = backend.build_cmd("read prices", None, None, None, "m", None, self.root, self.runs, self.runs)
        wrapper = cmd[:cmd.index("--") + 1]
        self.assertEqual(wrapper[wrapper.index("--ro-bind"):], ["--ro-bind", str(data_dir), str(data_dir), "--"])
        rules = json.loads((self.runs / "opencode-config.json").read_text(encoding="utf-8"))["permission"]
        for directory in (alias, data_dir):
            self.assertEqual(rules["external_directory"][f"{directory.as_posix()}/**"], "allow")

        pid_check = """
import os
from pathlib import Path

pid = os.getpid()
for status in (Path("/proc/self/status"), Path(f"/proc/{pid}/status")):
    recorded_pid = next(line.split()[1] for line in status.read_text().splitlines() if line.startswith("Pid:"))
    assert int(recorded_pid) == pid, (status, recorded_pid, pid)
"""
        subprocess.run(
            [*wrapper, sys.executable, "-c", pid_check],
            cwd=self.root, check=True, timeout=10,
        )

        writable_file = self.temp_dir / "scratch.txt"
        new_file = alias / "nested" / "new.txt"
        proc = subprocess.run(
            [*wrapper, "/bin/sh", "-ec", 'cat "$1"; touch "$2"; echo update > "$3"',
             "worker", str(alias / "nested" / "prices.txt"), str(writable_file), str(new_file)],
            cwd=self.root, capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(proc.stdout, "prices\n", proc.stderr)
        self.assertTrue(writable_file.is_file())
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn(str(new_file), proc.stderr)
        self.assertFalse(new_file.exists())

    @unittest.skipUnless(sys.platform.startswith("linux") and shutil.which("bwrap"), "bubblewrap is unavailable")
    def test_bwrap_timeout_terminates_worker_and_tool(self):
        self._check_bwrap_cancellation(stop=False)

    @unittest.skipUnless(sys.platform.startswith("linux") and shutil.which("bwrap"), "bubblewrap is unavailable")
    def test_bwrap_stop_terminates_worker_and_tool(self):
        self._check_bwrap_cancellation(stop=True)

    def _check_bwrap_cancellation(self, *, stop):
        from agy_task.runner import run_headless_agy
        from agy_task.stop import stop_worker

        data_dir = self.root / "data"
        data_dir.mkdir()
        (self.root / ".coding-compass.toml").write_text(
            f"read_only_dirs = [{json.dumps(str(data_dir))}]\n", encoding="utf-8",
        )
        ready = self.temp_dir / "tool-ready"
        worker_marker = self.temp_dir / "worker-survived"
        tool_marker = self.temp_dir / "tool-survived"
        write_delay = 3
        worker = self.root / "fake-opencode"
        worker.write_text(f"""#!{sys.executable}
from pathlib import Path
import subprocess, sys, time

if sys.argv[1] == "tool":
    Path({str(ready)!r}).touch()
    time.sleep({write_delay})
    Path({str(tool_marker)!r}).touch()
else:
    subprocess.Popen([sys.executable, __file__, "tool"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep({write_delay})
    Path({str(worker_marker)!r}).touch()
""", encoding="utf-8")
        worker.chmod(0o755)
        run_id = "oc-bwrap-stop" if stop else "oc-bwrap-timeout"

        def stop_when_ready():
            deadline = time.monotonic() + 5
            while not ready.is_file() and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(ready.is_file(), "fake OpenCode tool did not start")
            return stop_worker(run_id, self.runs)

        with (
            mock.patch.dict(os.environ, OPENCODE_BIN=str(worker), ODKEY_BIN=""),
            mock.patch("agy_task.backends.opencode.auto_commit"),
            ThreadPoolExecutor(max_workers=1) as executor,
        ):
            stop_result = executor.submit(stop_when_ready) if stop else None
            result = run_headless_agy(
                run_id, f"Temp dir: {self.temp_dir}/\ndo work", self.root, runs_dir=self.runs,
                agent="opencode", model="relay/deepseek-v4.1-flash-eco", effort="high",
                guard=True, no_account_check=True, timeout_sec=5 if stop else 2,
            )
            if stop_result is not None:
                self.assertTrue(stop_result.result())
        self.assertTrue(ready.is_file(), "fake OpenCode tool did not start")
        if not stop:
            self.assertEqual(result, 1)
            payload = json.loads((self.runs / run_id / "result.json").read_text(encoding="utf-8"))
            self.assertEqual(payload["status"], "TIMEOUT")
        time.sleep(write_delay + 0.1)
        for marker in (worker_marker, tool_marker):
            self.assertFalse(marker.exists(), f"{marker.name} wrote a file after cancellation")

    def test_read_only_dirs_not_allowed_without_bwrap(self):
        data_dir = self.root.parent / "data"
        data_dir.mkdir()
        (self.root / ".coding-compass.toml").write_text(
            f"read_only_dirs = [{json.dumps(data_dir.as_posix())}]\n", encoding="utf-8",
        )
        backend = get_backend("opencode")
        prompt = f"Temp dir: {self.temp_dir}/\nread README.md"
        for platform, bwrap in (("linux", None), ("darwin", "/usr/bin/bwrap")):
            with self.subTest(platform=platform):
                stderr = io.StringIO()
                with mock.patch.object(sys, "platform", platform), mock.patch("shutil.which", return_value=bwrap), contextlib.redirect_stderr(stderr):
                    cmd = backend.build_cmd(prompt, "ses_resume", None, None, "m", None, self.root, self.runs, self.runs)
                self.assertEqual(cmd[:2], ["opencode", "run"])
                permissions = json.loads((self.runs / "opencode-config.json").read_text(encoding="utf-8"))["permission"]
                self.assertEqual(permissions, build_opencode_permissions(self.root, [self.temp_dir]))
                self.assertEqual(stderr.getvalue().splitlines(), [f"Warning: 无法强制只读，未放行 {str(data_dir)!r}"])

    def test_read_only_dirs_skip_bad_paths_and_respect_config_precedence(self):
        data_dir = self.root.parent / "data"
        data_dir.mkdir()
        missing = self.root.parent / "missing"
        regular_file = self.root.parent / "not-a-directory"
        regular_file.touch()
        paths = [data_dir.as_posix(), "relative/path", missing.as_posix(), regular_file.as_posix()]
        (self.root / ".coding-compass.toml").write_text(
            f"read_only_dirs = {json.dumps(paths)}\n", encoding="utf-8",
        )
        backend = get_backend("opencode")
        prompt = f"Temp dir: {self.temp_dir}/\nread README.md"
        cfg_file = self.runs / "opencode-config.json"
        for override in (False, True):
            if override:
                (self.root / "pyproject.toml").write_text(
                    "[tool.coding-compass]\nread_only_dirs = []\n", encoding="utf-8",
                )
            stderr = io.StringIO()
            with mock.patch.object(sys, "platform", "linux"), mock.patch("shutil.which", return_value="/usr/bin/bwrap"), contextlib.redirect_stderr(stderr):
                backend.build_cmd(prompt, None, None, None, "m", None, self.root, self.runs, self.runs)
            rules = json.loads(cfg_file.read_text(encoding="utf-8"))["permission"]["external_directory"]
            self.assertEqual(f"{data_dir.as_posix()}/*" in rules, not override)
            for path in paths[1:]:
                self.assertNotIn(f"{path}/*", rules)
            lines = stderr.getvalue().splitlines()
            self.assertEqual(len(lines), 0 if override else 3)
            for line, path in zip(lines, paths[1:]):
                self.assertIn(f"Warning: read_only_dirs in .coding-compass.toml: skipped {path!r}", line)

    def test_read_only_dirs_format_errors_refuse_before_writing_config(self):
        config = self.root / ".coding-compass.toml"
        backend = get_backend("opencode")
        for value in ('"/data"', '["/data", 42]', '['):
            with self.subTest(value=value):
                config.write_text(f"read_only_dirs = {value}\n", encoding="utf-8")
                with self.assertRaisesRegex(ValueError, r"Refusal:.*(?:read_only_dirs|\.coding-compass\.toml)"):
                    backend.build_cmd("read README.md", None, None, None, "m", None, self.root, self.runs, self.runs)
                self.assertFalse((self.runs / "opencode-config.json").exists())

    def test_resume_with_bad_config_warns_and_uses_baseline_permissions(self):
        (self.root / "pyproject.toml").write_text("[tool.coding-compass]\nunrelated = [\n", encoding="utf-8")
        backend = get_backend("opencode")
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            cmd = backend.build_cmd(
                f"Temp dir: {self.temp_dir}/\ncontinue", "ses_resume", None, None, "m", None,
                self.root, self.runs, self.runs,
            )
        self.assertEqual(cmd[:2], ["opencode", "run"])
        self.assertEqual(cmd[cmd.index("-s") + 1], "ses_resume")
        permissions = json.loads((self.runs / "opencode-config.json").read_text(encoding="utf-8"))["permission"]
        self.assertEqual(permissions, build_opencode_permissions(self.root, [self.temp_dir]))
        self.assertIn("跳过 read_only_dirs", stderr.getvalue())
        self.assertIn("Refusal: Invalid pyproject.toml", stderr.getvalue())

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux launcher")
    def test_bwrap_startup_failure_is_reported_by_runner(self):
        from agy_task.runner import run_headless_agy

        bwrap = self.root.parent / "bwrap"
        error = "bwrap: Failed to mount test directory: Permission denied"
        bwrap.write_text(f"#!/bin/sh\necho '{error}' >&2\nexit 1\n", encoding="utf-8")
        bwrap.chmod(0o755)
        (self.root / ".coding-compass.toml").write_text(
            f"read_only_dirs = [{json.dumps(self.temp_dir.as_posix())}]\n", encoding="utf-8",
        )
        with (
            mock.patch.dict(os.environ, PATH=f"{bwrap.parent}{os.pathsep}{os.environ['PATH']}"),
            mock.patch("agy_task.backends.opencode.auto_commit"),
        ):
            result = run_headless_agy(
                "oc-bwrap-failure", f"Temp dir: {self.temp_dir}/\ndo work", self.root, runs_dir=self.runs,
                agent="opencode", model="relay/deepseek-v4.1-flash-eco", effort="high",
                guard=True, no_account_check=True,
            )
        self.assertEqual(result, 1)
        payload = json.loads((self.runs / "oc-bwrap-failure" / "result.json").read_text(encoding="utf-8"))
        self.assertEqual(payload["status"], "ERROR")
        self.assertEqual(payload["error"], error)
        self.assertEqual(payload["error_details"], {"stage": "launch", "message": error})

    def test_permissions_and_guard_lifecycle(self):
        backend = get_backend("opencode")
        guard = backend.setup_guard(self.root, self.runs, True)
        self.assertIsNotNone(guard)
        prompt = f"Temp dir: {self.temp_dir}/\ndo work"
        backend.build_cmd(prompt, None, None, None, "m", None, self.root, self.runs, self.runs, network=False)
        cfg_file = self.runs / "opencode-config.json"
        self.assertTrue(cfg_file.is_file())
        self.assertFalse((self.root / "opencode.json").exists())
        env = backend.get_env(self.root, self.runs, self.runs)
        self.assertEqual(env["OPENCODE_CONFIG"], str(cfg_file.resolve()))
        self.assertEqual(env["OPENCODE_DISABLE_EXTERNAL_SKILLS"], "1")
        cfg = json.loads(cfg_file.read_text(encoding="utf-8"))
        self.assertFalse(cfg["autoupdate"])
        self.assertEqual(cfg["share"], "disabled")
        self.assertFalse(cfg["snapshot"])
        self.assertFalse(cfg["lsp"])
        perm = cfg["permission"]
        self.assertEqual(perm["webfetch"], "deny")
        self.assertEqual(perm["edit"]["../*"], "deny")
        self.assertEqual(perm["edit"][f"{self.root.as_posix()}/*"], "allow")
        for blocked in ("git commit*", "git push*", "git reset --hard*", "git clean*", "sudo *", "rm -rf /*", "curl*"):
            self.assertEqual(perm["bash"][blocked], "deny")
        self.assertEqual(perm["external_directory"]["*"], "deny")
        self.assertEqual(perm["external_directory"][f"{self.temp_dir.as_posix()}/*"], "allow")
        guard.cleanup()
        self.assertFalse(cfg_file.exists())

        net_perm = build_opencode_permissions(self.root, [self.temp_dir], network=True)
        self.assertEqual(net_perm["webfetch"], "allow")
        self.assertNotIn("curl*", net_perm["bash"])

    @unittest.skipIf(sys.platform == "win32", "POSIX launcher resolution")
    def test_locate_opencode_falls_back_to_user_opencode_bin(self):
        home = Path(self.tmp.name) / "home"
        bin_dir = home / ".opencode" / "bin"
        bin_dir.mkdir(parents=True)
        oc = bin_dir / "opencode"
        oc.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        oc.chmod(0o755)
        with (
            mock.patch.dict(os.environ, {"OPENCODE_BIN": "", "PATH": ""}),
            mock.patch.object(Path, "home", return_value=home),
        ):
            self.assertEqual(_locate_opencode_cmd(), [str(oc)])
            oc.unlink()
            with self.assertRaises(FileNotFoundError) as err:
                _locate_opencode_cmd()
            self.assertIn("opencode", str(err.exception))

    def test_stream_parsing_tokens_tools_and_error(self):
        backend = get_backend("opencode")
        proc = StreamProcessor("oc-1", self.runs, cwd=self.root, backend=backend)
        events = [
            {"type": "step_start", "sessionID": "ses_real1", "part": {"type": "step-start"}},
            {"type": "text", "sessionID": "ses_real1", "part": {"type": "text", "text": "thinking chatter"}},
            {"type": "tool_use", "sessionID": "ses_real1", "part": {
                "type": "tool", "tool": "read", "callID": "c1", "state": {"status": "completed", "input": {"filePath": "a.py"}}}},
            {"type": "tool_use", "sessionID": "ses_real1", "part": {
                "type": "tool", "tool": "bash", "callID": "c2", "state": {"status": "completed", "input": {"command": "python3 -m unittest discover"}}}},
            {"type": "step_finish", "sessionID": "ses_real1", "part": {
                "type": "step-finish", "tokens": {"input": 6000, "output": 20, "reasoning": 5, "cache": {"read": 1000}}}},
            {"type": "step_start", "sessionID": "ses_real1", "part": {"type": "step-start"}},
            {"type": "text", "sessionID": "ses_real1", "part": {"type": "text", "text": "## Receipt\nConclusion: completed"}},
            {"type": "step_finish", "sessionID": "ses_real1", "part": {
                "type": "step-finish", "tokens": {"input": 500, "output": 10, "reasoning": 0, "cache": {"read": 6500}}}},
        ]
        for ev in events:
            proc.feed_line(json.dumps(ev))
        for bad in ("not json", "[]", '{"type":"unknown"}'):
            proc.feed_line(bad)
        res = proc.finalize(0)
        self.assertEqual(proc.conversation_id, "ses_real1")
        self.assertEqual(proc.turn_count, 2)
        self.assertEqual(proc.step_count, 2)
        self.assertEqual(proc.tool_names, ["read", "bash"])
        self.assertEqual(res["full_suite_runs_observed"], 1)
        self.assertEqual(res["response"], "## Receipt\nConclusion: completed")
        self.assertEqual(res["usage"], {"input_tokens": 14000, "output_tokens": 35, "cached_input_tokens": 7500})

    def test_error_mapping_and_quota_failover_signals(self):
        backend = get_backend("opencode")
        for msg, expected_kind, should_failover in (
            ("APIError (401): missing_api_key", "auth error", True),
            ("APIError (429): rate limit exceeded", "rate limit exceeded", True),
            ("APIError: insufficient_quota", "quota exhausted", True),
            ("ECONNREFUSED network failure", "network failure", True),
            ("syntax error in prompt", "exit 1", False),
        ):
            with self.subTest(msg=msg):
                payload = {"exit_code": 1, "status": "ERROR", "error": msg}
                with mock.patch("agy_task.backends.opencode.auto_commit"):
                    backend.post_turn(self.root, self.runs, self.runs, payload, "t", None)
                self.assertEqual(payload["status"], "ERROR")
                self.assertIn(expected_kind, payload["error"])
                self.assertEqual(backend.is_quota_exhausted("ERROR", 1, msg, "", payload), should_failover)
        self.assertFalse(backend.is_quota_exhausted("ERROR", 130, "interrupted"))
        self.assertFalse(backend.is_quota_exhausted("SUCCESS", 0))

    def test_timeout_is_not_quota_failover(self):
        backend = get_backend("opencode")
        payload = {
            "exit_code": -9, "status": "TIMEOUT", "timed_out": True,
            "error": "opencode: network failure: Task timed out after 0.2s",
        }
        self.assertFalse(backend.is_quota_exhausted(
            "TIMEOUT", -9, "Task timed out after 0.2s", "", payload,
        ))

    @slow
    def test_failover_from_opencode_to_commandcode_on_auth_or_rate_limit(self):
        from agy_task.runner import run_headless_agy
        subprocess.run(["git", "init"], cwd=self.root, check=True, capture_output=True)
        calls = []

        def fake_execute(**kwargs):
            agent = kwargs["processor"].backend.name
            calls.append(agent)
            if agent == "opencode":
                kwargs["processor"].feed_line(json.dumps({
                    "type": "error", "sessionID": "ses_fail",
                    "error": {"name": "APIError", "data": {"statusCode": 429, "message": "rate limit"}},
                }))
                return 1, False, None, ""
            kwargs["processor"].feed_line(json.dumps({
                "type": "result", "sessionId": "cc_ok", "subtype": "success", "finalText": "done",
            }))
            return 0, False, None, ""

        with (
            mock.patch("agy_task.runner._execute_turn_proc", side_effect=fake_execute),
            mock.patch("agy_task.runner.get_git_info", return_value=(None, None, None)),
            mock.patch("agy_task.backends.opencode.auto_commit"),
            mock.patch("agy_task.backends.commandcode.auto_commit"),
        ):
            rc = run_headless_agy(
                "oc-failover", "prompt", self.root, runs_dir=self.runs,
                agent="opencode", model="relay/deepseek-v4.1-flash-1214", effort="high",
                guard=True, no_account_check=True,
            )
        self.assertEqual(rc, 0)
        self.assertEqual(calls, ["opencode", "commandcode"])
        data = json.loads((self.runs / "oc-failover" / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(data["agent"], "commandcode")
        self.assertEqual(data["model"], "deepseek/deepseek-v4.1-flash")

    def test_spawn_pi_with_deepseek_and_explicit_role_still_requires_ticket(self):
        brief = self.root / "b.md"
        brief.write_text("hi", encoding="utf-8")
        args = build_parser().parse_args([
            "spawn", "--id", "x", "--brief", str(brief), "--cwd", str(self.root),
            "--why", "test", "--agent", "pi", "--model", "deepseek-relay/deepseek-v4.1-flash",
            "--task-role", "investigation",
        ])
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as cm:
            cmd_spawn(args)
        self.assertEqual(cm.exception.code, 2)
        self.assertIn("--ticket or --new-ticket is required", err.getvalue())

    def test_build_cmd_with_odkey_available_and_unavailable(self):
        odkey_bin = create_fake_odkey_script(self.root.parent / "fake_odkey.py")
        pool_dir = self.root.parent / "pool"
        pool_dir.mkdir()
        secret = "sk-test-secret-abcdef1234567890"
        (pool_dir / "acc1.key").write_text(secret, encoding="utf-8")

        backend = get_backend("opencode")
        backend.setup_guard(self.root, self.runs, True)
        prompt = f"Temp dir: {self.temp_dir}/\ndo work"

        with mock.patch.dict(os.environ, {"ODKEY_BIN": str(odkey_bin), "ODKEY_DIR": str(pool_dir)}):
            backend.build_cmd(prompt, None, None, None, "m", None, self.root, self.runs, self.runs)

        cfg_text = (self.runs / "opencode-config.json").read_text(encoding="utf-8")
        self.assertNotIn(secret, cfg_text)
        cfg = json.loads(cfg_text)
        expected_key_file = str((pool_dir / "acc1.key").resolve())
        self.assertEqual(cfg["provider"]["relay"]["options"]["apiKey"], f"{{file:{expected_key_file}}}")
        self.assertEqual((self.runs / "opencode-key-label.txt").read_text(encoding="utf-8"), "acc1")

        # When odkey is unavailable, config is byte-for-byte identical to baseline without provider override.
        run_no_odkey = self.root.parent / "runs-no-odkey"
        run_no_odkey.mkdir()
        backend.setup_guard(self.root, run_no_odkey, True)
        with mock.patch.dict(os.environ, {"ODKEY_BIN": ""}):
            backend.build_cmd(prompt, None, None, None, "m", None, self.root, run_no_odkey, run_no_odkey)

        expected_baseline = json.dumps({
            "autoupdate": False,
            "share": "disabled",
            "snapshot": False,
            "lsp": False,
            "mcp": {},
            "permission": build_opencode_permissions(self.root, [self.temp_dir], network=False),
        }, indent=2)
        self.assertEqual((run_no_odkey / "opencode-config.json").read_text(encoding="utf-8"), expected_baseline)
        self.assertFalse((run_no_odkey / "opencode-key-label.txt").exists())

    def test_quota_mark_uses_provider_reset_hours(self):
        from agy_task.fallback import _try_opencode_key_switch
        odkey_bin = create_fake_odkey_script(self.root.parent / "fake_odkey_402.py")
        pool_dir = self.root.parent / "pool-402"
        pool_dir.mkdir()
        (pool_dir / "k1.key").write_text("sk-fake-key-one-000001", encoding="utf-8")
        (pool_dir / "k2.key").write_text("sk-fake-key-two-000002", encoding="utf-8")
        run_dir = self.runs / "oc-402"
        turn_dir = run_dir / "turns" / "001"
        turn_dir.mkdir(parents=True)
        (run_dir / "opencode-key-label.txt").write_text("k1", encoding="utf-8")
        now = datetime(2026, 12, 6, 23, tzinfo=timezone.utc)
        reset = now + timedelta(hours=2, minutes=30)
        msg = f"APIError (402): [code=insufficient_balance] Coding Plan quota resets at {reset.isoformat()}"
        (turn_dir / "stderr.txt").write_text(msg, encoding="utf-8")
        run_data = {"opencode_key_switches": []}
        with (
            mock.patch.dict(os.environ, {"ODKEY_BIN": str(odkey_bin), "ODKEY_DIR": str(pool_dir)}),
            mock.patch("agy_task.fallback.datetime", wraps=datetime) as clock,
        ):
            clock.now.return_value = now
            retry = _try_opencode_key_switch(
                "t", run_dir, self.runs, turn_dir, 1, run_data, {"error": msg},
                run_dir / "run.json",
            )
        self.assertTrue(retry[0])
        state = json.loads((pool_dir / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["k1"]["cooldown_hours"], 3)

    def test_error_classification_402_and_concurrency_busy(self):
        backend = get_backend("opencode")
        for msg, expected in (
            ("APIError (402): insufficient balance", "quota exhausted"),
            ("APIError (429): membership concurrency limit exceeded", "busy"),
            ("APIError: credit exhausted", "quota exhausted"),
        ):
            with self.subTest(msg=msg):
                payload = {"exit_code": 1, "status": "ERROR", "error": msg}
                with mock.patch("agy_task.backends.opencode.auto_commit"):
                    backend.post_turn(self.root, self.runs, self.runs, payload, "t", None)
                self.assertIn(expected, payload["error"])

    @slow
    def test_opencode_key_pool_rotation_then_fallback_to_commandcode(self):
        from agy_task.runner import run_headless_agy
        odkey_bin = create_fake_odkey_script(self.root.parent / "fake_odkey_rot.py")
        pool_dir = self.root.parent / "pool-rot"
        pool_dir.mkdir()
        (pool_dir / "k1.key").write_text("sk-fake-key-one-000001", encoding="utf-8")
        (pool_dir / "k2.key").write_text("sk-fake-key-two-000002", encoding="utf-8")
        subprocess.run(["git", "init"], cwd=self.root, check=True, capture_output=True)

        observed = []

        def fake_execute(**kwargs):
            agent = kwargs["processor"].backend.name
            run_dir = self.runs / "oc-pool-rot"
            cfg = json.loads((run_dir / "opencode-config.json").read_text(encoding="utf-8")) if agent == "opencode" else {}
            api_key_ref = cfg.get("provider", {}).get("relay", {}).get("options", {}).get("apiKey")
            observed.append((agent, api_key_ref))
            if agent == "opencode":
                kwargs["processor"].feed_line(json.dumps({
                    "type": "error", "sessionID": "ses_oc",
                    "error": {"name": "APIError", "data": {"statusCode": 429, "message": "quota exhausted"}},
                }))
                return 1, False, None, ""
            kwargs["processor"].feed_line(json.dumps({
                "type": "result", "sessionId": "cc_ok", "subtype": "success", "finalText": "done",
            }))
            return 0, False, None, ""

        with (
            mock.patch.dict(os.environ, {"ODKEY_BIN": str(odkey_bin), "ODKEY_DIR": str(pool_dir)}),
            mock.patch("agy_task.runner._execute_turn_proc", side_effect=fake_execute),
            mock.patch("agy_task.runner.get_git_info", return_value=(None, None, None)),
            mock.patch("agy_task.backends.opencode.auto_commit"),
            mock.patch("agy_task.backends.commandcode.auto_commit"),
            mock.patch("agy_task.fallback.notify_if_enabled") as mock_notify,
        ):
            rc = run_headless_agy(
                "oc-pool-rot", "prompt", self.root, runs_dir=self.runs,
                agent="opencode", model="relay/deepseek-v4.1-flash-1214", effort="high",
                guard=True, no_account_check=True,
            )

        self.assertEqual(rc, 0)
        self.assertEqual([a for a, _ in observed], ["opencode", "opencode", "commandcode"])
        self.assertNotEqual(observed[0][1], observed[1][1])
        self.assertIn(str((pool_dir / "k1.key").resolve()), observed[0][1])
        self.assertIn(str((pool_dir / "k2.key").resolve()), observed[1][1])
        self.assertIsNone(observed[2][1])

        mock_notify.assert_called()
        self.assertIn("全部密钥冷却", mock_notify.call_args[0][1])
        decisions_files = list((self.runs / "_plans").glob("*/decisions.jsonl"))
        self.assertTrue(decisions_files)
        decisions_text = decisions_files[0].read_text(encoding="utf-8")
        self.assertIn("全部密钥冷却", decisions_text)

    @slow
    def test_upstream_400_does_not_retry_cooldown_or_switch_key(self):
        from agy_task.runner import run_headless_agy
        odkey_bin = create_fake_odkey_script(self.root.parent / "fake_odkey_400.py")
        pool_dir = self.root.parent / "pool-400"
        pool_dir.mkdir()
        (pool_dir / "k1.key").write_text("sk-fake-key-one-000001", encoding="utf-8")
        (pool_dir / "k2.key").write_text("sk-fake-key-two-000002", encoding="utf-8")
        subprocess.run(["git", "init"], cwd=self.root, check=True, capture_output=True)
        calls = []

        def fake_execute(**kwargs):
            agent = kwargs["processor"].backend.name
            calls.append(agent)
            if agent != "opencode":
                raise AssertionError("upstream_error must not enter the fallback chain")
            kwargs["on_started"]()
            kwargs["processor"].feed_line(json.dumps({
                "type": "tool_use", "sessionID": "ses_up",
                "part": {"type": "tool", "tool": "bash", "callID": "c1",
                         "state": {"status": "completed", "input": {"command": "python3 check.py"}}},
            }))
            kwargs["processor"].feed_line(json.dumps({
                "type": "error", "sessionID": "ses_up",
                "error": {"name": "APIError", "data": {
                    "statusCode": 400, "message": "upstream_error: The request could not be completed.",
                }},
            }))
            return 1, False, None, ""

        with (
            mock.patch.dict(os.environ, {"ODKEY_BIN": str(odkey_bin), "ODKEY_DIR": str(pool_dir)}),
            mock.patch("agy_task.runner._execute_turn_proc", side_effect=fake_execute),
            mock.patch("agy_task.runner.get_git_info", return_value=(None, None, None)),
            mock.patch("agy_task.backends.opencode.auto_commit"),
            mock.patch("agy_task.backends.commandcode.auto_commit"),
        ):
            rc = run_headless_agy(
                "oc-upstream-400", "prompt", self.root, runs_dir=self.runs,
                agent="opencode", model="relay/deepseek-v4.1-flash-eco", effort="high",
                guard=True, no_account_check=True,
            )

        self.assertEqual(rc, 1)
        self.assertEqual(calls, ["opencode"])
        data = json.loads((self.runs / "oc-upstream-400" / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(data["latest_status"], "ERROR")
        self.assertNotIn("upstream_error_retries", data)
        self.assertNotIn("opencode_key_switches", data)
        result = json.loads((self.runs / "oc-upstream-400" / "result.json").read_text(encoding="utf-8"))
        self.assertEqual(result["status"], "ERROR")
        self.assertIn("转发服务按内容拒收（upstream_error）", result["error"])
        self.assertIn("最后一条命令：python3 check.py", result["error"])
        self.assertTrue((self.runs / "oc-upstream-400" / "turns" / "001" / "result.json").is_file())
        state = json.loads((pool_dir / "state.json").read_text(encoding="utf-8"))
        self.assertNotIn("cooldown_until", state.get("k1", {}))
        self.assertNotIn("reason", state.get("k1", {}))

    @slow
    def test_upstream_error_reports_truncated_last_command(self):
        from agy_task.runner import run_headless_agy
        subprocess.run(["git", "init"], cwd=self.root, check=True, capture_output=True)
        command = "python3 -c 'print(" + "x" * 240 + ")'"
        calls = []

        def fake_execute(**kwargs):
            calls.append(kwargs["processor"].backend.name)
            kwargs["on_started"]()
            sid = f"ses_cmd{len(calls)}"
            kwargs["processor"].feed_line(json.dumps({
                "type": "tool_use", "sessionID": sid,
                "part": {"type": "tool", "tool": "bash", "callID": "c1",
                         "state": {"status": "completed", "input": {"command": command}}},
            }))
            kwargs["processor"].feed_line(json.dumps({
                "type": "error", "sessionID": sid,
                "error": {"name": "APIError", "data": {
                    "statusCode": 400, "message": "upstream_error: The request could not be completed.",
                }},
            }))
            return 1, False, None, ""

        with (
            mock.patch("agy_task.runner._execute_turn_proc", side_effect=fake_execute),
            mock.patch("agy_task.runner.get_git_info", return_value=(None, None, None)),
            mock.patch("agy_task.backends.opencode.auto_commit"),
        ):
            rc = run_headless_agy(
                "oc-upstream-cmd", "prompt", self.root, runs_dir=self.runs,
                agent="opencode", model="relay/deepseek-v4.1-flash-eco", effort="high",
                guard=True, no_account_check=True,
            )

        self.assertEqual(rc, 1)
        self.assertEqual(calls, ["opencode"])
        result = json.loads((self.runs / "oc-upstream-cmd" / "result.json").read_text(encoding="utf-8"))
        self.assertEqual(result["status"], "ERROR")
        self.assertIn("最后一条命令：", result["error"])
        self.assertIn(command[:200], result["error"])
        self.assertNotIn(command, result["error"])

    @slow
    def test_opencode_concurrency_429_does_not_cooldown_key(self):
        from agy_task.runner import run_headless_agy
        odkey_bin = create_fake_odkey_script(self.root.parent / "fake_odkey_busy.py")
        pool_dir = self.root.parent / "pool-busy"
        pool_dir.mkdir()
        (pool_dir / "k1.key").write_text("sk-fake-busy-one-000001", encoding="utf-8")
        (pool_dir / "k2.key").write_text("sk-fake-busy-two-000002", encoding="utf-8")
        subprocess.run(["git", "init"], cwd=self.root, check=True, capture_output=True)
        calls = []

        def fake_execute(**kwargs):
            agent = kwargs["processor"].backend.name
            calls.append(agent)
            if agent == "opencode":
                kwargs["processor"].feed_line(json.dumps({
                    "type": "error", "sessionID": "ses_busy",
                    "error": {"name": "APIError", "data": {
                        "statusCode": 429, "message": "membership concurrency limit exceeded",
                    }},
                }))
                return 1, False, None, ""
            kwargs["processor"].feed_line(json.dumps({
                "type": "result", "sessionId": "cc_ok", "subtype": "success", "finalText": "done",
            }))
            return 0, False, None, ""

        with (
            mock.patch.dict(os.environ, {"ODKEY_BIN": str(odkey_bin), "ODKEY_DIR": str(pool_dir)}),
            mock.patch("agy_task.runner._execute_turn_proc", side_effect=fake_execute),
            mock.patch("agy_task.runner.get_git_info", return_value=(None, None, None)),
            mock.patch("agy_task.backends.opencode.auto_commit"),
            mock.patch("agy_task.backends.commandcode.auto_commit"),
        ):
            rc = run_headless_agy(
                "oc-busy", "prompt", self.root, runs_dir=self.runs,
                agent="opencode", model="relay/deepseek-v4.1-flash-1214", effort="high",
                guard=True, no_account_check=True,
            )

        self.assertEqual(rc, 0)
        self.assertEqual(calls, ["opencode", "commandcode"])
        state = json.loads((pool_dir / "state.json").read_text(encoding="utf-8"))
        self.assertNotIn("cooldown_until", state.get("k1", {}))
        self.assertEqual(state.get("k1", {}).get("reason"), "busy")
        # Both keys remain immediately pickable.
        pick = subprocess.run(
            [str(odkey_bin), "pick", "--json"],
            env={**os.environ, "ODKEY_DIR": str(pool_dir)},
            capture_output=True, text=True, check=True,
        )
        self.assertIn(json.loads(pick.stdout)["label"], ("k1", "k2"))

    def _resume_run(self, run_id: str, session_dir: Path, review_cwd: Path, *,
                    previous_status: str = "SUCCESS",
                    previous_response: str = "上一轮结论：A1 已确认修复",
                    brief_text: str = "second turn") -> dict:
        from agy_task.runner import run_headless_agy

        run_dir = self.runs / run_id
        turn_dir = run_dir / "turns" / "001"
        turn_dir.mkdir(parents=True)
        (turn_dir / "brief.md").write_text("first turn", encoding="utf-8")
        (turn_dir / "result.json").write_text(
            json.dumps({"status": previous_status, "exit_code": 0, "response": previous_response}),
            encoding="utf-8",
        )
        (run_dir / "run.json").write_text(json.dumps({
            "run_id": run_id, "latest_status": "SUCCESS", "turn_count": 1,
            "conversation_id": "ses_old", "cwd": str(session_dir),
            "session_cwd": str(session_dir), "project": str(session_dir), "agent": "opencode",
            "model": "relay/deepseek-v4.1-flash-eco", "group": "worker",
            "ticket_links": [], "receipt_required": False,
            "brief_tail_options": {"reply_contract": False},
        }), encoding="utf-8")
        captured = {}

        def fake_execute(**kwargs):
            captured["cmd"] = kwargs["cmd"]
            captured["cwd"] = kwargs["cwd"]
            captured["config"] = (run_dir / "opencode-config.json").read_text(encoding="utf-8")
            kwargs["on_started"]()
            kwargs["processor"].feed_line(json.dumps({
                "type": "text", "sessionID": "ses_new",
                "part": {"type": "text", "text": "## Receipt\nConclusion: completed"},
            }))
            return 0, False, None, ""

        with (
            mock.patch("agy_task.runner._execute_turn_proc", side_effect=fake_execute),
            mock.patch("agy_task.runner.get_git_info", return_value=(None, None, None)),
            mock.patch("agy_task.backends.opencode.auto_commit"),
        ):
            run_headless_agy(
                run_id, brief_text, review_cwd, runs_dir=self.runs,
                agent="opencode", model="relay/deepseek-v4.1-flash-eco", effort="high",
                resume_cid="ses_old", turn_num=2, guard=True,
                no_account_check=True, group="worker",
            )
        captured["run_data"] = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
        captured["result"] = json.loads((run_dir / "result.json").read_text(encoding="utf-8"))
        captured["brief"] = (run_dir / "turns" / "002" / "brief.md").read_text(encoding="utf-8")
        return captured

    def test_resume_same_dir_still_uses_session(self):
        session_dir = self.root.parent / "same-session-dir"
        session_dir.mkdir()
        captured = self._resume_run("oc-resume-same", session_dir, session_dir)
        cmd = captured["cmd"]
        self.assertEqual(captured["cwd"], session_dir)
        self.assertEqual(cmd[cmd.index("--dir") + 1], str(session_dir.resolve()))
        self.assertEqual(cmd[cmd.index("-s") + 1], "ses_old")
        self.assertNotIn("## 上一轮你的结论", captured["brief"])

    def test_resume_changed_dir_starts_new_session_with_previous_reply(self):
        session_dir = self.root.parent / "old-session-dir"
        session_dir.mkdir()
        review_cwd = self.root.parent / "review-copy"
        review_cwd.mkdir()
        captured = self._resume_run("oc-resume-new", session_dir, review_cwd)
        cmd = captured["cmd"]
        self.assertEqual(captured["cwd"], review_cwd)
        self.assertEqual(cmd[cmd.index("--dir") + 1], str(review_cwd.resolve()))
        self.assertNotIn("-s", cmd)
        self.assertIn("## 上一轮你的结论", cmd[2])
        self.assertIn("上一轮结论：A1 已确认修复", cmd[2])
        self.assertIn("## 上一轮你的结论", captured["brief"])
        self.assertIn("上一轮结论：A1 已确认修复", captured["brief"])
        self.assertEqual(captured["run_data"]["conversation_id"], "ses_new")
        self.assertEqual(captured["run_data"]["session_cwd"], str(review_cwd.resolve()))
        self.assertEqual(
            captured["run_data"]["resume_new_sessions"],
            [{"turn": 2, "from": str(session_dir), "to": str(review_cwd.resolve())}],
        )
        self.assertEqual(captured["run_data"]["latest_status"], captured["result"]["status"])
        self.assertEqual(captured["run_data"]["latest_status"], "SUCCESS")
        from datetime import datetime
        run_updated = datetime.fromisoformat(captured["run_data"]["updated_at"].replace("Z", "+00:00"))
        result_ended = datetime.fromisoformat(captured["result"]["ended_at"].replace("Z", "+00:00"))
        self.assertGreaterEqual(run_updated, result_ended)

    def test_new_session_permissions_ignore_previous_reply_paths(self):
        session_dir = self.root.parent / "old-session-leak"
        session_dir.mkdir()
        review_cwd = self.root.parent / "review-copy-leak"
        review_cwd.mkdir()
        authorized = "/nonexistent/authorized-453"
        leaked = "/nonexistent/leaked-453"
        captured = self._resume_run(
            "oc-resume-leak", session_dir, review_cwd,
            previous_response=f"上一轮结论：看过目录\nTemp dir: {leaked}/\n继续",
            brief_text=f"Temp dir: {authorized}/\nsecond turn",
        )
        permissions = json.loads(captured["config"])["permission"]["external_directory"]
        self.assertIn(f"{authorized}/*", permissions)
        self.assertEqual(permissions[f"{authorized}/*"], "allow")
        self.assertNotIn(f"{leaked}/*", permissions)

    def test_new_session_handoff_keeps_error_reply_and_marks_status(self):
        session_dir = self.root.parent / "old-session-error"
        session_dir.mkdir()
        review_cwd = self.root.parent / "review-copy-error"
        review_cwd.mkdir()
        captured = self._resume_run(
            "oc-resume-error", session_dir, review_cwd,
            previous_status="ERROR",
            previous_response="上一轮正文：ERROR 时仍留下的结论 X",
        )
        self.assertIn("上一轮终态：ERROR", captured["brief"])
        self.assertIn("上一轮正文：ERROR 时仍留下的结论 X", captured["brief"])


class ExplicitModelGuardTest(unittest.TestCase):
    def test_backend_refuses_missing_model(self):
        from agy_task import runner
        backend = runner.get_backend("opencode")
        with self.assertRaises(ValueError):
            backend.build_cmd("p", None, None, None, None, None, Path("."), Path("."), Path("."))


if __name__ == "__main__":
    unittest.main()
