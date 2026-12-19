"""Common caching, locks, and utility constants for run_history."""

import functools
from pathlib import Path
import threading
from typing import Dict, List, Tuple, Union

# Global in-memory caches to guarantee sub-second indexing on large files
_INDEX_LOCK = threading.RLock()
_TRANSCRIPT_CACHE: Dict[str, Tuple[float, int, dict]] = {}
_TRANSCRIPT_COMMANDS_CACHE: Dict[str, Tuple[float, List[str]]] = {}


def with_index_lock(fn):
    """Decorator to ensure safe concurrent access and cache rebuilds."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        with _INDEX_LOCK:
            return fn(*args, **kwargs)
    return wrapper


def is_reserved_runs_entry(name: Union[str, Path]) -> bool:
    """Return True if name is a reserved top-level entry in runs_dir (starts with '_')."""
    entry_name = name.name if isinstance(name, Path) else str(name)
    return entry_name.startswith("_")


def is_pid_alive(pid: int) -> bool:
    """Return True if the given process PID is currently alive."""
    if not pid or pid <= 0:
        return False
    import sys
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
    else:
        import os
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:
            return False

