"""Public-entry tests for the periodic-retro guard: count, 24h fallback, skip, exclusions, reset."""

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
SCRIPTS_DIR = TESTS_DIR.parent / "scripts"
HOOKS_DIR = TESTS_DIR.parent / "user_hooks"
for _path in (SCRIPTS_DIR, HOOKS_DIR, TESTS_DIR):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from helpers import use_temp_home
from agy_task.retro_counter import mark_retro_done, read_counter, record_merged


def load_guard():
    spec = importlib.util.spec_from_file_location("retro_guard_hook", HOOKS_DIR / "guard.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


guard = load_guard()
CLI = SCRIPTS_DIR / "agy-task.py"


class TestRetroGuard(unittest.TestCase):
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_retro_guard_"))
        self.addCleanup(shutil.rmtree, self.temp_dir, True)
        self.home = use_temp_home(self)
        self.state = self.temp_dir / "state"
        self.runs_dir = self.temp_dir / "runs"
        self.runs_dir.mkdir()
        self.repo_dir = self._git_repo("repo", "org/repo")
        os.environ.pop("AGY_TASK_RUNS_DIR", None)
        os.environ.pop("CODING_COMPASS_SUITE_RUNS_DIR", None)
        os.environ.pop("AGY_RETRO_SKIP_WHY", None)
        os.environ["CODING_COMPASS_TEST"] = "1"
        self._config(8)

    def _git_repo(self, name, slug):
        repo = self.temp_dir / name
        repo.mkdir()
        subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
        subprocess.run(
            ["git", "-C", str(repo), "remote", "add", "origin",
             f"https://github.com/{slug}.git"],
            check=True,
            capture_output=True,
        )
        return repo

    def _config(self, value):
        config = self.home / ".config" / "compass" / "local.json"
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(
            json.dumps({
                "schema_version": 1,
                "hooks": {"frozen_paths": []},
                "retro": {"every_merged": value},
            }),
            encoding="utf-8",
        )

    def _command(self, subcommand: str) -> str:
        return (
            "python skills/coding-compass/scripts/agy-task.py "
            f"{subcommand} --runs-dir {self.runs_dir}"
        )

    def _spawn(self, extra: str = "") -> str:
        return (
            "python skills/coding-compass/scripts/agy-task.py spawn --id x "
            f"--brief b.md --cwd . --why why --runs-dir {self.runs_dir} {extra}"
        )

    def _decide(self, command: str, cwd=None) -> dict:
        event = {
            "tool_name": "Bash",
            "tool_input": {"command": command},
            "cwd": str(cwd or self.repo_dir),
            "session_id": "retro-guard-test",
        }
        result = guard.decide(event, state=self.state, home=self.home) or {}
        return result.get("hookSpecificOutput", {})

    def _retro_done(self, cwd=None):
        env = {
            **os.environ,
            "HOME": str(self.home),
            "CODING_COMPASS_TEST": "1",
        }
        env.pop("AGY_TASK_RUN_ID", None)
        env.pop("AGY_TASK_RUNS_DIR", None)
        return subprocess.run(
            [sys.executable, str(CLI), "retro-done", "--note", "https://example.test/comment",
             "--runs-dir", str(self.runs_dir)],
            capture_output=True, text=True, env=env, cwd=str(cwd or self.repo_dir),
            check=False,
        )

    def test_count_due_blocks_spawn_once(self):
        record_merged(self.runs_dir, [f"org/repo#{n}" for n in range(1, 9)])
        first = self._decide(self._spawn())
        self.assertEqual(first.get("permissionDecision"), "deny")
        reason = first["permissionDecisionReason"]
        self.assertIn("定期复盘", reason)
        self.assertIn("manual/process-qe.md", reason)
        self.assertIn("AGY_RETRO_SKIP_WHY", reason)
        again = self._decide(self._spawn())
        self.assertNotEqual(again.get("permissionDecision"), "deny")

    def test_count_due_blocks_ship(self):
        record_merged(self.runs_dir, [f"org/repo#{n}" for n in range(1, 9)])
        spec = self._decide(self._command("ship --branch feature"))
        self.assertEqual(spec.get("permissionDecision"), "deny")
        self.assertIn("定期复盘", spec["permissionDecisionReason"])

    def test_ship_dry_run_passes_and_does_not_use_up_the_block(self):
        record_merged(self.runs_dir, [f"org/repo#{n}" for n in range(1, 9)])
        dry = self._decide(self._command("ship --dry-run --branch feature"))
        self.assertNotEqual(dry.get("permissionDecision"), "deny")
        self.assertNotIn("block_signature", read_counter(self.runs_dir))
        real = self._decide(self._command("ship --branch feature"))
        self.assertEqual(real.get("permissionDecision"), "deny")

    def test_decision_command_matching_table(self):
        cases = (
            ("piped rg search", "rg -n 'agy-task.py ship' skills | head -1", False),
            ("short help", "ship -h", False),
            ("reason text mentions dry-run", "ship --why 'please --dry-run later' --branch feature", True),
            ("real ship", "ship --branch feature", True),
            ("dry-run", "ship --dry-run --branch feature", False),
            ("finish without ship", "finish", False),
            ("finish with ship", "finish --ship", True),
            ("unclosed quote fails open", "ship --why 'unclosed", False),
        )
        for index, (name, subcommand, expect_deny) in enumerate(cases):
            with self.subTest(name=name):
                self.runs_dir = self.temp_dir / f"runs-{index}"
                self.runs_dir.mkdir()
                record_merged(self.runs_dir, [f"org/repo#{n}" for n in range(1, 9)])
                command = subcommand if subcommand.startswith("rg ") else self._command(subcommand)
                spec = self._decide(command)
                denied = spec.get("permissionDecision") == "deny"
                self.assertEqual(denied, expect_deny)
                self.assertEqual("block_signature" in read_counter(self.runs_dir), expect_deny)

    def test_below_threshold_and_zero_disable_are_allowed(self):
        record_merged(self.runs_dir, [f"org/repo#{n}" for n in range(1, 8)])
        self.assertNotEqual(self._decide(self._spawn()).get("permissionDecision"), "deny")
        self._config(0)
        record_merged(self.runs_dir, ["org/repo#99"])
        self.assertNotEqual(self._decide(self._spawn()).get("permissionDecision"), "deny")

    def test_skip_reason_is_allowed_and_recorded(self):
        record_merged(self.runs_dir, [f"org/repo#{n}" for n in range(1, 9)])
        command = f'AGY_RETRO_SKIP_WHY="临时跳过：这批没有新问题" {self._spawn()}'
        spec = self._decide(command)
        self.assertNotEqual(spec.get("permissionDecision"), "deny")
        data = read_counter(self.runs_dir)
        self.assertEqual(data["skip_reason"], "临时跳过：这批没有新问题")
        self.assertEqual(data["skip_signature"], "count:org/repo:8:1")

    def test_empty_skip_reason_still_blocks(self):
        record_merged(self.runs_dir, [f"org/repo#{n}" for n in range(1, 9)])
        spec = self._decide(f'AGY_RETRO_SKIP_WHY="" {self._spawn()}')
        self.assertEqual(spec.get("permissionDecision"), "deny")

    def test_24h_fallback_needs_a_merge_since_last_retro(self):
        old = (datetime.now(UTC) - timedelta(hours=25)).isoformat()
        mark_retro_done(self.runs_dir, "old retro", at=old, cwd=self.repo_dir)
        record_merged(self.runs_dir, ["org/repo#1"])
        spec = self._decide(self._spawn())
        self.assertEqual(spec.get("permissionDecision"), "deny")
        self.assertIn("24 小时", spec["permissionDecisionReason"])

        mark_retro_done(self.runs_dir, "old retro", at=old, cwd=self.repo_dir)
        self.assertNotEqual(self._decide(self._spawn()).get("permissionDecision"), "deny")

    def test_investigation_spawn_is_not_blocked(self):
        record_merged(self.runs_dir, [f"org/repo#{n}" for n in range(1, 9)])
        for extra in ("--group investigation", "--group=investigation"):
            with self.subTest(extra=extra):
                spec = self._decide(self._spawn(extra))
                self.assertNotEqual(spec.get("permissionDecision"), "deny")

    def test_read_only_commands_are_not_blocked(self):
        record_merged(self.runs_dir, [f"org/repo#{n}" for n in range(1, 9)])
        for subcommand in ("status", "receipt --id r1 --response", "wait --id r1", "roles"):
            with self.subTest(subcommand=subcommand):
                spec = self._decide(self._command(subcommand))
                self.assertNotEqual(spec.get("permissionDecision"), "deny")

    def test_retro_done_clears_count_time_and_suppression(self):
        record_merged(self.runs_dir, [f"org/repo#{n}" for n in range(1, 9)])
        self.assertEqual(self._decide(self._spawn()).get("permissionDecision"), "deny")
        done = self._retro_done()
        self.assertEqual(done.returncode, 0, done.stderr)
        data = read_counter(self.runs_dir)
        self.assertEqual(data["count"], 0)
        self.assertNotIn("block_signature", data)
        self.assertNotIn("skip_signature", data)
        self.assertNotEqual(self._decide(self._spawn()).get("permissionDecision"), "deny")
        record_merged(self.runs_dir, ["org/repo#1"])
        self.assertNotEqual(self._decide(self._spawn()).get("permissionDecision"), "deny")

    def test_cwd_flag_resolves_repo_from_relative_path(self):
        other = self._git_repo("other-cwd", "org/other")
        record_merged(self.runs_dir, [f"org/other#{n}" for n in range(1, 9)])
        command = (
            "python skills/coding-compass/scripts/agy-task.py spawn --id x "
            f"--brief b.md --cwd other-cwd --why why --runs-dir {self.runs_dir}"
        )
        spec = self._decide(command, cwd=self.temp_dir)
        self.assertEqual(spec.get("permissionDecision"), "deny")
        self.assertIn("已合并 8 张", spec["permissionDecisionReason"])

    def test_cd_prefix_does_not_change_session_repo(self):
        other = self._git_repo("other-cd", "org/other")
        record_merged(self.runs_dir, [f"org/other#{n}" for n in range(1, 9)])
        command = (
            f"cd {other} && python skills/coding-compass/scripts/agy-task.py "
            f"spawn --id x --brief b.md --why why --runs-dir {self.runs_dir}"
        )
        spec = self._decide(command, cwd=self.repo_dir)
        self.assertNotEqual(spec.get("permissionDecision"), "deny")

    def test_two_repos_count_and_reset_are_isolated(self):
        other = self._git_repo("other", "org/other")
        record_merged(self.runs_dir, [f"org/repo#{n}" for n in range(1, 8)])
        record_merged(self.runs_dir, [f"org/other#{n}" for n in range(1, 9)])
        self.assertNotEqual(self._decide(self._spawn()).get("permissionDecision"), "deny")
        self.assertEqual(
            self._decide(self._spawn(), cwd=other).get("permissionDecision"), "deny"
        )
        self.assertEqual(self._retro_done().returncode, 0)
        self.assertEqual(
            read_counter(self.runs_dir)["merged_tickets"],
            [f"org/other#{n}" for n in range(1, 9)],
        )
        record_merged(self.runs_dir, ["org/repo#8"])
        self.assertNotEqual(self._decide(self._spawn()).get("permissionDecision"), "deny")
        self.assertEqual(
            self._decide(self._spawn(), cwd=other).get("permissionDecision"), "deny"
        )


if __name__ == "__main__":
    unittest.main()
