"""Public Linux containment boundaries; all OS changes and commands are faked."""

import json
import os
from pathlib import Path
import signal
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from agy_task import heavy_job_posix as posix


class PosixLifecycleTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def payload(self, **overrides):
        request = {"supervisor_pid": 123, "supervisor_birth": "777",
                   "unit": "fake.scope", "cpus": [0, 1], "cwd": str(self.root),
                   "command": ["fake-command", "argument"], "shell": False,
                   "cancelled": str(self.root / "cancelled"),
                   "ready": str(self.root / "ready")}
        request.update(overrides)
        path = self.root / "request.json"
        path.write_text(json.dumps(request))
        return path

    def test_exec_gate_refuses_wrong_cgroup_before_starting_user_command(self):
        payload = self.payload()
        original = Path.read_text
        def read(path, *args, **kwargs):
            if str(path).replace("\\", "/") == "/proc/self/cgroup":
                return "0::/unrelated.scope"
            return original(path, *args, **kwargs)
        with patch.object(posix, "_birth", return_value="777"), \
                patch.object(Path, "read_text", read), patch.object(subprocess, "call") as execute:
            with self.assertRaisesRegex(OSError, "requested cgroup v2"):
                posix.scope_exec(payload)
        execute.assert_not_called()
        self.assertFalse((self.root / "ready").exists())

    def test_cancelled_gate_and_recycled_supervisor_pid_refuse_to_launch(self):
        payload = self.payload()
        with patch.object(posix, "_birth", return_value="different"), \
                patch.object(subprocess, "call") as execute:
            with self.assertRaisesRegex(OSError, "no longer exists"):
                posix.scope_exec(payload)
            (self.root / "cancelled").touch()
            with self.assertRaisesRegex(OSError, "cleanup already started"):
                posix.scope_exec(payload)
        execute.assert_not_called()

    def test_affinity_gate_and_measurements_inside_scope(self):
        payload = self.payload()
        original = Path.read_text
        def read(path, *args, **kwargs):
            if str(path).replace("\\", "/") == "/proc/self/cgroup":
                return "0::/user.slice/fake.scope"
            return original(path, *args, **kwargs)
        with patch.object(posix, "_birth", return_value="777"), \
                patch.object(Path, "read_text", read), \
                patch.object(os, "sched_setaffinity", create=True) as pin, \
                patch.object(os, "sched_getaffinity", return_value={0, 1}, create=True), \
                patch.object(os, "chdir"), patch.object(subprocess, "call", return_value=3) as execute, \
                patch.object(posix, "telemetry", return_value={"fake": 1}), \
                patch.object(posix.time, "monotonic", side_effect=[10, 10.25]):
            self.assertEqual(posix.scope_exec(payload), 3)
        pin.assert_called_once_with(0, [0, 1])
        execute.assert_called_once_with(["fake-command", "argument"])
        result = json.loads((self.root / "ready.result").read_text())
        self.assertEqual(result["elapsed_seconds"], .25)
        self.assertEqual(result["exit_code"], 3)
        self.assertEqual(result["start"], {"fake": 1})

    def test_affinity_mismatch_refuses_before_user_command(self):
        payload = self.payload()
        original = Path.read_text
        def read(path, *args, **kwargs):
            if str(path).replace("\\", "/") == "/proc/self/cgroup":
                return "0::/fake.scope"
            return original(path, *args, **kwargs)
        with patch.object(posix, "_birth", return_value="777"), \
                patch.object(Path, "read_text", read), \
                patch.object(os, "sched_setaffinity", create=True), \
                patch.object(os, "sched_getaffinity", return_value={0, 2}, create=True), \
                patch.object(subprocess, "call") as execute:
            with self.assertRaisesRegex(OSError, "affinity verification"):
                posix.scope_exec(payload)
        execute.assert_not_called()

    def test_supervisor_inherits_lock_but_not_pipe_writer_and_waits_for_cleanup(self):
        child = Mock()
        child.wait.side_effect = [KeyboardInterrupt(), 0]
        child.poll.return_value = None
        lease = SimpleNamespace(stream=SimpleNamespace(fileno=lambda: 987), nested=False)
        with patch.object(subprocess, "Popen", return_value=child) as launch, \
                patch.object(os, "pipe", return_value=(123, 124)), patch.object(os, "close") as close:
            with self.assertRaises(KeyboardInterrupt):
                posix.supervise(["fake-command"], lease=lease)
        self.assertEqual(launch.call_args.kwargs["pass_fds"], [123, 987])
        self.assertTrue(launch.call_args.kwargs["start_new_session"])
        # os.close is also used by tempfile/shutil while the temp dir is cleaned
        # up; only the pipe descriptors under test are meaningful here.
        closed_pipe_fds = [call.args[0] for call in close.call_args_list
                           if call.args and call.args[0] in (123, 124)]
        self.assertEqual(closed_pipe_fds, [123, 124])
        self.assertEqual(child.wait.call_count, 2)

    def test_fake_systemd_launcher_receives_scope_and_returns_command_exit(self):
        scope = posix.Scope(self.root, {"command": ["fake-command"]})
        def launch(argv, **kwargs):
            request = json.loads(Path(argv[-1]).read_text())
            Path(request["ready"]).write_text(json.dumps({"cgroup": ["0::/" + request["unit"]]}))
            Path(request["ready"] + ".result").write_text(json.dumps({"elapsed_seconds": .125, "exit_code": 3}))
            self.assertEqual(request["cpus"], [0, 1])
            return SimpleNamespace(wait=lambda: 3, poll=lambda: 3)
        with patch.object(posix, "_birth", return_value="777"), \
                patch.object(subprocess, "Popen", side_effect=launch), patch.object(scope, "kill") as kill:
            self.assertEqual(scope.run([0, 1]), 3)
        self.assertEqual(scope.evidence[0]["elapsed_seconds"], .125)
        self.assertEqual(kill.call_count, 2)

    def test_interrupt_while_systemd_starts_keeps_gate_cancelled(self):
        scope = posix.Scope(self.root, {"command": ["fake-command"]})
        child = Mock()
        child.wait.side_effect = [posix.HolderGone("SIGKILL pipe EOF"), 0]
        child.poll.side_effect = [None, 0, 0]
        with patch.object(posix, "_birth", return_value="777"), \
                patch.object(subprocess, "Popen", return_value=child), \
                patch.object(scope, "kill") as kill, patch.object(posix.time, "sleep"):
            with self.assertRaises(posix.HolderGone):
                scope.run([])
        self.assertEqual(len(list(self.root.glob("*.cancelled"))), 1)
        self.assertGreaterEqual(kill.call_count, 2)

    def test_invalid_cache_refused_before_any_process(self):
        with patch.object(subprocess, "Popen") as launch:
            with self.assertRaisesRegex(ValueError, "cache must be"):
                posix.supervise(["fake-command"], cache="unknown")
        launch.assert_not_called()

    def test_supervisor_launch_refusal_is_an_oserror_in_the_original_caller(self):
        child = Mock()
        child.wait.return_value, child.poll.return_value = 1, 1
        def launch(argv, **kwargs):
            (Path(argv[-2]).parent / "failure.json").write_text(json.dumps({
                "type": "OSError", "message": "containment unavailable: no user session"}))
            return child
        with patch.object(subprocess, "Popen", side_effect=launch), \
                patch.object(os, "pipe", return_value=(123, 124)), patch.object(os, "close"):
            with self.assertRaisesRegex(OSError, "containment unavailable"):
                posix.supervise(["fake-command"])


if __name__ == "__main__":
    unittest.main()
