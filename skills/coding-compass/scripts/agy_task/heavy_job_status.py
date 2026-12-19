"""Inspect and format host-wide heavy-job lease status and queue metadata."""

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import time
from typing import Callable


def format_duration(seconds: float | None) -> str:
    """Format an elapsed duration in seconds as a compact human-readable string."""
    if seconds is None:
        return "unknown"
    total = max(0, int(seconds))
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours}h{minutes:02d}m{secs:02d}s"
    if minutes:
        return f"{minutes}m{secs:02d}s"
    return f"{secs}s"


def describe_processes(pids: list[int], procs: list[tuple] | None) -> str:
    """Format PIDs with command line and elapsed runtime when available."""
    entries = {int(e[0]): e for e in (procs or [])}

    def line(pid: int) -> str:
        e = entries.get(pid)
        cmd = " ".join(str(e[2]).split())[:80] if e and len(e) > 2 and e[2] else ""
        started = e[3] if e and len(e) > 3 and isinstance(e[3], (int, float)) and not isinstance(e[3], bool) else None
        age = f"已运行 {format_duration(time.time() - started)}" if started is not None else ""
        return " ".join(filter(None, (f"PID {pid}", cmd, age)))

    return "; ".join(map(line, pids[:5]))


def elapsed_seconds(record: dict, *, fallback_path: Path | None = None, field: str = "started") -> float | None:
    """Compute elapsed wall-clock seconds from epoch, ISO timestamp, or file mtime."""
    epoch = record.get(f"{field}_epoch")
    if isinstance(epoch, (int, float)) and not isinstance(epoch, bool):
        return max(0.0, time.time() - float(epoch))
    stamp = record.get(f"{field}_at")
    if isinstance(stamp, str) and stamp:
        try:
            parsed = datetime.fromisoformat(stamp)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return max(0.0, time.time() - parsed.timestamp())
        except ValueError:
            pass
    if fallback_path is not None:
        try:
            return max(0.0, time.time() - fallback_path.stat().st_mtime)
        except OSError:
            pass
    return None


def session_label(record: dict) -> str:
    """Return a readable session label from run_id, cwd, or pid."""
    run_id = record.get("run_id")
    lease = record.get("lease")
    if run_id and run_id != lease:
        return str(run_id)
    cwd = record.get("cwd")
    pid = record.get("pid")
    if cwd:
        name = Path(str(cwd)).name or str(cwd)
        return f"{name}(pid={pid})" if pid else name
    return f"pid={pid}" if pid else "unknown"


def is_owner_alive(owner: dict, birth_fn: Callable[[int], str]) -> bool | None:
    """Verify whether the recorded PID still exists with the same OS birth identity."""
    pid = owner.get("pid")
    birth = owner.get("birth")
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0 or not isinstance(birth, str) or not birth:
        return None
    try:
        return birth_fn(pid) == birth
    except OSError:
        return False


def format_holder_summary(owner: dict, metadata_path: Path | None = None) -> str:
    """Format '<session> / <purpose> / <command> / 已运行 <duration>' for queue logs."""
    session = session_label(owner)
    purpose = owner.get("purpose") or "unknown"
    command = owner.get("command") or "-"
    elapsed = format_duration(elapsed_seconds(owner, fallback_path=metadata_path, field="started"))
    return f"{session} / {purpose} / {command} / 已运行 {elapsed}"


def format_waiting_line(owner: dict, metadata_path: Path | None = None) -> str:
    """Format the per-minute queue progress line."""
    return f"正在等：持有者 {format_holder_summary(owner, metadata_path)}"


def write_json_atomic(target: Path, data: dict, token: str) -> None:
    """Write JSON atomically via a temporary sibling file."""
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_suffix(f".tmp.{token}")
    try:
        temporary.write_text(json.dumps(data), encoding="utf-8")
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)


def _active_flock_pids_on_linux(lock: Path) -> list[int] | None:
    """Return active FLOCK holder PIDs for lock's inode from /proc/locks, or None if unavailable."""
    proc_locks = Path("/proc/locks")
    if not proc_locks.is_file():
        return None
    try:
        st = lock.stat()
    except FileNotFoundError:
        return []
    except OSError:
        return None
    target = f"{os.major(st.st_dev):02x}:{os.minor(st.st_dev):02x}:{st.st_ino}"
    try:
        rows = proc_locks.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    pids: list[int] = []
    for row in rows:
        parts = row.split()
        # Blocked waiters show "->" at index 1; active holders show "FLOCK".
        if len(parts) >= 6 and parts[1] == "FLOCK" and parts[5] == target:
            try:
                pid = int(parts[4])
            except ValueError:
                pid = -1
            if pid not in pids:
                pids.append(pid)
    return pids


