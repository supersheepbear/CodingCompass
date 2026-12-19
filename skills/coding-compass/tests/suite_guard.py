#!/usr/bin/env python3
"""Suite-level guards: machine-wide runner lock and real ~/.agent-runs leak prevention.

Detection rule for real-history guard:
  1. Snapshot ~/.agent-runs before the run (path -> mtime_ns, size) and top-level directory names.
  2. The runner gives tests a unique temp root (%TEMP%/compass-suite-runs-*), setting both
     AGY_TASK_RUNS_DIR and CODING_COMPASS_SUITE_RUNS_DIR for the whole run.
  3. A leak is defined as any file under ~/.agent-runs created or modified during the run whose
     path or content contains that unique temp root in any of its forms (raw, posix, JSON-escaped,
     8.3 short path, or long path), or whose enclosing directory was newly created during the run
     with test markers.
  Concurrent live worker sessions (writing to real repos with real run IDs) do not know or contain
  this unique temp root and are never falsely flagged.
"""

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from typing import Optional

from no_model_stubs import BIN_ENV_VARS, block_posix_models


def block_real_models() -> None:
    """Put codex/pi/agy/command-code/claude stubs (exit 3) first on PATH and drop their _BIN overrides; tests that need a fake add their own."""
    if sys.platform != "win32":
        block_posix_models()
        return
    stub = str(Path(__file__).resolve().parent / "fixtures" / "no_model_bin")
    for var in BIN_ENV_VARS:
        os.environ.pop(var, None)
    if not os.environ.get("PATH", "").startswith(stub):
        os.environ["PATH"] = stub + os.pathsep + os.environ.get("PATH", "")


block_real_models()
try:  # same fix as the codex sandbox shim, in case a worker's PYTHONPATH dropped it: no owner-only mkdtemp ACLs
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "agy_task" / "backends" / "codex_shim"))
    import sitecustomize  # noqa: F401
except ImportError:
    pass

DEFAULT_LOCK_FILE = Path(tempfile.gettempdir()) / "coding-compass-full-suite.lock"


def is_pid_alive(pid: int) -> bool:
    """Return True if the given process PID is currently alive."""
    if not pid or pid <= 0:
        return False
    if sys.platform == "win32":
        try:
            import ctypes
            k32 = ctypes.windll.kernel32
            h = k32.OpenProcess(0x1000, False, pid)
            if not h:
                return False
            code = ctypes.c_ulong()
            alive = bool(k32.GetExitCodeProcess(h, ctypes.byref(code))) and code.value == 259
            k32.CloseHandle(h)
            return alive
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except (ProcessLookupError, PermissionError, OSError):
        return sys.exc_info()[0] is PermissionError


class LockHeldError(RuntimeError):
    """Raised when the full-suite lock is held and --no-wait is specified."""


