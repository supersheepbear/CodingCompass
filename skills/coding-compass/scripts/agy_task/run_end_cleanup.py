"""Best-effort cleanup at the end of a worker/reviewer turn."""

from __future__ import annotations

import os
import platform_process
import signal
import sys
import time
from pathlib import Path

from .stop import _TERMINAL_STATUSES
from .ticket_cleanup import _iter_runs

_RUN_ID_VAR = b"AGY_TASK_RUN_ID="


def _out(text: str, log) -> None:
    (log or (lambda line: sys.stderr.write(line + "\n")))(text)


def _matches_run(pid: int, run_id: str, root: Path) -> bool:
    try:
        raw = (root / str(pid) / "environ").read_bytes()
    except OSError:
        return False
    return (_RUN_ID_VAR + run_id.encode()) in raw.split(b"\0")


def _stat_fields(pid: int, root: Path) -> list[str] | None:
    try:
        text = (root / str(pid) / "stat").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    try:
        return text.rsplit(")", 1)[1].split()
    except IndexError:
        return None


def _alive(pid: int, root: Path) -> bool:
    fields = _stat_fields(pid, root)
    if fields:
        return fields[0] != "Z"
    return (root / str(pid)).is_dir()


def _create_time(pid: int) -> float | None:
    try:
        return platform_process.process_create_time(pid)
    except (OSError, ImportError):
        return None


def _other_host_pids(run_id: str, runs_dir: Path | None) -> set[int]:
    if runs_dir is None:
        return set()
    found: set[int] = set()
    for other_id, _run_dir, data in _iter_runs(Path(runs_dir)):
        host_pid = data.get("host_pid")
        if other_id == run_id or not isinstance(host_pid, int) or isinstance(host_pid, bool):
            continue
        if host_pid <= 0:
            continue
        if _create_time(host_pid) not in (None, data.get("host_create_time")):
            continue
        found.add(host_pid)
    return found


def stop_run_processes(
    run_id: str,
    proc_root: Path = Path("/proc"),
    *,
    current_pid: int | None = None,
    term_timeout: float = 5.0,
    kill=os.kill,
    sleep=time.sleep,
    clock=time.monotonic,
    log=None,
    runs_dir: Path | None = None,
) -> list[int]:
    """Stop processes carrying this run id, never touching other runs or ancestors."""
    root = Path(proc_root)
    self_pid = current_pid or os.getpid()
    if not root.is_dir():
        return []
    excluded = {self_pid} | _other_host_pids(run_id, runs_dir)
    pid = self_pid
    parent = _stat_fields(pid, root)
    while parent and len(parent) > 1 and int(parent[1]) not in excluded:
        excluded.add(int(parent[1]))
        pid = int(parent[1])
        parent = _stat_fields(pid, root)
    try:
        pids = sorted(int(item.name) for item in root.iterdir() if item.name.isdigit())
    except OSError:
        return []
    stopped = []
    for pid in pids:
        if pid in excluded or not _matches_run(pid, run_id, root):
            continue
        try:
            raw = (root / str(pid) / "cmdline").read_bytes()
        except OSError:
            cmd = ""
        else:
            text = b" ".join(part for part in raw.split(b"\0") if part)
            cmd = text.decode("utf-8", "replace")[:160]
        try:
            kill(pid, signal.SIGTERM)
        except OSError:
            continue
        deadline = clock() + max(term_timeout, 0.0)
        while clock() < deadline and _alive(pid, root):
            sleep(0.05)
        if _alive(pid, root) and _matches_run(pid, run_id, root):
            try:
                kill(pid, signal.SIGKILL)
            except OSError:
                pass
        stopped.append(pid)
        _out(f"run-end cleanup: stopped pid {pid}: {cmd or '(unknown)'}", log)
    return stopped

