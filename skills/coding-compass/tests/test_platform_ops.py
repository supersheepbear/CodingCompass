"""Unit tests for platform_ops: liveness, locks, flags, temp and quoting."""

import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

TESTS_DIR = Path(__file__).resolve().parent
SCRIPTS_DIR = TESTS_DIR.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import platform_ops
from agy_task import guard, run_folders


class PidAliveTest(unittest.TestCase):
    def test_invalid_pid_is_not_alive(self):
        self.assertFalse(platform_ops.pid_alive(0))
        self.assertFalse(platform_ops.pid_alive(-1))

    def test_current_process_is_alive(self):
        self.assertTrue(platform_ops.pid_alive(os.getpid()))

    def test_dead_process_is_not_alive(self):
        proc = subprocess.Popen([sys.executable, "-c", "pass"])
        proc.wait(timeout=30)
        self.assertFalse(platform_ops.pid_alive(proc.pid))

    def test_posix_permission_denied_counts_as_alive(self):
        with mock.patch.object(platform_ops.sys, "platform", "linux"), \
                mock.patch.object(platform_ops.os, "kill", side_effect=PermissionError):
            self.assertTrue(platform_ops.pid_alive(4242))

    def test_posix_missing_process_is_not_alive(self):
        with mock.patch.object(platform_ops.sys, "platform", "linux"), \
                mock.patch.object(platform_ops.os, "kill", side_effect=ProcessLookupError):
            self.assertFalse(platform_ops.pid_alive(4242))


class WindowsPidCompatibilityTest(unittest.TestCase):
    def setUp(self):
        self.kernel32 = mock.Mock()
        self.windll = mock.Mock(kernel32=self.kernel32)
        import ctypes
        self.enterContext(mock.patch.object(ctypes, "windll", self.windll, create=True))
        self.enterContext(mock.patch.object(platform_ops.sys, "platform", "win32"))
        self.kill = self.enterContext(mock.patch.object(platform_ops.os, "kill"))

    def callers(self):
        return ((guard.is_pid_alive, 0x1000), (run_folders.is_pid_alive, 0x101000))

    def test_run_folders_query_allowed_but_synchronize_denied(self):
        def open_process(access, inherit, pid):
            return 0 if access & 0x100000 else 123

        def get_exit_code(handle, code):
            code._obj.value = 259
            return 1

        self.kernel32.OpenProcess.side_effect = open_process
        self.kernel32.GetExitCodeProcess.side_effect = get_exit_code
        self.assertTrue(guard.is_pid_alive(4242))
        self.assertFalse(run_folders.is_pid_alive(4242))
        self.assertEqual(self.kernel32.OpenProcess.call_args_list,
                         [mock.call(0x1000, False, 4242), mock.call(0x101000, False, 4242)])
        self.kernel32.CloseHandle.assert_called_once_with(123)
        self.kill.assert_not_called()
        with tempfile.TemporaryDirectory() as tmp:
            turn = Path(tmp)
            (turn / "pid").write_text("4242", encoding="utf-8")
            stream = turn / "stream.ndjson"
            stream.touch()
            os.utime(stream, (1, 1))
            self.assertTrue(run_folders.check_turn_interrupted(turn, stale_sec=120))

    def test_run_folders_open_process_exception_preserves_each_fallback(self):
        self.kernel32.OpenProcess.side_effect = RuntimeError("query failed")
        # b8a5c4e: guard returns False; run_folders falls through to os.kill.
        for error in (None, ProcessLookupError(), PermissionError(), OSError()):
            for caller, access in self.callers():
                with self.subTest(error=error, access=access):
                    self.kill.reset_mock()
                    self.kill.side_effect = error
                    self.assertEqual(caller(4242), access == 0x101000 and error is None)
                    self.kernel32.OpenProcess.assert_called_with(access, False, 4242)
                    if access == 0x101000:
                        self.kill.assert_called_once_with(4242, 0)
                    else:
                        self.kill.assert_not_called()
        self.kernel32.CloseHandle.assert_not_called()

    def test_run_folders_access_denied_does_not_fall_through(self):
        self.kernel32.OpenProcess.return_value = 0
        for caller, access in self.callers():
            with self.subTest(access=access):
                self.assertFalse(caller(4242))
                self.kernel32.OpenProcess.assert_called_with(access, False, 4242)
        self.kill.assert_not_called()
        self.kernel32.CloseHandle.assert_not_called()

    def test_run_folders_dead_process_and_failed_query_close_handle(self):
        self.kernel32.OpenProcess.return_value = 123
        for query_result in (0, 1):
            self.kernel32.GetExitCodeProcess.return_value = query_result
            for caller, access in self.callers():
                with self.subTest(query_result=query_result, access=access):
                    self.kernel32.CloseHandle.reset_mock()
                    self.assertFalse(caller(4242))
                    self.kernel32.CloseHandle.assert_called_once_with(123)
        self.kill.assert_not_called()


class LockFileTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "lock.bin"
        self.path.touch()

    def open_stream(self):
        stream = self.path.open("a+b")
        self.addCleanup(stream.close)
        return stream

    def test_nonblocking_lock_reports_when_already_held(self):
        first, second = self.open_stream(), self.open_stream()
        self.assertTrue(platform_ops.lock_file(first, blocking=False))
        try:
            self.assertFalse(platform_ops.lock_file(second, blocking=False))
        finally:
            platform_ops.unlock_file(first)
        self.assertTrue(platform_ops.lock_file(second, blocking=False))
        platform_ops.unlock_file(second)

    def test_blocking_lock_waits_for_holder(self):
        first, second = self.open_stream(), self.open_stream()
        self.assertTrue(platform_ops.lock_file(first, blocking=False))
        acquired = threading.Event()

        def acquire():
            if platform_ops.lock_file(second, blocking=True):
                acquired.set()
                platform_ops.unlock_file(second)

        thread = threading.Thread(target=acquire, daemon=True)
        thread.start()
        try:
            self.assertFalse(acquired.wait(0.2))
        finally:
            platform_ops.unlock_file(first)
        self.assertTrue(acquired.wait(15))
        thread.join(timeout=15)
        self.assertFalse(thread.is_alive())


class CreationFlagTest(unittest.TestCase):
    def test_posix_uses_start_new_session(self):
        with mock.patch.object(platform_ops.sys, "platform", "linux"):
            self.assertEqual(platform_ops.no_window_creationflags(), 0)
            self.assertEqual(platform_ops.hidden_kwargs(), {})
            self.assertEqual(platform_ops.detached_kwargs(), {"start_new_session": True})
            self.assertEqual(
                platform_ops.child_process_group_kwargs(), {"start_new_session": True}
            )

    def test_windows_uses_creation_flags(self):
        with mock.patch.object(platform_ops.sys, "platform", "win32"), \
                mock.patch.object(
                    platform_ops.subprocess, "CREATE_NO_WINDOW", 0x08000000, create=True
                ), \
                mock.patch.object(
                    platform_ops.subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200, create=True
                ):
            self.assertEqual(platform_ops.no_window_creationflags(), 0x08000000)
            self.assertEqual(platform_ops.hidden_kwargs(), {"creationflags": 0x08000000})
            self.assertEqual(
                platform_ops.child_process_group_kwargs(),
                {"creationflags": 0x08000200},
            )
            detached = getattr(platform_ops.subprocess, "DETACHED_PROCESS", 0x8)
            new_group = getattr(platform_ops.subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200)
            self.assertEqual(
                platform_ops.detached_kwargs(), {"creationflags": detached | new_group}
            )


class TempDirTest(unittest.TestCase):
    def test_windows_prefers_temp_then_tmp(self):
        with mock.patch.object(platform_ops.sys, "platform", "win32"), \
                mock.patch.dict(os.environ, {"TEMP": r"C:\TempX", "TMP": r"C:\TmpX"}):
            self.assertEqual(platform_ops.temp_dir(), Path(r"C:\TempX"))
        with mock.patch.object(platform_ops.sys, "platform", "win32"), \
                mock.patch.dict(os.environ, {"TMP": r"C:\TmpX"}, clear=True):
            self.assertEqual(platform_ops.temp_dir(), Path(r"C:\TmpX"))

    def test_posix_prefers_tmpdir_then_slash_tmp(self):
        with mock.patch.object(platform_ops.sys, "platform", "linux"), \
                mock.patch.dict(os.environ, {"TMPDIR": "/var/tmpX"}):
            self.assertEqual(platform_ops.temp_dir(), Path("/var/tmpX"))
        with mock.patch.object(platform_ops.sys, "platform", "linux"), \
                mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(platform_ops.temp_dir(), Path("/tmp"))


class ShellQuoteTest(unittest.TestCase):
    def test_windows_uses_powershell_call_operator(self):
        with mock.patch.object(platform_ops.sys, "platform", "win32"):
            self.assertEqual(
                platform_ops.shell_quote(["a b", "it's"]), "& 'a b' 'it''s'"
            )

    def test_posix_uses_shlex_join(self):
        parts = ["cmd", "a b", "it's"]
        with mock.patch.object(platform_ops.sys, "platform", "linux"):
            self.assertEqual(platform_ops.shell_quote(parts), shlex.join(parts))


class WhichLauncherTest(unittest.TestCase):
    def test_explicit_path_expands_home_with_space(self):
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp) / "home with space"
            target = home / "bin" / "command-code.exe"
            target.parent.mkdir(parents=True)
            target.write_text("", encoding="utf-8")
            target.chmod(0o755)
            with mock.patch.dict(os.environ, {
                "HOME": str(home),
                "USERPROFILE": str(home),
                "PATH": "",
            }):
                resolved = platform_ops.which_launcher("~/bin/command-code.exe")
            self.assertEqual([Path(item) for item in resolved], [target])


if __name__ == "__main__":
    unittest.main()
