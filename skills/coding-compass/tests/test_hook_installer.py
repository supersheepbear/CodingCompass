import json
import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

# Add scripts directory to sys.path
SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
import sys
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import importlib.util
spec = importlib.util.spec_from_file_location("agy_task", SCRIPTS_DIR / "agy-task.py")
agy_task = importlib.util.module_from_spec(spec)
try:
    spec.loader.exec_module(agy_task)
except FileNotFoundError:
    agy_task = None

try:
    from .helpers import slow
except ImportError:
    from helpers import slow

HOOKS_DIR = Path(__file__).resolve().parent.parent / "user_hooks"
if str(HOOKS_DIR) not in sys.path:
    sys.path.insert(0, str(HOOKS_DIR))

import after  # noqa: E402
import guard  # noqa: E402
import install  # noqa: E402
import write_checks  # noqa: E402


@slow
class TestHookInstaller(unittest.TestCase):
    def setUp(self):
        if agy_task is None:
            self.fail("agy-task.py does not exist yet")
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_hook_inst_"))
        # Initialize a git repo in temp_dir
        subprocess.run(["git", "init"], cwd=str(self.temp_dir), capture_output=True)

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_install_and_cleanup_fresh(self):
        installer = agy_task.GuardHookInstaller(self.temp_dir)
        installer.install()

        hooks_file = self.temp_dir / ".agents" / "hooks.json"
        self.assertTrue(hooks_file.exists())
        data = json.loads(hooks_file.read_text(encoding="utf-8"))
        self.assertIn("agy-guard", data)
        self.assertIn("PreToolUse", data["agy-guard"])
        self.assertIn("PostInvocation", data["agy-guard"])
        self.assertIn("Stop", data["agy-guard"])

        # Check git exclude
        exclude_file = self.temp_dir / ".git" / "info" / "exclude"
        self.assertTrue(exclude_file.exists())
        exclude_text = exclude_file.read_text(encoding="utf-8")
        self.assertIn(".agents/", exclude_text)

        # Cleanup
        installer.cleanup()
        self.assertFalse(hooks_file.exists())
        exclude_text_after = exclude_file.read_text(encoding="utf-8")
        self.assertNotIn(".agents/", exclude_text_after)

    def test_merge_with_existing_hooks(self):
        agents_dir = self.temp_dir / ".agents"
        agents_dir.mkdir(parents=True, exist_ok=True)
        hooks_file = agents_dir / "hooks.json"
        existing_data = {
            "existing-hook": {
                "PreInvocation": [{"type": "command", "command": "echo 1"}]
            }
        }
        hooks_file.write_text(json.dumps(existing_data), encoding="utf-8")

        installer = agy_task.GuardHookInstaller(self.temp_dir)
        installer.install()

        data = json.loads(hooks_file.read_text(encoding="utf-8"))
        self.assertIn("existing-hook", data)
        self.assertIn("agy-guard", data)

        installer.cleanup()
        self.assertTrue(hooks_file.exists())
        data_after = json.loads(hooks_file.read_text(encoding="utf-8"))
        self.assertIn("existing-hook", data_after)
        self.assertNotIn("agy-guard", data_after)

    def test_overlapping_runs_in_one_workspace(self):
        hooks_file = self.temp_dir / ".agents" / "hooks.json"
        exclude_file = self.temp_dir / ".git" / "info" / "exclude"

        inst1 = agy_task.GuardHookInstaller(self.temp_dir)
        inst1.install()
        self.assertTrue(hooks_file.exists())

        inst2 = agy_task.GuardHookInstaller(self.temp_dir)
        inst2.install()

        # First run finishes: hooks must remain intact for the second run
        inst1.cleanup()
        self.assertTrue(hooks_file.exists(), "hooks.json should remain while second run is active")
        data = json.loads(hooks_file.read_text(encoding="utf-8"))
        self.assertIn("agy-guard", data)
        self.assertIn(".agents/", exclude_file.read_text(encoding="utf-8"))

        # Second run finishes: original state restored (hooks removed)
        inst2.cleanup()
        self.assertFalse(hooks_file.exists(), "hooks.json should be removed when last run exits")
        self.assertNotIn(".agents/", exclude_file.read_text(encoding="utf-8"))

    def test_stale_pid_entry_ignored(self):
        hooks_file = self.temp_dir / ".agents" / "hooks.json"
        refcount_file = self.temp_dir / ".agents" / "guard_refcount.json"

        # Simulate a dead run that crashed and left a refcount file
        agents_dir = self.temp_dir / ".agents"
        agents_dir.mkdir(parents=True, exist_ok=True)
        hooks_file.write_text(json.dumps({"agy-guard": {"test": 1}}), encoding="utf-8")
        refcount_file.write_text(
            json.dumps({
                "instances": {
                    "stale_dead_run": {"pid": 999999, "installed_at": 1000.0}
                },
                "original_state": {
                    "created_agents_dir": True,
                    "created_hooks_file": True,
                    "original_hooks_data": None,
                    "added_to_exclude": True,
                },
            }),
            encoding="utf-8",
        )

        # A new run starts in the same folder
        inst = agy_task.GuardHookInstaller(self.temp_dir)
        inst.install()
        self.assertTrue(hooks_file.exists())

        # When this new run finishes, stale PID 999999 is ignored, so cleanup occurs
        inst.cleanup()
        self.assertFalse(hooks_file.exists(), "hooks.json should be cleaned up as stale PID was ignored")


