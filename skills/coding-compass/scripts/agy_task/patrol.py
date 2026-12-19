"""Background patrol: open slots, roadmap differences and board gaps."""

from __future__ import annotations

import json
import os
import re
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
import sys

import compass_unread
import git_remotes

from .agent_config import get_max_parallel_tickets
from .board_bridge import board_context, is_bridge_enabled, read_rows
from .compass_config import (
    is_issue_workflow_enabled,
    is_milestone_required,
    is_parallel_patrol_enabled,
    load_issue_workflow_settings,
)
from .roadmap_audit import (
    audit_rows,
    fetch_other_statuses,
    load_roadmap_path,
    parse_roadmap,
)
from .ticket_query import (
    _is_blocked,
    _is_closed,
    _labels,
    eligible_issues,
    fetch_repo_issues,
    sort_issues,
)
from .run_folders import get_default_runs_dir
from run_history.tickets import is_gh_available

PATROL_TIMEOUT_SEC = 12.0
STALE_IN_PROGRESS_HOURS = 4.0
IMPLEMENTATION_ROLES = frozenset({"worker", "worker_hard", "worker_high_risk", "batch"})
IMPLEMENTATION_GROUPS = frozenset({"worker", "batch"})
GITHUB_REF = re.compile(
    r"^https?://(?:www\.)?github\.com/([^/]+)/([^/]+)/(issues|pull)/(\d+)(?:[/?#].*)?$",
    re.IGNORECASE,
)
SHORT_REF = re.compile(r"^([^#\s]*#)(\d+)$")


def resolve_session_id(explicit: str | None) -> str | None:
    if explicit and str(explicit).strip():
        return str(explicit).strip()
    for name in ("CLAUDE_SESSION_ID", "CLAUDE_CODE_SESSION_ID"):
        value = os.environ.get(name, "").strip()
        if value:
            return value
    return None


