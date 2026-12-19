"""Windows containment, crash and interrupt regression checks."""

import json
import os
from pathlib import Path
import subprocess
import sys
import time
import unittest
from unittest.mock import Mock, patch

from heavy_job_test_support import HeavyJobCase, assert_process_exited
from agy_task.heavy_job import HeavyLease, run_heavy
from agy_task.host_load import IdleResult


class WindowsChildTest(HeavyJobCase):
    @unittest.skipUnless(os.name == "nt", "Windows process handles")
    def test_cleanup_assertion_rejects_access_denied_instead_of_reporting_exit(self):
        import ctypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        def denied(*args):
            ctypes.set_last_error(5)
            return None
        kernel.OpenProcess = Mock(side_effect=denied)
        with patch.object(ctypes, "WinDLL", return_value=kernel):
            with self.assertRaises(OSError):
                assert_process_exited(self, 123)


    @unittest.skipUnless(os.name == "nt", "Windows atomic Job Object membership")
    def test_holder_crash_immediately_after_create_kills_suspended_child(self):
        import ctypes
        marker = self.root / "suspended.pid"
        script = '''import ctypes, os, time
from pathlib import Path
from unittest.mock import Mock
from agy_task.heavy_job import run_heavy
kernel = ctypes.WinDLL('kernel32', use_last_error=True)
create = kernel.CreateProcessW
def pause_after_create(*args):
    result = create(*args)
    if result:
        class Process(ctypes.Structure):
            _fields_ = [('process', ctypes.c_void_p), ('thread', ctypes.c_void_p),
                        ('pid', ctypes.c_uint32), ('tid', ctypes.c_uint32)]
        proc = ctypes.cast(args[-1], ctypes.POINTER(Process)).contents
        marker = Path(MARKER)
        temporary = marker.with_suffix('.tmp')
        temporary.write_text(str(proc.pid))
        os.replace(temporary, marker)
        time.sleep(60)
    return result
kernel.CreateProcessW = Mock(side_effect=pause_after_create)
ctypes.WinDLL = lambda *args, **kwargs: kernel
run_heavy([PYTHON, '-c', 'pass'], purpose='smoke')
'''.replace("MARKER", repr(str(marker))).replace("PYTHON", repr(sys.executable))
        holder = subprocess.Popen([sys.executable, "-c", script], env=self.env,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        kernel.OpenProcess.restype = ctypes.c_void_p
        kernel.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        kernel.TerminateProcess.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        kernel.CloseHandle.argtypes = [ctypes.c_void_p]
        handle = None
        try:
            deadline = time.monotonic() + 10
            last_read = "marker not published"
            while time.monotonic() < deadline:
                if holder.poll() is not None:
                    self.fail(f"holder exited before publishing a valid suspended-child PID: "
                              f"{holder.stderr.read().decode()}")
                try:
                    last_read = marker.read_text().strip()
                    pid = int(last_read)
                    if pid > 0:
                        break
                except (FileNotFoundError, ValueError):
                    pass
                time.sleep(0.02)
            else:
                self.fail(f"no valid suspended-child PID published within 10 s; last read: {last_read!r}")
            handle = kernel.OpenProcess(0x100001, False, pid)
            self.assertTrue(handle, f"OpenProcess failed: {ctypes.get_last_error()}")
            holder.kill()
            holder.wait(timeout=5)
            self.assertEqual(kernel.WaitForSingleObject(handle, 1000), 0,
                             "created child survived holder crash")
            with HeavyLease("smoke", path=self.path, timeout=1):
                pass
        finally:
            if holder.poll() is None:
                holder.kill()
            if handle:
                kernel.TerminateProcess(handle, 130)
                kernel.WaitForSingleObject(handle, 5000)
                kernel.CloseHandle(handle)
            holder.communicate(timeout=5)


    def test_killed_holder_releases_os_lock_and_kills_contained_descendants(self):
        marker = self.root / "child.pid"
        script = ("import subprocess,sys,time; from pathlib import Path; "
                  "p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)']); "
                  f"Path({str(marker)!r}).write_text(str(p.pid)); time.sleep(60)")
        holder = subprocess.Popen(self.cli + ["--", sys.executable, "-c", script],
                                  env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        try:
            deadline = time.monotonic() + 10
            while not marker.exists() and time.monotonic() < deadline:
                if holder.poll() is not None:
                    self.fail(holder.stderr.read().decode())
                time.sleep(0.02)
            self.assertTrue(marker.exists(), "child was not launched")
            pid = int(marker.read_text())
            holder.kill()
            holder.wait(timeout=5)
            with HeavyLease("smoke", path=self.path, timeout=1):
                pass
            if os.name == "nt":
                assert_process_exited(self, pid)
        finally:
            if holder.poll() is None:
                holder.kill()
            holder.communicate(timeout=5)


    @unittest.skipUnless(os.name == "nt", "Windows Job Object path")
    def test_containment_failure_never_resumes_child_and_marks_timing_reference_only(self):
        import ctypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.UpdateProcThreadAttribute = Mock(return_value=0)
        marker = self.root / "must-not-run"
        script = f"from pathlib import Path; Path({str(marker)!r}).touch()"
        with patch.dict(os.environ, self.env, clear=True):
            with patch.object(ctypes, "WinDLL", return_value=kernel):
                with patch("agy_task.host_load.wait_for_idle", return_value=IdleResult("idle", "synthetic", 0, 0)):
                    with self.assertRaisesRegex(OSError, "not acceptance-grade"):
                        run_heavy([sys.executable, "-c", script], purpose="timing", output_dir=self.root)
        self.assertFalse(marker.exists())
        record = json.loads(next(self.root.glob("host-idle-*.json")).read_text())
        self.assertEqual(record["status"], "reference-only")
        self.assertIn("containment", record["reason"])
        with HeavyLease("smoke", path=self.path, timeout=0):
            pass


    def test_interrupt_during_child_wait_kills_child_and_releases_lease(self):
        # Inject Ctrl+C at the wait boundary, after the Windows child was assigned
        # and resumed. The real finally path closes the Job Object.
        if os.name != "nt":
            self.skipTest("Windows Job Object path")
        from agy_task import heavy_job
        import ctypes
        original = ctypes.WinDLL
        child_pid = []
        class Kernel:
            def __init__(self):
                self.real = original("kernel32", use_last_error=True)
                self.WaitForSingleObject = Mock(side_effect=self.wait)
            def __getattr__(self, name):
                return getattr(self.real, name)
            def wait(self, handle, timeout):
                pid_fn = self.real.GetProcessId
                pid_fn.argtypes = [ctypes.c_void_p]
                child_pid.append(pid_fn(handle))
                raise KeyboardInterrupt()
        with patch.dict(os.environ, self.env, clear=True):
            with patch.object(ctypes, "WinDLL", return_value=Kernel()):
                with self.assertRaises(KeyboardInterrupt):
                    heavy_job.run_heavy([sys.executable, "-c", "import time; time.sleep(60)"], purpose="smoke")
        self.assertTrue(child_pid)
        assert_process_exited(self, child_pid[0])
        with HeavyLease("smoke", path=self.path, timeout=0):
            pass



if __name__ == "__main__":
    unittest.main()
