"""Records produced by failing unittest suites cannot pass the ship check."""

import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

TESTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS_DIR))
sys.path.insert(0, str(TESTS_DIR.parent / "scripts"))

import run_full
from agy_task.ship_checks import check_full_suite_record


class FailedSuiteRecordTest(unittest.TestCase):
    def test_generated_failure_and_error_records_are_rejected_by_ship(self) -> None:
        for index, statement in enumerate(('self.fail("expected failure")', 'raise RuntimeError("expected error")')):
            with self.subTest(statement=statement), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                tests = root / "tests"
                tests.mkdir()
                module = f"test_failed_record_sample_{index}"
                self.addCleanup(sys.modules.pop, module, None)
                (tests / f"{module}.py").write_text(
                    "import unittest\nclass Sample(unittest.TestCase):\n"
                    f"    def test_result(self):\n        {statement}\n", encoding="utf-8",
                )
                common = root / "git"
                sha = f"failed{index}"
                record = common / "compass" / "full-suite" / f"{sha}.json"
                real_runs = root / "fake-runs"
                real_runs.mkdir()
                with (patch.object(run_full, "TESTS_DIR", tests),
                      contextlib.redirect_stdout(io.StringIO()) as output,
                      contextlib.redirect_stderr(io.StringIO())):
                    code = run_full.run_full_suite([
                        "run_full.py", "--record-file", str(record), "--commit", sha,
                        "--lock-path", str(root / "suite.lock"), "--real-runs-dir", str(real_runs),
                    ])
                self.assertEqual(code, 1)
                self.assertIn("status: FAIL", output.getvalue())
                data = json.loads(record.read_text(encoding="utf-8"))
                self.assertFalse(data["ok"])
                self.assertEqual((data["failures"], data["errors"]), (1 - index, index))
                with patch("agy_task.ship_checks.get_git_common_dir", return_value=common):
                    accepted, reason = check_full_suite_record(root, sha)
                self.assertFalse(accepted)
                self.assertIn("failure(s)", reason)
