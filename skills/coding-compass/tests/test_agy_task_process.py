"""Private task groups must drain before pipes and worker resources are released."""
import contextlib
import io
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import platform_process as processes
from agy_task import runner
from agy_task.backends import commandcode_guard as workers


class TaskGroupPolicyTest(unittest.TestCase):
    def process(self):
        proc = object.__new__(processes.LinuxTaskProcess)
        proc._child_created = False
        proc.pid, proc.args, proc.returncode = 100, ["fake-aswap"], None
        proc._start_ticks, proc._tree_done = 123, False
        proc._tree_lock, proc._waitpid_lock = threading.RLock(), threading.Lock()
        return proc

    def fields(self, ticks=123, group=100, session=100):
        fields = ["Z", "1", str(group), str(session)] + ["0"] * 16
        fields[19] = str(ticks)
        return fields

    def test_poll_observes_exit_without_reaping_identity_anchor(self):
        proc = self.process()
        with mock.patch.multiple(processes.os, create=True, P_PID=1, WEXITED=4,
                                 WNOHANG=1, WNOWAIT=0x1000000, CLD_EXITED=1), \
                mock.patch.object(processes.os, "waitid", create=True,
                                  return_value=SimpleNamespace(si_code=1, si_status=7)) as observe:
            self.assertEqual(proc.poll(), 7)
            self.assertIsNone(proc.returncode)
            observe.assert_called_once_with(1, 100, 4 | 1 | 0x1000000)

    def test_group_launcher_creates_a_new_session_and_captures_start_identity(self):
        def created(proc, *args, **kwargs):
            proc._child_created, proc.pid = False, 100
        with mock.patch.object(subprocess.Popen, "__init__", autospec=True, side_effect=created) as launch, \
                mock.patch.object(processes, "_proc_stat_fields", return_value=self.fields()):
            proc = processes.LinuxTaskProcess(["fake-aswap"])
            self.assertTrue(launch.call_args.kwargs["start_new_session"])
            self.assertEqual(proc._start_ticks, 123)

    def test_group_wait_counts_only_live_members_of_this_session(self):
        own_live = self.fields()
        own_live[0] = "S"
        alien = self.fields(group=200, session=200)
        entries = [SimpleNamespace(name="101"), SimpleNamespace(name="200")]
        for own, expected in ((own_live, True), (self.fields(), False), (alien, False)):
            with self.subTest(own=own), mock.patch.object(processes.Path, "iterdir", return_value=entries), \
                    mock.patch.object(processes, "_proc_stat_fields", side_effect=lambda pid: own if pid == 101 else alien):
                self.assertEqual(self.process()._group_active(), expected)

    def test_launch_identity_probe_exception_also_drains_before_reaping(self):
        order = []
        def created(proc, *args, **kwargs):
            proc._child_created, proc.pid = False, 100
        with mock.patch.object(subprocess.Popen, "__init__", autospec=True, side_effect=created), \
                mock.patch.object(processes, "_proc_stat_fields", side_effect=OSError("probe failed")), \
                mock.patch.object(processes.os, "killpg", create=True, side_effect=lambda *a: order.append("kill")), \
                mock.patch.object(processes.signal, "SIGKILL", 9, create=True), \
                mock.patch.object(processes.LinuxTaskProcess, "_group_active", side_effect=[True, False]), \
                mock.patch.object(subprocess.Popen, "wait", side_effect=lambda **kw: order.append("reap")):
            with self.assertRaisesRegex(OSError, "probe failed"):
                processes.LinuxTaskProcess(["fake-aswap"])
        self.assertEqual(order, ["kill", "reap"])

    def test_identity_or_group_mismatch_never_signals_another_group(self):
        for fields in (self.fields(ticks=999), self.fields(group=200), self.fields(session=200)):
            with self.subTest(fields=fields), \
                    mock.patch.object(processes, "_proc_stat_fields", return_value=fields), \
                    mock.patch.object(processes.os, "killpg", create=True) as kill:
                with self.assertRaisesRegex(RuntimeError, "identity changed"):
                    self.process().kill()
                kill.assert_not_called()

    def test_wait_drains_group_before_reaping_and_disarms_late_watchdog(self):
        proc = self.process()
        order = []
        def reap(**kwargs):
            self.assertTrue(proc._tree_done)
            order.append("reap")
            proc.returncode = 0
            return 0
        with mock.patch.object(proc, "poll", return_value=0), \
                mock.patch.object(proc, "_group_active", side_effect=[True, False]), \
                mock.patch.object(processes, "_proc_stat_fields", return_value=self.fields()), \
                mock.patch.object(processes.os, "killpg", create=True, side_effect=lambda *a: order.append("kill")) as kill, \
                mock.patch.object(processes.signal, "SIGKILL", 9, create=True), \
                mock.patch.object(subprocess.Popen, "_wait", side_effect=reap):
            self.assertEqual(proc.wait(), 0)
            proc.kill()  # A timer already dispatched before cancellation must do nothing.
            kill.assert_called_once_with(100, 9)
        self.assertEqual(order, ["kill", "reap"])

    def test_only_linux_agy_opts_into_private_group(self):
        for platform, tree in (("win32", True), ("linux", False), ("linux", True)):
            proc = SimpleNamespace(poll=lambda: 0, wait=lambda: 0, stdout=io.StringIO())
            with self.subTest(platform=platform, tree=tree), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                with mock.patch.object(workers.sys, "platform", platform), \
                        mock.patch.object(workers, "LinuxTaskProcess", return_value=proc) as group, \
                        mock.patch.object(workers.subprocess, "Popen", return_value=proc) as plain:
                    with workers.worker_process(["fake"], root, {}, root / "stderr", None, tree=tree):
                        pass
                    self.assertEqual(group.call_count, int(platform == "linux" and tree))
                    self.assertEqual(plain.call_count, int(platform != "linux" or not tree))
                    selected = group if group.called else plain
                    self.assertNotIn("start_new_session", selected.call_args.kwargs)

    def test_runner_enables_tree_cleanup_for_agy_only(self):
        for agent in ("agy", "pi", None):
            proc = SimpleNamespace(returncode=0)
            processor = SimpleNamespace(backend=SimpleNamespace(name=agent) if agent else None)
            with tempfile.TemporaryDirectory() as directory, \
                    mock.patch.object(runner, "worker_process", return_value=contextlib.nullcontext(proc)) as launch, \
                    mock.patch.object(runner, "consume_turn_output", return_value=(False, None)):
                root = Path(directory)
                runner._execute_turn_proc(["fake"], root, {}, processor, root / "stderr", None)
                self.assertEqual(launch.call_args.kwargs["tree"], agent == "agy")

    def test_interrupt_waits_before_closing_output_and_stderr(self):
        order, handles = [], []
        output = io.StringIO()
        def waited():
            self.assertFalse(output.closed)
            self.assertFalse(handles[0].closed)
            order.append("waited")
        proc = SimpleNamespace(poll=lambda: None, kill=lambda: order.append("killed"),
                               wait=waited, stdout=output)
        def launched(*args, **kwargs):
            handles.append(kwargs["stderr"])
            return proc
        with tempfile.TemporaryDirectory() as directory, \
                mock.patch.object(workers.sys, "platform", "win32"), \
                mock.patch.object(workers.subprocess, "Popen", side_effect=launched):
            root = Path(directory)
            with self.assertRaises(KeyboardInterrupt):
                with workers.worker_process(["fake"], root, {}, root / "stderr", None, tree=True):
                    raise KeyboardInterrupt()
        self.assertEqual(order, ["killed", "waited"])
        self.assertTrue(output.closed)
        self.assertTrue(handles[0].closed)

    def test_captured_smoke_waits_for_group_on_timeout_and_exception(self):
        for error in (subprocess.TimeoutExpired(["fake"], 0.1), RuntimeError("capture failed")):
            proc = mock.MagicMock()
            proc.communicate.side_effect = error
            proc.__enter__.return_value = proc
            order = []
            proc.kill.side_effect = lambda: order.append("kill")
            proc.wait.side_effect = lambda: order.append("wait")
            proc.__exit__.side_effect = lambda *a: order.append("release")
            with self.subTest(error=type(error).__name__), \
                    mock.patch.object(processes, "LinuxTaskProcess", return_value=proc):
                with self.assertRaises(type(error)):
                    processes.capture_task(["fake"], timeout=0.1)
                self.assertEqual(order, ["kill", "wait", "release"])

    def test_captured_smoke_returns_completed_output(self):
        proc = mock.MagicMock(returncode=0)
        proc.__enter__.return_value = proc
        proc.communicate.return_value = ("SMOKE-OK", "")
        with mock.patch.object(processes, "LinuxTaskProcess", return_value=proc):
            result = processes.capture_task(["fake"], timeout=1, text=True)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "SMOKE-OK", ""))
        proc.kill.assert_not_called()


