"""Enforce ticket requirement, --new-ticket creation, and spec resolution for spawn."""

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from typing import Optional

from .compass_config import is_milestone_required
from .run_folders import get_default_runs_dir, is_reserved_runs_entry
from .spec_lookup import is_gh_available, lookup_spec
from .tickets import has_bad_encoding, parse_ticket
from human_speak_check import DETAIL_HEADING, check_body
from run_history.tickets import _write_atomic_json, get_ticket_cache_path, load_ticket_cache

EXEMPT_GROUPS = {"smoke", "investigation"}


def find_session_spec(runs_dir: Path, session_id: Optional[str] = None) -> Optional[dict]:
    """Find the spec of the latest run in the supervisor session."""
    if not session_id or not runs_dir.exists():
        return None

    candidate_runs = []
    for d in runs_dir.iterdir():
        if not d.is_dir() or is_reserved_runs_entry(d.name):
            continue
        rjson = d / "run.json"
        if not rjson.is_file():
            continue
        try:
            data = json.loads(rjson.read_text(encoding="utf-8", errors="replace"))
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        if data.get("parent_session_id") != session_id:
            continue

        ts = str(data.get("created_at") or data.get("updated_at") or "")
        candidate_runs.append((ts, d.stat().st_mtime, data))

    # Sort descending by timestamp / mtime
    candidate_runs.sort(key=lambda item: (item[0], item[1]), reverse=True)

    for _, _, rdata in candidate_runs:
        spec = rdata.get("spec")
        if isinstance(spec, dict) and spec.get("number") is not None:
            return spec

    return None


def resolve_current_spec(args, runs_dir: Optional[Path] = None) -> Optional[dict]:
    """Resolve current spec from --spec or latest run in session."""
    r_dir = (Path(runs_dir) if runs_dir else get_default_runs_dir()).expanduser().resolve()
    explicit_spec = getattr(args, "spec", None)
    if explicit_spec:
        parsed = parse_ticket(explicit_spec)
        if not parsed:
            sys.stderr.write(f"Invalid spec '{explicit_spec}': expected 'owner/repo#N'\n")
            sys.exit(2)
        return {"repo": parsed["repo"], "number": parsed["number"], "title": ""}

    session_id = os.environ.get("CLAUDE_CODE_SESSION_ID") or os.environ.get("CLAUDE_SESSION_ID")
    if not session_id:
        return None
    return find_session_spec(r_dir, session_id=session_id)


def _has_ticket_text(body: str) -> bool:
    """True when the part before the AI details has some non-heading text."""
    for line in body.splitlines():
        if DETAIL_HEADING.match(line):
            break
        text = line.strip()
        if text and not re.match(r"^#{1,6}\s", text):
            return True
    return False


def read_ticket_body(args) -> str:
    """Read and check the human-written body supplied for --new-ticket."""
    path_text = getattr(args, "ticket_body", None)
    if not path_text:
        sys.stderr.write("Error: --new-ticket requires --ticket-body <file>; write the ticket body separately in plain language.\n")
        sys.exit(2)
    try:
        body = Path(path_text).read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        sys.stderr.write(f"错误：无法读取 --ticket-body 文件：{exc}；未创建工单。\n")
        sys.exit(2)
    if not body.strip() or not _has_ticket_text(body):
        sys.stderr.write("Error: --ticket-body has no human-readable text before '## 给 AI 的细节'; write the ticket body in plain language.\n")
        sys.exit(2)
    problems = check_body(body)
    if problems:
        sys.stderr.write("Error: --ticket-body failed the human-speak check; rewrite it or move details after '## 给 AI 的细节':\n")
        for problem in problems:
            sys.stderr.write(f"- {problem}\n")
        sys.exit(2)
    return body


