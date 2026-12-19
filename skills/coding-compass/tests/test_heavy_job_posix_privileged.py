"""Shared privileged-command lifetime and cold/warm lock handoff regressions."""

import ast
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
from agy_task.host_load import IdleResult


class PrivilegedLifetimeTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.handlers = {sig: self.interrupted for sig in (signal.SIGTERM, signal.SIGINT)}
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.object(signal, "signal", side_effect=self.install))
        self.stack.enter_context(patch.object(signal, "raise_signal", side_effect=self.notify))
        self.stack.enter_context(contextlib.redirect_stdout(io.StringIO()))

    def interrupted(self, *_):
        raise posix.HolderGone("holder died")

    def install(self, sig, handler):
        previous = self.handlers[sig]
        self.handlers[sig] = handler
        return previous

    def notify(self, sig=signal.SIGTERM):
        handler = self.handlers[sig]
        if handler != signal.SIG_IGN:
            handler(sig, None)

    def test_cold_cache_death_never_writes_after_lock_release_or_next_warm_timing(self):
        for point in ("launch", "input", "written", "timeout", "pipe-error"):
            with self.subTest(point=point):
                self.handlers = {sig: self.interrupted for sig in self.handlers}
                events, queued = [], []
                child = Mock(pid=123, returncode=0)
                child.wait.side_effect = lambda: events.append("sudo reaped")

                def finish():
                    while queued:
                        queued.pop()
                        events.append("drop_caches")

                def launch(argv, **kwargs):
                    self.assertEqual(argv, ["sudo", "-n", "tee", "/proc/sys/vm/drop_caches"])
                    self.assertTrue(kwargs["start_new_session"])
                    if point == "launch":
                        self.notify()
                    return child

                def communicate(value=None, **kwargs):
                    if value is not None:
                        self.assertEqual(value, "3\n")
                        queued.append(value)
                        if point in ("input", "timeout", "pipe-error"):
                            self.notify()
                        if point == "timeout":
                            raise subprocess.TimeoutExpired("sudo", 15)
                        if point == "pipe-error":
                            raise OSError("broken pipe")
                        if point == "written":
                            finish()
                            self.notify(signal.SIGINT)
                    # The group member outlives sudo AND the inherited pipes.
                    return "", ""

                child.communicate.side_effect = communicate

                def group(pid, sig):
                    self.assertEqual((pid, sig), (123, 0))
                    if not queued:
                        raise ProcessLookupError
                    raise PermissionError  # root-owned tee remains alive

                def legacy_run(argv, **kwargs):
                    queued.append(kwargs["input"])
                    self.notify()  # subprocess.run kills sudo, leaving tee queued

                def timing(cache):
                    request = {"command": ["fake"], "output_dir": str(self.root / cache),
                               "cache": cache, "host_lock_held": True, "nested": False}
                    measured = {"frequency_khz": {"cpu0": 1},
                                "package_temperature_c": {"package": 40}}
                    scope = Mock(evidence=[{"elapsed_seconds": .1, "start": measured, "end": measured}])
                    scope.close.side_effect = lambda: events.append("scope cleanup") or []
                    scope.run.side_effect = lambda *_: events.append(cache + " run") or 0
                    governor = Mock(previous={}, restored={})
                    governor.restore.side_effect = lambda: events.append("restore") or []
                    with patch.object(posix, "Governors", return_value=governor), \
                            patch.object(posix, "p_cores",
                                         return_value=host.PCoreSelection([0], "non-hybrid")), \
                            patch.object(posix, "LinuxCounters"), \
                            patch.object(posix, "wait_for_idle", return_value=IdleResult("idle", "ok")), \
                            patch.object(posix, "telemetry", return_value=measured), \
                            patch.object(posix, "checked", return_value=""):
                        return posix.timing_run(request, self.root, scope)

                with patch.object(subprocess, "Popen", side_effect=launch), \
                        patch.object(subprocess, "run", side_effect=legacy_run), \
                        patch.object(host.os, "killpg", side_effect=group, create=True), \
                        patch.object(host.time, "sleep", side_effect=lambda _: finish()):
                    try:
                        with self.assertRaises(posix.HolderGone):
                            timing("cold")
                    finally:
                        events.append("lock released")
                    self.assertEqual(timing("warm"), 0)
                    finish()  # give any escaped tee another chance after handoff
                self.assertEqual(events.count("drop_caches"), 1)
                self.assertLess(events.index("drop_caches"), events.index("restore"))
                self.assertLess(events.index("restore"), events.index("lock released"))
                self.assertLess(events.index("lock released"), events.index("warm run"))
                self.assertNotIn("cold run", events)
                cold = json.loads(next((self.root / "cold").glob("host-idle-*.json")).read_text())
                warm = json.loads(next((self.root / "warm").glob("host-idle-*.json")).read_text())
                self.assertEqual(cold["status"], "reference-only")
                self.assertEqual(warm["status"], "acceptance")
                for path in self.root.glob("*/host-idle-*.json"):
                    path.unlink()

    def test_restore_write_defers_death_at_every_boundary(self):
        for point in ("launch", "input", "written"):
            with self.subTest(point=point):
                path = self.root / "policy0" / "scaling_governor"
                path.parent.mkdir(exist_ok=True)
                path.write_text("performance")
                governor = host.Governors(self.root)
                governor.previous = {path: "powersave"}
                child = Mock(pid=123, returncode=0)
                def communicate(value, **_):
                    if point == "input":
                        self.notify()
                    path.write_text(value)
                    if point == "written":
                        self.notify()
                    return "", ""
                child.communicate.side_effect = communicate
                def launch(*_, **kwargs):
                    self.assertTrue(kwargs["start_new_session"])
                    if point == "launch":
                        self.notify()
                    return child
                with patch.object(subprocess, "Popen", side_effect=launch), \
                        patch.object(host.os, "killpg", side_effect=ProcessLookupError, create=True):
                    with self.assertRaises(posix.HolderGone):
                        governor.restore()
                child.wait.assert_called_once_with()
                self.assertEqual(path.read_text().strip(), "powersave")

    def test_no_privileged_launch_bypasses_shared_helper(self):
        # Keep the sudo argv in one place; adding another direct launch fails.
        for module in (host, posix):
            tree = ast.parse(Path(module.__file__).read_text())
            sudo_functions = []
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    if any(isinstance(value, ast.Constant) and value.value == "sudo"
                           for value in ast.walk(node)):
                        sudo_functions.append(node.name)
            self.assertEqual(sudo_functions, ["privileged"] if module is host else [])
        tree = ast.parse(Path(host.__file__).read_text())
        setter = next(node for node in ast.walk(tree)
                      if isinstance(node, ast.FunctionDef) and node.name == "_set")
        self.assertTrue(any(isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                            and node.func.id == "privileged" for node in ast.walk(setter)))
        self.assertIs(posix.privileged, host.privileged)


if __name__ == "__main__":
    unittest.main()
