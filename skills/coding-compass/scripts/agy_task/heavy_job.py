"""Fixed OS lease, authenticated descendant reuse, and atomic Windows containment."""

from contextlib import contextmanager
from contextvars import ContextVar
from collections.abc import Iterator
from datetime import datetime, timezone
import errno
import hashlib
import hmac
import json
import math
import os
from pathlib import Path
import shlex
import signal
import secrets
import subprocess
import tempfile
import time
import uuid
from typing import BinaryIO

from .heavy_job_status import format_holder_summary, format_waiting_line, write_json_atomic
from .heavy_job_windows import _windows_child

LEASE_ENV = "AGY_TASK_HEAVY_LEASE"
PURPOSES = ("full-suite", "golden", "timing", "benchmark", "smoke")
DEFAULT_WAIT_MINUTES = 60
DEFAULT_QUEUE_TIMEOUT = DEFAULT_WAIT_MINUTES * 60
QUEUE_LOG_INTERVAL = 60.0
_active_lease = ContextVar("heavy_job_lease", default=None)


def _format_command(command: str | list[str] | None) -> str:
    if command is None:
        return ""
    if isinstance(command, str):
        return command
    if os.name == "nt":
        return subprocess.list2cmdline([str(part) for part in command])
    return shlex.join(str(part) for part in command)


def lock_path() -> Path:
    # Run-directory overrides must never split the production host lock.
    if os.environ.get("CODING_COMPASS_TEST") == "1" and os.environ.get("AGY_TASK_TEST_HEAVY_LOCK"):
        return Path(os.environ["AGY_TASK_TEST_HEAVY_LOCK"])
    root = Path(os.environ.get("ProgramData", "C:/ProgramData")) if os.name == "nt" else Path("/tmp")
    return root / "coding-compass" / "heavy-job.lock"


def _try_lock(stream: BinaryIO) -> bool:
    stream.seek(0)
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError as exc:
        if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
            return False
        raise


def _owner(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"owner": "unknown (metadata unavailable)"}


def _birth(pid: int) -> str:
    """OS creation identity; a recycled PID cannot authorize a nested lease."""
    if os.name != "nt":
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19]
    import ctypes as c
    from ctypes import wintypes as w
    kernel = c.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes, kernel.OpenProcess.restype = [w.DWORD, w.BOOL, w.DWORD], w.HANDLE
    kernel.GetProcessTimes.argtypes = [w.HANDLE, *([c.POINTER(w.FILETIME)] * 4)]
    kernel.CloseHandle.argtypes = [w.HANDLE]
    handle = kernel.OpenProcess(0x1000, False, pid)
    if not handle:
        raise c.WinError(c.get_last_error())
    try:
        times = [w.FILETIME() for _ in range(4)]
        if not kernel.GetProcessTimes(handle, *(c.byref(t) for t in times)):
            raise c.WinError(c.get_last_error())
        return str((times[0].dwHighDateTime << 32) | times[0].dwLowDateTime)
    finally:
        kernel.CloseHandle(handle)


def _related_owner(pid: int, birth: str) -> bool:
    """Check the live caller's ancestry without depending on psutil."""
    parents = {}
    if os.name == "nt":
        import ctypes as c
        from ctypes import wintypes as w
        class Entry(c.Structure):
            _fields_ = [("size", w.DWORD), ("usage", w.DWORD), ("pid", w.DWORD),
                        ("heap", c.c_size_t), ("module", w.DWORD), ("threads", w.DWORD),
                        ("parent", w.DWORD), ("priority", w.LONG), ("flags", w.DWORD),
                        ("exe", w.WCHAR * 260)]
        kernel = c.WinDLL("kernel32", use_last_error=True)
        kernel.CreateToolhelp32Snapshot.argtypes, kernel.CreateToolhelp32Snapshot.restype = [w.DWORD, w.DWORD], w.HANDLE
        kernel.Process32FirstW.argtypes = kernel.Process32NextW.argtypes = [w.HANDLE, c.POINTER(Entry)]
        kernel.CloseHandle.argtypes = [w.HANDLE]
        snapshot = kernel.CreateToolhelp32Snapshot(2, 0)
        if snapshot == c.c_void_p(-1).value:
            raise c.WinError(c.get_last_error())
        try:
            entry = Entry()
            entry.size = c.sizeof(entry)
            valid = kernel.Process32FirstW(snapshot, c.byref(entry))
            while valid:
                parents[entry.pid] = entry.parent
                valid = kernel.Process32NextW(snapshot, c.byref(entry))
            if c.get_last_error() != 18:  # ERROR_NO_MORE_FILES
                raise c.WinError(c.get_last_error())
        finally:
            kernel.CloseHandle(snapshot)
    current, seen = os.getpid(), set()
    while current and current not in seen:
        if current == pid:
            return _birth(current) == birth
        seen.add(current)
        current = (parents.get(current, 0) if os.name == "nt" else
                   int(Path(f"/proc/{current}/stat").read_text().rsplit(")", 1)[1].split()[1]))
    return False


