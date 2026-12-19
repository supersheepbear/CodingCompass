"""Publish quota waits while the spawn host is alive, before a child exists."""

from collections.abc import Callable
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sys

import platform_process
from platform_ops import run_pid_alive


def host_process_state(data: dict) -> str:
    """Return 'alive', 'exited', or 'unknown' from run.json host_pid and host_create_time."""
    if not isinstance(data, dict):
        return "unknown"
    pid = data.get("host_pid")
    created = data.get("host_create_time")
    if (not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0
            or not isinstance(created, (int, float)) or isinstance(created, bool)):
        return "unknown"
    if not run_pid_alive(pid):
        return "exited"
    try:
        return "alive" if platform_process.process_create_time(pid) == created else "exited"
    except ImportError:
        return "unknown"
    except (OSError, ValueError):
        return "exited" if not run_pid_alive(pid) else "unknown"


def host_is_alive(data: dict) -> bool:
    """Require both PID and creation time so a reused PID cannot hide a dead run."""
    return host_process_state(data) == "alive"


def host_cmdline_matches(argv: list[str], run_id: str) -> bool:
    """Return True when argv belongs to an agy-task spawn or resume host for run_id."""
    return (any(Path(arg).name == "agy-task.py" for arg in argv)
            and any(command in argv for command in ("spawn", "resume"))
            and (f"--id={run_id}" in argv
                 or any(argv[i:i + 2] == ["--id", run_id] for i in range(len(argv)))))


def current_host_identity(run_id: str | None = None) -> dict:
    """Return current host_pid and host_create_time when verifiable as the run host."""
    if run_id is not None and not host_cmdline_matches(sys.argv, run_id):
        return {}
    info: dict[str, object] = {"host_pid": os.getpid()}
    try:
        info["host_create_time"] = platform_process.process_create_time(os.getpid())
    except (ImportError, OSError):
        pass
    return info


def turn_is_waiting(turn_dir: Path) -> bool:
    """Recognize an active quota wait in current or legacy turn folders."""
    run_dir = turn_dir.parent.parent if turn_dir.parent.name == "turns" else turn_dir
    try:
        data = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return data.get("latest_status") == "WAITING_QUOTA" and host_is_alive(data)


def _write_status(path: Path, data: dict) -> None:
    temporary = path.with_suffix(".quota.tmp")
    try:
        temporary.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def sleep_with_status(path: Path | None, seconds: float,
                      cancel: Callable[[], bool] | None,
                      sleeper: Callable[[float, Callable[[], bool] | None], bool]) -> bool:
    """Publish a wait; the turn owner clears it after startup or final exit."""
    if path is None:
        return sleeper(seconds, cancel)
    data = json.loads(path.read_text(encoding="utf-8"))
    data["host_pid"] = os.getpid()
    data["host_create_time"] = platform_process.process_create_time(os.getpid())
    data["latest_status"] = "WAITING_QUOTA"
    data["quota_wait_until"] = (
        datetime.now(timezone.utc) + timedelta(seconds=max(0.0, seconds))
    ).isoformat()
    _write_status(path, data)
    return sleeper(seconds, cancel)


def finish_wait(path: Path | None) -> None:
    """Clear a wait after child startup or service exit, preserving terminal states."""
    if path is None:
        return
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if "quota_wait_until" not in data and data.get("latest_status") != "WAITING_QUOTA":
        return
    data.pop("quota_wait_until", None)
    if data.get("latest_status") == "WAITING_QUOTA":
        data["latest_status"] = "RUNNING"
    _write_status(path, data)
