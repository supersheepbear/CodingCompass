"""Read-only GitHub ticket query, eligibility filter and ordering for ``agy-task.py next``."""

import json
import subprocess
import time
from pathlib import Path
from typing import Any

import platform_ops
from run_history.tickets import is_gh_available

from .compass_config import is_issue_workflow_enabled as _config_is_enabled
from .ship_git import get_gh_cmd

GRAPHQL_QUERY = """query($owner: String!, $name: String!, $cursor: String) {
  repository(owner: $owner, name: $name) {
    issues(first: 100, after: $cursor, states: [OPEN, CLOSED]) {
      pageInfo { hasNextPage endCursor }
      nodes {
        number title state createdAt updatedAt
        labels(first: 20) { nodes { name } }
        milestone { title }
        blockedBy(first: 50) { nodes { number state repository { nameWithOwner } } }
      }
    }
  }
}"""


def is_issue_workflow_enabled(repo_path: Path) -> bool:
    """Whether this project's issue workflow is enabled by config or GitHub origin."""
    return _config_is_enabled(repo_path)


def _remaining(deadline: float | None) -> float | None:
    if deadline is None:
        return None
    return max(0.05, deadline - time.monotonic())


def fetch_repo_issues(
    repo: str, *, deadline: float | None = None
) -> list[dict[str, Any]]:
    """Read all repository issues through gh GraphQL without touching the ticket cache."""
    if "/" not in repo:
        raise ValueError(f"Invalid repo format '{repo}', expected 'owner/name'")
    owner, name = repo.split("/", 1)
    available, cmd_prefix = is_gh_available()
    if not available:
        raise RuntimeError(f"GitHub CLI executable not found: {' '.join(get_gh_cmd())}")

    issues: list[dict[str, Any]] = []
    cursor = None
    while True:
        cmd = list(cmd_prefix) + [
            "api",
            "graphql",
            "-F",
            f"owner={owner}",
            "-F",
            f"name={name}",
            "-f",
            f"query={GRAPHQL_QUERY}",
        ]
        if cursor:
            cmd.extend(["-F", f"cursor={cursor}"])
        try:
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
                timeout=_remaining(deadline),
                creationflags=platform_ops.no_window_creationflags(),
            )
        except FileNotFoundError as exc:
            raise RuntimeError("GitHub CLI executable not found") from exc
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError("ticket query timed out") from exc
        if result.returncode != 0:
            err = (result.stderr or "").strip() or (result.stdout or "").strip()
            raise RuntimeError(
                f"gh api graphql failed: {err or f'exit code {result.returncode}'}"
            )
        if not result.stdout or not result.stdout.strip():
            raise RuntimeError("gh api graphql returned empty output")
        try:
            payload = json.loads(result.stdout)
        except ValueError as exc:
            raise RuntimeError(
                f"Failed to parse gh api graphql JSON output: {exc}"
            ) from exc
        if payload.get("errors"):
            messages = "; ".join(
                str(item.get("message", item)) for item in payload["errors"]
            )
            raise RuntimeError(f"GraphQL returned errors: {messages}")
        repo_data = payload.get("data", {}).get("repository")
        if not repo_data:
            raise RuntimeError(f"Repository '{repo}' not found or inaccessible")
        issue_data = repo_data.get("issues", {})
        for node in issue_data.get("nodes", []):
            issues.append(_issue_from_node(node))
        page_info = issue_data.get("pageInfo", {})
        if not page_info.get("hasNextPage") or not page_info.get("endCursor"):
            break
        cursor = page_info["endCursor"]
    return issues