class HeavyLease:
    def __init__(self, purpose: str, *, timeout: float = DEFAULT_QUEUE_TIMEOUT, path: Path | None = None,
                 command: str | list[str] | None = None, cwd: Path | str | None = None,
                 report_interval: float = QUEUE_LOG_INTERVAL) -> None:
        if purpose not in PURPOSES or not math.isfinite(timeout) or timeout < 0:
            raise ValueError("invalid heavy-job purpose or queue timeout")
        if not math.isfinite(report_interval) or report_interval <= 0:
            raise ValueError("invalid queue report interval")
        self.purpose = purpose
        self.timeout = timeout
        self.path = path or lock_path()
        self.metadata = self.path.with_suffix(".owner.json")
        self.command = _format_command(command)
        self.cwd = str(Path(cwd).expanduser().resolve() if cwd is not None else Path.cwd())
        self.report_interval = report_interval
        self.stream = None
        self.nested = False
        self.token = uuid.uuid4().hex
        self.credential = secrets.token_hex(32)

    def _reuse(self, owner: dict) -> bool:
        inherited = os.environ.get(LEASE_ENV)
        try:
            proof = json.loads(inherited) if inherited else {}
            secret = proof.get("secret", "")
            nested = (proof.get("lease") == owner.get("lease") and bool(secret)
                      and hmac.compare_digest(hashlib.sha256(secret.encode()).hexdigest(),
                                              owner.get("credential_hash", ""))
                      and _related_owner(owner["pid"], owner["birth"]))
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return False
        if nested:
            self.nested = True
            self.token, self.credential = owner["lease"], secret
            self._close_stream()
        return nested

    def _publish(self) -> None:
        # Every acquisition gets a fresh identity, including reuse of this object.
        self.nested = False
        self.token, self.credential = uuid.uuid4().hex, secrets.token_hex(32)
        data = {"pid": os.getpid(), "purpose": self.purpose, "lease": self.token,
                "birth": _birth(os.getpid()),
                "credential_hash": hashlib.sha256(self.credential.encode()).hexdigest(),
                "run_id": os.environ.get("AGY_TASK_RUN_ID", self.token),
                "command": self.command, "cwd": self.cwd,
                "started_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "started_epoch": time.time()}
        write_json_atomic(self.metadata, data, self.token)
        print(f"Heavy-job acquired: {json.dumps(data)}", flush=True)

    def _register_waiter(self, waiter_path: Path) -> None:
        waiter_token = waiter_path.stem
        payload = {
            "pid": os.getpid(), "birth": _birth(os.getpid()), "purpose": self.purpose,
            "lease": waiter_token, "run_id": os.environ.get("AGY_TASK_RUN_ID", waiter_token),
            "command": self.command, "cwd": self.cwd,
            "queued_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "queued_epoch": time.time(),
        }
        write_json_atomic(waiter_path, payload, waiter_token)

    def _unregister_waiter(self, waiter_path: Path) -> None:
        try:
            waiter_path.unlink(missing_ok=True)
        except OSError:
            pass

    def __enter__(self) -> "HeavyLease":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.stream = self.path.open("a+b")
        deadline = time.monotonic() + self.timeout
        last_report: float | None = None
        waiter_path: Path | None = None
        try:
            while True:
                # Serialize primary-lock acquisition, identity publication,
                # nested authentication and release. Metadata alone cannot
                # prove who holds the primary lock during a hand-over.
                with self.path.with_suffix(".gate.lock").open("a+b") as gate:
                    if _try_lock(gate):
                        try:
                            if _try_lock(self.stream):
                                self._publish()
                                return self
                            if self._reuse(_owner(self.metadata)):
                                return self
                        except BaseException:
                            # Release a newly acquired primary before the gate.
                            self._close_stream()
                            raise
                owner = _owner(self.metadata)  # Informational only outside gate.
                now = time.monotonic()
                remaining = deadline - now
                if remaining <= 0:
                    if last_report is None:
                        print(f"Heavy-job queued; holder={json.dumps(owner, ensure_ascii=True)}", flush=True)
                        print(format_waiting_line(owner, self.metadata), flush=True)
                    raise TimeoutError(
                        f"heavy-job queue timeout after {self.timeout:g}s ({self.timeout / 60:g}m); "
                        f"holder={format_holder_summary(owner, self.metadata)}; command was not launched"
                    )
                if waiter_path is None:
                    waiter_path = self.path.with_suffix(".waiters") / f"{uuid.uuid4().hex}.json"
                    self._register_waiter(waiter_path)
                if last_report is None:
                    print(f"Heavy-job queued; holder={json.dumps(owner, ensure_ascii=True)}", flush=True)
                    print(format_waiting_line(owner, self.metadata), flush=True)
                    last_report = now
                elif now - last_report >= self.report_interval:
                    print(format_waiting_line(owner, self.metadata), flush=True)
                    last_report = now
                time.sleep(min(1.0, remaining))
        except BaseException:
            self._close_stream()
            raise
        finally:
            if waiter_path is not None:
                self._unregister_waiter(waiter_path)

    def _close_stream(self) -> None:
        if self.stream is not None:
            self.stream.close()
            self.stream = None

    def __exit__(self, *_: object) -> None:
        if self.stream is not None:
            try:
                with self.path.with_suffix(".gate.lock").open("a+b") as gate:
                    while not _try_lock(gate):
                        time.sleep(.01)
                    try:
                        self.metadata.unlink(missing_ok=True)
                    except OSError:
                        pass
                    self._close_stream()
            finally:
                # OS handles also close on crashes. Never unlink either fixed
                # lock file: contenders must all lock the same file objects.
                self._close_stream()

    def child_env(self) -> dict[str, str]:
        return {**os.environ, LEASE_ENV: json.dumps({"lease": self.token, "secret": self.credential})}


@contextmanager
def _lease_environment(lease: HeavyLease) -> Iterator[None]:
    old = os.environ.get(LEASE_ENV)
    os.environ[LEASE_ENV] = lease.child_env()[LEASE_ENV]
    token = _active_lease.set(lease)
    try:
        yield
    finally:
        _active_lease.reset(token)
        if old is None:
            os.environ.pop(LEASE_ENV, None)
        else:
            os.environ[LEASE_ENV] = old


def run_child(command: str | list[str], *, cwd: Path | str | None = None,
              env: dict[str, str] | None = None, shell: bool = False,
              output: BinaryIO | None = None) -> int:
    if os.name == "nt":
        return _windows_child(command, cwd=cwd, env=env, shell=shell, output=output)
    from .heavy_job_posix import supervise
    lease = _active_lease.get()
    if lease is not None:
        return supervise(command, cwd=cwd, env=env, shell=shell, output=output, lease=lease)
    with HeavyLease("smoke") as lease, _lease_environment(lease):
        return supervise(command, cwd=cwd, env=env, shell=shell, output=output, lease=lease)


def run_heavy(command: str | list[str], *, purpose: str, queue_timeout: float = DEFAULT_QUEUE_TIMEOUT,
              cwd: Path | str | None = None, shell: bool = False,
              output_dir: Path | None = None, cache: str = "warm",
              allow_in_repair: bool = False, runs_dir: Path | None = None, ticket: str | None = None) -> int:
    from .host_load import wait_for_idle
    from .repair_guard import enforce_heavy_repair_gate

    enforce_heavy_repair_gate(
        entry="heavy-job", cwd=cwd, command=command,
        allow_in_repair=allow_in_repair, runs_dir=runs_dir, ticket=ticket,
    )
    with HeavyLease(purpose, timeout=queue_timeout, command=command, cwd=cwd) as lease:
        if os.name != "nt":
            from .heavy_job_posix import supervise
            with _lease_environment(lease):
                return supervise(command, cwd=cwd, env=lease.child_env(), shell=shell,
                                 timing=purpose == "timing", cache=cache,
                                 output_dir=output_dir, lease=lease)
        if purpose == "timing":
            result = wait_for_idle()
            print(f"Host idle: {json.dumps(result.to_dict())}", flush=True)
            directory = output_dir or Path(tempfile.gettempdir()) / os.environ.get("AGY_TASK_RUN_ID", lease.token)
            directory.mkdir(parents=True, exist_ok=True)
            invocation = uuid.uuid4().hex
            report = directory / f"host-idle-{invocation}.json"
            report.write_text(json.dumps(result.to_dict(), indent=2), encoding="utf-8")
            print(f"Host idle record: {report}", flush=True)
            output_path = directory / f"heavy-job-{invocation}.log"
            print(f"Heavy-job output: {output_path}", flush=True)
            try:
                with output_path.open("wb") as output, _lease_environment(lease):
                    return run_child(command, cwd=cwd, env=lease.child_env(), shell=shell, output=output)
            except BaseException as exc:
                result.status = "reference-only"
                result.reason = f"command interrupted or containment/launch failed; not acceptance-grade: {type(exc).__name__}: {exc}"
                report.write_text(json.dumps(result.to_dict(), indent=2), encoding="utf-8")
                raise
        with _lease_environment(lease):
            return run_child(command, cwd=cwd, env=lease.child_env(), shell=shell)