def create_ticket_via_gh(spec: dict, title: str, body: str, milestone: str | None = None) -> dict:
    """Create a labelled issue with the supplied human-written body, then attach it to the spec."""
    avail, cmd_prefix = is_gh_available()
    if not avail:
        sys.stderr.write("错误：找不到 gh，未创建工单，停止派发。\n")
        sys.exit(1)

    repo = spec["repo"]
    spec_num = spec["number"]
    full_body = f"Parent: #{spec_num}\n\n{body.strip()}\n"
    try:
        with tempfile.TemporaryDirectory(prefix="agy-ticket-") as temp_dir:
            body_file = Path(temp_dir) / "body.md"
            body_file.write_text(full_body, encoding="utf-8")
            cmd = list(cmd_prefix) + ["issue", "create", "-R", repo, "--title", title,
                                      "--body-file", str(body_file), "--label", "ready-for-agent"]
            if milestone:
                cmd.extend(["--milestone", milestone])
            res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                                 errors="replace", check=False, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as exc:
        sys.stderr.write(f"错误：gh 创建工单未完成：{exc}；停止派发。请先检查仓库，避免重试时重复创建。\n")
        sys.exit(1)
    if res.returncode != 0:
        err = (res.stderr or "").strip() or (res.stdout or "").strip() or f"exit code {res.returncode}"
        sys.stderr.write(f"错误：gh 创建工单失败：{err}；停止派发。\n")
        sys.exit(1)

    stdout = (res.stdout or "").strip()
    m = re.search(r"/issues/(\d+)", stdout) or re.search(r"#?(\d+)", stdout)
    if not m:
        sys.stderr.write(f"错误：无法从 gh 输出确认工单编号：{stdout}；停止派发。请先检查仓库，避免重复创建。\n")
        sys.exit(1)

    new_num = int(m.group(1))
    try:
        lookup = subprocess.run(list(cmd_prefix) + ["api", f"repos/{repo}/issues/{new_num}", "--jq", ".id"],
                                capture_output=True, text=True, encoding="utf-8", errors="replace", check=False, timeout=30)
        if lookup.returncode or not lookup.stdout.strip().isdigit():
            raise ValueError((lookup.stderr or lookup.stdout).strip() or "未返回工单 ID")
        linked = subprocess.run(list(cmd_prefix) + ["api", "--method", "POST",
                                f"repos/{repo}/issues/{spec_num}/sub_issues", "-F",
                                f"sub_issue_id={lookup.stdout.strip()}"],
                                capture_output=True, text=True, encoding="utf-8", errors="replace", check=False, timeout=30)
        if linked.returncode:
            raise ValueError((linked.stderr or linked.stdout).strip() or f"退出码 {linked.returncode}")
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        sys.stderr.write(f"警告：已创建 {repo}#{new_num}，但未能确认关联为 spec #{spec_num} 的子工单：{exc}。保留工单并继续派发，请检查父子关联。\n")
    else:
        print(f"已创建 {repo}#{new_num}，已关联为 spec #{spec_num} 的子工单。")
    return {"repo": repo, "number": new_num}


def enforce_ticket_rule(args, runs_dir: Optional[Path] = None) -> tuple[list[dict], Optional[dict]]:
    """Validate ticket requirements, process --new-ticket, and resolve spec.

    Returns (ticket_links, spec_data).
    """
    target_runs_dir = (Path(runs_dir) if runs_dir else get_default_runs_dir()).expanduser().resolve()
    grp = (getattr(args, "group", None) or ("smoke" if os.environ.get("AGY_TASK_RUN_ID") else "")).strip().lower()
    is_exempt = grp in EXEMPT_GROUPS

    raw_tickets = getattr(args, "ticket", None) or []
    new_ticket_title = getattr(args, "new_ticket", None)

    if new_ticket_title and has_bad_encoding(str(new_ticket_title)):
        sys.stderr.write("Error: --new-ticket contains U+FFFD or invalid UTF-8; resend it as UTF-8 (set PYTHONIOENCODING=utf-8)\n")
        sys.exit(2)
    if grp == "review":
        if not raw_tickets:
            sys.stderr.write("Error: --group review requires --ticket owner/repo#N for the reviewed ticket\n")
            sys.exit(2)
        if new_ticket_title:
            sys.stderr.write("Error: --group review reviews an existing ticket; use --ticket, not --new-ticket\n")
            sys.exit(2)
    elif not is_exempt and not raw_tickets and not new_ticket_title:
        sys.stderr.write("Error: --ticket or --new-ticket is required (unless --group is smoke or investigation)\n")
        sys.exit(2)

    spec_data = None
    ticket_links = []
    seen = set()

    if new_ticket_title:
        milestone = str(getattr(args, "milestone", None) or "").strip()
        if milestone and has_bad_encoding(milestone):
            sys.stderr.write("Error: --milestone contains U+FFFD or invalid UTF-8; resend it as UTF-8 (set PYTHONIOENCODING=utf-8)\n")
            sys.exit(2)
        spec_data = resolve_current_spec(args, runs_dir=target_runs_dir)
        if not spec_data:
            sys.stderr.write("警告：尚不知道父级 spec，无法填写 Parent 或建立子工单关联。\n")
            sys.stderr.write("错误：--new-ticket 需要当前 spec；请传 --spec owner/repo#N，或先在本主管会话关联 spec。未创建工单，停止派发。\n")
            sys.exit(2)
        cwd = Path(getattr(args, "cwd", None) or Path.cwd())
        try:
            required = is_milestone_required(cwd)
        except ValueError as exc:
            sys.stderr.write(f"{exc}；未创建工单，停止派发。\n")
            sys.exit(1)
        if required and not milestone:
            sys.stderr.write("错误：--new-ticket 需要 --milestone；先选里程碑；没有合适的，先在路线图加一个阶段再建单。\n")
            sys.exit(2)
        args._ticket_body_text = read_ticket_body(args)
        args._milestone_text = milestone or None

    for t_str in raw_tickets:
        parsed = parse_ticket(t_str)
        if not parsed:
            sys.stderr.write(
                f"Invalid ticket '{t_str}': expected 'owner/repo#N' with valid GitHub repository and positive issue number (e.g. owner/repo#123)\n"
            )
            sys.exit(1)
        key = (parsed["repo"].lower(), parsed["number"])
        if key not in seen:
            seen.add(key)
            ticket_links.append(parsed)

    if not spec_data:
        explicit_spec = getattr(args, "spec", None)
        if explicit_spec:
            spec_data = resolve_current_spec(args, runs_dir=target_runs_dir)
        elif ticket_links:
            for t in ticket_links:
                s = lookup_spec(repo=t["repo"], ticket_number=t["number"], runs_dir=target_runs_dir)
                if s:
                    spec_data = s
                    break

    return ticket_links, spec_data


