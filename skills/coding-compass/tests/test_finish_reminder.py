"""Tests for the finish reminder about Compass smoke runs before merging."""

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
    from .test_finish_cmd import FinishCommandTest, _git
except ImportError:
    from test_finish_cmd import FinishCommandTest, _git


class FinishReminderTest(FinishCommandTest):
    def test_compass_change_prints_release_smoke_reminder(self):
        _git(self.repo, "branch", "baseline")
        (self.repo / "skills/coding-compass/notes.md").write_text("change\n", encoding="utf-8")
        _git(self.repo, "add", "skills/coding-compass/notes.md")
        _git(self.repo, "commit", "-m", "compass change")
        self.sha = _git(self.repo, "rev-parse", "HEAD")
        self.review_args = [
            arg for run_id in self._lineup_runs("compass") for arg in ("--review", run_id)
        ]
        self._record()
        with mock.patch("agy_task.commands.finish_cmd._run_full_suite") as suite:
            result = self._finish("--base", "baseline")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("可以发布", result.stdout)
        self.assertIn("在本仓试派一次最小写手任务", result.stdout)
        self.assertIn("finish --ship --smoke-cwd", result.stdout)
        self.assertNotIn("agy-task.py spawn", result.stdout)
        suite.assert_not_called()

    def test_non_compass_change_omits_release_smoke_reminder(self):
        _git(self.repo, "branch", "baseline")
        (self.repo / "README.md").write_text("hello\nchange\n", encoding="utf-8")
        _git(self.repo, "add", "README.md")
        _git(self.repo, "commit", "-m", "readme change")
        self.sha = _git(self.repo, "rev-parse", "HEAD")
        self.review_args = [
            arg for run_id in self._lineup_runs("readme") for arg in ("--review", run_id)
        ]
        self._record()
        with mock.patch("agy_task.commands.finish_cmd._run_full_suite") as suite:
            result = self._finish("--base", "baseline")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("可以发布", result.stdout)
        self.assertNotIn("在本仓试派一次最小写手任务", result.stdout)
        suite.assert_not_called()


def _iter_tests(suite):
    for test in suite:
        if isinstance(test, unittest.TestSuite):
            yield from _iter_tests(test)
        else:
            yield test


def load_tests(loader, standard_tests, pattern):
    own = {name for name in vars(FinishReminderTest) if name.startswith("test")}
    return unittest.TestSuite(
        test for test in _iter_tests(standard_tests) if test._testMethodName in own
    )


if __name__ == "__main__":
    unittest.main()
