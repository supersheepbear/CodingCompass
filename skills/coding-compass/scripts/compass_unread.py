"""Scan compass runs for active workers and unread finished receipts.

Shared by the wait loop and the Stop guard so both use the same statuses,
handled markers and unread expiry.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
import re
import time
from pathlib import Path

# Keep in sync with scripts/agy_task/worktree_inspect.py::ACTIVE_RUN_STATUSES.
ACTIVE_STATUSES = {"", "RUNNING", "WAITING_QUOTA", "DISPATCHED", "QUEUED", "PENDING", "STARTING"}
# A seat that dies abnormally may need a replacement seat right away, so its group wakes early.
ABNORMAL_STATUSES = {"ERROR", "TIMEOUT", "INTERRUPTED", "NEEDS_APPROVAL"}
DEFAULT_UNREAD_MAX_AGE_NO_SID = 86400.0


def parse_float_env(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        val = float(raw)
        return val if val >= 0 else default
    except ValueError:
        return default


def pid_alive(pid: object) -> bool | None:
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return None
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return None


def current_turn(run_dir: Path, run_data: dict) -> int:
    try:
        turn = max(1, int(run_data.get("turn_count") or 1))
    except (TypeError, ValueError):
        turn = 1
    tdir = run_dir / "turns"
    if tdir.is_dir():
        try:
            digits = [int(d.name) for d in tdir.iterdir() if d.is_dir() and d.name.isdigit()]
            if digits and max(digits) > turn:
                turn = max(digits)
        except OSError:
            pass
    return turn


def latest_result_path(run_dir: Path, turn: int) -> Path | None:
    tdir = run_dir / "turns"
    if tdir.is_dir():
        cand = tdir / f"{turn:03d}" / "result.json"
        return cand if cand.is_file() else None
    top = run_dir / "result.json"
    return top if top.is_file() else None


# Keep in sync with skills/coding-compass/scripts/agy_task/worktree_inspect.py::_turn_covered
# (installed standalone into ~/.local/bin, so it cannot import agy_task).
def turn_covered(marker: object, turn: int) -> bool:
    if not marker:
        return False
    if isinstance(marker, dict):
        m_turn = marker.get("turn")
        if m_turn is None:
            return True
        if isinstance(m_turn, bool):
            return False
        try:
            return int(m_turn) >= turn
        except (TypeError, ValueError):
            return False
    return True


def is_handled(run_dir: Path, run_data: dict, turn: int) -> bool:
    if turn_covered(run_data.get("dismissed"), turn):
        return True
    stamp = run_dir / "receipt_read.json"
    if stamp.is_file():
        try:
            data = json.loads(stamp.read_text(encoding="utf-8"))
            if turn_covered(data, turn):
                return True
        except (OSError, ValueError):
            pass
    return False


def run_mtime(run_dir: Path, run_data: dict, res_path: Path | None) -> float:
    raw = run_data.get("updated_at")
    if isinstance(raw, str) and raw.strip():
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except ValueError:
            pass
    for p in (res_path, run_dir / "run.json"):
        if p is not None:
            try:
                return p.stat().st_mtime
            except OSError:
                pass
    return time.time()


def has_live_steer(run_dir: Path, run_data: dict) -> bool:
    steer = run_dir / "steer"
    if not steer.is_dir():
        return False
    try:
        has_md = any(steer.rglob("*.md"))
    except OSError:
        return False
    if not has_md:
        return False
    return pid_alive(run_data.get("host_pid")) is not False


ROUNDTABLE_PREFIX = "roundtable:"
_ROUNDTABLE_SEAT = re.compile(r"^(?P<rt>.+)-r(?P<round>\d+)-\d+(?:-|$)")


def group_key(data: dict, run_id: str) -> str | None:
    """One review activity, one batch, or one roundtable round waits as a unit."""
    group = str(data.get("group") or "").strip()
    activity = data.get("review_activity_id")
    if group == "review" and isinstance(activity, str) and activity.strip():
        return f"review:{data.get('parent_session_id') or ''}:{activity.strip()}"
    if group == "batch":
        parts = run_id.split("-")
        if len(parts) >= 2 and parts[0] == "batch" and parts[1]:
            return f"batch:{parts[1]}"
    if group == "roundtable":
        match = _ROUNDTABLE_SEAT.match(run_id)
        if match:
            return f"{ROUNDTABLE_PREFIX}{match.group('rt')}:r{match.group('round')}"
        return f"{ROUNDTABLE_PREFIX}{run_id}"
    return None


def ready_unread(unread: dict, active: dict) -> dict:
    """Finished runs the supervisor may be told about now.

    A review or batch run waits while any member of its group is still active;
    an ungrouped run or abnormal review/batch seat wakes immediately. A
    roundtable seat waits until every seat of its round is terminal, including
    when one seat failed, so a broken seat never wakes or stalls the round alone.
    """
    active_groups = {group for group in active.values() if group}
    ready: dict[str, tuple[str, Path | None, str | None, bool]] = {}
    for rid, entry in unread.items():
        status, _path, group, _is_review = entry
        if group and group.startswith(ROUNDTABLE_PREFIX):
            if group not in active_groups:
                ready[rid] = entry
            continue
        if status in ABNORMAL_STATUSES or group is None or group not in active_groups:
            ready[rid] = entry
    return ready


def scan_runs(
    runs_dir: Path, sid: str, max_unread_age: float, now: float, *,
    errors: list[str] | None = None,
) -> tuple[dict[str, str | None], dict[str, tuple[str, Path | None, str | None, bool]]]:
    active: dict[str, str | None] = {}
    unread: dict[str, tuple[str, Path | None, str | None, bool]] = {}
    if not runs_dir.is_dir():
        if errors is not None and runs_dir.exists():
            errors.append(f"not a directory: {runs_dir}")
        return active, unread
    try:
        entries = sorted(runs_dir.iterdir(), key=lambda p: p.name)
    except OSError as exc:
        if errors is not None:
            errors.append(str(exc))
        return active, unread

    for run_dir in entries:
        if not run_dir.is_dir() or run_dir.name.startswith("_"):
            continue
        rj = run_dir / "run.json"
        try:
            data = json.loads(rj.read_text(encoding="utf-8"))
        except FileNotFoundError:
            continue
        except (OSError, ValueError) as exc:
            if errors is not None:
                errors.append(str(exc))
                continue
            if isinstance(exc, OSError):
                raise
            continue
        if not isinstance(data, dict):
            continue
        if sid and data.get("parent_session_id") != sid:
            continue
        run_id = str(data.get("run_id") or run_dir.name)
        status = str(data.get("latest_status") or "").strip().upper()
        turn = current_turn(run_dir, data)
        group = group_key(data, run_id)
        is_review = str(data.get("group") or "").strip() == "review"

        if has_live_steer(run_dir, data):
            active[run_id] = group
            continue

        res_path = latest_result_path(run_dir, turn)
        is_terminal = False
        eff_status = status

        if res_path is not None:
            is_terminal = True
            try:
                res_data = json.loads(res_path.read_text(encoding="utf-8"))
                if isinstance(res_data, dict) and res_data.get("status"):
                    eff_status = str(res_data["status"]).strip().upper()
            except (OSError, ValueError):
                pass
            eff_status = eff_status or "UNKNOWN"
        elif status in ACTIVE_STATUSES:
            alive = pid_alive(data.get("host_pid"))
            if alive is False:
                is_terminal = True
                eff_status = "INTERRUPTED"
            else:
                active[run_id] = group
        else:
            is_terminal = True
            eff_status = status or "UNKNOWN"

        if is_terminal:
            if eff_status == "STOPPED":
                continue
            if is_handled(run_dir, data, turn):
                continue
            if max_unread_age > 0 and (now - run_mtime(run_dir, data, res_path)) > max_unread_age:
                continue
            unread[run_id] = (eff_status, res_path, group, is_review)

    return active, unread
