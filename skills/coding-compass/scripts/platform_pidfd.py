"""Identity-checked Linux termination through pidfds.

A PID can be reused between discovery and signalling, so every PID is pinned
with ``os.pidfd_open`` and its procfs identity is re-read before ``SIGKILL``.
Windows never uses this module; its psutil path stays in platform_process.
"""

import os
from pathlib import Path
import signal

from platform_process import _proc_stat_fields


def _read_process_table() -> dict[int, tuple[int, int]]:
    """Return ``{pid: (parent_pid, start_ticks)}`` for every Linux process.

    Raises:
        OSError: When ``/proc`` cannot be listed or read.
    """
    table: dict[int, tuple[int, int]] = {}
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            fields = _proc_stat_fields(int(entry.name))
            table[int(entry.name)] = (int(fields[1]), int(fields[19]))
        except (OSError, IndexError, ValueError):
            continue
    return table


def process_tree_identity(pid: int) -> list[tuple[int, int, int]]:
    """Return ``(pid, parent_pid, start_ticks)`` for ``pid`` and descendants.

    Records are captured in one procfs read so a later kill can re-check that
    the PID still names the same process. Parents come before children.

    Raises:
        OSError: When ``/proc`` cannot be read.
    """
    table = _read_process_table()
    if pid not in table:
        return []
    children: dict[int, list[int]] = {}
    for child, (parent, _ticks) in table.items():
        children.setdefault(parent, []).append(child)
    records: list[tuple[int, int, int]] = []
    pending, seen = [pid], set()
    while pending:
        current = pending.pop(0)
        if current in seen:
            continue
        seen.add(current)
        parent, ticks = table[current]
        records.append((current, parent, ticks))
        pending.extend(children.get(current, []))
    return records


def _open_pidfd(pid: int) -> int | None:
    """Open a pidfd for ``pid`` or return ``None`` when it cannot be opened.

    Never substitutes a plain ``os.kill``: a missing pidfd means "skip this
    PID", because the identity could no longer be pinned to the process.
    """
    opener = getattr(os, "pidfd_open", None)
    if opener is None:
        return None
    try:
        return opener(pid)
    except OSError:
        return None


def _identity_matches(
    pid: int,
    expected_ticks: int,
    expected_parent: int | None,
    root_pid: int,
    ticks_by_pid: dict[int, int],
) -> bool:
    """Return True when ``pid`` still matches its recorded identity.

    Compares the procfs start time and, for descendants, the recorded parent
    chain up to ``root_pid``, re-checking every ancestor's start time.
    """
    try:
        fields = _proc_stat_fields(pid)
        current_ticks, parent = int(fields[19]), int(fields[1])
    except (OSError, IndexError, ValueError):
        return False
    if current_ticks != expected_ticks:
        return False
    if pid == root_pid:
        return True
    if parent != expected_parent:
        return False
    seen: set[int] = set()
    while True:
        if parent in seen or parent not in ticks_by_pid:
            return False
        seen.add(parent)
        try:
            ancestor = _proc_stat_fields(parent)
            if int(ancestor[19]) != ticks_by_pid[parent]:
                return False
        except (OSError, IndexError, ValueError):
            return False
        if parent == root_pid:
            return True
        parent = int(ancestor[1])


def kill_tree_verified(pid: int, start_ticks: int | None = None) -> bool:
    """Kill ``pid`` and its descendants on Linux after re-checking identity.

    For each PID the pidfd is opened first, the recorded start time (and, for
    descendants, the recorded parent chain) is re-read from procfs, and only a
    match receives ``SIGKILL`` through the pidfd. A PID whose pidfd cannot be
    opened or whose identity changed is skipped; there is no fallback to a
    plain ``os.kill``.

    Args:
        pid: Root process ID.
        start_ticks: Expected ``/proc/<pid>/stat`` start time. ``None`` uses
            the value read when the tree was captured.

    Returns:
        True when the root process received the signal, False otherwise.

    Raises:
        OSError: When procfs cannot be read to establish identity.
    """
    records = process_tree_identity(pid)
    if not records:
        return False
    ticks_by_pid = {record_pid: ticks for record_pid, _parent, ticks in records}
    if start_ticks is not None:
        ticks_by_pid[pid] = start_ticks
    root_signalled = False
    for record_pid, parent, ticks in reversed(records):
        expected_ticks = start_ticks if record_pid == pid and start_ticks is not None else ticks
        expected_parent = None if record_pid == pid else parent
        fd = _open_pidfd(record_pid)
        if fd is None:
            continue
        try:
            if not _identity_matches(record_pid, expected_ticks, expected_parent, pid, ticks_by_pid):
                continue
            try:
                signal.pidfd_send_signal(fd, signal.SIGKILL)
            except OSError:
                continue
            if record_pid == pid:
                root_signalled = True
        finally:
            os.close(fd)
    return root_signalled
