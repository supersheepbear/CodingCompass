"""Process introspection helpers: /proc on POSIX, psutil on Windows.

Windows keeps the previous psutil behavior byte-for-byte. POSIX reads procfs so
the Linux host needs no third-party module. Platform checks run at call time so
tests can patch ``sys.platform`` on one machine.
"""

import os
from contextlib import contextmanager
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time


def _proc_stat_fields(pid: int) -> list[str]:
    """Return Linux ``/proc/<pid>/stat`` fields after the command name.

    Index 0 is the state field, 1 is the parent PID and 19 is the process
    start time in clock ticks since boot.

    Raises:
        OSError: When the process does not exist or is unreadable.
    """
    text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    return text.rsplit(")", 1)[1].split()


def _proc_state(pid: int) -> str:
    """Return the Linux process state letter, or ``""`` if unreadable."""
    try:
        return _proc_stat_fields(pid)[0]
    except (OSError, IndexError):
        return ""


def pid_is_zombie(pid: int) -> bool:
    """Return True when a Linux process has exited but is not reaped yet."""
    return _proc_state(pid) == "Z"


def pid_alive(pid: int) -> bool:
    """Return True when ``pid`` names a process that is currently alive.

    On POSIX a permission error means the process exists but belongs to another
    user, which still counts as alive; a zombie counts as dead.

    Args:
        pid: Process identifier to test.

    Returns:
        True for a live process, False for a dead one, an invalid PID, or an
        unqueryable process.
    """
    if pid <= 0:
        return False
    if sys.platform == "win32":
        try:
            import ctypes
            from ctypes import wintypes
            kernel32 = ctypes.windll.kernel32
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if not handle:
                return False
            try:
                exit_code = wintypes.DWORD()
                if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return exit_code.value == STILL_ACTIVE
                return False
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return _proc_state(pid) != "Z"
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def run_pid_alive(pid: int) -> bool:
    """Check run-owner liveness with the original run_folders semantics.

    Unlike pid_alive (the guard policy), Windows requests SYNCHRONIZE too and
    exceptions fall through to os.kill; any OSError there means False.
    """
    if pid <= 0:
        return False
    if sys.platform == "win32":
        try:
            import ctypes
            kernel32 = ctypes.windll.kernel32
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            SYNCHRONIZE = 0x00100000
            STILL_ACTIVE = 259
            handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE, False, pid)
            if not handle:
                return False
            try:
                ec = ctypes.c_ulong()
                if kernel32.GetExitCodeProcess(handle, ctypes.byref(ec)):
                    return ec.value == STILL_ACTIVE
                return False
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            pass
    try:
        os.kill(pid, 0)
        return _proc_state(pid) != "Z"
    except (ProcessLookupError, OSError):
        return False


def process_create_time(pid: int) -> float:
    """Return a process creation timestamp in seconds since the epoch.

    POSIX uses the same arithmetic as psutil (``btime`` plus start ticks).

    Raises:
        ImportError: On Windows when psutil is unavailable.
        OSError: When the process does not exist or is unreadable.
    """
    if sys.platform == "win32":
        import psutil
        return psutil.Process(pid).create_time()
    start_ticks = int(_proc_stat_fields(pid)[19])
    boot_time = 0
    for line in Path("/proc/stat").read_text(encoding="utf-8").splitlines():
        if line.startswith("btime "):
            boot_time = int(line.split()[1])
            break
    return boot_time + start_ticks / os.sysconf("SC_CLK_TCK")


def start_ticks_from_create_time(created: float) -> int:
    """Convert an epoch creation time to ``/proc/<pid>/stat`` start ticks.

    ``run.json`` stores ``host_create_time`` as seconds since the epoch; field
    22 of procfs ``stat`` counts clock ticks since boot. Comparing ticks keeps
    the reuse check integral instead of relying on float equality.

    Raises:
        OSError: When ``/proc/stat`` has no ``btime`` line.
    """
    boot_time = None
    for line in Path("/proc/stat").read_text(encoding="utf-8").splitlines():
        if line.startswith("btime "):
            boot_time = int(line.split()[1])
            break
    if boot_time is None:
        raise OSError("no btime in /proc/stat")
    return round((created - boot_time) * os.sysconf("SC_CLK_TCK"))


def process_cmdline(pid: int) -> list[str]:
    """Return a process command line as argument strings.

    Raises:
        ImportError: On Windows when psutil is unavailable.
        OSError: When the process does not exist or is unreadable.
    """
    if sys.platform == "win32":
        import psutil
        return psutil.Process(pid).cmdline()
    raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    return [part.decode("utf-8", "replace") for part in raw.split(b"\0") if part]


