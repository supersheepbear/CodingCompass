"""Best-effort progress-board updates; never changes the caller's exit code."""

from __future__ import annotations
import contextlib
import hashlib
import importlib
import io
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

_SCRIPTS_DIR = Path(__file__).resolve().parent.parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))
import board_storage

board_context = board_storage.board_context
import git_remotes
from agy_task.compass_config import is_issue_workflow_enabled, load_compass_config_value
from agy_task.run_folders import get_default_runs_dir
from agy_task.tickets import parse_ticket


def _warn(message: str) -> None:
    sys.stderr.write(f"Warning: {message}\n")

_title_sync_done: set[str] = set()
title_sync_launches: list[str] = []


def _run_board(
    arguments: list[str], runs_dir: Path | None = None
) -> tuple[int, str]:
    output, error = io.StringIO(), io.StringIO()
    old = os.environ.get("AGY_TASK_RUNS_DIR")
    if runs_dir is not None:
        os.environ["AGY_TASK_RUNS_DIR"] = str(runs_dir)
    try:
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(error):
            code = importlib.import_module("board").main(arguments)
    except Exception as exc:
        return 1, str(exc)
    finally:
        if runs_dir is not None:
            if old is None:
                os.environ.pop("AGY_TASK_RUNS_DIR", None)
            else:
                os.environ["AGY_TASK_RUNS_DIR"] = old
    detail = (error.getvalue() or output.getvalue()).strip()
    return (0 if code == 0 else (code or 1)), detail


