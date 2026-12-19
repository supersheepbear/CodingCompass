"""One containment owner, including real main/Scope paths and lock handoff."""

import contextlib
import io
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from agy_task import heavy_job as heavy
from agy_task import heavy_job_linux_host as host
from agy_task import heavy_job_posix as posix


class PosixOwnershipTest(unittest.TestCase):
    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.stack.enter_context(patch.object(signal, "signal"))
        self.stack.enter_context(patch.object(posix.threading, "Thread"))
        self.stack.enter_context(patch.object(posix, "_birth", return_value="777"))
        self.stack.enter_context(contextlib.redirect_stderr(io.StringIO()))

    def request(self, name, **changes):
        request = {"command": ["user-command"], "cwd": str(self.root), "shell": False,
                   "timing": False, "nested": False, "cache": "warm",
                   "host_lock_held": True, "output_dir": str(self.root)}
        request.update(changes)
        path = self.root / name
        path.write_text(json.dumps(request))
        return path

    def main(self, path):
        with patch.object(sys, "argv", ["heavy_job_posix.py", "supervisor", str(path), "123"]):
            return posix.main()

    def test_outer_holder_death_covers_nested_reexec_and_daemon_descendants(self):
        for death in ("SIGTERM", "SIGKILL EOF"):
            with self.subTest(death=death):
                members, launched = {}, []
                current = [None]
                outer = self.request("outer.json")
                inner = self.request("inner.json", nested=True, command="nested command", shell=True)

                def systemctl(argv, **_):
                    if argv[2] == "kill":
                        members.pop(argv[-1], None)
                        return SimpleNamespace(returncode=0)
                    self.assertEqual(argv[2], "show")
                    return SimpleNamespace(returncode=0, stdout="LoadState=not-found\n")

                def command(argv, **kwargs):
                    self.assertEqual(argv, "nested command")
                    self.assertEqual(kwargs, {"cwd": str(self.root), "shell": True})
                    # Kernel membership is inherited across exec, setsid and
                    # double fork; parent PID/session changes cannot move it.
                    members[current[0]].update({"inner holder", "re-exec", "daemon grandchild"})
                    outer_scope.kill(current[0])  # outer watchdog's kill, while inner is live
                    self.assertFalse(members, "nested user command escaped outer cleanup")
                    return 7

                def launch(argv, **_):
                    payload = json.loads(Path(argv[-1]).read_text())
                    unit = payload["unit"]
                    launched.append(unit)
                    self.assertEqual(len(launched), 1, "nested invocation created a separate scope")
                    current[0] = unit
                    members[unit] = {"outer command"}
                    child = Mock()
                    def wait():
                        child.wait.side_effect = None
                        child.wait.return_value = 0
                        self.assertEqual(self.main(inner), 7)
                        raise posix.HolderGone(death)
                    child.wait.side_effect = wait
                    child.poll.side_effect = lambda: None if unit in members else 0
                    return child

                outer_scope = posix.Scope(self.root, json.loads(outer.read_text()))
                with patch.object(posix, "Scope", return_value=outer_scope), \
                        patch.object(outer_scope, "preflight"), \
                        patch.object(subprocess, "Popen", side_effect=launch), \
                        patch.object(subprocess, "call", side_effect=command), \
                        patch.object(subprocess, "run", side_effect=systemctl), \
                        patch.object(posix, "Governors") as governors, \
                        patch.object(posix, "privileged") as writes:
                    with self.assertRaises(posix.HolderGone):
                        self.main(outer)
                self.assertFalse(members)  # only now may the host lock be handed off
                self.assertEqual(len(launched), 1)
                governors.assert_not_called()
                writes.assert_not_called()

    def test_nested_timing_refused_before_scope_watchdog_or_host_changes(self):
        path = self.request("nested.json", nested=True, timing=True, cache="cold")
        with patch.object(posix, "Scope") as scope, \
                patch.object(posix, "Governors") as governor, \
                patch.object(posix, "privileged") as writes, \
                patch.object(subprocess, "call") as command:
            with self.assertRaisesRegex(OSError, "nested Linux timing refused"):
                self.main(path)
            with self.assertRaisesRegex(OSError, "nested Linux timing refused"):
                posix.timing_run(json.loads(path.read_text()), self.root, Mock())
        for operation in (scope, governor, writes, command, posix.threading.Thread):
            operation.assert_not_called()

    def test_full_suite_run_child_forwards_primary_or_nested_lease(self):
        # full-suite uses _lease_environment + run_child instead of run_heavy.
        for nested in (False, True):
            lease = SimpleNamespace(nested=nested, child_env=lambda: {heavy.LEASE_ENV: "proof"})
            with self.subTest(nested=nested), \
                    patch.object(heavy, "os", SimpleNamespace(name="posix", environ=os.environ)), \
                    patch.object(posix, "supervise", return_value=4) as supervise:
                with heavy._lease_environment(lease):
                    self.assertEqual(heavy.run_child(["fake"]), 4)
                self.assertIs(supervise.call_args.kwargs["lease"], lease)
                self.assertIsNone(heavy._active_lease.get())

    def test_standalone_run_child_acquires_lease_before_supervision(self):
        lease = Mock(nested=False)
        lease.child_env.return_value = {heavy.LEASE_ENV: "proof"}
        manager = Mock()
        manager.__enter__ = Mock(return_value=lease)
        manager.__exit__ = Mock(return_value=False)
        def supervise(*args, **kwargs):
            self.assertIs(kwargs["lease"], lease)
            self.assertIs(heavy._active_lease.get(), lease)
            return 6
        with patch.object(heavy, "os", SimpleNamespace(name="posix", environ=os.environ)), \
                patch.object(heavy, "HeavyLease", return_value=manager) as acquire, \
                patch.object(posix, "supervise", side_effect=supervise):
            self.assertEqual(heavy.run_child(["fake"]), 6)
        acquire.assert_called_once_with("smoke")
        manager.__exit__.assert_called_once()

    def test_cleanup_retains_lock_across_kill_errors_and_population_delay(self):
        scope = posix.Scope(self.root, {})
        scope.units = ["fake.scope"]
        events = []
        with patch.object(scope, "kill", side_effect=[subprocess.TimeoutExpired("kill", 15), None, None]), \
                patch.object(posix, "scope_empty", side_effect=[False, True]) as empty, \
                patch.object(posix.time, "sleep", side_effect=lambda _: events.append("lock retained")):
            failures = scope.close()
            events.append("lock released")
        self.assertEqual(empty.call_count, 2)
        self.assertEqual(events, ["lock retained", "lock retained", "lock released"])
        self.assertIn("retaining host lock", failures[0])

    def test_successful_kill_does_not_release_lock_on_unverifiable_exit(self):
        scope = posix.Scope(self.root, {})
        scope.units = ["fake.scope"]
        with patch.object(scope, "kill"), \
                patch.object(posix, "scope_empty", side_effect=[OSError("bus lost"), ValueError("bad state"), True]), \
                patch.object(posix.time, "sleep") as wait:
            self.assertEqual(len(scope.close()), 2)
        self.assertEqual(wait.call_count, 2)

    def test_closed_diagnostic_pipe_cannot_interrupt_cleanup(self):
        scope = posix.Scope(self.root, {})
        scope.units = ["fake.scope"]
        with patch.object(scope, "kill", side_effect=[OSError("bus lost"), None]) as kill, \
                patch.object(posix, "scope_empty", return_value=True), \
                patch.object(posix.time, "sleep"), \
                patch("builtins.print", side_effect=BrokenPipeError):
            self.assertEqual(len(scope.close()), 1)
        self.assertEqual(kill.call_count, 2)

    def test_kernel_population_and_manager_failure_states(self):
        cases = [("loaded", "/user.slice/fake.scope", 0, "populated 1\n", False),
                 ("loaded", "/user.slice/fake.scope", 0, "populated 0\n", True),
                 ("not-found", "", 1, "", True),
                 ("loaded", "", 0, "", OSError),
                 ("loaded", "/", 0, "", OSError),
                 ("loaded", "/user.slice/fake.scope", 1, "", OSError),
                 ("loaded", "/user.slice/fake.scope", 0, "", ValueError)]
        for state, group, code, contents, expected in cases:
            with self.subTest(state=state, group=group, contents=contents, code=code), \
                    patch.object(subprocess, "run", return_value=SimpleNamespace(
                        returncode=code, stdout=f"LoadState={state}\nControlGroup={group}\n", stderr="lost")), \
                    patch.object(Path, "read_text", return_value=contents):
                if isinstance(expected, type):
                    with self.assertRaises(expected):
                        host.scope_empty("fake.scope")
                else:
                    self.assertEqual(host.scope_empty("fake.scope"), expected)


if __name__ == "__main__":
    unittest.main()
