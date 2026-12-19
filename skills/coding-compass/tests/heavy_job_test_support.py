"""Shared isolated lock fixture and strict Windows process-death assertion."""

import os
from pathlib import Path
import sys
import tempfile
import unittest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

from agy_task.heavy_job import LEASE_ENV


def assert_process_exited(test: unittest.TestCase, pid: int) -> None:
    """Shared process-death assertion; query failures must not pass silently."""
    import ctypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    kernel.OpenProcess.restype = ctypes.c_void_p
    test.assertGreater(pid, 0)
    handle = kernel.OpenProcess(0x100000, False, pid)
    if not handle:
        error = ctypes.get_last_error()
        if error == 87:  # ERROR_INVALID_PARAMETER: this positive PID no longer exists
            return
        raise ctypes.WinError(error)
    kernel.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    kernel.CloseHandle.argtypes = [ctypes.c_void_p]
    try:
        test.assertEqual(kernel.WaitForSingleObject(handle, 5000), 0)
    finally:
        kernel.CloseHandle(handle)



class HeavyJobCase(unittest.TestCase):
    def setUp(self):
        self.holder = tempfile.TemporaryDirectory(prefix="compass-test-heavy-")
        self.addCleanup(self.holder.cleanup)
        self.root = Path(self.holder.name)
        self.path = self.root / "host.lock"
        self.runs_dir = self.root / "runs"
        self.runs_dir.mkdir()
        self.env = {**os.environ, "PYTHONPATH": str(SCRIPTS), "CODING_COMPASS_TEST": "1",
                    "AGY_TASK_TEST_HEAVY_LOCK": str(self.path), "AGY_TASK_RUNS_DIR": str(self.runs_dir),
                    "PYTHONIOENCODING": "utf-8"}
        for key in (LEASE_ENV, "AGY_TASK_RUN_ID", "CODING_COMPASS_SUITE_RUNS_DIR"):
            self.env.pop(key, None)
        self.cli = [sys.executable, str(SCRIPTS / "agy-task.py"), "heavy-job", "run", "--purpose", "smoke"]

