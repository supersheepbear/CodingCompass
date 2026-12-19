"""Derive a board row's live state from run folders and local session names."""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from agy_task.run_folders import get_default_runs_dir, is_pid_alive, is_reserved_runs_entry
from board_timeline import STAGE_NAMES, stage_index
from compass_local import LocalConfigError, load_local_config

STANDBY = "待命"
RUNNING = "进行中"
WAITING = "等你拍板"
QUEUED = "排队"


_WORKER_ROLES = {
    "worker", "worker_hard", "batch", "reviewer", "pre_reviewer",
    "architecture_reviewer", "pr_writer", "card_writer", "supervisor",
}
_REVIEW_ROLES = {"reviewer", "pre_reviewer", "architecture_reviewer"}


def _run_worker_entry(run_id: str, data: dict[str, Any]) -> dict[str, Any]:
    role = str(data.get("task_role") or "").strip().lower()
    if role not in _WORKER_ROLES:
        role = "reviewer" if str(data.get("group") or "").lower() == "review" else "worker"
    entry: dict[str, Any] = {"id": run_id, "role": role}
    model = str(data.get("model") or "").strip()
    if model:
        entry["model"] = model
    return entry


def running_ticket_workers(
    identities: set[tuple[str, int]],
    runs_dirs: set[Path] | None = None,
) -> dict[tuple[str, int], list[dict[str, Any]]]:
    """Map running, unfinished runs to the tickets named in their run.json."""
    dirs = {get_default_runs_dir()} | set(runs_dirs or ())
    if not identities:
        return {}
    run_files = [
        run_file
        for runs_dir in dirs
        if Path(runs_dir).is_dir()
        for run_file in Path(runs_dir).glob("*/run.json")
    ]
    workers: dict[tuple[str, int], list[dict[str, Any]]] = {}
    for run_file in run_files:
        try:
            data = json.loads(run_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        if not _run_is_running(run_file.parent.name, run_file.parent.parent):
            continue
        entry = _run_worker_entry(run_file.parent.name, data)
        for link in data.get("ticket_links") or []:
            if not isinstance(link, dict):
                continue
            repo = str(link.get("repo") or "").strip().casefold()
            try:
                number = int(link.get("number"))
            except (TypeError, ValueError):
                continue
            key = (repo, number)
            if key not in identities:
                continue
            items = workers.setdefault(key, [])
            if all(item.get("id") != entry["id"] for item in items):
                items.append(entry)
    return workers


_READONLY_REVIEW_GROUPS = {
    "review", "investigation", "roundtable", "docs", "smoke",
}
_READONLY_REVIEW_ROLES = {
    "reviewer", "pre_reviewer", "architecture_reviewer", "pr_writer",
    "card_writer", "investigation", "roundtable", "docs", "smoke",
}


_EVENT_TS_RE = re.compile(r"T\d{2}:\d{2}:\d{2}\.\d+")
_WRITER_ERROR_STATUSES = ("ERROR", "TIMEOUT", "STOPPED")
_WRITER_DONE_STATUSES = ("SUCCESS",) + _WRITER_ERROR_STATUSES
_WRITER_ERROR_TEXT = "写手停了或出错，等主管处理"
_WRITER_REVIEW_TEXT = "等主管派审查"


def _event_time(value: Any) -> datetime | None:
    """Parse an event timestamp; second-only values count as the end of that second."""
    if not isinstance(value, str) or not value.strip():
        return None
    original = value.strip()
    text = original[:-1] + "+00:00" if original.endswith("Z") else original
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    if not _EVENT_TS_RE.search(original):
        parsed = parsed.replace(microsecond=999999)
    return parsed


def _latest_turn_end(run_dir: Path) -> str | None:
    turns = sorted(
        (p for p in (run_dir / "turns").glob("*") if p.is_dir() and p.name.isdigit()),
        key=lambda p: int(p.name),
    )
    try:
        data = json.loads((turns[-1] / "result.json").read_text(encoding="utf-8"))
    except (OSError, ValueError, IndexError):
        return None
    if not isinstance(data, dict):
        return None
    return str(data.get("ended_at") or "").strip() or None


def run_end_times(
    run_ids: set[str], runs_dirs: set[Path] | None = None,
) -> dict[str, str]:
    """Map the given run ids to their best-known end (latest turn ended_at, else run.json)."""
    dirs = [get_default_runs_dir(), *sorted(set(runs_dirs or ()), key=str)]
    ends: dict[str, str] = {}
    for run_id in run_ids:
        for runs_dir in dirs:
            run_dir = Path(runs_dir) / run_id
            try:
                data = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(data, dict):
                break
            end = _latest_turn_end(run_dir) or data.get("updated_at") or data.get("created_at")
            if isinstance(end, str) and end.strip():
                ends[run_id] = end
            break
    return ends


def review_event(
    item: dict[str, Any], run_ends: dict[str, str],
) -> tuple[datetime | None, str] | None:
    """Return the latest review round's timestamp and next-step text."""
    if stage_index(item) != 2:
        return None
    pending, reason = review_state(item)
    text = "还有审查席没交" if pending else (reason or "等完整测试或合并")
    activity = str(item.get("review_active_activity") or "").strip()
    times: list[datetime] = []
    for entry in item.get("review_verdicts") or []:
        if not isinstance(entry, dict) or not activity or entry.get("activity") != activity:
            continue
        stamp = _event_time(entry.get("at") or run_ends.get(str(entry.get("run") or "")))
        if stamp is not None:
            times.append(stamp)
    for worker in item.get("active_workers") or []:
        if isinstance(worker, dict) and str(worker.get("role") or "").lower() in _REVIEW_ROLES:
            stamp = _event_time(run_ends.get(str(worker.get("id") or "")))
            if stamp is not None:
                times.append(stamp)
    return (max(times) if times else None, text)


def apply_writer_result(item: dict[str, Any], derived: tuple[str, str, str] | None) -> None:
    """Copy the latest writer's terminal status onto the row for display."""
    if not derived:
        return
    status, commit, _run_end = derived
    status, commit = str(status).upper(), str(commit).strip()
    if stage_index(item) <= 1 and status in _WRITER_ERROR_STATUSES and not commit:
        item["result"], item["commit"] = status, ""
    elif status == "SUCCESS" and str(item.get("result") or "").upper() in _WRITER_ERROR_STATUSES:
        item["result"] = ""


def decide_next_text(item: dict[str, Any], derived: tuple[str, str, str] | None,
                     run_ends: dict[str, str] | None = None) -> str | None:
    """Pick the newest of manual, writer, and review events for 下一步 and 待命原因."""
    events: list[tuple[datetime, int, str]] = []
    manual = str(item.get("next_step") or "").strip()
    manual_at = _event_time(item.get("next_step_at"))
    if manual and manual_at is not None:
        events.append((manual_at, 3, manual))
    status = commit = ""
    if derived:
        status, commit, run_end = derived
        status, commit = str(status).upper(), str(commit).strip()
        writer_at = _event_time(run_end)
        if writer_at is not None and stage_index(item) <= 1 and status in _WRITER_DONE_STATUSES:
            failed_writer = status in _WRITER_ERROR_STATUSES and not commit
            events.append((writer_at, 2, _WRITER_ERROR_TEXT if failed_writer else _WRITER_REVIEW_TEXT))
    review = review_event(item, run_ends or {})
    if review is not None and review[0] is not None:
        events.append((review[0], 1, review[1]))
    if events:
        events.sort(key=lambda event: (event[0], event[1]))
        return events[-1][2]
    if derived is not None:
        if stage_index(item) <= 1 and status in _WRITER_DONE_STATUSES:
            return _WRITER_ERROR_TEXT if status in _WRITER_ERROR_STATUSES and not commit else _WRITER_REVIEW_TEXT
    elif (stage_index(item) <= 1
          and str(item.get("result") or "").upper() in _WRITER_ERROR_STATUSES
          and not str(item.get("commit") or "").strip()):
        return _WRITER_ERROR_TEXT
    return review[1] if review is not None else None


_NEXT_STEPS = {
    "计划": "先写清方案，再开始改代码。",
    "写代码": "写完后交审查。",
    "审查": "审查通过后跑全测。",
    "完整测试": "全测通过后开合并申请。",
    "开 PR": "申请开好后按合并许可规则合并。",
    "合并": "按合并许可规则合并。",
}


def default_next_step(item: dict[str, Any]) -> str:
    for entry in item.get("stage_bar", []):
        if isinstance(entry, dict) and entry.get("state") == "now":
            return _NEXT_STEPS.get(str(entry.get("name")), "")
    return ""


def latest_writer_results(
    identities: set[tuple[str, int]],
    runs_dirs: set[Path] | None = None,
) -> dict[tuple[str, int], tuple[str, str, str]]:
    """Map each ticket to its latest writer run's status, commit, and end time."""
    dirs = {get_default_runs_dir()} | set(runs_dirs or ())
    if not identities:
        return {}
    run_files = [
        run_file
        for runs_dir in dirs
        if Path(runs_dir).is_dir()
        for run_file in Path(runs_dir).glob("*/run.json")
    ]
    latest: dict[tuple[str, int], tuple[str, str, str, str]] = {}
    for run_file in run_files:
        try:
            data = json.loads(run_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        group = str(data.get("group") or "").strip().lower()
        role = str(data.get("task_role") or "").strip().lower()
        if group in _READONLY_REVIEW_GROUPS or role in _READONLY_REVIEW_ROLES:
            continue
        when = str(data.get("updated_at") or data.get("created_at") or "")
        result_file = run_file.parent / "result.json"
        status = ""
        commit = ""
        try:
            result = json.loads(result_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            result = {}
        if isinstance(result, dict):
            status = str(result.get("status") or "").upper()
            commit = str(result.get("auto_commit") or "").strip()
        if not status:
            status = str(data.get("latest_status") or "").upper()
            commit = str(data.get("auto_commit") or "").strip()
        for link in data.get("ticket_links") or []:
            if not isinstance(link, dict):
                continue
            repo = str(link.get("repo") or "").strip().casefold()
            try:
                number = int(link.get("number"))
            except (TypeError, ValueError):
                continue
            key = (repo, number)
            if key not in identities:
                continue
            if key not in latest or when >= latest[key][0]:
                latest[key] = (when, status, commit, data.get("updated_at") or when)
    return {
        key: (status, commit, run_end)
        for key, (_when, status, commit, run_end) in latest.items()
    }


def _run_pid_alive(run_dir: Path, data: dict[str, Any]) -> bool:
    turns_dir = run_dir / "turns"
    if turns_dir.is_dir():
        digits = sorted(
            (item.name for item in turns_dir.iterdir() if item.is_dir() and item.name.isdigit()),
            key=int,
        )
        if digits:
            try:
                pid = int((turns_dir / digits[-1] / "pid").read_text(encoding="utf-8").strip())
            except (OSError, ValueError):
                pid = 0
            if pid > 0 and is_pid_alive(pid):
                return True
    host_pid = data.get("host_pid")
    if isinstance(host_pid, int) and not isinstance(host_pid, bool) and host_pid > 0:
        if is_pid_alive(host_pid):
            return True
    return False


def _run_is_running(run_id: str, runs_dir: Path) -> bool:
    run_dir = Path(runs_dir) / run_id
    try:
        data = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict):
        return False
    status = str(data.get("latest_status") or "").upper()
    if status not in ("RUNNING", "WAITING_QUOTA"):
        return False
    return _run_pid_alive(run_dir, data)


def _active_review_seats(item: dict[str, Any]) -> str:
    """Return running, stopped, idle, or empty for the row's active review seats."""
    workers = item.get("active_workers")
    if not isinstance(workers, list) or not workers:
        return ""
    runs_dir = Path(str(item.get("runs_dir") or get_default_runs_dir()))
    running = stopped = found = False
    for worker in workers:
        if not isinstance(worker, dict):
            continue
        run_id = str(worker.get("id") or "").strip()
        if not run_id:
            continue
        found = True
        run_dir = runs_dir / run_id
        try:
            data = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        status = str(data.get("latest_status") or "").upper() if isinstance(data, dict) else ""
        if status in ("STOPPED", "ERROR", "INTERRUPTED"):
            stopped = True
        elif status in ("RUNNING", "WAITING_QUOTA"):
            if _run_is_running(run_dir.name, runs_dir):
                running = True
    if running:
        return "running"
    if stopped:
        return "stopped"
    return "idle" if found else ""


def review_state(item: dict[str, Any]) -> tuple[bool, str]:
    """Return (still-running, waiting reason) from one review round's verdicts."""
    if stage_index(item) != 2:
        return False, ""
    activity = str(item.get("review_active_activity") or "").strip()
    if not activity:
        verdict = str(item.get("review_verdict") or "").upper()
        if verdict in ("FAIL", "BLOCK"):
            return False, "等主管派修复"
        if verdict == "PASS":
            return False, "等完整测试或合并"
        return False, ""
    entries = item.get("review_verdicts")
    if not isinstance(entries, list):
        entries = []
    matching = [
        entry for entry in entries
        if isinstance(entry, dict) and entry.get("activity") == activity
    ]
    verdicts = [str(entry.get("verdict") or "").upper() for entry in matching]
    if any(verdict in ("FAIL", "BLOCK") for verdict in verdicts):
        return False, "等主管派修复"
    total = item.get("review_activity_total")
    try:
        total = int(total)
    except (TypeError, ValueError):
        total = max(
            (int(entry.get("total") or 0) for entry in matching),
            default=0,
        )
    seats = {int(entry.get("seat")) for entry in matching if str(entry.get("seat") or "").isdigit()}
    if (
        total
        and seats >= {seat for seat in range(1, total + 1)}
        and all(verdict == "PASS" for verdict in verdicts)
    ):
        return False, "等完整测试或合并"
    entry_stopped = any(
        str(entry.get("status") or "").upper() in ("STOPPED", "ERROR", "INTERRUPTED")
        for entry in matching
    )
    seat_state = _active_review_seats(item)
    if seat_state == "running":
        return True, "还有审查席没交"
    if seat_state == "stopped" or entry_stopped:
        return False, "有审查席被停，等主管处理"
    return False, "有审查席没交结论，等主管处理"


def running_run_ids() -> set[str]:
    runs_dir = get_default_runs_dir()
    if not runs_dir.is_dir():
        return set()
    ids: set[str] = set()
    for child in runs_dir.iterdir():
        if not child.is_dir() or is_reserved_runs_entry(child.name):
            continue
        if _run_is_running(child.name, runs_dir):
            ids.add(child.name)
    return ids


def run_owner_sessions(
    identities: set[tuple[str, int]],
    runs_dirs: set[Path] | None = None,
) -> dict[tuple[str, int], str]:
    """Fill a missing owner_session from the latest run dispatched for that ticket."""
    dirs = {get_default_runs_dir()} | set(runs_dirs or ())
    if not identities:
        return {}
    latest: dict[tuple[str, int], tuple[str, str]] = {}
    run_files = [
        run_file
        for runs_dir in dirs
        if Path(runs_dir).is_dir()
        for run_file in Path(runs_dir).glob("*/run.json")
    ]
    for run_file in run_files:
        try:
            data = json.loads(run_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        session = str(data.get("parent_session_id") or "").strip()
        if not session:
            continue
        when = str(data.get("updated_at") or data.get("created_at") or "")
        for link in data.get("ticket_links") or []:
            if not isinstance(link, dict):
                continue
            repo = str(link.get("repo") or "").strip().casefold()
            try:
                number = int(link.get("number"))
            except (TypeError, ValueError):
                continue
            key = (repo, number)
            if key not in identities:
                continue
            if key not in latest or when >= latest[key][0]:
                latest[key] = (when, session)
    return {key: value[1] for key, value in latest.items()}


def session_names(home: Path) -> dict[str, str]:
    try:
        config = load_local_config(home)
    except LocalConfigError:
        return {}
    raw = config.get("session_names")
    if not isinstance(raw, dict):
        return {}
    return {
        str(key): str(value).strip()
        for key, value in raw.items()
        if isinstance(value, str) and str(value).strip()
    }


def owner_session_name(item: dict[str, Any], names: dict[str, str]) -> str:
    stored = str(item.get("owner_session_name") or "").strip()
    if stored:
        return stored
    session = str(item.get("owner_session") or "").strip()
    if not session:
        return ""
    return names.get(session, session[:8])


def full_suite_state(item: dict[str, Any]) -> str:
    state = str(item.get("full_suite_state") or "")
    if state == "queued":
        return "queued"
    if state == "running" or item.get("full_suite_running") is True:
        pid = item.get("full_suite_pid")
        if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0:
            if is_pid_alive(pid):
                return "running"
        return ""
    return ""


def running_workers(
    item: dict[str, Any], running_ids: set[str],
    extra_workers: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    if full_suite_state(item) == "running":
        return [{"id": "full-suite", "role": "supervisor"}]
    workers = item.get("active_workers")
    if not isinstance(workers, list):
        workers = []
    full_test = stage_index(item) == STAGE_NAMES.index("完整测试")
    custom_dir = str(item.get("runs_dir") or "").strip()
    result = []
    seen: set[str] = set()
    for worker in list(workers) + list(extra_workers or []):
        if not isinstance(worker, dict):
            continue
        run_id = str(worker.get("id") or "").strip()
        if not run_id:
            continue
        running = run_id in running_ids or (
            bool(custom_dir) and _run_is_running(run_id, Path(custom_dir))
        )
        if not running:
            continue
        role = str(worker.get("role") or "").strip().lower()
        if role != "supervisor" or full_test:
            run_id_text = str(worker.get("id") or "").strip()
            if run_id_text in seen:
                continue
            seen.add(run_id_text)
            result.append(dict(worker))
    return result


def live_status(
    item: dict[str, Any], running_ids: set[str],
    extra_workers: list[dict[str, Any]] | None = None,
) -> str:
    status = str(item.get("status") or "")
    if status == WAITING:
        return WAITING
    suite_state = full_suite_state(item)
    if suite_state == "running":
        return RUNNING
    if suite_state == "queued":
        return STANDBY
    if stage_index(item) == 2:
        if running_workers(item, running_ids, extra_workers):
            return RUNNING
        pending, _reason = review_state(item)
        return RUNNING if pending else STANDBY
    if status == QUEUED:
        return RUNNING if running_workers(item, running_ids, extra_workers) else STANDBY
    if status != RUNNING:
        return status
    return RUNNING if running_workers(item, running_ids, extra_workers) else STANDBY


def waiting_reason(item: dict[str, Any], live_status: str) -> str:
    suite_state = full_suite_state(item)
    if suite_state == "queued":
        return "排队等完整测试"
    if str(item.get("status") or "") == QUEUED and live_status != RUNNING:
        return "排队中"
    decided = str(item.get("decided_next_text") or "").strip()
    if decided:
        return decided
    stage = stage_index(item)
    blocker = str(item.get("blocker") or item.get("waiting") or "").strip()
    if live_status == WAITING:
        return blocker or WAITING
    if blocker:
        return blocker
    if stage == 1:
        return "等主管派审查"
    if stage == 2:
        pending, reason = review_state(item)
        return "还有审查席没交" if pending else (reason or "等完整测试或合并")
    if stage == 3:
        return "在跑完整测试" if live_status == RUNNING else "等完整测试或合并"
    if stage == 4:
        return "等主管开 PR"
    if stage == 5:
        return "等主管合并"
    return "等主管派下一步"