class TestWriteReminders(unittest.TestCase):
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_write_reminders_"))
        self.state = self.temp_dir / "state"
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=str(self.temp_dir), check=True)
        (self.temp_dir / "src").mkdir()
        (self.temp_dir / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
        (self.temp_dir / "tests").mkdir()
        (self.temp_dir / "tests" / "test_a.py").write_text("", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=str(self.temp_dir), check=True)
        subprocess.run(["git", "-c", "user.email=t@example.com", "-c", "user.name=T",
                        "commit", "-qm", "base"], cwd=str(self.temp_dir), check=True)

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def write_event(self, path, **tool_input):
        return {"hook_event_name": "PostToolUse", "tool_name": "Write", "session_id": "s1",
                "cwd": str(self.temp_dir), "tool_input": {"file_path": str(path), **tool_input}}

    def test_spec_load_reminder_accumulates_with_g7(self):
        content = "importlib.util.spec_from_file_location('m', p)"
        spec = guard.decide({"tool_name": "Write", "tool_input": {"file_path": "tests/test_a.py",
                                                                  "content": content}})["hookSpecificOutput"]
        self.assertIn("Reminder (G10)", spec["additionalContext"])
        self.assertNotIn("permissionDecision", spec)
        for path, text in (("src/a.py", content), ("tests/test_a.py", "import os")):
            self.assertIsNone(guard.decide({"tool_name": "Write", "tool_input": {"file_path": path, "content": text}}))
        config = self.temp_dir / ".config" / "compass" / "local.json"
        config.parent.mkdir(parents=True)
        config.write_text(json.dumps({"schema_version": 1, "hooks": {
            "frozen_paths": [], "supervisor_code_roots": ["/srv/code"]}}), encoding="utf-8")
        both = guard.decide({"tool_name": "Write", "tool_input": {
            "file_path": "/srv/code/tests/test_a.py", "content": content}},
            home=self.temp_dir)["hookSpecificOutput"]
        self.assertIn("Reminder (G7)", both["additionalContext"])
        self.assertIn("Reminder (G10)", both["additionalContext"])
        edits = {"file_path": "tests/test_a.py", "edits": [{"old_string": "", "new_string": content}]}
        self.assertIsNotNone(guard.decide({"tool_name": "MultiEdit", "tool_input": edits}))

    def test_test_growth_counts_untracked_and_reminds_once(self):
        (self.temp_dir / "tests" / "test_new.py").write_text("line\n" * 121, encoding="utf-8")
        event = self.write_event(self.temp_dir / "tests" / "test_new.py", content="line")
        notes = after.decide(event, state=self.state)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("Reminder (A5)", notes)
        self.assertIn("max_test_ratio", notes)
        self.assertIn("non-blocking", notes)
        self.assertNotIn("Ship refuses", notes)
        self.assertNotIn("hard blocking", notes)
        self.assertIsNone(after.decide(event, state=self.state))

    def test_test_growth_silent_below_threshold_and_outside_git(self):
        (self.temp_dir / "tests" / "test_a.py").write_text("line\n" * 50, encoding="utf-8")
        silent = self.write_event(self.temp_dir / "tests" / "test_a.py", new_string="line")
        self.assertIsNone(after.decide(silent, state=self.state))
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp) / "tests"
            folder.mkdir()
            path = folder / "test_b.py"
            path.write_text("line\n" * 200, encoding="utf-8")
            self.assertIsNone(after.decide(
                {"hook_event_name": "PostToolUse", "tool_name": "Write", "session_id": "s2",
                 "tool_input": {"file_path": str(path), "content": ""}}, state=self.state))

    def test_growth_falls_back_to_origin_main(self):
        subprocess.run(["git", "update-ref", "refs/remotes/origin/main", "HEAD"], cwd=str(self.temp_dir),
                       check=True, capture_output=True)
        subprocess.run(["git", "checkout", "-q", "-b", "work"], cwd=str(self.temp_dir), check=True, capture_output=True)
        subprocess.run(["git", "branch", "-D", "main"], cwd=str(self.temp_dir), check=True, capture_output=True)
        (self.temp_dir / "tests" / "test_a.py").write_text("line\n" * 121, encoding="utf-8")
        event = self.write_event(self.temp_dir / "tests" / "test_a.py", new_string="line")
        self.assertIn("Reminder (A5)", after.decide(event, state=self.state)["hookSpecificOutput"]["additionalContext"])

    def test_citations_scan_whole_saved_doc_from_cwd(self):
        docs = self.temp_dir / "docs" / "design"
        docs.mkdir(parents=True)
        (docs / "d.md").write_text("intro broken.py:999\n", encoding="utf-8")
        event = {"hook_event_name": "PostToolUse", "tool_name": "Edit", "session_id": "s1",
                 "cwd": str(self.temp_dir),
                 "tool_input": {"file_path": "docs/design/d.md", "old_string": "intro", "new_string": "new intro"}}
        notes = after.decide(event, state=self.state)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("broken.py:999", notes)

    def test_citation_edges(self):
        docs = self.temp_dir / "docs" / "design"
        docs.mkdir(parents=True)
        (self.temp_dir / "src" / "a.py").write_text("1\n2\n", encoding="utf-8")
        (self.temp_dir / "my code.py").write_text("1\n", encoding="utf-8")
        (self.temp_dir / "中文.py").write_text("1\n", encoding="utf-8")
        (self.temp_dir / "install.sh").write_text("#!/bin/sh\n", encoding="utf-8")
        text = ("ok src/a.py:2; low src/a.py:0; back src/a.py:2-1; space my code.py:1; "
                "cjk 中文.py:1; url https://example.com?q=missing.py:2; port example.com:8080; "
                "proto //example.py:8080; gone src/missing.py:2; range src/a.py:1–9; "
                "sh install.sh:99; zero install.sh:0")
        (docs / "edge.md").write_text(text, encoding="utf-8")
        notes = after.decide(self.write_event(docs / "edge.md"), state=self.state)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("src/a.py:0 (invalid line range)", notes)
        self.assertIn("src/a.py:2-1 (invalid line range)", notes)
        self.assertIn("src/missing.py:2", notes)
        self.assertIn("src/a.py:1–9", notes)
        self.assertIn("install.sh:99 (file has 1 lines)", notes)
        self.assertIn("install.sh:0 (invalid line range)", notes)
        self.assertEqual(notes.count("missing.py:2"), 1)
        for fine in ("src/a.py:2 ", "my code.py:1", "中文.py:1", "example.com:8080", "//example.py:8080"):
            self.assertNotIn(fine, notes)
        (docs / "edge.md").write_text("ok src/a.py:1\n", encoding="utf-8")
        self.assertIsNone(after.decide(self.write_event(docs / "edge.md"), state=self.state))


