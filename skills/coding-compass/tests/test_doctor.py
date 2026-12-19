"""Tests for scripts/doctor.py diagnostic utility."""

import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest import mock

# Ensure repo root and scripts are in sys.path
REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

try:
    import doctor
except ImportError:
    doctor = None


class TestDoctor(unittest.TestCase):
    def setUp(self):
        if doctor is None:
            self.fail("doctor.py does not exist yet")
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_doctor_"))
        self.fake_repo = self.temp_dir / "fake_repo"
        self.fake_repo.mkdir(parents=True, exist_ok=True)

        # Create fake hook
        hooks_dir = self.fake_repo / ".git" / "hooks"
        hooks_dir.mkdir(parents=True, exist_ok=True)
        pre_commit = hooks_dir / "pre-commit"
        pre_commit.write_text("# coding-compass: line-limit pre-commit hook\nexit 0\n", encoding="utf-8")

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_all_ok_returns_exit_0(self):
        with mock.patch("doctor.check_agy", return_value=(True, "agy found (/bin/agy)", "")), \
             mock.patch("doctor.check_aswap", return_value=(True, "aswap reachable (12 usable accounts)", "")), \
             mock.patch("doctor.check_line_limit_hook", return_value=(True, "commit line-limit hook installed", "")), \
             mock.patch("doctor.check_browser", return_value=(True, "Chrome/Edge found for browser_check", "")), \
             mock.patch("doctor.check_optional_tools", return_value=[(True, "codex found", ""), (False, "pi not found", "")]):
            code, results = doctor.run_doctor(verbose=False)
            self.assertEqual(code, 0)
            self.assertTrue(all(r["ok"] for r in results if r["required"]))

    def test_agy_missing_fails_with_exit_1(self):
        with mock.patch("doctor.check_agy", return_value=(False, "agy not found", "npm install -g @google/antigravity-cli")), \
             mock.patch("doctor.check_aswap", return_value=(True, "aswap reachable", "")), \
             mock.patch("doctor.check_line_limit_hook", return_value=(True, "installed", "")), \
             mock.patch("doctor.check_browser", return_value=(True, "found", "")), \
             mock.patch("doctor.check_optional_tools", return_value=[]):
            code, results = doctor.run_doctor(verbose=False)
            self.assertEqual(code, 1)
            agy_res = next(r for r in results if r["name"] == "agy")
            self.assertFalse(agy_res["ok"])
            self.assertTrue(len(agy_res["fix"]) > 0)

    def test_aswap_missing_or_no_usable_accounts_fails(self):
        with mock.patch("doctor.check_agy", return_value=(True, "ok", "")), \
             mock.patch("doctor.check_aswap", return_value=(False, "aswap has no usable accounts", "aswap login")), \
             mock.patch("doctor.check_line_limit_hook", return_value=(True, "ok", "")), \
             mock.patch("doctor.check_browser", return_value=(True, "ok", "")), \
             mock.patch("doctor.check_optional_tools", return_value=[]):
            code, results = doctor.run_doctor(verbose=False)
            self.assertEqual(code, 1)

    def test_hook_missing_fails(self):
        with mock.patch("doctor.check_agy", return_value=(True, "ok", "")), \
             mock.patch("doctor.check_aswap", return_value=(True, "ok", "")), \
             mock.patch("doctor.check_line_limit_hook", return_value=(False, "hook missing", "python line_limit.py install-hook")), \
             mock.patch("doctor.check_browser", return_value=(True, "ok", "")), \
             mock.patch("doctor.check_optional_tools", return_value=[]):
            code, results = doctor.run_doctor(verbose=False)
            self.assertEqual(code, 1)

    def test_browser_missing_fails(self):
        with mock.patch("doctor.check_agy", return_value=(True, "ok", "")), \
             mock.patch("doctor.check_aswap", return_value=(True, "ok", "")), \
             mock.patch("doctor.check_line_limit_hook", return_value=(True, "ok", "")), \
             mock.patch("doctor.check_browser", return_value=(False, "browser missing", "install chrome")), \
             mock.patch("doctor.check_optional_tools", return_value=[]):
            code, results = doctor.run_doctor(verbose=False)
            self.assertEqual(code, 1)

    def test_codex_and_pi_missing_is_info_only_exit_0(self):
        # Even when both codex and pi are missing, if all required pass, exit code is 0
        with mock.patch("doctor.check_agy", return_value=(True, "ok", "")), \
             mock.patch("doctor.check_aswap", return_value=(True, "ok", "")), \
             mock.patch("doctor.check_line_limit_hook", return_value=(True, "ok", "")), \
             mock.patch("doctor.check_browser", return_value=(True, "ok", "")), \
             mock.patch("doctor.check_optional_tools", return_value=[(False, "codex not found on PATH (info only)", ""), (False, "pi not found on PATH (info only)", "")]):
            code, results = doctor.run_doctor(verbose=False)
            self.assertEqual(code, 0)


if __name__ == "__main__":
    unittest.main()
