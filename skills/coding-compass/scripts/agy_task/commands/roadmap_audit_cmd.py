"""``agy-task.py roadmap-audit``: read-only roadmap and ticket consistency audit."""

import argparse
from datetime import datetime, timezone
from pathlib import Path
import sys

import git_remotes
import roadmap_state

from ..compass_config import is_milestone_required
from ..roadmap_audit import (
    audit_rows,
    fetch_other_statuses,
    load_roadmap_path,
    parse_roadmap,
)
from ..ticket_query import fetch_repo_issues
from run_history.tickets import is_gh_available

NAME = "roadmap-audit"


def register(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser(
        NAME,
        help="Read-only audit of open tickets and the project roadmap (never changes anything)",
        description=(
            "List four problem classes with gh: open tickets without a milestone "
            "(only when require_milestone=true), milestone tickets missing from the roadmap, "
            "roadmap tickets already merged or closed whose line explicitly marks "
            "待做/未开始/进行中/开着/TODO/[ ], "
            "and open tickets with no update for 7 days."
        ),
    )
    parser.add_argument("--cwd", default=".", help="Project directory (default: current directory)")


def _format(
    groups: dict[str, list[tuple[str, list[str]]]],
    roadmap_exists: bool,
    require_milestone: bool,
) -> str:
    if not roadmap_exists:
        checked = "“没挂里程碑”和“7 天没动静”" if require_milestone else "“7 天没动静”"
        header = f"没有路线图：只检查了{checked}。"
        if not groups:
            return header + "\n"
        lines = [header]
    else:
        if not groups:
            return "路线图与工单一致\n"
        lines = []
    for group in sorted(groups, key=lambda name: (name == "未挂里程碑", name)):
        lines.append(f"{group}：")
        for label, tags in groups[group]:
            lines.append(f"- {label}（{'、'.join(tags)}）")
    return "\n".join(lines) + "\n"


def run(args: argparse.Namespace) -> None:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    cwd = Path(args.cwd).expanduser()
    repo = git_remotes.resolve_git_github_repo(cwd)
    if repo is None:
        print("手工模式：当前目录不是 GitHub 项目，roadmap-audit 需要 gh 查询工单。")
        return
    try:
        available, cmd_prefix = is_gh_available()
        if not available:
            raise RuntimeError("GitHub CLI executable not found")
        require_milestone = is_milestone_required(cwd)
        roadmap = load_roadmap_path(cwd)
        roadmap_exists = roadmap.is_file()
        text = roadmap.read_text(encoding="utf-8") if roadmap_exists else ""
        if not roadmap_exists:
            sys.stderr.write(f"提示：路线图文件 {roadmap.as_posix()} 不存在。\n")
        refs = parse_roadmap(text, repo)
        issues = fetch_repo_issues(repo)
        issue_numbers = {
            (repo.lower(), issue["number"])
            for issue in issues
            if isinstance(issue.get("number"), int)
        }
        missing = [key for key in refs if key not in issue_numbers]
        statuses = fetch_other_statuses(cmd_prefix, missing)
        rows = audit_rows(
            repo,
            issues,
            refs,
            statuses,
            require_milestone,
            roadmap_exists,
            datetime.now(timezone.utc),
        )
        groups: dict[str, list[tuple[str, list[str]]]] = {}
        for row in rows:
            groups.setdefault(row["milestone"] or "未挂里程碑", []).append(
                (row["label"], row["tags"])
            )
        sys.stdout.write(_format(groups, roadmap_exists, require_milestone))
        roadmap_state.mark_ran(roadmap_state.state_dir(), cwd)
    except (OSError, UnicodeError, ValueError, RuntimeError) as exc:
        sys.stderr.write(f"Error: {exc}\n")
        sys.exit(2)