def refresh_run_board(run_json_path: Path) -> bool:
    """Rebuild the board after a run starts or reaches a terminal state."""
    try:
        data = json.loads(Path(run_json_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict) or not data.get("ticket_links"):
        return False
    runs_dir = Path(run_json_path).resolve().parent.parent
    code, detail = _run_board(["build"], runs_dir=runs_dir)
    if code != 0:
        _warn(f"重建进度板失败：{detail or f'退出码 {code}'}")
        return False
    return True


def mark_full_suite(
    tickets: Any, state: str | bool, *, cwd: Path | None = None,
    repo: str | None = None, runs_dir: Path | None = None,
    pid: int | None = None,
) -> bool:
    """Show queued or running host full-suite state for a ticket."""
    if state is True:
        state = "running"
    elif state is False:
        state = ""
    state = str(state)
    if state not in ("", "queued", "running"):
        raise ValueError("full-suite state must be queued or running")
    if state == "running":
        if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
            raise ValueError("running full-suite state requires a live pid")
        fields: dict[str, Any] = {
            "full_suite_state": "running",
            "full_suite_running": True,
            "full_suite_pid": pid,
            "stage": "完整测试",
            "stage_key": "完整测试",
        }
    else:
        fields = {
            "full_suite_state": state,
            "full_suite_running": False,
            "full_suite_pid": 0,
        }
    return update_row(tickets, fields, cwd=cwd, repo=repo, runs_dir=runs_dir)


def parent_session_id(run_id: str) -> str:
    """Read the supervisor session recorded for a run, falling back to this process."""
    try:
        data = json.loads(
            (get_default_runs_dir() / str(run_id) / "run.json").read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        data = {}
    session = str(data.get("parent_session_id") or "").strip() if isinstance(data, dict) else ""
    return session or str(os.environ.get("CLAUDE_CODE_SESSION_ID") or "").strip()


def owner_session_fields(session_id: Any) -> dict[str, str]:
    """Board fields for the supervisor that dispatched this ticket."""
    session = str(session_id or "").strip()
    if not session:
        return {}
    return {
        "owner_session": session,
        "owner_session_name": str(os.environ.get("COMPASS_SESSION_NAME") or "").strip(),
    }


def _context() -> tuple[Path, dict[str, str]] | None:
    root, repositories, error = board_storage.board_context()
    if error is not None:
        _warn(error)
        return None
    if root is None:
        return None
    return root, repositories


def is_bridge_enabled(cwd: Path | None = None, repo: str | None = None, *, allow_mapped: bool = False) -> bool:
    """Whether this project's board automation should run at all."""
    context = _context()
    if context is None:
        return False
    if cwd is not None:
        try:
            raw, _source, _err = load_compass_config_value(cwd, "issue_workflow_enabled")
        except Exception:
            raw = None
        if raw is False:
            return False
        try:
            if is_issue_workflow_enabled(cwd):
                return True
        except Exception:
            pass
    if not allow_mapped:
        return False
    target = repo
    if target is None and cwd is not None:
        try:
            target = git_remotes.resolve_git_github_repo(cwd)
        except Exception:
            target = None
    folded = (target or "").casefold()
    return any(value.casefold() == folded for value in context[1].values())


def _pairs(tickets: Any, repo: str | None = None) -> list[tuple[str, int]]:
    if tickets is None:
        return []
    if isinstance(tickets, (str, dict, tuple)):
        tickets = [tickets]
    result: list[tuple[str, int]] = []
    for item in tickets:
        pair = None
        if isinstance(item, dict):
            number = item.get("number")
            item_repo = str(item.get("repo") or "").strip()
            if item_repo and isinstance(number, int) and number > 0:
                pair = (item_repo, number)
        elif isinstance(item, tuple) and len(item) == 2:
            number = item[1]
            if str(item[0] or "").strip() and isinstance(number, int) and number > 0:
                pair = (str(item[0]).strip(), number)
        elif isinstance(item, str):
            text = item.strip()
            if text.isdigit() and repo:
                pair = (repo, int(text))
            else:
                parsed = parse_ticket(text)
                if parsed:
                    pair = (parsed["repo"], parsed["number"])
        if pair and pair not in result:
            result.append(pair)
    return result


def _row_id(number: int) -> str:
    return f"t{number}"


_GITHUB_ROW_RE = re.compile(
    r"^https?://(?:www\.)?github\.com/([^/]+)/([^/]+)/issues/(\d+)(?:[/?#].*)?$", re.I
)
_TICKET_ROW_RE = re.compile(r"^([^#\s]*#)(\d+)$")


def _row_identity(
    row: dict[str, Any], repositories: dict[str, str]
) -> tuple[str, int] | None:
    ticket = str(row.get("ticket") or row.get("issue") or "").strip()
    if ticket and not ticket.lower().startswith(("http://", "https://")):
        match = _TICKET_ROW_RE.match(ticket)
        if match:
            repo = repositories.get(match.group(1))
            if repo:
                return repo.casefold(), int(match.group(2))
        if ticket.isdigit() and repositories.get("#"):
            return repositories["#"].casefold(), int(ticket)
    for field in ("url", "issue", "ticket"):
        value = str(row.get(field) or "").strip()
        match = _GITHUB_ROW_RE.match(value)
        if match:
            return f"{match.group(1)}/{match.group(2)}".casefold(), int(match.group(3))
    return None


def _existing_row_id(
    root: Path, repositories: dict[str, str], repo: str, number: int
) -> str | None:
    target = (repo.casefold(), number)
    rows_dir = root / "data" / "rows"
    if not rows_dir.is_dir():
        return None
    for path in sorted(rows_dir.glob("*.json")):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(payload, dict) and _row_identity(payload, repositories) == target:
            return path.stem
    return None


def _row_id_for(
    root: Path, repositories: dict[str, str], repo: str, number: int
) -> str:
    existing = _existing_row_id(root, repositories, repo, number)
    if existing:
        return existing
    preferred = _row_id(number)
    if not (root / "data" / "rows" / f"{preferred}.json").exists():
        return preferred
    owner, name = repo.split("/", 1) if "/" in repo else (repo, repo)
    suffix = f"t{number}@{owner}@{name}"
    candidate = suffix
    index = 2
    while (root / "data" / "rows" / f"{candidate}.json").exists():
        candidate = f"{suffix}-{index}"
        index += 1
    return candidate


def row_name(tickets: Any, repo: str | None = None) -> str | None:
    """Return the actual row file name for the first ticket identity."""
    pairs = _pairs(tickets, repo)
    context = _context()
    if not pairs or context is None:
        return None
    return _row_id_for(context[0], context[1], pairs[0][0], pairs[0][1])


def worker_role(group: Any, task_role: Any) -> str:
    role = str(task_role or "").strip().lower()
    if role in {"reviewer", "pre_reviewer", "architecture_reviewer", "pr_writer", "card_writer"}:
        return role
    return "reviewer" if str(group or "").strip().lower() == "review" else "worker"


def active_workers(
    row: dict[str, Any] | None, run_id: str, role: str, model: str, *, start: bool
) -> list[dict[str, str]]:
    items = [
        dict(item)
        for item in (row or {}).get("active_workers") or []
        if isinstance(item, dict) and item.get("id") != run_id
    ]
    if start:
        entry = {"id": run_id, "role": role}
        if model:
            entry["model"] = model
        items.append(entry)
    return items


def read_only_run(group: Any, task_role: Any) -> bool:
    """Read-only runs never create a board row."""
    readonly = {"review", "investigation", "roundtable", "docs", "smoke", "pr_writer"}
    return str(group or "").strip().lower() in readonly or str(task_role or "").strip().lower() in readonly


_ROW_UPDATING_ROLES = frozenset({"reviewer", "pre_reviewer", "architecture_reviewer", "pr_writer"})


def updates_existing_run(group: Any, task_role: Any) -> bool:
    """Only review and pr_writer runs may update an already existing row."""
    return read_only_run(group, task_role) and worker_role(group, task_role) in _ROW_UPDATING_ROLES


_IMPLEMENTATION_GROUPS = frozenset({"worker", "worker_hard", "batch"})
_NON_STAGE_ROLES = frozenset({
    "pre_reviewer", "architecture_reviewer", "card_writer", "pr_writer",
    "investigation", "roundtable", "docs", "smoke",
})
_NON_STAGE_GROUPS = frozenset({"investigation", "roundtable", "docs", "smoke"})


def stage_changing_run(group: Any, task_role: Any, review_sequence: Any = None) -> bool:
    """Only implementation writers and formal reviewers change a card's stage."""
    text_group = str(group or "").strip().lower()
    role = str(task_role or "").strip().lower()
    if role in _NON_STAGE_ROLES or text_group in _NON_STAGE_GROUPS:
        return False
    if text_group == "review":
        return role in ("", "reviewer") and bool(review_sequence)
    if text_group in _IMPLEMENTATION_GROUPS or role in _IMPLEMENTATION_GROUPS:
        return True
    return not text_group and role in ("", "worker")


def update_resume(
    run_data: dict[str, Any], cwd: Path, model_name: str, turn_num: int,
    runs_dir: Path | None = None,
) -> bool:
    tickets = run_data.get("ticket_links") or []
    if not tickets:
        return False
    role = worker_role(run_data.get("group"), run_data.get("task_role"))
    readonly = read_only_run(run_data.get("group"), run_data.get("task_role"))
    row = read_row(tickets)
    if readonly and (row is None or not updates_existing_run(run_data.get("group"), run_data.get("task_role"))):
        return False
    run_id = str(run_data.get("run_id") or "")
    fields: dict[str, Any] = {
        "active_workers": active_workers(row, run_id, role, model_name, start=True)
    }
    if str((row or {}).get("result") or "").upper() in ("ERROR", "TIMEOUT"):
        fields["result"] = ""
    fields.update(owner_session_fields(run_data.get("parent_session_id")))
    activity = str(run_data.get("review_activity_id") or "").strip()
    if activity:
        fields["review_active_activity"] = activity
        sequence = run_data.get("review_sequence")
        if isinstance(sequence, dict):
            try:
                fields["review_activity_total"] = int(sequence.get("m"))
            except (TypeError, ValueError):
                pass
    if stage_changing_run(
        run_data.get("group"), run_data.get("task_role"), run_data.get("review_sequence")
    ):
        if role == "reviewer":
            fields.update({"stage": "审查", "stage_key": "审查"})
        else:
            fields.update({"stage": f"写代码第{turn_num}轮", "stage_key": "写代码",
                           "round": turn_num})
    if model_name and role != "pr_writer":
        fields["model"] = model_name
    return update_row(tickets, fields, cwd=cwd, runs_dir=runs_dir)


def read_rows() -> tuple[str, list[dict[str, Any]]]:
    return board_storage.read_rows(warn=_warn)


def read_row(tickets: Any, repo: str | None = None) -> dict[str, Any] | None:
    pairs = _pairs(tickets, repo)
    context = _context()
    if not pairs or context is None:
        return None
    row_id = _existing_row_id(context[0], context[1], pairs[0][0], pairs[0][1])
    if row_id is None:
        return None
    path = context[0] / "data" / "rows" / f"{row_id}.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        _warn(f"读进度板行 {path.name} 失败：{exc}")
        return None
    return payload if isinstance(payload, dict) else None


def update_row(
    tickets: Any, fields: dict[str, Any], *, cwd: Path | None = None,
    repo: str | None = None, runs_dir: Path | None = None,
) -> bool:
    """Merge fields into the first ticket's row; every failure only warns."""
    try:
        pairs = _pairs(tickets, repo)
        context = _context()
        if not pairs or context is None or not is_bridge_enabled(cwd, pairs[0][0]):
            return False
        pair_repo, number = pairs[0]
        row_id = _row_id_for(context[0], context[1], pair_repo, number)
        payload = dict(fields)
        if runs_dir is not None:
            payload.setdefault("runs_dir", str(Path(runs_dir).expanduser().resolve()))
        payload.setdefault("ticket", f"https://github.com/{pair_repo}/issues/{number}")
        code, detail = _run_board(
            ["set", row_id, json.dumps(payload, ensure_ascii=False)],
            runs_dir=runs_dir,
        )
        if code != 0:
            _warn(f"更新进度板 {row_id} 失败：{detail or f'退出码 {code}'}")
            return False
        row = read_row([(pair_repo, number)])
        digest = hashlib.sha1(row_id.encode()).hexdigest()[:8]
        marker = context[0] / "data" / f".title-sync.{digest}.pending"
        recent = marker.exists() and time.time() - marker.stat().st_mtime < 60
        if (row and not row.get("title") and (row.get("url") or row.get("ticket"))
                and row_id not in _title_sync_done and not recent):
            _title_sync_done.add(row_id)
            with contextlib.suppress(OSError):
                marker.touch()
            runs = str(Path(runs_dir).expanduser().resolve()) if runs_dir else str(get_default_runs_dir())
            if os.environ.get("CODING_COMPASS_TEST"):
                title_sync_launches.append(row_id)
            else:
                with contextlib.suppress(Exception):
                    subprocess.Popen([sys.executable, str(_SCRIPTS_DIR / "board.py"), "sync"],
                                     env={**os.environ, "AGY_TASK_RUNS_DIR": runs},
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                     start_new_session=True)
        return True
    except Exception as exc:
        _warn(f"更新进度板失败：{exc}")
        return False


def update_activity(
    tickets: Any,
    *, run_id: str, role: str, model: str, start: bool,
    stage: str | None = None, stage_key: str | None = None,
    cwd: Path | None = None, repo: str | None = None,
    runs_dir: Path | None = None,
) -> bool:
    """Record or clear one worker activity; only existing rows are touched."""
    row = read_row(tickets, repo)
    if start and row is None:
        return False
    if not start and row is None:
        return False
    fields: dict[str, Any] = {
        "active_workers": active_workers(row, run_id, role, model, start=start)
    }
    if start and stage:
        fields["stage"] = stage
    if start and stage_key:
        fields["stage_key"] = stage_key
    if start and model:
        fields["model"] = model
    return update_row(tickets, fields, cwd=cwd, repo=repo, runs_dir=runs_dir)


def remove_row(
    tickets: Any, *, cwd: Path | None = None, repo: str | None = None,
    runs_dir: Path | None = None,
) -> bool:
    try:
        pairs = _pairs(tickets, repo)
        context = _context()
        if not pairs or context is None or not is_bridge_enabled(cwd, pairs[0][0]):
            return False
        row_id = _existing_row_id(context[0], context[1], pairs[0][0], pairs[0][1])
        if row_id is None:
            return False
        code, detail = _run_board(["remove", row_id], runs_dir=runs_dir)
        if code != 0:
            _warn(f"删除进度板 {row_id} 失败：{detail or f'退出码 {code}'}")
            return False
        return True
    except Exception as exc:
        _warn(f"删除进度板行失败：{exc}")
        return False