def _probe_lock(lock: Path, metadata_path: Path, read_owner) -> tuple[bool | None, dict, list[int] | None]:
    lock_pids = _active_flock_pids_on_linux(lock)
    if lock_pids is not None:
        if not lock_pids:
            return False, {}, []
        return True, read_owner(metadata_path), lock_pids
    # Degraded path (Windows or /proc/locks unavailable): read metadata only.
    # Missing metadata cannot prove the lock is idle during acquire/release windows.
    try:
        owner = json.loads(metadata_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None, {}, None
    except (OSError, ValueError):
        return None, {"owner": "unknown (metadata unavailable)"}, None
    if not isinstance(owner, dict):
        return None, {"owner": "unknown (metadata unavailable)"}, None
    return True, owner, None


def _read_waiters(waiters_dir: Path, birth_fn: Callable[[int], str]) -> list[dict]:
    if not waiters_dir.is_dir():
        return []
    entries = []
    for waiter_file in sorted(waiters_dir.glob("*.json")):
        try:
            data = json.loads(waiter_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        if is_owner_alive(data, birth_fn) is False:
            continue
        waited = elapsed_seconds(data, fallback_path=waiter_file, field="queued")
        entries.append({
            **data,
            "waited_seconds": round(waited, 3) if waited is not None else None,
            "waited": format_duration(waited),
            "session": session_label(data),
        })
    entries.sort(key=lambda item: item.get("queued_epoch") or 0.0)
    return entries


def inspect_lease(path: Path | None = None) -> dict:
    """Inspect the current heavy-job lock holder and active waiters without mutating locks."""
    from . import heavy_job

    lock = path or heavy_job.lock_path()
    metadata_path = lock.with_suffix(".owner.json")
    waiters_dir = lock.with_suffix(".waiters")

    held, owner, lock_pids = _probe_lock(lock, metadata_path, heavy_job._owner)
    waiters = _read_waiters(waiters_dir, heavy_job._birth)

    if held is False:
        return {
            "state": "no_holder_seen",
            "held": None,
            "lock_path": str(lock),
            "lock_pids": lock_pids,
            "holder": None,
            "waiters": waiters,
        }
    if held is None:
        return {
            "state": "unknown",
            "held": None,
            "lock_path": str(lock),
            "lock_pids": lock_pids,
            "holder": owner or None,
            "waiters": waiters,
        }

    alive = is_owner_alive(owner, heavy_job._birth)
    if alive is True:
        state = "held"
    elif alive is False:
        state = "stale"
    else:
        state = "held-unknown"

    elapsed = elapsed_seconds(owner, fallback_path=metadata_path, field="started")
    holder = {
        **owner,
        "alive": alive,
        "lock_pids": lock_pids,
        "elapsed_seconds": round(elapsed, 3) if elapsed is not None else None,
        "elapsed": format_duration(elapsed),
        "session": session_label(owner),
    }
    return {
        "state": state,
        "held": True,
        "lock_path": str(lock),
        "lock_pids": lock_pids,
        "holder": holder,
        "waiters": waiters,
    }


def _format_holder_block(holder: dict, *, stale: bool, lock_pids: list[int] | None) -> list[str]:
    recorded_pid = holder.get("pid")
    pid_text = str(recorded_pid if recorded_pid is not None else "unknown")
    if stale:
        pid_text = f"{pid_text} (已退出或 PID 已复用)"
    lines = [f"  PID: {pid_text}"]
    if lock_pids and lock_pids != [recorded_pid]:
        lines.append(f"  实际持锁 PID (/proc/locks): {', '.join(str(p) for p in lock_pids)}")
    lines.extend([
        f"  会话: {holder.get('session') or 'unknown'}",
        f"  用途: {holder.get('purpose') or 'unknown'}",
        f"  命令: {holder.get('command') or '-'}",
        f"  工作目录: {holder.get('cwd') or '-'}",
        f"  开始时间: {holder.get('started_at') or 'unknown'}",
        f"  已运行时长: {holder.get('elapsed') or 'unknown'}",
    ])
    return lines


def format_status_text(info: dict) -> str:
    """Format inspect_lease() output for humans."""
    state = info["state"]
    holder = info.get("holder")
    lock_pids = info.get("lock_pids")
    waiters = info.get("waiters") or []
    lines = []

    if state == "no_holder_seen":
        lines.append("锁状态: 未检测到持有者（查询仅供参考，能否拿到锁以排队为准）")
    elif state == "held":
        lines.append("锁状态: 占用中")
    elif state == "stale":
        pid = holder.get("pid") if holder else "unknown"
        lines.append(
            f"锁状态: 异常占用（锁被死进程占着：PID {pid} 已退出或已复用，"
            "可能仍有子进程/孤儿进程未释放锁描述符）"
        )
    elif state == "unknown":
        lines.append("锁状态: 未知（无法确认：当前平台或环境无法只读检查内核锁表，且无有效持有者记录）")
    else:
        lines.append("锁状态: 占用中（持有者元数据不可用）")

    lines.append(f"锁路径: {info['lock_path']}")

    if holder and state in ("held", "stale"):
        lines.append("当前持有者:" if state == "held" else "原持有者记录:")
        lines.extend(_format_holder_block(holder, stale=(state == "stale"), lock_pids=lock_pids))
    elif state == "held-unknown":
        if lock_pids:
            lines.append(f"实际持锁 PID (/proc/locks): {', '.join(str(p) for p in lock_pids)}")
        if holder:
            lines.append(f"说明: {holder.get('owner', 'metadata unavailable')}")
    elif state == "unknown" and holder:
        lines.append(f"说明: {holder.get('owner', 'metadata unavailable')}")

    if not waiters:
        lines.append("排队者: 无")
    else:
        lines.append(f"排队者 ({len(waiters)}):")
        for idx, waiter in enumerate(waiters, 1):
            lines.append(
                f"  {idx}. PID={waiter.get('pid', '?')} | 会话={waiter.get('session', 'unknown')} | "
                f"用途={waiter.get('purpose', 'unknown')} | 命令={waiter.get('command') or '-'} | "
                f"工作目录={waiter.get('cwd') or '-'} | 已等待 {waiter.get('waited', 'unknown')}"
            )
    return "\n".join(lines)
