"""POSIX temp label and interpreter defaults reach briefs and commands."""

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import platform_ops
from agy_task.spawn_checks import collect_spawn_checks

BRIEF = (
    "## Goal\nFix dispatch\n## Why\nAvoid wasted runs\n"
    "## Current state\nBaseline: 1e0e60d\n## Completion criteria\n- Done\n"
    "## Validation\nbreadth: smallest\n"
)


class PosixTempLabelTest(unittest.TestCase):
    def setUp(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.cwd = Path(holder.name)

    def _check(self, prompt=BRIEF, agent="agy", group="worker"):
        return collect_spawn_checks(prompt, self.cwd, agent, group, check_brief=True)

    def test_temp_label_and_python_command_follow_host_platform(self):
        with patch.object(platform_ops.sys, "platform", "win32"):
            self.assertEqual(platform_ops.temp_dir_label(), "%TEMP%")
            self.assertEqual(platform_ops.python_command(), "python")
        with (
            patch.object(platform_ops.sys, "platform", "linux"),
            patch.dict(platform_ops.os.environ, {"TMPDIR": "/var/tmpX"}),
        ):
            self.assertEqual(platform_ops.temp_dir_label(), "$TMPDIR")
            self.assertEqual(platform_ops.python_command(), "python3")
        with (
            patch.object(platform_ops.sys, "platform", "linux"),
            patch.dict(platform_ops.os.environ, {}, clear=True),
        ):
            self.assertEqual(platform_ops.temp_dir_label(), "/tmp")

    def test_posix_temp_label_reaches_the_brief(self):
        with (
            patch.object(platform_ops.sys, "platform", "linux"),
            patch.dict(platform_ops.os.environ, {"TMPDIR": "/var/tmpX"}),
        ):
            prompt, errors, _ = self._check()
        self.assertEqual(errors, [])
        self.assertIn("Temp dir: $TMPDIR/compass/<ticket>/<run-id>/", prompt)
        self.assertNotIn("%TEMP%", prompt)
        with (
            patch.object(platform_ops.sys, "platform", "linux"),
            patch.dict(platform_ops.os.environ, {}, clear=True),
        ):
            prompt, errors, _ = self._check()
        self.assertEqual(errors, [])
        self.assertIn("Temp dir: /tmp/work/<ticket>/<run-id>/", prompt)


if __name__ == "__main__":
    unittest.main()
