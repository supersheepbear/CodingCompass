"""Launch/death interleavings with fake signals, systemd and user commands."""

import contextlib
import io
import json
from pathlib import Path
import signal
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from agy_task import heavy_job_linux_host as host
from agy_task import heavy_job_posix as posix


class PosixLaunchTest(unittest.TestCase):
    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.scope = posix.Scope(self.root, {
            "command": ["fake-command"], "cwd": str(self.root), "shell": False,
            "output_dir": str(self.root), "cache": "warm",
            "host_lock_held": True, "nested": False})
        self.events = []
        self.handler = self.interrupted
        self.stack.enter_context(patch.object(posix.signal, "signal", side_effect=self.set_handler))
        self.stack.enter_context(patch.object(posix, "_birth", return_value="777"))
        self.stack.enter_context(patch.object(self.scope, "preflight"))
        self.kill = self.stack.enter_context(patch.object(self.scope, "kill", side_effect=self.kill_scope))
        self.stack.enter_context(patch.object(posix.time, "sleep"))
        self.stack.enter_context(patch.object(
            posix, "p_cores", return_value=host.PCoreSelection([], "non-hybrid")))
        self.stack.enter_context(patch.object(posix, "telemetry", return_value={}))
        self.governor = Mock(previous={}, restored={})
        self.governor.restore.side_effect = lambda: self.events.append("restored") or []
        self.stack.enter_context(patch.object(posix, "Governors", return_value=self.governor))
        self.stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        self.execute = self.stack.enter_context(patch.object(subprocess, "call", return_value=0))
        self.registered = False
        self.stopped = False
        self.stack.enter_context(patch.object(posix, "scope_empty",
                                             side_effect=lambda _: not self.registered or self.stopped))
        self.payload = None
        self.child = Mock()
        self.child.poll.side_effect = self.poll_launcher
        self.child.wait.side_effect = self.wait_launcher
        self.child.kill.side_effect = self.stop_launcher

    def interrupted(self, *_):
        raise posix.HolderGone("holder EOF / SIGTERM")

    def set_handler(self, number, handler):
        self.assertEqual(number, signal.SIGTERM)
        previous, self.handler = self.handler, handler
        return previous

    def terminate(self):
        if self.handler != signal.SIG_IGN:
            self.handler(signal.SIGTERM, None)

    def kill_scope(self, unit):
        self.events.append("kill")
        if self.registered:
            self.stopped = True

    def stop_launcher(self):
        self.events.append("launcher-killed")
        self.stopped = True

    def wait_launcher(self):
        self.events.append("waited")
        self.assertTrue(self.stopped)
        return 0

    def poll_launcher(self):
        if not self.registered:
            self.registered = True
            self.events.append("registered")
            self.assert_gate_closed()
        return 0 if self.stopped else None

    def assert_gate_closed(self):
        request = json.loads(self.payload.read_text())
        original = Path.read_text
        def read(path, *args, **kwargs):
            if str(path).replace("\\", "/") == "/proc/self/cgroup":
                return "0::/" + request["unit"]
            return original(path, *args, **kwargs)
        with patch.object(Path, "read_text", read), patch.object(posix.os, "chdir"):
            try:
                posix.scope_exec(self.payload)
            except OSError as exc:
                self.assertIn("cleanup already started", str(exc))
        self.assertEqual(self.execute.call_count, 0, "user command started after cleanup")
        self.assertTrue(Path(request["cancelled"]).exists())

    def run_failure(self, launch, error=posix.HolderGone):
        with patch.object(subprocess, "Popen", side_effect=launch):
            with self.assertRaises(error):
                posix.timing_run(self.scope.request, self.root, self.scope)
        self.assert_gate_closed()  # A late registration after final cleanup refuses user code.
        self.assertEqual(len(list(self.root.glob("*.cancelled"))), 1)
        self.assertIn("restored", self.events)
        self.execute.assert_not_called()

    def test_holder_death_inside_popen_before_handle_assignment(self):
        def launch(argv, **_):
            self.payload = Path(argv[-1])
            self.events.append("created")
            self.terminate()
            return self.child
        self.run_failure(launch)
        self.child.wait.assert_called_once()
        self.assertLess(self.events.index("waited"), self.events.index("restored"))
        self.assertLess(self.events.index("registered"), self.events.index("restored"))

    def death_while_waiting(self, registered):
        def launch(argv, **_):
            self.payload = Path(argv[-1])
            self.registered = registered
            def wait():
                self.child.wait.side_effect = self.wait_launcher
                self.terminate()
            self.child.wait.side_effect = wait
            return self.child
        self.run_failure(launch)
        self.assertLess(self.events.index("waited"), self.events.index("restored"))

    def test_death_before_scope_registration(self):
        self.death_while_waiting(False)

    def test_sigterm_after_scope_registration(self):
        self.death_while_waiting(True)

    def test_popen_exception_closes_gate_without_a_child_handle(self):
        def launch(argv, **_):
            self.payload = Path(argv[-1])
            raise OSError("Popen failed")
        self.run_failure(launch, OSError)
        self.child.wait.assert_not_called()

    def test_scope_registration_exception_waits_and_closes_gate(self):
        def launch(argv, **_):
            self.payload = Path(argv[-1])
            self.child.wait.side_effect = [RuntimeError("registration failed"), 0]
            return self.child
        self.run_failure(launch, RuntimeError)
        self.assertEqual(self.child.wait.call_count, 2)

    def test_repeated_sigterm_during_cleanup_cannot_skip_wait(self):
        def launch(argv, **_):
            self.payload = Path(argv[-1])
            self.terminate()
            return self.child
        original = self.kill_scope
        def kill(unit):
            self.terminate()
            original(unit)
        self.kill.side_effect = kill
        self.run_failure(launch)
        self.child.wait.assert_called_once()

    def test_cleanup_kill_error_still_kills_and_waits_for_launcher(self):
        def launch(argv, **_):
            self.payload = Path(argv[-1])
            self.terminate()
            return self.child
        self.child.poll.side_effect = lambda: None if not self.stopped else 0
        self.kill.side_effect = [OSError("kill failed"), None, None]
        self.run_failure(launch, OSError)
        self.child.kill.assert_called_once()
        self.child.wait.assert_called_once()
        self.assertLess(self.events.index("waited"), self.events.index("restored"))

    def test_launcher_timeout_is_killed_and_waited_before_final_cleanup(self):
        def launch(argv, **_):
            self.payload = Path(argv[-1])
            self.terminate()
            return self.child
        self.child.poll.side_effect = lambda: None if not self.stopped else 0
        with patch.object(posix.time, "monotonic", side_effect=[0, 31]):
            self.run_failure(launch, OSError)
        self.child.kill.assert_called_once()
        self.child.wait.assert_called_once()
        self.assertLess(self.events.index("waited"), self.events.index("restored"))


if __name__ == "__main__":
    unittest.main()