class FullSuiteLock:
    """Machine-wide exclusive lock so only one full suite runs at a time."""

    def __init__(
        self,
        lock_path: Optional[Path] = None,
        no_wait: bool = False,
        poll_interval: float = 0.5,
        timeout: Optional[float] = None,
    ):
        self.lock_path = Path(lock_path) if lock_path else DEFAULT_LOCK_FILE
        self.no_wait = no_wait
        self.poll_interval = poll_interval
        self.timeout = timeout
        self.acquired = False

    def _read_lock(self) -> Optional[dict]:
        if not self.lock_path.exists():
            return None
        try:
            data = json.loads(self.lock_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
        except Exception:
            return None

    def _create_lock(self) -> bool:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "pid": os.getpid(),
            "started_at": datetime.now(timezone.utc).isoformat(),
            "argv": sys.argv,
            "cwd": os.getcwd(),
        }
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
        try:
            fd = os.open(str(self.lock_path), flags)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(json.dumps(payload, indent=2))
            return True
        except (FileExistsError, OSError):
            return False

    def _take_over_stale_lock(self) -> bool:
        stale_tmp = self.lock_path.with_name(f"{self.lock_path.name}.stale.{os.getpid()}")
        try:
            os.replace(self.lock_path, stale_tmp)
            try:
                stale_tmp.unlink(missing_ok=True)
            except Exception:
                pass
            return self._create_lock()
        except Exception:
            return False

    def acquire(self):
        start_time = time.monotonic()
        first_wait = True

        while True:
            if self._create_lock():
                self.acquired = True
                return

            lock_data = self._read_lock()
            if lock_data:
                holder_pid = lock_data.get("pid")
                started_at = lock_data.get("started_at", "unknown")
                if holder_pid and not is_pid_alive(int(holder_pid)):
                    sys.stderr.write(f"Taking over stale full-suite lock from dead PID {holder_pid}\n")
                    if self._take_over_stale_lock():
                        self.acquired = True
                        return
                else:
                    if self.no_wait:
                        raise LockHeldError(
                            f"Full-suite lock is currently held by PID {holder_pid} (since {started_at}). "
                            "--no-wait specified; refusing to run."
                        )
                    if first_wait:
                        print(f"Full-suite lock is held by PID {holder_pid} (since {started_at}). Waiting...")
                        first_wait = False

            if self.timeout is not None and (time.monotonic() - start_time) > self.timeout:
                raise TimeoutError(f"Timed out waiting for full-suite lock at {self.lock_path}")
            time.sleep(self.poll_interval)

    def release(self):
        if not self.acquired:
            return
        lock_data = self._read_lock()
        if lock_data and lock_data.get("pid") == os.getpid():
            try:
                self.lock_path.unlink(missing_ok=True)
            except Exception:
                pass
        self.acquired = False

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.release()


class RealHistoryViolationError(RuntimeError):
    """Raised when tests write into the real ~/.agent-runs directory."""

    def __init__(self, violations: list[tuple[str, str]]):
        self.violations = violations
        lines = [f"Real history guard violation: {len(violations)} test leak(s) detected in real runs dir:"]
        for path, reason in violations:
            lines.append(f"  - {path}: {reason}")
        super().__init__("\n".join(lines))


def _snapshot_dir(dir_path: Path) -> dict[str, tuple[int, int]]:
    snap: dict[str, tuple[int, int]] = {}
    if not dir_path.exists():
        return snap
    try:
        for p in dir_path.rglob("*"):
            if p.is_file():
                try:
                    snap[str(p.relative_to(dir_path))] = (p.stat().st_mtime_ns, p.stat().st_size)
                except Exception:
                    pass
    except Exception:
        pass
    return snap


def _snapshot_top_dirs(dir_path: Path) -> set[str]:
    if not dir_path.exists():
        return set()
    try:
        return {p.name for p in dir_path.iterdir() if p.is_dir()}
    except Exception:
        return set()


def get_path_variants(path: Path) -> set[str]:
    """Return representations of a path (raw, posix, json-escaped, short, long)."""
    raw = str(path.resolve())
    v = {raw.lower(), raw.replace("\\", "/").lower(), json.dumps(raw)[1:-1].lower(), path.name.lower()}
    if sys.platform == "win32":
        try:
            import ctypes
            buf = ctypes.create_unicode_buffer(1024)
            for fn in (ctypes.windll.kernel32.GetShortPathNameW, ctypes.windll.kernel32.GetLongPathNameW):
                if fn(raw, buf, 1024):
                    s = buf.value.lower()
                    v.update({s, s.replace("\\", "/"), json.dumps(s)[1:-1]})
        except Exception:
            pass
    return {x for x in v if x}


