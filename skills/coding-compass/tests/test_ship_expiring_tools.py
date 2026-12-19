"""Tests for verify_dir configuration and expiring/<N>-* ship gate."""

import json
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
SCRIPTS_DIR = TESTS_DIR.parent / "scripts"
for _p in (SCRIPTS_DIR, TESTS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from agy_task.compass_config import load_verify_dir
from agy_task.ship import ship_commit
from agy_task.ship_checks import check_expiring_verify_tools
from test_ship import SAMPLE_VALID_BODY, _ShipCommandMixin, write_review_pass


class TestShipExpiringVerifyTools(_ShipCommandMixin, unittest.TestCase):
    def _git(self, *args: str) -> str:
        res = subprocess.run(["git", "-C", str(self.repo_dir), *args], check=True, capture_output=True, text=True)
        return res.stdout.strip()

    def _commit_file(self, rel_path: str, content: str, msg: str = "update") -> str:
        target = self.repo_dir / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        self._git("add", rel_path)
        self._git("commit", "-m", msg)
        self.head_sha = self._git("rev-parse", "HEAD")
        self._write_record(self.head_sha, ok=True)
        return self.head_sha

    def _ship(self, **kw) -> tuple[int, str]:
        defaults = {
            "repo_path": self.repo_dir,
            "body": SAMPLE_VALID_BODY,
            "spec": "62",
            "tickets": ["org/repo#70"],
            "runs_dir": self.runs_dir,
            "dry_run": True,
        }
        defaults.update(kw)
        return ship_commit(**defaults)

    def test_configured_and_expiring_folder_exists_refuses_and_prints_path(self):
        self._commit_file("pyproject.toml", '[tool.coding-compass]\nverify_dir = "benchmarks"\n', "add pyproject")
        self._commit_file("benchmarks/expiring/70-old-new-diff/check.py", "print('tmp')\n", "add expiring")

        rc, msg = self._ship(dry_run=False, tickets=["owner/repo#70"])
        self.assertNotEqual(rc, 0)
        self.assertIn("Refusal:", msg)
        self.assertIn("benchmarks/expiring/70-old-new-diff", msg)

        rc_dry, msg_dry = self._ship(dry_run=True, tickets=["owner/repo#70"])
        self.assertNotEqual(rc_dry, 0)
        self.assertIn("benchmarks/expiring/70-old-new-diff", msg_dry)

    def test_committed_expiring_folder_deleted_only_in_working_tree_still_refuses(self):
        self._commit_file("pyproject.toml", '[tool.coding-compass]\nverify_dir = "benchmarks"\n', "add pyproject")
        self._commit_file("benchmarks/expiring/70-leftover/check.py", "print('committed')\n", "add expiring")
        shutil.rmtree(self.repo_dir / "benchmarks" / "expiring" / "70-leftover")

        rc, msg = self._ship(dry_run=False, tickets=["70"])
        self.assertNotEqual(rc, 0)
        self.assertIn("Refusal:", msg)
        self.assertIn("benchmarks/expiring/70-leftover", msg)

    def test_uncommitted_expiring_folder_only_in_working_tree_does_not_block_clean_commit(self):
        self._commit_file("pyproject.toml", '[tool.coding-compass]\nverify_dir = "benchmarks"\n', "add pyproject")
        uncommitted = self.repo_dir / "benchmarks" / "expiring" / "70-scratch"
        uncommitted.mkdir(parents=True, exist_ok=True)
        (uncommitted / "check.py").write_text("print('uncommitted')\n", encoding="utf-8")

        write_review_pass(self.runs_dir, self.head_sha)
        rc, msg = self._ship()
        self.assertEqual(rc, 0, msg)

    def test_mid_spec_batch_with_refs_spec_allows_when_expiring_spec_folder_exists(self):
        self._commit_file("pyproject.toml", '[tool.coding-compass]\nverify_dir = "benchmarks"\n', "add pyproject")
        self._commit_file("benchmarks/expiring/62-old-new-diff/check.py", "print('spec')\n", "add spec expiring")

        body_refs_spec = SAMPLE_VALID_BODY.replace("Closes #62", "Refs #62")
        write_review_pass(self.runs_dir, self.head_sha, ticket=("owner/repo", 70))
        rc, msg = self._ship(dry_run=True, body=body_refs_spec, spec="owner/repo#62", tickets=["owner/repo#70"])
        self.assertEqual(rc, 0, msg)

    def test_closing_spec_with_closes_fixes_or_resolves_refuses_expiring_spec_folder(self):
        self._commit_file("pyproject.toml", '[tool.coding-compass]\nverify_dir = "benchmarks"\n', "add pyproject")
        self._commit_file("benchmarks/expiring/62-old-new-diff/check.py", "print('spec')\n", "add spec expiring")

        for spec_line in ("Closes #62", "closes owner/repo#62", "Fixes #62", "Resolves owner/repo#62"):
            with self.subTest(spec_line=spec_line):
                body = SAMPLE_VALID_BODY.replace("Closes #62", spec_line)
                rc, msg = self._ship(dry_run=True, body=body, spec="owner/repo#62", tickets=["owner/repo#70"])
                self.assertNotEqual(rc, 0)
                self.assertIn("Refusal:", msg)
                self.assertIn("benchmarks/expiring/62-old-new-diff", msg)

    def test_cross_branch_ship_reads_verify_dir_from_target_commit_with_working_tree_fallback(self):
        self._git("checkout", "-b", "feat/test")
        self._commit_file("pyproject.toml", '[tool.coding-compass]\nverify_dir = "benchmarks"\n', "add pyproject")
        feat_sha = self._commit_file("benchmarks/expiring/70-leftover/check.py", "print('feat')\n", "add expiring")
        self._git("checkout", "task/v6-ship")
        self.assertFalse((self.repo_dir / "pyproject.toml").exists())

        rc, msg = self._ship(dry_run=True, head_branch="feat/test", tickets=["70"])
        self.assertNotEqual(rc, 0)
        self.assertIn("Refusal:", msg)
        self.assertIn("benchmarks/expiring/70-leftover", msg)

        # Fallback to working tree when config is not yet committed in target commit
        self._commit_file("benchmarks/expiring/70-untracked-cfg/check.py", "print('tmp')\n", "add dir")
        (self.repo_dir / ".coding-compass.toml").write_text('verify_dir = "benchmarks"\n', encoding="utf-8")
        rc_fb, msg_fb = self._ship(dry_run=True, tickets=["70"])
        self.assertNotEqual(rc_fb, 0)
        self.assertIn("benchmarks/expiring/70-untracked-cfg", msg_fb)
        self.assertNotEqual(feat_sha, self.head_sha)

    def test_configured_dotfile_and_ticket_8_does_not_match_expiring_80_or_18(self):
        self._commit_file(".coding-compass.toml", 'verify_dir = "verify_tools/"\n', "add dot config")
        self._commit_file("verify_tools/expiring/80-xxx/check.py", "print('80')\n", "add 80")
        self._commit_file("verify_tools/expiring/18-yyy/check.py", "print('18')\n", "add 18")
        self._commit_file("verify_tools/expiring/99-another/check.py", "print('99')\n", "add 99")

        body_for_8 = SAMPLE_VALID_BODY.replace("Closes #70", "Closes #8")
        write_review_pass(self.runs_dir, self.head_sha, ticket=("org/repo", 8))
        rc, msg = self._ship(body=body_for_8, spec="62", tickets=["org/repo#8"])
        self.assertEqual(rc, 0, msg)

    def test_config_fixture_keeps_standalone_and_invalid_verify_dir_results(self):
        fixture_path = TESTS_DIR / "fixtures" / "project_compat" / "config-baseline.json"
        fixture = json.loads(fixture_path.read_text(encoding="utf-8"))
        entries = {entry["id"]: entry for entry in fixture["entries"]}
        for entry_id in ("standalone_file", "invalid_verify_dir"):
            entry = entries[entry_id]
            tree = self.temp_dir / f"fixture_{entry_id}"
            tree.mkdir(parents=True, exist_ok=True)
            for name, text in entry["files"].items():
                if text is not None:
                    (tree / name).write_text(text, encoding="utf-8")
            call = next(call for call in entry["calls"] if call[0] == "load_verify_dir")[2]
            expected_value = Path(call["value"]) if call["value"] is not None else None
            self.assertEqual(load_verify_dir(tree), (expected_value, call["error"]))

    def test_unconfigured_repo_skips_check_without_error(self):
        self._commit_file("benchmarks/expiring/70-leftover/check.py", "print('tmp')\n", "add expiring")

        write_review_pass(self.runs_dir, self.head_sha)
        rc, msg = self._ship()
        self.assertEqual(rc, 0, msg)

    def test_invalid_verify_dir_and_cross_repo_ticket_boundaries(self):
        self._commit_file("pyproject.toml", '[tool.coding-compass]\nverify_dir = "../outside"\n', "bad config")
        rc_bad, msg_bad = self._ship(dry_run=True, tickets=["70"])
        self.assertNotEqual(rc_bad, 0)
        self.assertIn("verify_dir", msg_bad)

        self._commit_file("pyproject.toml", '[tool.coding-compass]\nverify_dir = "benchmarks"\n', "good config")
        self._commit_file("benchmarks/expiring/70-leftover/check.py", "print('tmp')\n", "add expiring")
        ok_cross, msg_cross = check_expiring_verify_tools(
            self.repo_dir, ["other/repo#70"], commit_sha=self.head_sha, target_repo="owner/repo",
        )
        self.assertTrue(ok_cross, msg_cross)

    def test_non_git_dir_and_empty_tickets_skip_git_show(self):
        import tempfile
        from unittest import mock

        with tempfile.TemporaryDirectory() as plain_dir:
            plain = Path(plain_dir)
            with mock.patch("agy_task.compass_config.subprocess.run") as run_mock:
                ok_empty, msg_empty = check_expiring_verify_tools(self.repo_dir, [], commit_sha=self.head_sha)
                ok_plain, msg_plain = check_expiring_verify_tools(plain, ["70"], commit_sha="a" * 40)
        self.assertTrue(ok_empty, msg_empty)
        self.assertTrue(ok_plain, msg_plain)
        run_mock.assert_not_called()


if __name__ == "__main__":
    unittest.main()
