"""``agy-task.py next`` subcommand: read-only claimable-ticket list."""

import sys
from pathlib import Path

import git_remotes

from ..compass_config import load_issue_workflow_settings
from ..ticket_query import (
    eligible_issues,
    fetch_repo_issues,
    is_issue_workflow_enabled,
    sort_issues,
)

NAME = "next"
MANUAL_MODE_TEXT = "手工模式：当前目录不是 GitHub 项目，或项目配置关闭了自动选单；请按计划手工挑下一张。"


def register(subparsers) -> None:
    parser = subparsers.add_parser(
        NAME,
        help="List claimable GitHub tickets in priority order (read-only)",
    )
    parser.add_argument(
        "--cwd", default=".", help="Project directory (default: current directory)"
    )


def _priority_label(issue: dict, labels: list[str]) -> str:
    keys = issue.get("labels", [])
    for label in labels:
        if any(str(key).casefold() == label.casefold() for key in keys):
            return label
    return "未标"


def _format(repo: str, issues: list[dict], settings: dict) -> str:
    if not issues:
        return "可领工单：无\n"
    lines = ["可领工单（按优先级排序）："]
    labels = settings["priority_labels"]
    for index, issue in enumerate(issues, 1):
        parts = [
            f"{index}. {repo}#{issue['number']} [{_priority_label(issue, labels)}]"
        ]
        if issue["milestone"]:
            parts.append(f"阶段={issue['milestone']}")
        if issue["created_at"]:
            parts.append(f"开单={issue['created_at'][:10]}")
        if issue["title"]:
            parts.append(issue["title"])
        lines.append(" ".join(parts))
    return "\n".join(lines) + "\n"


def run(args) -> None:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    cwd = Path(args.cwd).expanduser()
    repo = git_remotes.resolve_git_github_repo(cwd)
    if repo is None:
        print(MANUAL_MODE_TEXT)
        return
    try:
        if not is_issue_workflow_enabled(cwd):
            print(MANUAL_MODE_TEXT)
            return
        settings = load_issue_workflow_settings(cwd)
        issues = sort_issues(
            eligible_issues(fetch_repo_issues(repo), settings), settings
        )
    except (RuntimeError, OSError, ValueError) as exc:
        sys.stderr.write(f"Error: {exc}\n")
        sys.exit(2)
    sys.stdout.write(_format(repo, issues, settings))