class TestHookInstallerSettings(unittest.TestCase):
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_hook_settings_"))
        self.home = self.temp_dir / "home"

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_installed_hook_imports_copied_modules_and_blocks_due_retro(self):
        install.install(self.home)
        repo = self.temp_dir / "repo"
        repo.mkdir()
        subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
        subprocess.run(
            ["git", "-C", str(repo), "remote", "add", "origin",
             "https://github.com/org/repo.git"],
            check=True,
            capture_output=True,
        )
        counter = self.home / ".agent-runs" / "_retro" / "counter.json"
        counter.parent.mkdir(parents=True)
        counter.write_text(json.dumps({
            "merged_tickets": [f"org/repo#{n}" for n in range(1, 9)],
        }), encoding="utf-8")
        script = "\n".join((
            "import json, sys",
            "from pathlib import Path",
            f"sys.path.insert(0, {str(self.home / '.claude' / 'hooks')!r})",
            "import guard",
            f"event = {{'tool_name': 'Bash', 'cwd': {str(repo)!r}, 'session_id': 's1',",
            "         'tool_input': {'command': 'python agy-task.py spawn --id x --brief b --cwd . --why w'}}",
            f"out = guard.decide(event, home=Path({str(self.home)!r}))",
            "print(json.dumps(out))",
        ))
        env = {key: os.environ[key] for key in ("PATH",) if key in os.environ}
        env.update({"HOME": str(self.home), "USERPROFILE": str(self.home)})
        res = subprocess.run(
            [sys.executable, "-I", "-c", script], capture_output=True, text=True,
            env=env, cwd=str(self.temp_dir), timeout=30,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        output = json.loads(res.stdout)["hookSpecificOutput"]
        self.assertEqual(output.get("permissionDecision"), "deny")
        self.assertIn("已合并 8 张", output["permissionDecisionReason"])

    def test_install_is_idempotent_and_keeps_settings(self):
        (self.home / ".claude").mkdir(parents=True)
        (self.home / ".claude" / "settings.json").write_text('{"env": {"PAGER": "less"}}', encoding="utf-8")
        self.assertTrue(install.install(self.home))
        self.assertEqual(install.install(self.home), [])
        settings = json.loads((self.home / ".claude" / "settings.json").read_text(encoding="utf-8"))
        self.assertEqual(settings["env"]["PAGER"], "less")
        self.assertEqual(settings["env"]["GIT_TERMINAL_PROMPT"], "0")
        self.assertEqual(len(settings["hooks"]["PermissionRequest"]), 1)
        self.assertIn("guard.py", settings["hooks"]["PreToolUse"][0]["hooks"][0]["command"])
        self.assertEqual(settings["hooks"]["PostToolUse"][0]["matcher"], "*")
        self.assertTrue((self.home / ".claude" / "hooks" / "write_checks.py").exists())
        self.assertTrue(list((self.home / ".claude").glob("settings.json.bak-*")))

    def install_hooks(self, hooks):
        path = self.home / ".claude" / "settings.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"hooks": hooks}), encoding="utf-8")
        install.install(self.home)
        return json.loads(path.read_text(encoding="utf-8"))["hooks"]

    def test_unquoted_existing_hooks_are_recognised(self):
        base = (self.home / ".claude" / "hooks").as_posix()
        interpreter = install.platform_ops.python_command()
        cmd = {name: {"type": "command", "command": f"{interpreter} {base}/{name}.py", "timeout": 20}
               for name in ("guard", "after", "permission")}
        hooks = self.install_hooks({
            "PermissionRequest": [{"matcher": "Bash", "hooks": [cmd["permission"]]}], "PreToolUse": [{"matcher": "Bash", "hooks": [cmd["guard"]]}],
            "PostToolUse": [{"matcher": "Bash|PowerShell", "hooks": [cmd["after"]]}]})
        self.assertEqual(hooks["PermissionRequest"], [{"matcher": "*", "hooks": [cmd["permission"]]}])
        self.assertEqual(hooks["PreToolUse"], [{"matcher": "Bash", "hooks": [cmd["guard"]]}])
        self.assertEqual(hooks["PostToolUse"], [{"matcher": "*", "hooks": [cmd["after"]]}])
        self.assertFalse(install.mentions_script('python "unterminated', Path("guard.py")))
        self.assertEqual(install.install(self.home), [])

    def test_duplicate_installer_copies_collapse(self):
        base = (self.home / ".claude" / "hooks").as_posix()
        interpreter = install.platform_ops.python_command()
        guard = {"type": "command", "command": f"{interpreter} {base}/guard.py", "timeout": 20}
        after = {"type": "command", "command": f"{interpreter} {base}/after.py", "timeout": 20, "extra": 1}
        broad = {name: {"type": "command", "command": f'other-tool "{base}/{name}.py"'} for name in ("guard", "after")}
        read = {"matcher": "Read", "hooks": [{"type": "command", "command": "true"}]}
        hooks = self.install_hooks({
            "PreToolUse": [{"matcher": "Bash", "hooks": [broad["guard"]]}, {"matcher": "Bash", "hooks": [guard]}, {"matcher": "*", "hooks": [{"type": "command", "command": f'{interpreter} "{base}/guard.py"', "timeout": 10}]}],
            "PostToolUse": [{"matcher": "Bash|Read", "hooks": [after, broad["after"]]},
                            {"matcher": "|".join(install.POST_TOOLS), "hooks": [{"type": "command", "command": f'{interpreter} "{base}/after.py"', "timeout": 10}]},
                            read]})
        self.assertEqual(hooks["PreToolUse"], [{"matcher": "Bash", "hooks": [broad["guard"]]}, {"matcher": "*", "hooks": [guard]}])
        self.assertEqual(hooks["PostToolUse"], [
            {"matcher": "Bash|Read", "hooks": [broad["after"]]}, read,
            {"matcher": "*", "hooks": [after]}])
        self.assertEqual(install.install(self.home), [])

    def test_options_env_and_other_launchers_are_left_alone(self):
        base = (self.home / ".claude" / "hooks").as_posix()
        for template in ('python -u "{p}"', 'py -3 "{p}"', 'PYTHONUTF8=1 python "{p}"', 'env PYTHONUTF8=1 python "{p}"',
                         'python "{p}" --extra', 'python "{p}" && echo OTHER', 'python.bat "{p}"'):
            with self.subTest(template=template):
                shutil.rmtree(self.home, ignore_errors=True)
                hook = {"type": "command", "command": template.format(p=f"{base}/guard.py"), "timeout": 20}
                hooks = self.install_hooks({"PreToolUse": [{"matcher": "Bash", "hooks": [hook]}]})
                self.assertEqual(hooks["PreToolUse"], [{"matcher": "Bash", "hooks": [hook]}])
        hooks = self.install_hooks({"PostToolUse": [{"matcher": "Read", "hooks": [{"type": "command", "command": f'other-tool "{base}/after.py"'}]}]})
        self.assertEqual(hooks["PostToolUse"], [{"matcher": "Read", "hooks": [{"type": "command", "command": f'other-tool "{base}/after.py"'}]}])


class TestHookInstallMigration(unittest.TestCase):
    """The installer writes local config, snapshot and marker before replacing hooks."""

    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_hook_migration_"))
        self.home = self.temp_dir / "home"
        self.config_dir = self.home / ".config" / "compass"

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def legacy(self, **hooks):
        return {"schema_version": 1, "hooks": {"frozen_paths": ["/legacy/frozen"], **hooks}}

    def read(self, name):
        return json.loads((self.config_dir / name).read_text(encoding="utf-8"))

    def test_fresh_install_writes_unconfigured_config_and_is_idempotent(self):
        self.assertTrue(install.install(self.home))
        local = self.read("local.json")
        snapshot = self.read("legacy-local.json")
        self.assertEqual(local, snapshot)
        self.assertEqual(local["hooks"]["frozen_paths"], [])
        marker = self.home / ".local" / "lib" / "compass" / "local-required"
        self.assertTrue(marker.is_file())
        hooks = self.home / ".claude" / "hooks"
        self.assertEqual((hooks / "compass_local.py").read_bytes(),
                         (HOOKS_DIR.parent / "scripts" / "compass_local.py").read_bytes())
        self.assertEqual(install.install(self.home), [])
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(self.config_dir.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE((self.config_dir / "local.json").stat().st_mode), 0o600)

    def test_migration_fills_missing_keys_and_keeps_user_values_and_first_snapshot(self):
        self.config_dir.mkdir(parents=True)
        user = {"schema_version": 1, "hooks": {"frozen_paths": ["/user/frozen"]},
                "accounts": {"premium_accounts": []}}
        (self.config_dir / "local.json").write_text(json.dumps(user), encoding="utf-8")
        legacy = {"schema_version": 1,
                  "hooks": {"frozen_paths": ["/legacy/frozen"], "supervisor_code_roots": ["/legacy/code"]},
                  "accounts": {"premium_accounts": ["legacy-premium"]},
                  "agents": {"codex": {"profiles": ["fake-profile"]}}}
        install.install(self.home, legacy_values=legacy)
        local = self.read("local.json")
        self.assertEqual(local["hooks"]["frozen_paths"], ["/user/frozen"])
        self.assertEqual(local["hooks"]["supervisor_code_roots"], ["/legacy/code"])
        self.assertEqual(local["accounts"]["premium_accounts"], [])
        self.assertEqual(local["agents"]["codex"]["profiles"], ["fake-profile"])
        self.assertEqual(self.read("legacy-local.json"), local)
        first_snapshot = (self.config_dir / "legacy-local.json").read_bytes()
        install.install(self.home, legacy_values={**legacy, "ops": {"state_dir": "~/other"}})
        self.assertEqual((self.config_dir / "legacy-local.json").read_bytes(), first_snapshot)

    def test_old_hooks_without_migration_input_refuse_before_touching_settings(self):
        hooks = self.home / ".claude" / "hooks"
        hooks.mkdir(parents=True)
        (hooks / "guard.py").write_text("old", encoding="utf-8")
        settings = self.home / ".claude" / "settings.json"
        settings.write_text('{"hooks": {"PreToolUse": []}}', encoding="utf-8")
        with self.assertRaises(install.InstallError):
            install.install(self.home)
        self.assertEqual(settings.read_text(encoding="utf-8"), '{"hooks": {"PreToolUse": []}}')
        self.assertEqual((self.home / ".claude" / "hooks" / "guard.py").read_text(encoding="utf-8"), "old")
        self.assertFalse((self.config_dir / "local.json").exists())

    def test_invalid_migration_input_without_frozen_paths_is_rejected(self):
        with self.assertRaises(install.InstallError):
            install.install(self.home, legacy_values={"schema_version": 1, "hooks": {}})
        self.assertFalse((self.config_dir / "local.json").exists())

    def test_legacy_input_cli_and_its_error_exit_code(self):
        data = self.legacy(accounts={"premium_accounts": ["fake-premium"]})
        source = self.temp_dir / "legacy.json"
        source.write_text(json.dumps(data), encoding="utf-8")
        res = subprocess.run(
            [sys.executable, str(HOOKS_DIR / "install.py"), "--home", str(self.home),
             "--legacy-input", str(source)], capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(self.read("local.json")["hooks"]["frozen_paths"], ["/legacy/frozen"])
        bad = self.temp_dir / "bad.json"
        bad.write_text("{not json", encoding="utf-8")
        res = subprocess.run(
            [sys.executable, str(HOOKS_DIR / "install.py"), "--home", str(self.home),
             "--legacy-input", str(bad)], capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(res.returncode, 1)

    def test_migrated_profiles_and_accounts_feed_public_runtime_entry(self):
        models = {
            name: {"account": f"fake-account-{index}"}
            for index, name in enumerate((
                "gemini-4-carbon-medium", "gemini-4-carbon-high",
                "gemini-4-argon-medium", "gemini-4-argon-high",
                "claude-opus-5-5-high", "claude-sonnet-5-5-high",
            ), start=1)
        }
        legacy = {
            "schema_version": 1,
            "hooks": {"frozen_paths": []},
            "agents": {"codex": {"profiles": ["fake-profile-1", "fake-profile-2"]},
                       "agy": {"models": models}},
        }
        install.install(self.home, legacy_values=legacy)
        codex_home = self.temp_dir / "codex-empty"
        codex_home.mkdir()
        env = {k: v for k, v in os.environ.items()
               if k not in ("CODEX_FAILOVER_FALLBACK_PROFILES", "CODING_COMPASS_TEST")}
        env.update({"HOME": str(self.home), "USERPROFILE": str(self.home),
                    "CODEX_HOME": str(codex_home)})
        script = (
            "import json, sys; "
            f"sys.path.insert(0, {str(SCRIPTS_DIR)!r}); "
            "from agy_task import agent_config; "
            "print(json.dumps({'limits': agent_config.get_agent_limits('codex')['profiles'], "
            "'models': agent_config.load_agent_config()['agents']['agy']['models']}))"
        )
        res = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True,
                             timeout=60, env=env)
        self.assertEqual(res.returncode, 0, res.stderr)
        observed = json.loads(res.stdout)
        self.assertEqual(observed["limits"], ["fake-profile-1", "fake-profile-2"])
        for name, entry in models.items():
            self.assertEqual(observed["models"][name]["account"], entry["account"])

    def _plant_old_install(self):
        hooks = self.home / ".claude" / "hooks"
        hooks.mkdir(parents=True)
        (hooks / "guard.py").write_text("old", encoding="utf-8")
        settings = self.home / ".claude" / "settings.json"
        settings.write_text('{"hooks": {"PreToolUse": []}}', encoding="utf-8")
        return settings

    def test_old_install_rejects_migration_without_ops_state_dir(self):
        settings = self._plant_old_install()
        legacy = {"schema_version": 1, "hooks": {"frozen_paths": []}}
        with self.assertRaises(install.InstallError) as caught:
            install.install(self.home, legacy_values=legacy)
        self.assertIn("ops.state_dir", str(caught.exception))
        self.assertEqual(settings.read_text(encoding="utf-8"), '{"hooks": {"PreToolUse": []}}')
        self.assertEqual((self.home / ".claude" / "hooks" / "guard.py").read_text(encoding="utf-8"), "old")
        self.assertFalse((self.config_dir / "local.json").exists())
        self.assertFalse((self.config_dir / "legacy-local.json").exists())

    def test_old_install_accepts_migration_with_ops_state_dir(self):
        self._plant_old_install()
        legacy = {"schema_version": 1, "hooks": {"frozen_paths": []},
                  "ops": {"state_dir": "~/old-ops"}}
        self.assertTrue(install.install(self.home, legacy_values=legacy))
        self.assertEqual(self.read("local.json")["ops"]["state_dir"], "~/old-ops")

    def test_bad_profiles_type_is_rejected_before_any_config_write(self):
        legacy = {"schema_version": 1, "hooks": {"frozen_paths": []},
                  "agents": {"codex": {"profiles": "not-a-list"}}}
        with self.assertRaises(install.InstallError) as caught:
            install.install(self.home, legacy_values=legacy)
        self.assertIn("agents.codex.profiles", str(caught.exception))
        self.assertFalse((self.config_dir / "local.json").exists())
        self.assertFalse((self.config_dir / "legacy-local.json").exists())

    def test_concurrent_install_is_refused_without_removing_the_lock(self):
        libdir = self.home / ".local" / "lib" / "compass"
        libdir.mkdir(parents=True)
        lock_path = libdir / "install.lock"
        with open(lock_path, "a+b") as held:
            self.assertTrue(install._try_lock(held))
            with self.assertRaises(install.InstallError):
                install.install(self.home)
            self.assertTrue(lock_path.exists())
            install._unlock(held)


class TestHookPayloads(unittest.TestCase):
    def test_bad_payloads_exit_zero(self):
        cases = [
            ("guard", "[]"),
            ("after", "[]"),
            ("guard", '{"tool_name":"Write","tool_input":{"file_path":"tests/a.py","edits":42}}'),
            ("after", '{"tool_name":"Write","tool_input":{"file_path":"docs/design/x.md","edits":42}}'),
        ]
        for name, payload in cases:
            with self.subTest(name=name, payload=payload):
                res = subprocess.run([sys.executable, str(HOOKS_DIR / f"{name}.py")], input=payload,
                                     capture_output=True, text=True, timeout=30)
                self.assertEqual(res.returncode, 0, res.stderr)


if __name__ == "__main__":
    unittest.main()