def check_runs_dir_violations(
    real_runs_dir: Path,
    before_files: dict[str, tuple[int, int]],
    before_top_dirs: set[str],
    temp_root: Path,
) -> list[tuple[str, str]]:
    """Detect test leaks in real_runs_dir matching the unique temp root while ignoring live workers."""
    violations: list[tuple[str, str]] = []
    if not real_runs_dir.exists():
        return violations

    root_variants = get_path_variants(temp_root)
    test_markers = ("dummy_guard", "fake-agy")

    try:
        for p in real_runs_dir.rglob("*"):
            if not p.is_file():
                continue
            try:
                rel = str(p.relative_to(real_runs_dir))
                curr_tuple = (p.stat().st_mtime_ns, p.stat().st_size)
            except Exception:
                continue

            if rel in before_files and before_files[rel] == curr_tuple:
                continue

            top_dir = Path(rel).parts[0] if Path(rel).parts else ""
            rel_lower = rel.lower()
            is_violation, reason = False, ""

            run_json = real_runs_dir / top_dir / "run.json" if top_dir else None
            rdata = None
            if run_json is not None and run_json.is_file():
                try:
                    rdata = json.loads(run_json.read_text(encoding="utf-8", errors="replace"))
                except Exception:
                    rdata = None
            cwd = str((rdata or {}).get("cwd", "")).lower()
            run_id = str((rdata or {}).get("run_id") or "").lower()
            test_run = any(v in cwd for v in root_variants) or any(m in run_id for m in ("test", "fake", "dummy", "mock"))
            # A real worker run folder (normal run.json, cwd outside the test root) may log test markers.
            real_worker = bool(cwd) and not test_run

            if any(v in rel_lower for v in root_variants):
                is_violation = True
                reason = f"File {rel} path contains temp-test root"
            elif top_dir and top_dir not in before_top_dirs:
                if test_run:
                    is_violation, reason = True, f"Folder {top_dir} created with test cwd or test run_id"
                elif any(m in top_dir.lower() for m in ("test", "temp", "fake", "dummy", "mock")):
                    is_violation, reason = True, f"Folder {top_dir} created with test name marker"

            if not is_violation and not real_worker and p.stat().st_size < 1_000_000:
                try:
                    content = p.read_text(encoding="utf-8", errors="replace").lower()
                    if any(v in content for v in root_variants) or any(m in content for m in test_markers):
                        is_violation, reason = True, f"File {rel} content mentions test root or test markers"
                except Exception:
                    pass

            if is_violation:
                violations.append((rel, reason))
    except Exception:
        pass

    return violations


class RealHistoryGuard:
    """Context manager isolating AGY_TASK_RUNS_DIR in temp and asserting ~/.agent-runs was untouched."""

    def __init__(self, real_runs_dir: Optional[Path] = None, temp_runs_dir: Optional[Path] = None):
        self.real_runs_dir = Path(real_runs_dir) if real_runs_dir else (Path.home() / ".agent-runs")
        self._custom_temp = temp_runs_dir is not None
        self.temp_runs_dir = Path(temp_runs_dir) if temp_runs_dir else Path(tempfile.mkdtemp(prefix="compass-suite-runs-"))
        self._prev_env = None
        self._before_files: dict[str, tuple[int, int]] = {}
        self._before_top_dirs: set[str] = set()

    def __enter__(self):
        self.temp_runs_dir.mkdir(parents=True, exist_ok=True)
        self._prev_env = os.environ.get("AGY_TASK_RUNS_DIR")
        os.environ["AGY_TASK_RUNS_DIR"] = str(self.temp_runs_dir)
        os.environ["CODING_COMPASS_SUITE_RUNS_DIR"] = str(self.temp_runs_dir)

        self._before_files = _snapshot_dir(self.real_runs_dir)
        self._before_top_dirs = _snapshot_top_dirs(self.real_runs_dir)
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        import shutil

        if self._prev_env is not None:
            os.environ["AGY_TASK_RUNS_DIR"] = self._prev_env
        else:
            os.environ.pop("AGY_TASK_RUNS_DIR", None)
        os.environ.pop("CODING_COMPASS_SUITE_RUNS_DIR", None)

        if not self._custom_temp:
            try:
                shutil.rmtree(self.temp_runs_dir, ignore_errors=True)
            except Exception:
                pass

        violations = check_runs_dir_violations(
            self.real_runs_dir,
            self._before_files,
            self._before_top_dirs,
            self.temp_runs_dir,
        )
        if violations:
            if exc_type is None:
                raise RealHistoryViolationError(violations)
            else:
                sys.stderr.write(f"WARNING: Leak detected alongside exception: {violations}\n")
