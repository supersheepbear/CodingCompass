"""Finish runs the same preflight gates as ship dry-run before the full suite."""

import os
from pathlib import Path
import sys
import unittest
from unittest import mock

os.environ["CODING_COMPASS_TEST"] = "1"
os.environ.pop("AGY_TASK_RUN_ID", None)

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

try:
    from .test_finish_cmd import FinishCommandTest
except ImportError:
    from test_finish_cmd import FinishCommandTest


class FinishPreflightTest(FinishCommandTest):
    def test_milestone_gate_stops_before_suite_when_project_requires_it(self):
        (self.repo / "pyproject.toml").write_text(
            "[tool.coding-compass]\nrequire_milestone = true\n", encoding="utf-8"
        )
        with (
            mock.patch(
                "agy_task.ship.check_ticket_milestones",
                return_value=(False, "Refusal: ticket lacks milestone"),
            ) as milestone,
            mock.patch(
                "agy_task.commands.finish_cmd._run_full_suite"
            ) as suite,
        ):
            result = self._finish()
        self.assertEqual(result.returncode, 1)
        self.assertIn("[milestones]", result.stdout)
        self.assertIn("ticket lacks milestone", result.stdout)
        milestone.assert_called_once()
        suite.assert_not_called()


def _iter_tests(suite):
    for test in suite:
        if isinstance(test, unittest.TestSuite):
            yield from _iter_tests(test)
        else:
            yield test


def load_tests(loader, standard_tests, pattern):
    own = {name for name in vars(FinishPreflightTest) if name.startswith("test")}
    return unittest.TestSuite(
        test for test in _iter_tests(standard_tests) if test._testMethodName in own
    )


if __name__ == "__main__":
    unittest.main()
