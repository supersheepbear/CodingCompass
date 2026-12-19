"""Format this session's plan, notifications, live tasks, and board state for recovery."""

from pathlib import Path
import json
import os
import re
import time

try:
    import compass_local
except ImportError:
    compass_local = None
try:
    import board_storage
    import retro_state
    import roadmap_state
except ImportError:
    board_storage = retro_state = roadmap_state = None
try:
    import compass_unread
except ImportError:
    compass_unread = None
NOTIFICATIONS_FILE = "notifications.tsv"
TICKET_RE = re.compile(
    r"(?P<link>https?://(?:www\.)?github\.com/(?P<link_owner>[A-Za-z0-9_.-]+)/"
    r"(?P<link_repo>[A-Za-z0-9_.-]+)/issues/(?P<link_number>\d+))"
    r"|(?P<repo>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#(?P<repo_number>\d+)"
    r"|(?P<prefix>[A-Za-z0-9_.-]+#)(?P<prefix_number>\d+)"
    r"|(?<![A-Za-z0-9_.-])#(?P<bare_number>\d+)"
)
ROLE_NAMES = {
    "reviewer", "pre_reviewer", "architecture_reviewer", "pr_writer", "card_writer",
}


def _read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return None


PLAN_DECISIONS_TAIL_LINES = 5
_DECISION_HEADING_RE = re.compile(r"^\s{0,3}#{2,6}\s+.*(?:Decisions|决定)", re.IGNORECASE)
_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s+")


def _decisions_lines(text: str) -> list[str]:
    lines = text.splitlines()
    heading_start = None
    for index, line in enumerate(lines):
        if _DECISION_HEADING_RE.match(line):
            heading_start = index
    if heading_start is None:
        return []
    decisions = []
    for line in lines[heading_start + 1:]:
        if _HEADING_RE.match(line):
            break
        if line.strip():
            decisions.append(line.strip())
    return decisions


def _plan_file_lines(name: str, path: Path) -> list[str]:
    try:
        path.stat()
    except FileNotFoundError:
        return [f"{name}: 先创建 {path.as_posix()}"]
    except OSError:
        return [f"{name}: 读不了，核对这个文件 {path.as_posix()}"]
    text = _read_text(path)
    if text is None:
        return [f"{name}: 读不了，核对这个文件 {path.as_posix()}"]
    if name == "plan.md":
        decisions = _decisions_lines(text)
        header = f"## {name} ({path.as_posix()})"
        if not decisions:
            return [header, text]
        tail = decisions[-PLAN_DECISIONS_TAIL_LINES:]
        return [
            header,
            f"（只注入 Decisions 最后 {PLAN_DECISIONS_TAIL_LINES} 行非空行；完整计划见这个文件）",
            *tail,
        ]
    return [f"## {name} ({path.as_posix()})", text]


def _notification_lines(plan_dir: Path) -> list[str]:
    path = plan_dir / NOTIFICATIONS_FILE
    try:
        if not path.exists():
            return []
        text = _read_text(path)
    except OSError as exc:
        return [f"计划目录读取失败：{exc}"]
    if text is None:
        return [f"待发通知：读不了，核对这个文件 {path.as_posix()}"]
    lines = []
    for raw in text.splitlines():
        if not raw.strip():
            continue
        parts = raw.split("\t", 2)
        if len(parts) != 3:
            continue
        target, when, content = parts
        lines.append(f"- 发给 {target or '未填'} | 时间 {when or '未填'} | {content}")
    if not lines:
        return []
    return [f"## 待发通知 ({path.as_posix()})"] + lines


def _ticket_refs(
    text: str,
    default_repo: str = "",
    repositories: dict | None = None,
) -> set[tuple[str | None, int]]:
    refs: set[tuple[str | None, int]] = set()
    prefixes = repositories if isinstance(repositories, dict) else {}
    for match in TICKET_RE.finditer(text):
        if match.group("link"):
            repo = f"{match.group('link_owner')}/{match.group('link_repo')}"
            refs.add((repo.casefold(), int(match.group("link_number"))))
        elif match.group("repo"):
            refs.add((match.group("repo").casefold(), int(match.group("repo_number"))))
        elif match.group("prefix"):
            prefix = match.group("prefix")
            repo = prefixes.get(prefix) if prefix != "#" else None
            if isinstance(repo, str) and repo.strip():
                refs.add((repo.strip().casefold(), int(match.group("prefix_number"))))
        else:
            repo = default_repo.strip().casefold()
            refs.add((repo or None, int(match.group("bare_number"))))
    return refs