def process_children(pid: int) -> list[int]:
    """Return descendants of ``pid``, deepest included, as process IDs.

    Raises:
        ImportError: On Windows when psutil is unavailable.
        OSError: When ``pid`` does not exist or is unreadable.
    """
    if sys.platform == "win32":
        import psutil
        return [child.pid for child in psutil.Process(pid).children(recursive=True)]
    parents: dict[int, list[int]] = {}
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            parent = int(_proc_stat_fields(int(entry.name))[1])
        except (OSError, IndexError):
            continue
        parents.setdefault(parent, []).append(int(entry.name))
    descendants: list[int] = []
    pending = [pid]
    while pending:
        for child in parents.get(pending.pop(), []):
            descendants.append(child)
            pending.append(child)
    return descendants


def kill_process(pid: int) -> None:
    """Force-kill ``pid``; a process that is already gone is not an error.

    Raises:
        PermissionError: When the process exists but cannot be signalled.
    """
    if sys.platform == "win32":
        import psutil
        psutil.Process(pid).kill()
        return
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


class LinuxTaskProcess(subprocess.Popen):
    """Keep our child unreaped as the identity anchor for its private task group.

    Only agy launches opt in. poll uses WNOWAIT so an exited aswap leader still
    reserves its PID/session/group until every group member has stopped. This
    prevents a delayed watchdog from signalling a reused, unrelated group ID.
    _wait also covers communicate's KeyboardInterrupt path, which bypasses wait.
    """

    def __init__(self, *args, **kwargs):
        self._tree_lock = threading.RLock()
        self._tree_done = False
        super().__init__(*args, **kwargs, start_new_session=True)
        try:
            self._start_ticks = int(_proc_stat_fields(self.pid)[19])
        except BaseException:
            # Popen's child has not been reaped: its freshly created group is ours.
            os.killpg(self.pid, signal.SIGKILL)
            while self._group_active():
                time.sleep(0.01)
            self._tree_done = True
            super().wait()
            raise

    def poll(self):
        with self._waitpid_lock:
            if self.returncode is not None:
                return self.returncode
            status = os.waitid(os.P_PID, self.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
            if status is None:
                return None
            return status.si_status if status.si_code == os.CLD_EXITED else -status.si_status

    def kill(self):
        with self._tree_lock:
            if self._tree_done:
                return
            fields = _proc_stat_fields(self.pid)
            if (int(fields[19]) != self._start_ticks
                    or int(fields[2]) != self.pid or int(fields[3]) != self.pid):
                raise RuntimeError("Refusing to signal a task group whose leader identity changed")
            os.killpg(self.pid, signal.SIGKILL)

    def _group_active(self):
        for entry in Path('/proc').iterdir():
            if not entry.name.isdigit():
                continue
            try:
                fields = _proc_stat_fields(int(entry.name))
            except (OSError, IndexError):
                continue
            if int(fields[2]) == self.pid and int(fields[3]) == self.pid and fields[0] != 'Z':
                return True
        return False

    def _wait(self, timeout=None):
        # Popen.communicate calls _wait directly on KeyboardInterrupt. Never let
        # that path reap the leader before its group is drained and disarmed.
        deadline = None if timeout is None else time.monotonic() + timeout
        while self.poll() is None:
            if deadline is not None and time.monotonic() >= deadline:
                raise subprocess.TimeoutExpired(self.args, timeout)
            time.sleep(0.01)
        with self._tree_lock:
            if not self._tree_done:
                self.kill()
                # Zombies cannot write or hold pipes; only our direct child is reapable here.
                while self._group_active():
                    time.sleep(0.01)
                self._tree_done = True
            return super()._wait(timeout=timeout)


def capture_task(cmd, *, timeout=None, **kwargs):
    """Capture a Linux smoke command with the same group cleanup as a streamed turn."""
    with LinuxTaskProcess(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kwargs) as proc:
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        except BaseException:
            proc.kill()
            proc.wait()
            raise
        return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)


@contextmanager
def timeout_watchdog(proc, timeout_sec):
    """Kill a child at its total-runtime deadline on POSIX; no-op on Windows.

    The deadline is measured from process start and caps the whole run, exactly
    like the Windows subprocess timeout. It is not an inactivity timer.

    Yields a ``threading.Event`` that is set when the deadline fired, or
    ``None`` when no watchdog runs.
    """
    if sys.platform == "win32" or not timeout_sec:
        yield None
        return
    expired = threading.Event()
    timer = threading.Timer(timeout_sec, lambda: (expired.set(), proc.kill()))
    timer.daemon = True
    timer.start()
    try:
        yield expired
    finally:
        timer.cancel()