def _issue_from_node(node: dict[str, Any]) -> dict[str, Any]:
    labels_nodes = node.get("labels", {}).get("nodes", []) if node.get("labels") else []
    milestone_node = node.get("milestone")
    blocked_nodes = (
        node.get("blockedBy", {}).get("nodes", []) if node.get("blockedBy") else []
    )
    return {
        "number": node.get("number"),
        "title": node.get("title", ""),
        "state": str(node.get("state") or "").lower(),
        "labels": [
            label.get("name")
            for label in labels_nodes
            if isinstance(label, dict) and "name" in label
        ],
        "milestone": milestone_node.get("title", "")
        if isinstance(milestone_node, dict)
        else "",
        "created_at": node.get("createdAt") or "",
        "updated_at": node.get("updatedAt") or "",
        "blocked_by": [
            blocker.get("number")
            for blocker in blocked_nodes
            if isinstance(blocker, dict) and "number" in blocker
        ],
        "blocked_by_details": [
            detail
            for detail in (_blocker_detail(blocker) for blocker in blocked_nodes)
            if detail is not None
        ],
    }


def _blocker_detail(blocker: Any) -> dict[str, Any] | None:
    if not isinstance(blocker, dict) or "number" not in blocker:
        return None
    repository = blocker.get("repository")
    repo = repository.get("nameWithOwner") if isinstance(repository, dict) else ""
    state = blocker.get("state")
    if state is None and not repo:
        return None
    return {
        "number": blocker.get("number"),
        "state": str(state or "").strip().lower(),
        "repo": repo if isinstance(repo, str) else "",
    }


def _labels(issue: dict[str, Any]) -> list[str]:
    return [label for label in issue.get("labels", []) if isinstance(label, str)]


def _is_closed(issue: dict[str, Any]) -> bool:
    return str(issue.get("state") or "").strip().lower() == "closed"


def _is_blocked(issue: dict[str, Any], by_number: dict[int, dict[str, Any]]) -> bool:
    details = issue.get("blocked_by_details")
    if isinstance(details, list) and details:
        for blocker in details:
            if not isinstance(blocker, dict):
                return True
            if str(blocker.get("state") or "").strip().lower() != "closed":
                return True
        return False
    for number in issue.get("blocked_by", []):
        blocker = by_number.get(number) if isinstance(number, int) else None
        if blocker is None or not _is_closed(blocker):
            return True
    return False


def eligible_issues(
    issues: list[dict[str, Any]], settings: dict[str, Any]
) -> list[dict[str, Any]]:
    """Keep open issues without an open blocker, a parked state label or a skip label."""
    by_number = {
        issue["number"]: issue
        for issue in issues
        if isinstance(issue.get("number"), int)
    }
    state_labels = [
        settings["state_labels"][key]
        for key in ("in_progress", "needs_decision", "triage")
    ]
    skip_labels = settings["next_skip_labels"]
    eligible = []
    for issue in issues:
        if not isinstance(issue, dict) or _is_closed(issue):
            continue
        labels = _labels(issue)
        if any(label in labels for label in state_labels):
            continue
        if skip_labels and any(label in labels for label in skip_labels):
            continue
        if _is_blocked(issue, by_number):
            continue
        eligible.append(issue)
    return eligible


def _priority_rank(issue: dict[str, Any], labels: list[str]) -> int:
    keys = issue.get("labels", [])
    for rank, label in enumerate(labels):
        if any(str(key).casefold() == label.casefold() for key in keys):
            return rank
    return len(labels)


def _milestone_rank(issue: dict[str, Any], order: list[str]) -> int:
    milestone = issue.get("milestone") or ""
    for rank, name in enumerate(order):
        if name == milestone:
            return rank
    return len(order)


def sort_issues(
    issues: list[dict[str, Any]], settings: dict[str, Any]
) -> list[dict[str, Any]]:
    """Order by P0..P3, milestone order, then opening time and issue number."""
    labels = settings["priority_labels"]
    order = settings["milestone_order"]

    def key(issue: dict[str, Any]) -> tuple:
        opened = issue.get("created_at") or ""
        return (
            _priority_rank(issue, labels),
            _milestone_rank(issue, order),
            0 if opened else 1,
            opened,
            issue.get("number") or 0,
        )

    return sorted(issues, key=key)