def _current_repo(cwd: str | Path | None) -> str | None:
    if not cwd or retro_state is None:
        return None
    try:
        repo = retro_state.repo_from_cwd(cwd)
    except Exception:
        return None
    return str(repo).casefold() if repo else None


def _row_refs(row: dict, repositories: dict | None = None) -> set[tuple[str | None, int]]:
    project = str(row.get("project") or row.get("repo") or "").strip()
    refs = _ticket_refs(str(row.get("ticket") or row.get("issue") or ""), project, repositories)
    refs |= _ticket_refs(str(row.get("issue_label") or ""), project, repositories)
    try:
        number = int(row.get("issue_number"))
    except (TypeError, ValueError):
        number = 0
    if number:
        refs.add((project.casefold() if project else None, number))
    return refs


def _row_matches(
    row: dict,
    session_id: str,
    wanted: set[tuple[str | None, int]],
    current_repo: str | None,
    repositories: dict | None = None,
) -> bool:
    if str(row.get("owner_session") or "") == session_id:
        return True
    for row_repo, row_number in _row_refs(row, repositories):
        for want_repo, want_number in wanted:
            if row_number != want_number:
                continue
            if want_repo is None:
                if current_repo is not None and row_repo == current_repo:
                    return True
            elif row_repo == want_repo:
                return True
    return False


def _board_lines(
    home: Path | None, session_id: str, open_loops: str, cwd: str | Path | None
) -> list[str]:
    if board_storage is None:
        return ["进度板：模块缺失，无法读取"]
    root, repositories, error = board_storage.board_context(home)
    if error:
        return [f"进度板：{error}"]
    if root is None:
        return ["进度板：未配置"]
    path = root / "data" / "board.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return [f"进度板：读不到程序状态 {path.as_posix()}（先运行 board.py build）"]
    rows = data.get("rows") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        return [f"进度板：读不到程序状态 {path.as_posix()}（先运行 board.py build）"]
    wanted = _ticket_refs(open_loops, repositories=repositories)
    current_repo = _current_repo(cwd)
    matched = [
        row for row in rows
        if isinstance(row, dict)
        and _row_matches(row, session_id, wanted, current_repo, repositories)
    ]
    if not matched:
        return ["进度板：没有匹配行（按会话编号和短表工单都没找到）"]
    lines = ["## 进度板程序状态", "程序状态优先于摘要和短表。"]
    for row in matched:
        ticket = row.get("ticket") or row.get("issue") or row.get("issue_label") or row.get("row_id") or "未填"
        status = row.get("live_status") or row.get("status") or "未填"
        next_step = row.get("next_step") or row.get("decided_next_text") or "未填"
        line = f"- {ticket} | 状态={status} | 下一步={next_step}"
        reason = str(row.get("waiting_reason") or "").strip()
        if reason and reason != next_step:
            line += f" | 原因={reason}"
        lines.append(line)
    return lines


