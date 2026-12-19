"""Only source-backed environment skips can pass the real ship record check."""

import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

TESTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS_DIR.parent / "scripts"))
sys.path.insert(0, str(TESTS_DIR))
import run_full
from agy_task.ship_checks import check_full_suite_record
from suite_skips import allowed_environment_skips


class FullSuiteSkipsTest(unittest.TestCase):
    def setUp(self) -> None:
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.root = Path(holder.name)
        self.tests = self.root / "tests"
        self.tests.mkdir()
        self.common = self.root / "git"
        self.real = self.root / "fake-runs"
        self.real.mkdir()
        self.module = f"test_skip_sample_{self._testMethodName}"
        self.addCleanup(sys.modules.pop, self.module, None)

    def run_record(self, source: str) -> dict:
        (self.tests / f"{self.module}.py").write_text(source, encoding="utf-8")
        self.record = self.common / "compass/full-suite/test-sha.json"
        with (patch.object(run_full, "TESTS_DIR", self.tests),
              contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO())):
            code = run_full.run_full_suite([
                "run_full.py", "--record-file", str(self.record), "--commit", "test-sha",
                "--lock-path", str(self.root / "suite.lock"), "--real-runs-dir", str(self.real),
            ])
        self.assertEqual(code, 0)
        return json.loads(self.record.read_text(encoding="utf-8"))

    def ship_accepts(self) -> bool:
        with patch("agy_task.ship_checks.get_git_common_dir", return_value=self.common):
            accepted, reason = check_full_suite_record(self.root, "test-sha")
        if not accepted:
            self.assertIn("skipped tests not named", reason)
        return accepted

    def test_platform_method_and_class_skips_are_named_and_accepted(self) -> None:
        win = "skipIf" if sys.platform == "win32" else "skipUnless"
        nt = "skipIf" if os.name == "nt" else "skipUnless"
        linux = "skipIf" if sys.platform.startswith("linux") else "skipUnless"
        data = self.run_record(
            "import os, sys, unittest\n"
            f'@unittest.{win}(sys.platform == "win32", "fixed platform reason")\n'
            "class ClassSkip(unittest.TestCase):\n"
            "    def test_one(self): pass\n    def test_two(self): pass\n"
            "class MethodSkip(unittest.TestCase):\n"
            f'    @unittest.{nt}(os.name == "nt", "fixed OS reason")\n'
            "    def test_os(self): pass\n"
            f'    @unittest.{linux}(sys.platform.startswith("linux"), "fixed Linux reason")\n'
            "    def test_linux(self): pass\n"
        )
        self.assertEqual(data["skipped"], 4)
        self.assertEqual(set(data["allowed_skips"]), {
            f"{self.module}.ClassSkip.test_one", f"{self.module}.ClassSkip.test_two",
            f"{self.module}.MethodSkip.test_os", f"{self.module}.MethodSkip.test_linux",
        })
        self.assertTrue(self.ship_accepts())

    def test_unregistered_skip_is_rejected_even_with_a_platform_reason(self) -> None:
        data = self.run_record(
            "import unittest\nclass Unregistered(unittest.TestCase):\n"
            '    @unittest.skip("Windows Job Object path")\n'
            "    def test_one(self): pass\n"
            '    @unittest.skipUnless(False, "Windows process handles")\n'
            "    def test_two(self): pass\n"
        )
        self.assertEqual(data["skipped"], 2)
        self.assertEqual(data["allowed_skips"], [])
        self.assertFalse(self.ship_accepts())

    def test_inactive_platform_condition_cannot_approve_a_runtime_skip(self) -> None:
        active = "skipUnless" if sys.platform == "win32" else "skipIf"
        data = self.run_record(
            "import sys, unittest\nclass RuntimeSkip(unittest.TestCase):\n"
            f'    @unittest.{active}(sys.platform == "win32", "same reason")\n'
            '    def test_one(self): self.skipTest("same reason")\n'
        )
        self.assertEqual(data["skipped"], 1)
        self.assertEqual(data["allowed_skips"], [])
        self.assertFalse(self.ship_accepts())

    def test_one_unknown_skip_still_blocks_a_partly_approved_record(self) -> None:
        win = "skipIf" if sys.platform == "win32" else "skipUnless"
        data = self.run_record(
            "import sys, unittest\nclass Mixed(unittest.TestCase):\n"
            f'    @unittest.{win}(sys.platform == "win32", "known reason")\n'
            "    def test_known(self): pass\n"
            '    def test_unknown(self): self.skipTest("unknown reason")\n'
        )
        self.assertEqual(data["skipped"], 2)
        self.assertEqual(data["allowed_skips"], [f"{self.module}.Mixed.test_known"])
        self.assertFalse(self.ship_accepts())

    def test_exact_source_reason_is_required(self) -> None:
        win = "skipIf" if sys.platform == "win32" else "skipUnless"
        self.run_record(
            "import sys, unittest\nclass Exact(unittest.TestCase):\n"
            f'    @unittest.{win}(sys.platform == "win32", "exact reason")\n'
            "    def test_one(self): pass\n"
        )
        case = sys.modules[self.module].Exact("test_one")
        self.assertEqual(allowed_environment_skips([(case, "changed reason")]), [])

    def test_empty_reason_does_not_approve_a_platform_skip(self) -> None:
        win = "skipIf" if sys.platform == "win32" else "skipUnless"
        data = self.run_record(
            "import sys, unittest\nclass Unexplained(unittest.TestCase):\n"
            f'    @unittest.{win}(sys.platform == "win32", "")\n'
            "    def test_empty(self): pass\n"
        )
        self.assertEqual(data["skipped"], 1)
        self.assertEqual(data["allowed_skips"], [])
        self.assertFalse(self.ship_accepts())

    def test_known_body_guards_require_exact_identity_reason_and_environment(self) -> None:
        import test_matt_staleness as matt
        case = matt.TestMattStaleness("test_shared_skills_staleness")
        missing = self.root / "absent-matt"
        with patch.object(matt, "MATT_REPO", missing):
            reason = f"Matt repo {missing} is absent"
            self.assertEqual(allowed_environment_skips([(case, reason)]), [case.id()])
            self.assertEqual(allowed_environment_skips([(case, reason + " changed")]), [])
            self.assertEqual(allowed_environment_skips([(case, "Sync file is absent")]), [])
            missing.mkdir()
            self.assertEqual(allowed_environment_skips([(case, reason)]), [])
        import test_heavy_job_windows as windows
        case = windows.WindowsChildTest("test_interrupt_during_child_wait_kills_child_and_releases_lease")
        expected = [case.id()] if os.name != "nt" else []
        self.assertEqual(allowed_environment_skips([(case, "Windows Job Object path")]), expected)
        self.assertEqual(allowed_environment_skips([(case, "Windows Job Object path changed")]), [])
        import test_repair_enforcement as repair
        case = repair.TestRepairEnforcement("test_zero_pytest_injection_on_fake_project")
        reason = "pytest is not installed in current Python environment or repo .venv"
        with patch.object(repair, "_find_pytest_python", return_value=None):
            self.assertEqual(allowed_environment_skips([(case, reason)]), [case.id()])
            self.assertEqual(allowed_environment_skips([(case, reason + " changed")]), [])
        with patch.object(repair, "_find_pytest_python", return_value="/usr/bin/python3"):
            self.assertEqual(allowed_environment_skips([(case, reason)]), [])


if __name__ == "__main__":
    unittest.main()
