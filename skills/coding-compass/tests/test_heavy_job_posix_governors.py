"""Governor cancellation interleavings without real sudo or host changes."""

import contextlib
from pathlib import Path
import signal
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from agy_task import heavy_job_linux_host as host
from agy_task.heavy_job_posix import HolderGone


class GovernorCancellationTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.path = self.root / "policy0" / "scaling_governor"
        self.path.parent.mkdir()
        self.path.write_text("powersave")
        self.governor = host.Governors(self.root)
        self.handlers = {signal.SIGTERM: self.holder_gone,
                         signal.SIGINT: self.holder_gone}
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(host.os, "killpg", side_effect=ProcessLookupError, create=True))
        stack.enter_context(patch.object(host.signal, "signal", side_effect=self.install))
        stack.enter_context(patch.object(host.signal, "raise_signal", side_effect=self.notify))

    def holder_gone(self, *_):
        raise HolderGone("holder died")

    def install(self, signum, handler):
        previous = self.handlers[signum]
        self.handlers[signum] = handler
        return previous

    def notify(self, signum=signal.SIGTERM):
        handler = self.handlers[signum]
        if handler != signal.SIG_IGN:
            handler(signum, None)

    def test_death_before_during_and_after_write_waits_before_restore(self):
        for point in ("launch", "input", "written"):
            with self.subTest(point=point):
                self.path.write_text("powersave")
                events = []
                outstanding = []

                def finish():
                    for value in outstanding:
                        self.path.write_text(value)
                        events.append(value.strip())
                    outstanding.clear()

                def launch(argv, **kwargs):
                    self.assertEqual(argv, ["sudo", "-n", "tee", str(self.path)])
                    self.assertTrue(kwargs["start_new_session"])
                    child = Mock(returncode=0)
                    def communicate(value, **_):
                        outstanding.append(value)
                        if value == "performance\n" and point == "input":
                            self.notify()
                            self.notify()  # repeated death notification
                        finish()  # tee writes only after input/notification
                        if value == "performance\n" and point == "written":
                            self.notify()
                        return "", ""
                    child.communicate.side_effect = communicate
                    if not events and point == "launch":
                        self.notify()
                    return child

                # Model the old subprocess.run behavior too: killing sudo leaves
                # tee's input queued until after restore. The old code must fail.
                def legacy_run(argv, **kwargs):
                    outstanding.append(kwargs["input"])
                    self.notify()

                with patch.object(host.subprocess, "Popen", side_effect=launch), \
                        patch.object(host.subprocess, "run", side_effect=legacy_run):
                    try:
                        with self.assertRaises(HolderGone):
                            self.governor.performance()
                    finally:
                        failures = self.governor.restore()
                    finish()  # any surviving late writer now gets to run
                self.assertEqual(failures, [])
                self.assertEqual(self.path.read_text().strip(), "powersave")
                self.assertEqual(events, ["performance", "powersave"])
                self.assertEqual(self.governor.restored[str(self.path)], "powersave")

    def test_timeout_or_exception_drains_late_tee_before_restore(self):
        for error in (subprocess.TimeoutExpired("sudo", 15), OSError("pipe error")):
            with self.subTest(error=type(error).__name__):
                self.path.write_text("powersave")
                calls = []
                def launch(argv, **kwargs):
                    child = Mock(returncode=0)
                    queued = []
                    def communicate(value=None, **_):
                        if value == "performance\n":
                            queued.append(value)
                            raise error
                        if queued:
                            self.notify()  # cancellation also deferred while draining
                            self.path.write_text(queued.pop())
                            calls.append("late performance")
                        else:
                            self.path.write_text(value)
                            calls.append(value.strip())
                        return "", ""
                    child.communicate.side_effect = communicate
                    return child
                with patch.object(host.subprocess, "Popen", side_effect=launch):
                    with self.assertRaises(HolderGone):
                        self.governor.performance()
                    self.assertEqual(self.governor.restore(), [])
                self.assertEqual(calls, ["late performance", "powersave"])
                self.assertEqual(self.path.read_text().strip(), "powersave")

    def test_restore_writes_even_if_original_is_still_visible(self):
        self.governor.previous = {self.path: "powersave"}
        with patch.object(self.governor, "_set") as write:
            self.assertEqual(self.governor.restore(), [])
        write.assert_called_once_with(self.path, "powersave")

    def test_timeout_is_reported_after_writer_finishes_without_cancellation(self):
        child = Mock(returncode=0)
        def communicate(value=None, **_):
            if value is not None:
                raise subprocess.TimeoutExpired("sudo", 15)
            self.path.write_text("performance")
            return "", ""
        child.communicate.side_effect = communicate
        with patch.object(host.subprocess, "Popen", return_value=child):
            with self.assertRaises(subprocess.TimeoutExpired):
                self.governor.performance()
        child.wait.assert_called_once_with()
        self.assertEqual(self.path.read_text(), "performance")
        with patch.object(self.governor, "_set",
                          side_effect=lambda path, value: path.write_text(value)):
            self.assertEqual(self.governor.restore(), [])
        self.assertEqual(self.path.read_text(), "powersave")

    def test_broken_drain_still_waits_for_sudo_and_tee(self):
        child = Mock(returncode=0)
        child.communicate.side_effect = OSError("broken pipe")
        child.wait.side_effect = lambda: self.path.write_text("performance")
        with patch.object(host.subprocess, "Popen", return_value=child):
            with self.assertRaisesRegex(OSError, "broken pipe"):
                self.governor.performance()
        child.wait.assert_called_once_with()
        with patch.object(self.governor, "_set",
                          side_effect=lambda path, value: path.write_text(value)):
            self.assertEqual(self.governor.restore(), [])
        self.assertEqual(self.path.read_text(), "powersave")

    def test_restore_readback_mismatch_is_failure_without_success_record(self):
        self.governor.previous = {self.path: "powersave"}
        with patch.object(self.governor, "_set",
                          side_effect=lambda *_: self.path.write_text("performance")):
            errors = self.governor.restore()
        self.assertEqual(len(errors), 1)
        self.assertIn("verification failed", errors[0])
        self.assertEqual(self.governor.restored, {})

    def test_launch_failure_restores_signal_handlers_and_recorded_value(self):
        with patch.object(host.subprocess, "Popen", side_effect=OSError("sudo unavailable")):
            with self.assertRaisesRegex(OSError, "sudo unavailable"):
                self.governor.performance()
        self.assertEqual(self.handlers[signal.SIGTERM], self.holder_gone)
        self.assertEqual(self.governor.previous, {self.path: "powersave"})
        with patch.object(self.governor, "_set"):
            self.assertEqual(self.governor.restore(), [])


if __name__ == "__main__":
    unittest.main()