def _run_data(runs_dir: Path, run_id: str) -> dict:
    try:
        data = json.loads((runs_dir / run_id / "run.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _role(group, task_role) -> str:
    role = str(task_role or "").strip().lower()
    if role in ROLE_NAMES:
        return role
    return "reviewer" if str(group or "").strip().lower() == "review" else "worker"


def _tickets(data: dict) -> str:
    tickets = []
    for link in data.get("ticket_links") or []:
        if not isinstance(link, dict) or link.get("number") is None:
            continue
        repo = str(link.get("repo") or "").strip()
        number = link.get("number")
        tickets.append(f"{repo}#{number}" if repo else f"#{number}")
    return ",".join(tickets) or "未填"


def _default_runs_dir(home: Path | None = None) -> Path:
    raw = os.environ.get("AGY_TASK_RUNS_DIR") or os.environ.get("CODING_COMPASS_SUITE_RUNS_DIR")
    if raw and raw.strip():
        return Path(raw).expanduser().resolve()
    return (Path(home) if home is not None else Path.home()) / ".agent-runs"


def has_running_worker_or_reviewer(session_id: str, home: Path | None) -> bool:
    """Return True when this session has an active writer or reviewer; errors are conservative."""
    if not session_id:
        return False
    if compass_unread is None:
        return True
    runs_dir = _default_runs_dir(home)
    if not runs_dir.exists():
        return False
    if not runs_dir.is_dir():
        return True
    errors: list[str] = []
    try:
        next(runs_dir.iterdir(), None)
        active, _unread = compass_unread.scan_runs(
            runs_dir, session_id, 0.0, time.time(), errors=errors,
        )
    except Exception:
        return True
    if errors:
        return True
    for run_id in active:
        data = _run_data(runs_dir, run_id)
        group = str(data.get("group") or "").strip().lower()
        task_role = str(data.get("task_role") or "").strip().lower()
        if group == "review" or task_role in ("reviewer", "pre_reviewer", "architecture_reviewer"):
            return True
        if task_role in ("worker", "worker_hard", "worker_high_risk"):
            return True
        if not task_role and group in ("", "worker"):
            return True
    return False


def _task_lines(session_id: str, home: Path | None) -> list[str]:
    runs_dir = _default_runs_dir(home)
    title = f"## 本会话任务清单（运行目录：{runs_dir.as_posix()}）"
    if compass_unread is None:
        return [title, "任务清单：模块缺失，无法读取"]
    if not runs_dir.is_dir():
        return [title, f"任务清单：读不到运行目录 {runs_dir.as_posix()}"]
    try:
        active, unread = compass_unread.scan_runs(runs_dir, session_id, 0.0, time.time())
    except OSError as exc:
        return [title, f"运行清单读取失败：{exc}"]
    lines = [title, "程序状态优先于摘要和短表。", "正在跑："]
    if active:
        for run_id in sorted(active):
            data = _run_data(runs_dir, run_id)
            status = str(data.get("latest_status") or "").strip().upper() or "UNKNOWN"
            lines.append(
                f"- 运行编号={run_id} | 岗位={_role(data.get('group'), data.get('task_role'))}"
                f" | 工单={_tickets(data)} | 状态={status}"
            )
    else:
        lines.append("- 无")
    lines.append("已结束未读：")
    if unread:
        for run_id in sorted(unread):
            status = str(unread[run_id][0] or "").strip().upper() or "UNKNOWN"
            data = _run_data(runs_dir, run_id)
            lines.append(
                f"- 运行编号={run_id} | 岗位={_role(data.get('group'), data.get('task_role'))}"
                f" | 工单={_tickets(data)} | 状态={status}"
            )
    else:
        lines.append("- 无")
    return lines


def format_session_recovery(
    session_id: str, home: Path | None, cwd: str | Path | None = None
) -> str:
    """Return this session's plan, notifications, live tasks, board state, and roadmap."""
    if not session_id:
        return ""
    plan_dir = (compass_local.session_plan_dir(session_id, home=home) if compass_local is not None
                else Path(home or Path.home()) / ".agent-runs" / "_plans" / session_id)
    lines = []
    open_loops = ""
    for name in ("plan.md", "open-loops.md"):
        path = plan_dir / name
        lines.extend(_plan_file_lines(name, path))
        if name == "open-loops.md":
            open_loops = _read_text(path) or ""
    lines.extend(_notification_lines(plan_dir))
    lines.extend(_task_lines(session_id, home))
    lines.extend(_board_lines(home, session_id, open_loops, cwd))
    if cwd and roadmap_state is not None:
        try:
            roadmap = roadmap_state.roadmap_path(cwd)
            if roadmap.is_file():
                lines.append(f"重读路线图：{roadmap.as_posix()}（正文以文件为准）")
        except Exception:
            pass
    lines.append("核对计划，逐行核对短表和进度板，再派活。")
    return "\n".join(lines)