def fetch_issue_title(repo: str, number: int, runs_dir=None) -> str:
    """Fetch and cache an issue title; repeated calls reuse the ticket cache."""
    cache = load_ticket_cache(repo, runs_dir=runs_dir)
    titles = cache.get("issue_titles") if isinstance(cache, dict) else None
    if isinstance(titles, dict) and str(number) in titles:
        return str(titles[str(number)])
    avail, cmd_prefix = is_gh_available()
    if not avail:
        return ""
    cmd = list(cmd_prefix) + ["issue", "view", str(number), "-R", repo, "--json", "title"]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)
        if res.returncode == 0 and res.stdout:
            data = json.loads(res.stdout)
            title = str(data.get("title") or "")
            if title:
                if not isinstance(cache, dict):
                    cache = {"repo": repo}
                cache.setdefault("repo", repo)
                bucket = cache.setdefault("issue_titles", {})
                if isinstance(bucket, dict):
                    bucket[str(number)] = title
                try:
                    _write_atomic_json(get_ticket_cache_path(repo, runs_dir=runs_dir), cache)
                except Exception:
                    pass
            return title
    except Exception:
        pass
    return ""


def title_fetcher(runs_dir=None):
    return lambda repo, number: fetch_issue_title(repo, number, runs_dir=runs_dir)


def create_new_ticket_if_requested(
    args, spec_data: Optional[dict], ticket_links: list[dict]
) -> list[dict]:
    """Create a new ticket via gh right before spawn starts, after all checks have passed."""
    if spec_data and not spec_data.get("title") and spec_data.get("repo") and spec_data.get("number"):
        spec_runs_dir = Path(getattr(args, "runs_dir", None) or get_default_runs_dir())
        title = fetch_issue_title(spec_data["repo"], spec_data["number"], runs_dir=spec_runs_dir)
        if title:
            spec_data["title"] = title

    new_ticket_title = getattr(args, "new_ticket", None)
    if new_ticket_title and has_bad_encoding(str(new_ticket_title)):
        sys.stderr.write("Error: --new-ticket contains U+FFFD or invalid UTF-8; resend it as UTF-8 (set PYTHONIOENCODING=utf-8)\n")
        sys.exit(2)
    if new_ticket_title and spec_data:
        body = getattr(args, "_ticket_body_text", None) or read_ticket_body(args)
        created = create_ticket_via_gh(spec_data, str(new_ticket_title).strip(), body,
                                       getattr(args, "_milestone_text", None))
        from .run_summary import sync_repo_warning
        sync_repo_warning(created["repo"], Path(getattr(args, "runs_dir", None) or get_default_runs_dir()))
        key = (created["repo"].lower(), created["number"])
        if key not in {(t["repo"].lower(), t["number"]) for t in ticket_links}:
            ticket_links.insert(0, created)
    return ticket_links
