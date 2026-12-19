"""Runner cleanup failure must still restore host signal handlers."""

import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))


class CleanupRestoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name).resolve()
        self.workspace = base / "workspace"
        self.workspace.mkdir()
        self.runs = base / "runs"
        self.runs.mkdir()

    def test_cleanup_error_still_restores_host_signals(self):
        from agy_task.runner import run_headless_agy

        installer = mock.Mock()
        installer.cleanup.side_effect = OSError("cleanup failed")
        restore = mock.Mock()
        with (
            mock.patch.dict(os.environ, {"OPENCODE_BIN": "/bin/true", "ODKEY_BIN": ""}),
            mock.patch(
                "agy_task.backends.opencode.OpenCodeBackend.setup_guard",
                return_value=installer,
            ),
            mock.patch("agy_task.runner.install_host_interrupt_handler", return_value=restore),
            mock.patch("agy_task.runner._execute_turn_proc", return_value=(0, False, None, "")),
            mock.patch("agy_task.backends.opencode.auto_commit"),
            self.assertRaises(OSError),
        ):
            run_headless_agy(
                "cleanup-restore", "cleanup probe", self.workspace, runs_dir=self.runs,
                agent="opencode", model="relay/deepseek-v4.1-flash-eco", effort="high",
                guard=True, no_account_check=True, task_role="worker",
            )
        installer.cleanup.assert_called_once()
        restore.assert_called_once()


if __name__ == "__main__":
    unittest.main()