def _atomic_write(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _tickets(data: dict) -> set[tuple[str, int]]:
    keys: set[tuple[str, int]] = set()
    for entry in data.get("ticket_links") or []:
        if not isinstance(entry, dict):
            continue
        repo = str(entry.get("repo") or "").strip().lower()
        number = entry.get("number")
        if repo and isinstance(number, int) and not isinstance(number, bool):
            keys.add((repo, number))
    return keys


def _active_run_data(runs_dir: Path) -> tuple[list[dict], set[str]]:
    active, _unread = compass_unread.scan_runs(runs_dir, "", 0.0, time.time())
    result = []
    for run_id in sorted(active):
        data = _read_json(runs_dir / run_id / "run.json")
        if data:
            result.append(data)
    return result, set(active)


def _is_implementation(data: dict) -> bool:
    role = str(data.get("task_role") or "").strip().lower()
    group = str(data.get("group") or "").strip().lower()
    if role:
        return role in IMPLEMENTATION_ROLES
    return group in IMPLEMENTATION_GROUPS


def _collect_active(active_runs: list[dict], session_id: str) -> tuple[set[tuple[str, int]], set[tuple[str, int]]]:
    """Return (all running tickets, this session's implementation tickets)."""
    all_tickets: set[tuple[str, int]] = set()
    implementations: set[tuple[str, int]] = set()
    for data in active_runs:
        tickets = _tickets(data)
        all_tickets.update(tickets)
        if data.get("parent_session_id") != session_id:
            continue
        if not _is_implementation(data):
            continue
        implementations.update(tickets)
    return all_tickets, implementations


def _claimable(issues: list[dict], settings: dict, excluded: set[tuple[str, int]],
               slots: int, repo: str) -> list[dict]:
    if slots <= 0:
        return []
    candidates = sort_issues(eligible_issues(issues, settings), settings)
    result = []
    for issue in candidates:
        key = (repo.lower(), issue.get("number"))
        if key in excluded:
            continue
        result.append({
            "repo": repo,
            "number": issue.get("number"),
            "title": issue.get("title") or "",
        })
        if len(result) >= slots:
            break
    return result


def _parse_stamp(value: object) -> float | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        stamp = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp.timestamp()


def _run_end_time(folder: Path, data: dict) -> float | None:
    turn = compass_unread.current_turn(folder, data)
    result_path = compass_unread.latest_result_path(folder, turn)
    if result_path is not None:
        ended = _parse_stamp(_read_json(result_path).get("ended_at"))
        if ended is not None:
            return ended
    for value in (data.get("ended_at"), data.get("updated_at")):
        ended = _parse_stamp(value)
        if ended is not None:
            return ended
    for path in (result_path, folder / "run.json"):
        if path is None:
            continue
        try:
            return path.stat().st_mtime
        except OSError:
            continue
    return None


def _latest_ended_by_ticket(runs_dir: Path,
                            active_ids: set[str]) -> dict[tuple[str, int], float]:
    latest: dict[tuple[str, int], float] = {}
    try:
        entries = sorted(runs_dir.iterdir(), key=lambda path: path.name)
    except OSError:
        return latest
    for folder in entries:
        if not folder.is_dir() or folder.name.startswith("_"):
            continue
        data = _read_json(folder / "run.json")
        if not data:
            continue
        run_id = str(data.get("run_id") or folder.name)
        if run_id in active_ids:
            continue
        ended = _run_end_time(folder, data)
        if ended is None:
            continue
        for key in _tickets(data):
            if key not in latest or ended > latest[key]:
                latest[key] = ended
    return latest


def _stale_in_progress(issues: list[dict], settings: dict, running: set[tuple[str, int]],
                       latest_ended: dict[tuple[str, int], float], repo: str,
                       now: float, hours: float) -> list[dict]:
    label = settings["state_labels"]["in_progress"]
    result = []
    for issue in issues:
        if not isinstance(issue, dict) or _is_closed(issue):
            continue
        number = issue.get("number")
        if not isinstance(number, int) or isinstance(number, bool):
            continue
        if label not in _labels(issue):
            continue
        key = (repo.lower(), number)
        if key in running:
            continue
        reference = latest_ended.get(key)
        if reference is None:
            reference = _parse_stamp(issue.get("updated_at"))
        if reference is None or (now - reference) <= hours * 3600.0:
            continue
        result.append({
            "repo": repo,
            "number": number,
            "title": issue.get("title") or "",
        })
    return result


def _unblocked(issues: list[dict], running: set[tuple[str, int]], repo: str) -> list[dict]:
    by_number = {
        issue["number"]: issue
        for issue in issues
        if isinstance(issue, dict)
        and isinstance(issue.get("number"), int)
        and not isinstance(issue.get("number"), bool)
    }
    result = []
    for issue in issues:
        if not isinstance(issue, dict) or _is_closed(issue):
            continue
        number = issue.get("number")
        if not isinstance(number, int) or isinstance(number, bool):
            continue
        if (repo.lower(), number) in running:
            continue
        blockers = issue.get("blocked_by") or []
        if not blockers:
            continue
        if _is_blocked(issue, by_number):
            continue
        result.append({
            "repo": repo,
            "number": number,
            "title": issue.get("title") or "",
        })
    return result


def _http_ref(value: object) -> tuple[str, int] | None:
    if not isinstance(value, str):
        return None
    match = GITHUB_REF.match(value.strip())
    if not match:
        return None
    return f"{match.group(1)}/{match.group(2)}", int(match.group(4))


def _row_refs(payload: dict, default_repo: str,
              repositories: dict[str, str]) -> list[tuple[str, int]]:
    refs: list[tuple[str, int]] = []
    for field in ("url", "issue", "ticket"):
        ref = _http_ref(payload.get(field))
        if ref and ref not in refs:
            refs.append(ref)
    text = payload.get("ticket")
    if text is None or str(text).strip() == "":
        text = payload.get("issue")
    text = "" if text is None else str(text).strip()
    if text and not text.lower().startswith(("http://", "https://")):
        match = SHORT_REF.match(text)
        if match:
            prefix, number = match.group(1), int(match.group(2))
            direct = prefix[:-1]
            if "/" in direct:
                target = direct
            elif prefix == "#":
                target = repositories.get("#", default_repo)
            else:
                target = repositories.get(prefix, "")
        elif text.isdigit():
            target, number = repositories.get("#", default_repo), int(text)
        else:
            target, number = "", 0
        ref = (target, number) if target else None
        if ref:
            refs.append(ref)
    return refs


def _board_gaps(cwd: Path, repo: str, tickets: set[tuple[str, int]]) -> tuple[str, list[dict]]:
    root, repositories, error = board_context()
    if error is not None:
        return "failed", []
    try:
        enabled = is_bridge_enabled(cwd, repo)
    except Exception:
        return "failed", []
    if root is None or not enabled:
        return "n/a", []
    status, rows = read_rows()
    if status != "ok":
        return "failed", []
    present = set()
    for row in rows:
        present.update(
            (ref_repo.lower(), ref_number)
            for ref_repo, ref_number in _row_refs(row, repo, repositories)
        )
    missing = [
        {"repo": repo_name, "number": number}
        for repo_name, number in sorted(tickets)
        if (repo_name.lower(), number) not in present
    ]
    return "ok", missing


def _roadmap_gaps(cwd: Path, repo: str, issues: list[dict], deadline: float,
                  query_ok: bool) -> tuple[str, list[dict]]:
    if not query_ok:
        return "failed", []
    try:
        roadmap = load_roadmap_path(cwd)
        if not roadmap.is_file():
            return "n/a", []
        require_milestone = is_milestone_required(cwd)
        refs = parse_roadmap(roadmap.read_text(encoding="utf-8"), repo)
        available, cmd_prefix = is_gh_available()
        if not available:
            return "failed", []
        issue_numbers = {
            (repo.lower(), issue["number"])
            for issue in issues
            if isinstance(issue.get("number"), int)
        }
        missing = [key for key in refs if key not in issue_numbers]
        statuses = fetch_other_statuses(cmd_prefix, missing, deadline=deadline)
        rows = audit_rows(
            repo, issues, refs, statuses, require_milestone, True,
            datetime.now(timezone.utc),
        )
    except (OSError, UnicodeError, ValueError, RuntimeError):
        return "failed", []
    differences = []
    for row in rows:
        for tag in row["tags"]:
            differences.append({
                "category": tag,
                "repo": row["repo"],
                "number": row["number"],
            })
    return "ok", differences


def _append_log(path: Path, statuses: dict, gaps: dict) -> None:
    signature = {
        "statuses": statuses,
        "claimable": len(gaps["claimable_tickets"]),
        "roadmap": len(gaps["roadmap_differences"]),
        "board": len(gaps["board_missing_tickets"]),
        "stale_in_progress": len(gaps["stale_in_progress_tickets"]),
        "unblocked": len(gaps["unblocked_tickets"]),
    }
    previous = None
    try:
        lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
        if lines:
            previous = json.loads(lines[-1]).get("statuses")
    except (OSError, ValueError):
        previous = None
    if previous == statuses:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    record = {"ts": datetime.now(timezone.utc).isoformat(), **signature}
    with open(path, "a", encoding="utf-8") as stream:
        stream.write(json.dumps(record, ensure_ascii=False) + "\n")


def run_patrol(cwd: Path, session_id: str | None = None) -> int:
    sid = resolve_session_id(session_id)
    if sid is None:
        print("patrol skipped: no session id")
        return 0
    cwd = Path(cwd).expanduser()
    repo = git_remotes.resolve_git_github_repo(cwd)
    if repo is None:
        print("patrol skipped: not a GitHub project")
        return 0
    try:
        if not is_parallel_patrol_enabled(cwd):
            print("patrol skipped: parallel_patrol is false")
            return 0
        if not is_issue_workflow_enabled(cwd):
            print("patrol skipped: issue workflow is off")
            return 0
    except ValueError as exc:
        print(f"patrol skipped: {exc}")
        return 0

    deadline = time.monotonic() + PATROL_TIMEOUT_SEC
    runs_dir = get_default_runs_dir()
    active_runs, active_ids = _active_run_data(runs_dir)
    all_tickets, implementations = _collect_active(active_runs, sid)
    latest_ended = _latest_ended_by_ticket(runs_dir, active_ids)

    claimable_status = "ok"
    issues: list[dict] = []
    settings: dict = {}
    try:
        settings = load_issue_workflow_settings(cwd)
        issues = fetch_repo_issues(repo, deadline=deadline)
    except (OSError, ValueError, RuntimeError):
        claimable_status = "failed"

    max_parallel = get_max_parallel_tickets()
    slots = max(0, max_parallel - len(implementations))
    if claimable_status == "ok":
        claimable = _claimable(issues, settings, all_tickets, slots, repo)
        stale_in_progress = _stale_in_progress(
            issues, settings, all_tickets, latest_ended, repo, time.time(),
            STALE_IN_PROGRESS_HOURS,
        )
        unblocked = _unblocked(issues, all_tickets, repo)
    else:
        claimable = []
        stale_in_progress = []
        unblocked = []

    roadmap_status, roadmap_differences = _roadmap_gaps(
        cwd, repo, issues, deadline, claimable_status == "ok"
    )
    board_status, board_missing = _board_gaps(cwd, repo, implementations)

    result = {
        "generated_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "repo": repo,
        "session_id": sid,
        "max_parallel_tickets": max_parallel,
        "active_implementations": len(implementations),
        "claimable_tickets": claimable,
        "roadmap_differences": roadmap_differences,
        "board_missing_tickets": board_missing,
        "stale_in_progress_tickets": stale_in_progress,
        "unblocked_tickets": unblocked,
        "statuses": {
            "claimable": claimable_status,
            "roadmap": roadmap_status,
            "board": board_status,
            "stale_in_progress": claimable_status,
            "unblocked": claimable_status,
        },
    }
    target = Path(runs_dir).expanduser() / "_plans" / sid / "patrol.json"
    try:
        _atomic_write(target, result)
        _append_log(target.with_name("patrol.log"), result["statuses"], result)
    except OSError as exc:
        sys.stderr.write(f"Error: cannot write patrol result: {exc}\n")
        return 2
    def _measured(category: str, items: list) -> str:
        status = result["statuses"][category]
        return str(len(items)) if status == "ok" else status

    print(
        "patrol: {repo} active={active} slots={slots} claimable={claimable} "
        "roadmap={roadmap} board={board} stale_in_progress={stale} unblocked={unblocked}".format(
            repo=repo,
            active=result["active_implementations"],
            slots=slots,
            claimable=_measured("claimable", claimable),
            roadmap=_measured("roadmap", roadmap_differences),
            board=_measured("board", board_missing),
            stale=_measured("stale_in_progress", stale_in_progress),
            unblocked=_measured("unblocked", unblocked),
        )
    )
    return 0
