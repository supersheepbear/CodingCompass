"""Local configuration reader and runtime wiring tests."""

import contextlib
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
TESTS_DIR = Path(__file__).resolve().parent
for _path in (SCRIPTS_DIR, TESTS_DIR):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import compass_local
from agy_task import accounts, agent_config, spawn_checks
from model_config_fixtures import build_model_config

PREFLIGHT_COMMAND = '''python -c "import os,subprocess,sys; from pathlib import Path; root=Path('.venv'); p=root / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python'); sys.exit(0 if not root.is_dir() else subprocess.call([str(p.resolve()),'-m','pytest','--version']))"'''


def write_local(home: Path, document: dict) -> Path:
    path = home / ".config" / "compass" / "local.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


class LocalReaderTest(unittest.TestCase):
    def setUp(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.home = Path(holder.name) / "home"
        self.home.mkdir()

    def test_missing_files_and_no_marker_is_a_new_machine(self):
        self.assertEqual(compass_local.load_local_config(self.home), {})

    def test_installed_marker_without_files_reports_loss(self):
        marker = self.home / ".local" / "lib" / "compass" / "local-required"
        marker.parent.mkdir(parents=True)
        marker.write_text("", encoding="utf-8")
        with self.assertRaisesRegex(compass_local.LocalConfigError, "installed local configuration is missing"):
            compass_local.load_local_config(self.home)

    def test_main_file_wins_whole_document_over_snapshot(self):
        write_local(self.home, {"schema_version": 1, "accounts": {"premium_accounts": []}})
        snapshot = self.home / ".config" / "compass" / "legacy-local.json"
        snapshot.parent.mkdir(parents=True, exist_ok=True)
        snapshot.write_text(json.dumps({"schema_version": 1, "accounts": {"premium_accounts": ["old@x"]}}),
                             encoding="utf-8")
        with contextlib.redirect_stderr(io.StringIO()) as warnings:
            self.assertEqual(compass_local.load_local_config(self.home)["accounts"]["premium_accounts"], [])
        self.assertEqual(warnings.getvalue(), "")

    def test_snapshot_is_used_only_when_main_file_is_absent(self):
        snapshot = self.home / ".config" / "compass" / "legacy-local.json"
        snapshot.parent.mkdir(parents=True, exist_ok=True)
        snapshot.write_text(json.dumps({"schema_version": 1, "notify": {"topic_file": "~/ntfy"}}),
                            encoding="utf-8")
        with contextlib.redirect_stderr(io.StringIO()) as warnings:
            self.assertEqual(compass_local.load_local_config(self.home)["notify"]["topic_file"], "~/ntfy")
            self.assertEqual(compass_local.load_local_config(self.home)["notify"]["topic_file"], "~/ntfy")
        self.assertEqual(warnings.getvalue().count("仍在快照模式"), 1)
        snapshot.write_text('{"schema_version": 1, "notify": {"topic_file": "~/changed"}}', encoding="utf-8")
        with contextlib.redirect_stderr(io.StringIO()) as warnings:
            self.assertEqual(compass_local.load_local_config(self.home)["notify"]["topic_file"], "~/changed")
        self.assertEqual(warnings.getvalue(), "")

    def test_broken_main_file_never_falls_back_to_snapshot(self):
        write_local(self.home, {"schema_version": 1})
        main = self.home / ".config" / "compass" / "local.json"
        main.write_text("{bad", encoding="utf-8")
        (main.parent / "legacy-local.json").write_text('{"schema_version": 1}', encoding="utf-8")
        with self.assertRaisesRegex(compass_local.LocalConfigError, "invalid JSON"):
            compass_local.load_local_config(self.home)

    def test_schema_version_is_required_and_integer(self):
        for document in ({}, {"schema_version": True}, {"schema_version": "1"}, {"schema_version": 2}):
            with self.subTest(document=document):
                write_local(self.home, document)
                with self.assertRaisesRegex(compass_local.LocalConfigError, "schema_version"):
                    compass_local.load_local_config(self.home)

    def test_local_path_expands_only_against_the_given_home(self):
        other = Path("/tmp/not-the-real-home")
        self.assertEqual(compass_local.local_path("~/topic", self.home), self.home / "topic")
        self.assertEqual(compass_local.local_path("/abs/path", self.home), Path("/abs/path"))
        for value in ("relative/topic", "", "   ", "~", "~user/topic"):
            with self.subTest(value=value), self.assertRaises(compass_local.LocalConfigError):
                compass_local.local_path(value, self.home)
        self.assertNotEqual(compass_local.local_path("~/topic", self.home), other / "topic")


class LocalAgentConfigTest(unittest.TestCase):
    def setUp(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.root = Path(holder.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.cfg = build_model_config()
        self.config_path = self.root / "agents.json"
        self.config_path.write_text(json.dumps(self.cfg), encoding="utf-8")

    def test_local_agents_and_connections_apply_without_exposing_other_sections(self):
        write_local(self.home, {
            "schema_version": 1,
            "agents": {
                "codex": {"profiles": ["local-a", "local-b"]},
                "agy": {"models": {"model-c": {"account": "local-account"}}},
            },
            "connections": {"codex": {"profile": "local-profile"}},
            "roles": {"worker": "agy/model-c"},
        })
        with mock.patch.dict(os.environ, {"HOME": str(self.home)}, clear=False):
            loaded = agent_config.load_agent_config(self.config_path)
        self.assertEqual(loaded["agents"]["codex"]["profiles"], ["local-a", "local-b"])
        self.assertEqual(loaded["agents"]["agy"]["models"]["model-c"]["account"], "local-account")
        self.assertEqual(loaded["connections"]["codex"]["profile"], "local-profile")
        self.assertEqual(loaded["roles"]["worker"], "agy/model-c")

    def test_local_account_tier_is_not_an_allowed_override(self):
        write_local(self.home, {
            "schema_version": 1,
            "agents": {"agy": {"models": {"model-c": {"account_tier": "premium"}}}},
        })
        with mock.patch.dict(os.environ, {"HOME": str(self.home)}, clear=False):
            with self.assertRaisesRegex(ValueError, "account_tier"):
                agent_config.load_agent_config(self.config_path)

    def test_max_parallel_tickets_defaults_and_local_override(self):
        repo_config = SCRIPTS_DIR.parent / "agents" / "agents.json"
        self.assertEqual(agent_config.get_max_parallel_tickets(repo_config, local_overrides={}), 5)
        write_local(self.home, {"schema_version": 1, "max_parallel_tickets": 4})
        with mock.patch.dict(os.environ, {"HOME": str(self.home)}, clear=False):
            self.assertEqual(agent_config.load_agent_config(self.config_path)["max_parallel_tickets"], 4)
        for bad in (0, -1, "4", True, 4.0):
            with self.subTest(value=bad):
                write_local(self.home, {"schema_version": 1, "max_parallel_tickets": bad})
                with mock.patch.dict(os.environ, {"HOME": str(self.home)}, clear=False):
                    with self.assertRaisesRegex(ValueError, "max_parallel_tickets"):
                        agent_config.load_agent_config(self.config_path)
        self.cfg["max_parallel_tickets"] = 0
        self.config_path.write_text(json.dumps(self.cfg), encoding="utf-8")
        with mock.patch.dict(os.environ, {"HOME": str(self.home)}, clear=False):
            with self.assertRaisesRegex(ValueError, "max_parallel_tickets"):
                agent_config.load_agent_config(self.config_path, local_overrides={})

    def test_agent_max_parallel_default_and_local_override(self):
        repo_config = SCRIPTS_DIR.parent / "agents" / "agents.json"
        self.assertEqual(
            agent_config.load_agent_config(repo_config, local_overrides={})["agents"]["codex"]["max_parallel"], 12)
        write_local(self.home, {"schema_version": 1, "agents": {"codex": {"max_parallel": 12}}})
        with mock.patch.dict(os.environ, {"HOME": str(self.home)}, clear=False):
            loaded = agent_config.load_agent_config(self.config_path)
            self.assertEqual(loaded["agents"]["codex"]["max_parallel"], 12)
            self.assertEqual(agent_config.get_agent_limits("codex", self.config_path)["max_parallel"], 12)
        write_local(self.home, {"schema_version": 1, "agents": {"agy": {"max_parallel": 9}}})
        with mock.patch.dict(os.environ, {"HOME": str(self.home)}, clear=False):
            self.assertEqual(agent_config.load_agent_config(self.config_path)["agents"]["agy"]["max_parallel"], 9)

    def test_agent_max_parallel_bad_values_exit_2(self):
        from helpers_cmd import run_cli

        for bad in (0, -1, "10", True, 10.0):
            with self.subTest(value=bad):
                write_local(self.home, {"schema_version": 1, "agents": {"codex": {"max_parallel": bad}}})
                with mock.patch.dict(os.environ, {"HOME": str(self.home),
                        "AGY_TASK_AGENTS_CONFIG": str(self.config_path)}):
                    with self.assertRaisesRegex(ValueError, "agents.codex.max_parallel"):
                        agent_config.load_agent_config(self.config_path)
                    result = run_cli(["roles"])
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("local override agents.codex.max_parallel", result.stderr)
                self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)

    def test_explicit_empty_overrides_do_not_read_home(self):
        write_local(self.home, {"schema_version": 1})
        (self.home / ".config" / "compass" / "local.json").write_text("{bad", encoding="utf-8")
        with mock.patch.dict(os.environ, {"HOME": str(self.home)}, clear=False):
            loaded = agent_config.load_agent_config(self.config_path, local_overrides={})
        self.assertEqual(loaded["agents"]["codex"], self.cfg["agents"]["codex"])
        with mock.patch.dict(os.environ, {"HOME": str(self.home)}, clear=False):
            with self.assertRaises(compass_local.LocalConfigError):
                agent_config.load_agent_config(self.config_path)

    def test_local_model_choices_and_effort_reach_roles_and_spawn(self):
        from agy_task import build_parser, cmd_spawn, fallback, model_policy, review_snapshot

        config_path = SCRIPTS_DIR.parent / "agents" / "agents.json"
        baseline = agent_config.load_agent_config(config_path, local_overrides={})
        env = {"HOME": str(self.home), "AGY_TASK_AGENTS_CONFIG": str(config_path)}
        with mock.patch.dict(os.environ, env, clear=False):
            self.assertEqual(agent_config.load_agent_config(), baseline)
            write_local(self.home, {"schema_version": 1})
            self.assertEqual(agent_config.load_agent_config(), baseline)
            frozen = review_snapshot.build_review_snapshot(baseline, "high", "before-local")
            reviewer = "codex/gpt-6.1-sol"
            write_local(self.home, {
                "schema_version": 1,
                "roles": {"reviewer": reviewer, "round1_reviewers": [reviewer],
                          "pr_writer": "codex/gpt-6-luna"},
                "task_fallbacks": {"worker": [reviewer]},
                "call_aliases": {"local-reviewer": reviewer},
                "smoke_targets": {"codex": "codex/gpt-6-luna"},
                "repair_diagnosis": {"seats": [reviewer] * 3, "synthesis": "codex/gpt-6-luna"},
                "agents": {"codex": {"default_model": "gpt-6.1-sol",
                                      "models": {"gpt-6.1-sol": {"effort": "max"}}}},
            })
            loaded = agent_config.load_agent_config()
            self.assertEqual(loaded["roles"]["pr_writer"], "codex/gpt-6-luna")
            self.assertEqual(model_policy.resolve_task_role(loaded, "codex/gpt-6-luna"), "pr_writer")
            self.assertEqual(loaded["task_fallbacks"]["worker"], [reviewer])
            self.assertEqual(fallback.find_qualifying_fallback_model(
                "opencode", "relay/deepseek-v4.1-flash-1214", task_role="worker")[2]["effort"], "max")
            self.assertEqual(loaded["call_aliases"]["local-reviewer"], reviewer)
            self.assertEqual(loaded["smoke_targets"]["codex"], "codex/gpt-6-luna")
            self.assertEqual(loaded["repair_diagnosis"]["seats"], [reviewer] * 3)
            self.assertEqual(loaded["repair_diagnosis"]["synthesis"], "codex/gpt-6-luna")
            self.assertEqual(agent_config.resolve_agent_model("codex")[:2], ("codex", "gpt-6.1-sol"))
            self.assertEqual(frozen["ordered_lineup"], baseline["roles"]["round1_reviewers"])
            for agent, info in loaded["agents"].items():
                for model in info["models"]:
                    for role in model_policy.TASK_ROLES:
                        if role == "architecture_reviewer" and info["models"][model]["review_class"] != "strong":
                            with self.assertRaisesRegex(ValueError, "strong"):
                                model_policy.resolve_task_role(loaded, f"{agent}/{model}", explicit=role)
                            continue
                        self.assertEqual(model_policy.resolve_task_role(
                            loaded, f"{agent}/{model}", explicit=role), role)
            result = subprocess.run(
                [sys.executable, str(SCRIPTS_DIR / "agy-task.py"), "roles", "--json"],
                capture_output=True, text=True, check=True,
            )
            self.assertEqual(json.loads(result.stdout)["reviewer"], reviewer)
            runs = self.root / "runs"
            brief = self.root / "brief.md"
            brief.write_text("Investigate local settings\n", encoding="utf-8")
            args = build_parser().parse_args([
                "spawn", "--id", "local-choice", "--brief", str(brief),
                "--cwd", str(self.root), "--runs-dir", str(runs),
                "--agent", "local-reviewer", "--group", "investigation", "--why", "test",
                "--no-brief-check", "--no-account-check", "--foreground",
            ])
            with (mock.patch("agy_task.spawn.run_headless_agy", return_value=0),
                  mock.patch("agy_task.concurrency.check_spawn_concurrency", return_value=(True, None)),
                  mock.patch("agy_task.spawn_checks.platform_ops.temp_dir", return_value=self.root / "temp"),
                  contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as exited):
                cmd_spawn(args)
            self.assertEqual(exited.exception.code, 0)
            metadata = json.loads((runs / "local-choice" / "run.json").read_text(encoding="utf-8"))
            self.assertEqual((metadata["agent"], metadata["model"], metadata["effort"]),
                             ("codex", "gpt-6.1-sol", "max"))
            # A file edit is picked up by the next load, without a process restart.
            write_local(self.home, {"schema_version": 1})
            self.assertEqual(agent_config.load_agent_config(), baseline)

    def test_local_strong_seat_rejects_deepseek(self):
        config_path = SCRIPTS_DIR.parent / "agents" / "agents.json"
        deepseek = "opencode/relay/deepseek-v4.1-flash-eco"
        for roles in ({"reviewer": deepseek}, {"round1_reviewers": [deepseek]},
                      {"architecture_reviewer": deepseek}, {"strong_models": [deepseek]}):
            with self.subTest(roles=roles):
                write_local(self.home, {"schema_version": 1, "roles": roles})
                with mock.patch.dict(os.environ, {"HOME": str(self.home)}, clear=False):
                    with self.assertRaisesRegex(ValueError, "strong"):
                        agent_config.load_agent_config(config_path)

    def test_local_structural_and_architecture_strong_floors(self):
        config_path = SCRIPTS_DIR.parent / "agents" / "agents.json"
        strong = "codex/gpt-6.2-sol"
        for weak in ("codex/gpt-6-luna", "opencode/relay/deepseek-v4.1-flash-eco"):
            for overrides in (
                {"roles": {"fallback_architecture_reviewers": [strong, weak]}},
                {"task_fallbacks": {"architecture_reviewer": [strong, weak]}},
            ):
                with self.subTest(overrides=overrides):
                    write_local(self.home, {"schema_version": 1, **overrides})
                    with mock.patch.dict(os.environ, {"HOME": str(self.home)}):
                        with self.assertRaisesRegex(ValueError, "strong"):
                            agent_config.load_agent_config(config_path)
            write_local(self.home, {"schema_version": 1, "roles": {
                "round1_reviewers_structural": [strong, weak]}})
            with mock.patch.dict(os.environ, {"HOME": str(self.home)}):
                agent_config.load_agent_config(config_path)
            write_local(self.home, {"schema_version": 1, "roles": {
                "round1_reviewers_structural": [weak, weak]}})
            with mock.patch.dict(os.environ, {"HOME": str(self.home)}):
                with self.assertRaisesRegex(ValueError, "strong"):
                    agent_config.load_agent_config(config_path)
        write_local(self.home, {"schema_version": 1, "roles": {
            "round1_reviewers_structural": [strong, strong]}})
        with mock.patch.dict(os.environ, {"HOME": str(self.home)}):
            agent_config.load_agent_config(config_path)

    def test_local_seat_chain_updates_permissions_and_new_snapshot(self):
        from agy_task import review_snapshot

        frozen = review_snapshot.build_review_snapshot(self.cfg, "high", "before")
        write_local(self.home, {"schema_version": 1,
            "roles": {"seat_fallbacks": {"codex/model-a": ["agy/model-a"]}},
            "task_fallbacks": {"reviewer": ["agy/model-a"]}})
        with mock.patch.dict(os.environ, {"HOME": str(self.home)}):
            loaded = agent_config.load_agent_config(self.config_path)
        rules = loaded["replacement_rules"]["codex/model-a"]
        self.assertEqual(rules, {"agy/model-a": {"allowed": True, "require_basis": True}})
        snapshot = review_snapshot.build_review_snapshot(loaded, "high", "after")
        self.assertEqual(snapshot["fallback_reviewers"], ["agy/model-a"])
        self.assertEqual(snapshot["replacement_rules"]["codex/model-a"], rules)
        self.assertEqual(frozen["fallback_reviewers"], ["codex/model-b"])
        # A new strong candidate gets a rule without editing the repository.
        write_local(self.home, {"schema_version": 1, "roles": {
            "seat_fallbacks": {"agy/model-a": ["codex/model-a"]}}})
        with mock.patch.dict(os.environ, {"HOME": str(self.home)}):
            loaded = agent_config.load_agent_config(self.config_path)
        rules = loaded["replacement_rules"]["agy/model-a"]
        self.assertEqual(rules["codex/model-a"], {"allowed": True, "require_basis": True})

    def make_branch_repo(self):
        repo = self.root / "branch-repo"
        repo.mkdir()
        subprocess.run(["git", "-C", str(repo), "init", "-b", "test-branch"],
                       check=True, capture_output=True)
        env = {**os.environ, "GIT_AUTHOR_NAME": "test", "GIT_AUTHOR_EMAIL": "t@t",
               "GIT_COMMITTER_NAME": "test", "GIT_COMMITTER_EMAIL": "t@t"}
        subprocess.run(["git", "-C", str(repo), "commit", "--allow-empty", "-m", "init"],
                       check=True, capture_output=True, env=env)
        return repo, "test-branch"

    def test_local_replacement_rules_and_weak_seat_fallback_refuse_through_cli(self):
        from helpers_cmd import run_cli

        branch_repo, branch = self.make_branch_repo()
        cases = [
            ({"replacement_rules": {}}, "放行规则由 roles.seat_fallbacks 和模型强弱属性推出，本机不能单独设置"),
            ({"roles": {"seat_fallbacks": {"codex/model-a": ["opencode/model-b"]}}}, "opencode/model-b"),
        ]
        for overrides, message in cases:
            with self.subTest(overrides=overrides):
                write_local(self.home, {"schema_version": 1, **overrides})
                with mock.patch.dict(os.environ, {"HOME": str(self.home),
                        "AGY_TASK_AGENTS_CONFIG": str(self.config_path)}):
                    with self.assertRaisesRegex(ValueError, message):
                        agent_config.load_agent_config()
                    for command in (["roles", "--json"], ["models"],
                                    ["ship", "--dry-run", "--large", "--base", "HEAD",
                                     "--branch", branch, "--cwd", str(branch_repo)]):
                        with self.subTest(command=command), \
                                mock.patch("agy_task.ship.ensure_delete_branch_on_merge", return_value=None), \
                                mock.patch("agy_task.ship.check_retro_reminder"):
                            result = run_cli(command)
                        self.assertEqual(result.returncode, 2, result.stderr)
                        self.assertIn(message, result.stderr)
                        self.assertNotIn("Traceback", result.stderr)
                        self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)

    def test_cli_config_errors_are_distinct_from_program_errors(self):
        from agy_task.cli import main
        from helpers_cmd import run_cli

        with mock.patch.dict(os.environ, {"HOME": str(self.home),
                "AGY_TASK_AGENTS_CONFIG": str(self.config_path)}):
            for contents, message in (("{bad", "invalid JSON"),
                                      ('{"schema_version": 2}', "schema_version")):
                path = write_local(self.home, {"schema_version": 1})
                path.write_text(contents, encoding="utf-8")
                result = run_cli(["models"])
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn(message, result.stderr)
                self.assertEqual(len(result.stderr.splitlines()), 1)
            path.unlink()
            for contents in ("{bad", '{"agents": {}}'):
                self.config_path.write_text(contents, encoding="utf-8")
                result = run_cli(["models"])
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
            self.config_path.unlink()
            self.assertEqual(run_cli(["models"]).returncode, 2)
        for error in (ValueError("program bug"), RuntimeError("program bug")):
            with self.subTest(error=error), mock.patch("agy_task.cli.cmd_models", side_effect=error):
                with self.assertRaisesRegex(type(error), "program bug"):
                    main(["models"])

    def test_local_worker_chain_reaches_second_hop(self):
        from agy_task import fallback

        write_local(self.home, {"schema_version": 1, "task_fallbacks": {
            "worker": ["agy/model-c", "codex/model-b"]}})
        with mock.patch.dict(os.environ, {"HOME": str(self.home)}):
            first = fallback.find_qualifying_fallback_model(
                "codex", "model-a", self.config_path, task_role="worker")
            self.assertEqual(first[:2], ("agy", "model-c"))
            second = fallback.find_qualifying_fallback_model(
                *first[:2], self.config_path, task_role="worker")
            self.assertEqual(second[:2], ("codex", "model-b"))
            self.assertIsNone(fallback.find_qualifying_fallback_model(
                *second[:2], self.config_path, task_role="worker"))

    def test_local_roles_cli_rejects_invalid_model_without_traceback(self):
        write_local(self.home, {"schema_version": 1, "roles": {"worker": "codex/unknown"}})
        with mock.patch.dict(os.environ, {"HOME": str(self.home),
                "AGY_TASK_AGENTS_CONFIG": str(self.config_path)}):
            result = subprocess.run([sys.executable, str(SCRIPTS_DIR / "agy-task.py"), "roles", "--json"],
                                    capture_output=True, text=True)
        self.assertEqual(result.returncode, 2)
        self.assertIn("local override roles.worker", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(result.stdout, "")

    def test_local_unknown_model_reports_its_key(self):
        cases = [
            ({"roles": {"worker": "codex/unknown"}}, "roles.worker"),
            ({"roles": {"seat_fallbacks": {"codex/unknown": []}}}, "roles.seat_fallbacks.codex/unknown"),
            ({"task_fallbacks": {"worker": ["codex/unknown"]}}, "task_fallbacks.worker[0]"),
            ({"call_aliases": {"local": "codex/unknown"}}, "call_aliases.local"),
            ({"smoke_targets": {"codex": "codex/unknown"}}, "smoke_targets.codex"),
            ({"repair_diagnosis": {"synthesis": "codex/unknown"}}, "repair_diagnosis.synthesis"),
            ({"agents": {"codex": {"default_model": "unknown"}}}, "agents.codex.default_model"),
            ({"agents": {"codex": {"models": {"unknown": {"effort": "high"}}}}}, "agents.codex.models.unknown"),
        ]
        for overrides, key in cases:
            with self.subTest(key=key):
                write_local(self.home, {"schema_version": 1, **overrides})
                with mock.patch.dict(os.environ, {"HOME": str(self.home)}, clear=False):
                    with self.assertRaises(ValueError) as error:
                        agent_config.load_agent_config(self.config_path)
                self.assertIn("local override " + key, str(error.exception))



class LocalAccountTiersTest(unittest.TestCase):
    def setUp(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.home = Path(holder.name) / "home"
        self.home.mkdir()

    def test_missing_accounts_section_refuses_when_selection_needs_it(self):
        write_local(self.home, {"schema_version": 1})
        with mock.patch.dict(os.environ, {"HOME": str(self.home)}, clear=False):
            with self.assertRaisesRegex(ValueError, "accounts"):
                accounts.load_account_tiers()

    def test_explicit_empty_premium_list_is_a_real_empty_list(self):
        write_local(self.home, {"schema_version": 1, "accounts": {"premium_accounts": []}})
        with mock.patch.dict(os.environ, {"HOME": str(self.home)}, clear=False):
            self.assertEqual(accounts.load_account_tiers(), {"premium_accounts": []})


class ProfilePriorityTest(unittest.TestCase):
    def setUp(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.root = Path(holder.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.codex_home = self.root / "codex"
        self.codex_home.mkdir()
        self.cfg = build_model_config()
        self.config_path = self.root / "agents.json"
        self.config_path.write_text(json.dumps(self.cfg), encoding="utf-8")

    def patch_home(self):
        return mock.patch.dict(os.environ, {
            "HOME": str(self.home), "CODEX_HOME": str(self.codex_home),
        }, clear=False)

    def write_legacy(self, profiles):
        (self.codex_home / "failover.toml").write_text(
            f"fallback_profiles = {json.dumps(profiles)}\n", encoding="utf-8")

    def test_environment_beats_local_and_legacy(self):
        write_local(self.home, {"schema_version": 1, "agents": {"codex": {"profiles": ["local-a"]}}})
        self.write_legacy(["legacy-a"])
        with self.patch_home(), mock.patch.dict(
                os.environ, {"CODEX_FAILOVER_FALLBACK_PROFILES": "env-1, env-2, env-1"}, clear=False):
            self.assertEqual(agent_config.get_agent_limits("codex", self.config_path)["profiles"],
                             ["env-1", "env-2"])

    def test_empty_environment_falls_through_to_local_list(self):
        write_local(self.home, {"schema_version": 1, "agents": {"codex": {"profiles": ["local-a"]}}})
        self.write_legacy(["legacy-a"])
        with self.patch_home(), mock.patch.dict(
                os.environ, {"CODEX_FAILOVER_FALLBACK_PROFILES": " , "}, clear=False):
            self.assertEqual(agent_config.get_agent_limits("codex", self.config_path)["profiles"], ["local-a"])

    def test_explicit_empty_local_list_never_falls_back(self):
        write_local(self.home, {"schema_version": 1, "agents": {"codex": {"profiles": []}}})
        self.write_legacy(["legacy-a"])
        with self.patch_home():
            os.environ.pop("CODEX_FAILOVER_FALLBACK_PROFILES", None)
            self.assertEqual(agent_config.get_agent_limits("codex", self.config_path)["profiles"], [])

    def test_legacy_file_is_used_when_no_local_or_explicit_list(self):
        self.write_legacy(["legacy-a", "legacy-a", "legacy-b"])
        with self.patch_home():
            os.environ.pop("CODEX_FAILOVER_FALLBACK_PROFILES", None)
            self.assertEqual(agent_config.get_agent_limits("codex", self.config_path)["profiles"],
                             ["legacy-a", "legacy-b"])

    def test_no_source_leaves_an_empty_candidate_list(self):
        with self.patch_home():
            os.environ.pop("CODEX_FAILOVER_FALLBACK_PROFILES", None)
            self.assertEqual(agent_config.get_agent_limits("codex", self.config_path)["profiles"], [])

    def test_explicit_config_profiles_are_the_same_explicit_level(self):
        cfg = build_model_config()
        cfg["agents"]["codex"]["profiles"] = ["explicit-a"]
        self.config_path.write_text(json.dumps(cfg), encoding="utf-8")
        self.write_legacy(["legacy-a"])
        with self.patch_home():
            os.environ.pop("CODEX_FAILOVER_FALLBACK_PROFILES", None)
            self.assertEqual(agent_config.get_agent_limits("codex", self.config_path)["profiles"],
                             ["explicit-a"])


class CompassPreflightContractTest(unittest.TestCase):
    def setUp(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.repo = Path(holder.name)
        (self.repo / ".coding-compass.toml").write_text(
            f"preflight_command = '''{PREFLIGHT_COMMAND}'''\n", encoding="utf-8")

    def make_venv(self, exit_code: int | None) -> None:
        venv_bin = self.repo / ".venv" / "bin"
        venv_bin.mkdir(parents=True, exist_ok=True)
        if exit_code is None:
            return
        interpreter = venv_bin / "python"
        interpreter.write_text(
            "#!/usr/bin/env python3\nimport sys\nprint('pytest 9.0')\nsys.exit("
            f"{exit_code})\n", encoding="utf-8")
        interpreter.chmod(interpreter.stat().st_mode | stat.S_IXUSR)

    def checks(self):
        prompt = "## Goal\nProbe contract\n## Validation\nbreadth: smallest\n"
        return spawn_checks.collect_spawn_checks(prompt, self.repo, "agy", "worker", check_brief=False)

    def test_declared_probe_success_allows_and_nonzero_refuses(self):
        self.make_venv(0)
        self.assertEqual(self.checks()[1:], ([], []))
        self.make_venv(1)
        errors = self.checks()[1]
        self.assertTrue(any("preflight_command failed" in error for error in errors), errors)

    def test_missing_interpreter_inside_existing_venv_refuses(self):
        self.make_venv(None)
        errors = self.checks()[1]
        self.assertTrue(any("preflight_command failed" in error for error in errors), errors)

    def test_absent_venv_keeps_the_old_skip_behaviour(self):
        self.assertEqual(self.checks()[1:], ([], []))


class LocalModelCopyTest(unittest.TestCase):
    def setUp(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.home = Path(holder.name) / "home"
        self.home.mkdir()
        self.config_path = SCRIPTS_DIR.parent / "agents" / "agents.json"

    def test_copy_from_registers_new_model_for_roles(self):
        eco = "relay/deepseek-v4.1-flash-eco"
        new = "relay/deepseek-local-new"
        write_local(self.home, {"schema_version": 1, "roles": {"worker": f"opencode/{new}"},
                                "agents": {"opencode": {"models": {new: {"copy_from": eco}}}}})
        with mock.patch.dict(os.environ, {"HOME": str(self.home)}, clear=False):
            loaded = agent_config.load_agent_config(self.config_path)
            self.assertEqual(agent_config.resolve_agent_model(config_path=self.config_path)[:2], ("opencode", new))
        source = loaded["agents"]["opencode"]["models"][eco]
        copied = loaded["agents"]["opencode"]["models"][new]
        self.assertEqual(loaded["roles"]["worker"], f"opencode/{new}")
        self.assertEqual((copied["review_class"], copied["executor_note_roles"]),
                         (source["review_class"], source["executor_note_roles"]))
    def test_copy_from_unknown_or_existing_model_is_rejected(self):
        cases = [
            ("relay/new", "gpt-6-luna", "copy_from references unknown model 'opencode/gpt-6-luna'"),
            ("relay/deepseek-v4.1-flash-eco", "relay/deepseek-v4.1-flash", "copy_from only allowed for new models"),
        ]
        for model, source, message in cases:
            with self.subTest(model=model):
                write_local(self.home, {"schema_version": 1, "agents": {"opencode": {
                    "models": {model: {"copy_from": source}}}}})
                with mock.patch.dict(os.environ, {"HOME": str(self.home)}, clear=False):
                    with self.assertRaises(ValueError) as error:
                        agent_config.load_agent_config(self.config_path)
                self.assertIn(message, str(error.exception))

    def test_unknown_model_without_copy_from_keeps_existing_error(self):
        write_local(self.home, {"schema_version": 1, "agents": {"opencode": {"models": {"relay/unknown": {"effort": "high"}}}}})
        with mock.patch.dict(os.environ, {"HOME": str(self.home)}, clear=False):
            with self.assertRaisesRegex(ValueError, "agents.opencode.models.relay/unknown references unknown model"):
                agent_config.load_agent_config(self.config_path)
if __name__ == "__main__":
    unittest.main()