@unittest.skipUnless(sys.platform.startswith("linux"), "requires Linux sessions, waitid and procfs")
class LinuxTaskTreeTest(unittest.TestCase):
    def run_tree(self, mode):
        with tempfile.TemporaryDirectory(prefix="agy-tree-") as directory:
            root = Path(directory)
            wrapper_ids, child_ids, heartbeat = [root / name for name in ("wrapper.json", "child.json", "heartbeat")]
            agy = root / "agy.py"
            agy.write_text('''import json, os, subprocess, sys, time
from pathlib import Path
child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])
while not Path(sys.argv[3]).exists():
    time.sleep(0.01)
Path(sys.argv[1]).write_text(json.dumps([os.getpid(), child.pid]))
Path(sys.argv[2]).write_text(str(time.monotonic()))
print('child ready', flush=True)
while True:
    Path(sys.argv[2]).write_text(str(time.monotonic()))
    time.sleep(0.02)
''', encoding="utf-8")
            aswap = root / "aswap.py"
            aswap.write_text('''import json, os, subprocess, sys
from pathlib import Path
child = subprocess.Popen([sys.executable, sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]])
Path(sys.argv[4]).write_text(json.dumps([os.getpid(), child.pid]))
if sys.argv[5] != 'leader_exit':
    sys.exit(child.wait())
''', encoding="utf-8")
            sentinel = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                                        start_new_session=True, stdout=subprocess.DEVNULL)
            results = []
            def feed(line):
                if mode == "exception":
                    raise RuntimeError("stream callback failed")
                if mode == "interrupt":
                    raise KeyboardInterrupt()
            processor = SimpleNamespace(backend=SimpleNamespace(name="agy"), feed_line=feed)
            timeout = None if mode in ("exception", "interrupt") else 0.5
            def execute():
                try:
                    cmd = [sys.executable, str(aswap), str(agy), str(child_ids), str(heartbeat), str(wrapper_ids), mode]
                    if mode == "smoke_timeout":
                        results.append(processes.capture_task(cmd, timeout=timeout, text=True))
                    else:
                        results.append(runner._execute_turn_proc(
                            cmd, root, dict(os.environ), processor, root / "stderr", timeout))
                except BaseException as error:
                    results.append(error)
            worker = threading.Thread(target=execute, daemon=True)
            try:
                worker.start()
                worker.join(60 if timeout is None else 5)
                self.assertFalse(worker.is_alive(), "cleanup hung on inherited output pipes")
                self.assertTrue(child_ids.exists(), "fake agy never started")
                pids = json.loads(child_ids.read_text()) + json.loads(wrapper_ids.read_text())
                self.assertFalse(any(processes.pid_alive(pid) for pid in pids), pids)
                self.assertIsNone(sentinel.poll(), "unrelated process must survive")
                if mode in ("exception", "interrupt"):
                    self.assertIsInstance(results[0], RuntimeError if mode == "exception" else KeyboardInterrupt)
                elif mode == "smoke_timeout":
                    self.assertIsInstance(results[0], subprocess.TimeoutExpired)
                else:
                    self.assertTrue(results[0][1], results)
                before = heartbeat.read_bytes()
                time.sleep(0.08)
                self.assertEqual(heartbeat.read_bytes(), before, "agy kept writing after cleanup returned")
            finally:
                # Cleanup a failing test by identity, never by a process name or unverified PID.
                from platform_pidfd import kill_tree_verified
                for path in (wrapper_ids, child_ids):
                    if path.exists():
                        for pid in json.loads(path.read_text()):
                            if processes.pid_alive(pid):
                                ticks = int(processes._proc_stat_fields(pid)[19])
                                kill_tree_verified(pid, ticks)
                worker.join(2)
                sentinel.kill()
                sentinel.wait()

    def test_timeout_kills_wrapper_agy_and_grandchild_without_touching_sentinel(self):
        self.run_tree("timeout")

    def test_exception_kills_wrapper_agy_and_grandchild_without_touching_sentinel(self):
        self.run_tree("exception")

    def test_interrupt_drains_task_group_before_returning(self):
        self.run_tree("interrupt")

    def test_exited_wrapper_is_kept_as_group_anchor_until_timeout_cleans_children(self):
        self.run_tree("leader_exit")

    def test_captured_smoke_timeout_drains_children_before_releasing_resources(self):
        self.run_tree("smoke_timeout")

    def test_real_sigint_during_smoke_capture_keeps_exited_leader_until_children_stop(self):
        # Real communicate(), pipes and SIGINT: no mocked KeyboardInterrupt path.
        with tempfile.TemporaryDirectory(prefix="agy-capture-sigint-") as directory:
            root = Path(directory)
            ids, caught, heartbeat = [root / name for name in ("ids.json", "caught", "heartbeat")]
            child = root / "child.py"
            child.write_text('''import os, subprocess, sys, time
from pathlib import Path
grandchild = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])
Path(sys.argv[1]).write_text(__import__('json').dumps([os.getppid(), os.getpid(), grandchild.pid]))
while True:
    Path(sys.argv[2]).write_text(str(time.monotonic()))
    time.sleep(0.02)
''', encoding="utf-8")
            wrapper = root / "aswap.py"
            wrapper.write_text('''import subprocess, sys, time
from pathlib import Path
subprocess.Popen([sys.executable, sys.argv[1], sys.argv[2], sys.argv[3]])
while not Path(sys.argv[2]).exists():
    time.sleep(0.01)
''', encoding="utf-8")
            driver = root / "driver.py"
            driver.write_text(f'''import signal, sys
from pathlib import Path
signal.signal(signal.SIGINT, signal.default_int_handler)
signal.pthread_sigmask(signal.SIG_UNBLOCK, {{signal.SIGINT}})
sys.path.insert(0, {str(Path(processes.__file__).parent)!r})
from platform_process import capture_task
try:
    capture_task([sys.executable, {str(wrapper)!r}, {str(child)!r}, {str(ids)!r}, {str(heartbeat)!r}], timeout=15)
except KeyboardInterrupt:
    Path({str(caught)!r}).write_text('KeyboardInterrupt')
''', encoding="utf-8")
            sentinel = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                                        start_new_session=True)
            parent = subprocess.Popen([sys.executable, str(driver)], start_new_session=True,
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            pids = []
            limit = 60
            try:
                deadline = time.monotonic() + limit
                while time.monotonic() < deadline:
                    try:
                        pids = json.loads(ids.read_text())
                        if processes._proc_state(pids[0]) == "Z" and heartbeat.exists():
                            break
                    except (OSError, ValueError):
                        pass
                    time.sleep(0.01)
                self.assertEqual(len(pids), 3, "fake task never started")
                self.assertEqual(processes._proc_state(pids[0]), "Z", "wrapper must exit before SIGINT")
                os.kill(parent.pid, signal.SIGINT)
                stdout, stderr = parent.communicate(timeout=limit)
                self.assertEqual(parent.returncode, 0, stdout + stderr)
                self.assertEqual(caught.read_text(), "KeyboardInterrupt")
                self.assertFalse(any(processes.pid_alive(pid) for pid in pids), pids)
                self.assertIsNone(sentinel.poll(), "unrelated process must survive")
                before = heartbeat.read_bytes()
                time.sleep(0.08)
                self.assertEqual(heartbeat.read_bytes(), before)
            finally:
                from platform_pidfd import kill_tree_verified
                for pid in pids:
                    if processes.pid_alive(pid):
                        kill_tree_verified(pid, int(processes._proc_stat_fields(pid)[19]))
                if parent.poll() is None:
                    parent.kill()
                parent.communicate(timeout=5)
                sentinel.kill()
                sentinel.wait()
