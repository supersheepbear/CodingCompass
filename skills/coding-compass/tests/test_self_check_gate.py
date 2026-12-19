"""Tests for generic project-configured self-check receipts and ship gate."""

import contextlib
import io
import json
import subprocess
import sys
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
SCRIPTS_DIR = TESTS_DIR.parent / "scripts"
for _p in (SCRIPTS_DIR, TESTS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from agy_task.cli import build_parser
from agy_task.self_check import match_changed_paths, run_and_record_self_check
from agy_task.ship import ship_commit
from test_ship import SAMPLE_VALID_BODY, _ShipCommandMixin, write_review_pass


class TestSelfCheckGate(_ShipCommandMixin, unittest.TestCase):
    def _git(self, *args: str) -> str:
        res = subprocess.run(["git", "-C", str(self.repo_dir), *args], check=True, capture_output=True, text=True)
        return res.stdout.strip()

    def _ship(self, **kw) -> tuple[int, str]:
        defaults = {"repo_path": self.repo_dir, "body": SAMPLE_VALID_BODY, "spec": "62", "tickets": ["org/repo#70"], "runs_dir": self.runs_dir, "dry_run": True}
        defaults.update(kw)
        return ship_commit(**defaults)

    def _commit_file(self, rel_path: str, content: str, msg: str = "update") -> str:
        target = self.repo_dir / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        self._git("add", rel_path)
        self._git("commit", "-m", msg)
        self.head_sha = self._git("rev-parse", "HEAD")
        self._write_record(self.head_sha, ok=True)
        write_review_pass(self.runs_dir, self.head_sha)
        return self.head_sha

    def _write_self_check_config(self, command: str | None = None) -> None:
        cmd_line = f"command = {json.dumps(command)}\n" if command is not None else ""
        (self.repo_dir / "pyproject.toml").write_text(
            '[tool.coding-compass]\n[[tool.coding-compass.self_checks]]\n'
            'name = "checker-self-check"\npaths = ["tools/*checker*.py", "tools/_*checker*/"]\n' + cmd_line,
            encoding="utf-8",
        )
        self._git("add", "pyproject.toml")
        self._git("commit", "-m", "configure self-check")
        self.head_sha = self._git("rev-parse", "HEAD")
        self._write_record(self.head_sha, ok=True)

    def test_unconfigured_repo_passes_without_self_check(self):
        self._commit_file("tools/my_checker.py", "print('ok')\n", "add checker")
        self.assertEqual(self._ship()[0], 0)

    def test_unrelated_file_change_does_not_require_self_check(self):
        self._write_self_check_config(f"{sys.executable} -c \"print('checked')\"")
        self._commit_file("src/normal.py", "x = 1\n", "normal change")
        self.assertEqual(self._ship()[0], 0)

    def test_ship_self_check_prefers_origin_and_warns_on_local_fallback(self):
        self._write_self_check_config(f"{sys.executable} -c pass")
        base_sha = self._commit_file("tools/upstream_checker.py", "UPSTREAM = 1\n", "upstream change")
        self._git("update-ref", "refs/remotes/origin/main", base_sha)
        self._commit_file("src/normal.py", "x = 1\n", "task change")

        rc, msg = self._ship()
        self.assertEqual(rc, 0, msg)

        self._git("update-ref", "-d", "refs/remotes/origin/main")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc, msg = self._ship()
        self.assertEqual(rc, 1, msg)
        self.assertIn("[self-check]", msg)
        self.assertIn("tools/upstream_checker.py", msg)
        self.assertIn("origin/main", err.getvalue())
        self.assertIn("using local base 'main'", err.getvalue())

        rc, msg = self._ship(base_branch="missing")
        self.assertEqual(rc, 1, msg)
        self.assertIn("[self-check] Refusal: Cannot resolve base branch 'missing'", msg)

    def test_changed_declared_file_refused_until_self_check_recorded_for_commit(self):
        self._write_self_check_config(f"{sys.executable} -c \"print('self-check ok')\"")
        sha1 = self._commit_file("tools/order_checker.py", "VERSION = 1\n", "edit checker")

        rc, msg = self._ship(dry_run=False)
        self.assertNotEqual(rc, 0)
        self.assertIn("checker-self-check", msg)
        self.assertIn("tools/order_checker.py", msg)

        rc_dry, msg_dry = self._ship()
        self.assertNotEqual(rc_dry, 0)
        self.assertIn("self-check", msg_dry.lower())

        sc_rc, sc_msg = run_and_record_self_check(self.repo_dir, name="checker-self-check")
        self.assertEqual(sc_rc, 0, sc_msg)
        receipt = self.common_dir / "compass" / "self-check" / sha1 / "checker-self-check.json"
        data = json.loads(receipt.read_text(encoding="utf-8"))
        self.assertEqual((data["commit"], data["name"], data["ok"], data["exit_code"]), (sha1, "checker-self-check", True, 0))
        self.assertEqual(self._ship()[0], 0)

        # New commit touching directory prefix invalidates old sha1 receipt
        sha2 = self._commit_file("tools/_order_checker/helper.py", "H = 2\n", "edit helper")
        self.assertNotEqual(sha1, sha2)
        rc3, msg3 = self._ship()
        self.assertNotEqual(rc3, 0)
        self.assertIn("tools/_order_checker/helper.py", msg3)

    def test_failed_self_check_clears_stale_receipt_and_dirty_file_refused(self):
        flag = self.temp_dir / "pass.flag"
        flag.write_text("ok", encoding="utf-8")
        self._write_self_check_config(
            f"{sys.executable} -c \"from pathlib import Path; import sys; sys.exit(0 if Path({str(flag)!r}).exists() else 2)\""
        )
        sha = self._commit_file("tools/state_checker.py", "A = 1\n", "add checker")

        self.assertEqual(run_and_record_self_check(self.repo_dir, name="checker-self-check")[0], 0)
        receipt = self.common_dir / "compass" / "self-check" / sha / "checker-self-check.json"
        self.assertTrue(receipt.is_file())

        flag.unlink()
        self.assertNotEqual(run_and_record_self_check(self.repo_dir, name="checker-self-check")[0], 0)
        self.assertFalse(receipt.exists())
        rc_gate, msg_gate = self._ship()
        self.assertNotEqual(rc_gate, 0)
        self.assertIn("checker-self-check", msg_gate)

        flag.write_text("ok", encoding="utf-8")
        (self.repo_dir / "tools" / "state_checker.py").write_text("A = 2\n", encoding="utf-8")
        rc_dirty, msg_dirty = run_and_record_self_check(self.repo_dir, name="checker-self-check")
        self.assertNotEqual(rc_dirty, 0)
        self.assertIn("uncommitted", msg_dirty.lower())
        self.assertFalse(receipt.exists())

    def test_cmd_override_and_mismatched_receipt_command_refused(self):
        self._write_self_check_config(f"{sys.executable} -c \"import sys; sys.exit(7)\"")
        sha = self._commit_file("tools/bypass_checker.py", "B = 1\n", "edit checker")

        rc_bypass, msg_bypass = run_and_record_self_check(
            self.repo_dir, name="checker-self-check", command=f"{sys.executable} -c \"print('fake')\"",
        )
        self.assertNotEqual(rc_bypass, 0)
        self.assertIn("--cmd", msg_bypass)
        receipt = self.common_dir / "compass" / "self-check" / sha / "checker-self-check.json"
        self.assertFalse(receipt.exists())

        receipt.parent.mkdir(parents=True, exist_ok=True)
        receipt.write_text(json.dumps({
            "commit": sha, "name": "checker-self-check", "ok": True, "exit_code": 0,
            "command": "python3 -c pass", "finished_at": "2026-11-29T00:00:00+00:00", "duration_s": 0.1,
        }), encoding="utf-8")
        rc_ship, msg_ship = self._ship()
        self.assertNotEqual(rc_ship, 0)
        self.assertIn("command", msg_ship.lower())

    def test_malformed_config_and_corrupt_receipt_fail_closed(self):
        self._commit_file("tools/my_checker.py", "X = 1\n", "add checker")
        (self.repo_dir / "pyproject.toml").write_text(
            '[tool.coding-compass]\n[[tool.coding-compass.self_checks]]\nname = "../escape"\npaths = ["tools/*checker*.py"]\n',
            encoding="utf-8",
        )
        rc_bad, msg_bad = self._ship()
        self.assertNotEqual(rc_bad, 0)
        self.assertIn("self_checks", msg_bad)

        self._write_self_check_config(f"{sys.executable} -c \"print('ok')\"")
        sha = self._commit_file("tools/my_checker.py", "X = 2\n", "edit checker")
        receipt = self.common_dir / "compass" / "self-check" / sha / "checker-self-check.json"
        receipt.parent.mkdir(parents=True, exist_ok=True)
        receipt.write_text("{broken json", encoding="utf-8")
        rc_corrupt, msg_corrupt = self._ship()
        self.assertNotEqual(rc_corrupt, 0)
        self.assertIn("checker-self-check", msg_corrupt)

    def test_config_error_clears_stale_self_check_receipt(self):
        self._write_self_check_config(f"{sys.executable} -c \"print('ok')\"")
        sha = self._commit_file("tools/read_checker.py", "R = 1\n", "add checker")
        self.assertEqual(run_and_record_self_check(self.repo_dir, name="checker-self-check")[0], 0)
        receipt = self.common_dir / "compass" / "self-check" / sha / "checker-self-check.json"
        self.assertTrue(receipt.is_file())

        (self.repo_dir / "pyproject.toml").write_text(
            '[tool.coding-compass]\n[[tool.coding-compass.self_checks]]\nname = "../escape"\npaths = ["tools/*checker*.py"]\n',
            encoding="utf-8",
        )
        rc, msg = run_and_record_self_check(self.repo_dir, name="checker-self-check")

        self.assertNotEqual(rc, 0)
        self.assertIn("self_checks", msg)
        self.assertFalse(receipt.exists())

    def test_missing_declared_command_clears_stale_self_check_receipt(self):
        self._write_self_check_config(f"{sys.executable} -c \"print('ok')\"")
        sha = self._commit_file("tools/no_cmd_checker.py", "N = 1\n", "add checker")
        self.assertEqual(run_and_record_self_check(self.repo_dir, name="checker-self-check")[0], 0)
        receipt = self.common_dir / "compass" / "self-check" / sha / "checker-self-check.json"
        self.assertTrue(receipt.is_file())

        (self.repo_dir / "pyproject.toml").write_text(
            '[tool.coding-compass]\n[[tool.coding-compass.self_checks]]\n'
            'name = "checker-self-check"\npaths = ["tools/*checker*.py"]\n',
            encoding="utf-8",
        )
        rc, msg = run_and_record_self_check(self.repo_dir, name="checker-self-check")

        self.assertNotEqual(rc, 0)
        self.assertIn("No command", msg)
        self.assertFalse(receipt.exists())

    def test_cli_self_check_subcommand_run_and_check_modes(self):
        from agy_task.commands import self_check_cmd

        self._write_self_check_config(f"{sys.executable} -c \"print('cli ok')\"")
        self._commit_file("tools/cli_checker.py", "C = 1\n", "add cli checker")
        parser = build_parser()
        args_check = parser.parse_args(["self-check", "--cwd", str(self.repo_dir), "--check"])
        args_run = parser.parse_args(["self-check", "--cwd", str(self.repo_dir), "--name", "checker-self-check"])

        err, out, out2 = io.StringIO(), io.StringIO(), io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as sysex:
            self_check_cmd.run(args_check)
        self.assertEqual(sysex.exception.code, 1)
        self.assertIn("checker-self-check", err.getvalue())

        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as sysex2:
            self_check_cmd.run(args_run)
        self.assertEqual(sysex2.exception.code, 0)

        with contextlib.redirect_stdout(out2), self.assertRaises(SystemExit) as sysex3:
            self_check_cmd.run(args_check)
        self.assertEqual(sysex3.exception.code, 0)

    def test_standalone_dotfile_config_and_glob_precision(self):
        matched = match_changed_paths(
            ["benchmarks/continuation_fuzz.py", "benchmarks/_ca_fuzz/sub/helper.py", "benchmarks/other/nested_fuzz.py", "benchmarks/normal.py"],
            ["benchmarks/*fuzz*.py", "benchmarks/_*fuzz*/"],
        )
        self.assertEqual(matched, ["benchmarks/continuation_fuzz.py", "benchmarks/_ca_fuzz/sub/helper.py"])

        (self.repo_dir / ".coding-compass.toml").write_text(
            f'[[self_checks]]\nname = "dot-check"\npaths = ["scripts/*verify*.sh"]\ncommand = {json.dumps(f"{sys.executable} -c pass")}\n',
            encoding="utf-8",
        )
        self._git("add", ".coding-compass.toml")
        self._git("commit", "-m", "add dot config")
        self._commit_file("scripts/run_verify.sh", "#!/bin/sh\n", "add verify script")
        rc, msg = self._ship()
        self.assertNotEqual(rc, 0)
        self.assertIn("dot-check", msg)
        self.assertIn("scripts/run_verify.sh", msg)


if __name__ == "__main__":
    unittest.main()
