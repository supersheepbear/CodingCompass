"""Shared roadmap parsing and ticket comparison for roadmap-audit and patrol."""

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
import re
import subprocess
import time

import platform_ops
import roadmap_state

from .compass_config import load_compass_config_value, normalize_rel_path

STALE_DAYS = 7
TAG_NO_MILESTONE = "没挂里程碑"
TAG_NOT_IN_ROADMAP = "里程碑里开着但路线图没提"
TAG_NOT_COMPLETE = "路线图未标完成"
TAG_STALE = "7 天没动静"
UNFINISHED_MARK = re.compile(r"\[\s*\]|待做|未开始|进行中|开着|TODO", re.IGNORECASE)
TICKET_REF = re.compile(
    r"(?<![A-Za-z0-9_.\-/])(?:([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+))?#([0-9]+)"
)
REPO_NAME = re.compile(r"^[A-Za-z0-9_.-]+$")


def load_roadmap_path(cwd: Path) -> Path:
    raw, source, err = load_compass_config_value(cwd, "roadmap_path")
    if err:
        raise ValueError(err)
    rel = roadmap_state.ROADMAP_DEFAULT
    if raw is not None:
        if not isinstance(raw, str) or not raw.strip():
            raise ValueError(
                f"Refusal: Invalid roadmap_path in {source}: expected a non-empty relative path string"
            )
        rel = normalize_rel_path(raw).rstrip("/")
        if (
            not rel
            or Path(rel).is_absolute()
            or re.match(r"^[A-Za-z]:", rel)
            or ".." in Path(rel).parts
        ):
            raise ValueError(
                f"Refusal: Invalid roadmap_path '{raw}' in {source}: must be a relative file inside the repository"
            )
    return roadmap_state.project_root(cwd) / rel


def parse_roadmap(text: str, default_repo: str) -> dict[tuple[str, int], bool]:
    """Return each referenced ticket and whether any of its lines explicitly marks it unfinished."""
    refs: dict[tuple[str, int], bool] = {}
    for line in text.splitlines():
        unfinished = bool(UNFINISHED_MARK.search(line))
        for match in TICKET_REF.finditer(line):
            repo = (match.group(1) or default_repo).lower()
            key = (repo, int(match.group(2)))
            refs[key] = refs.get(key, False) or unfinished
    return refs


def _status_node(node: dict) -> tuple[str, str]:
    if not isinstance(node, dict):
        return "", ""
    merged = node.get("merged")
    state = str(node.get("state") or "").lower()
    milestone = node.get("milestone")
    title = milestone.get("title", "") if isinstance(milestone, dict) else ""
    if merged is True:
        return "merged", title
    return state, title


def _remaining(deadline: float | None) -> float | None:
    if deadline is None:
        return None
    return max(0.05, deadline - time.monotonic())


def fetch_other_statuses(
    cmd_prefix: list[str],
    keys: list[tuple[str, int]],
    *,
    deadline: float | None = None,
) -> dict[tuple[str, int], tuple[str, str]]:
    """Read issue/PR state for roadmap references outside the current issue list."""
    if not keys:
        return {}
    groups: dict[str, list[tuple[str, int]]] = {}
    alias_map: dict[str, tuple[str, int]] = {}
    for index, (repo, number) in enumerate(keys):
        groups.setdefault(repo, []).append((f"t{index}", number))
        alias_map[f"t{index}"] = (repo, number)
    repo_blocks = []
    for index, (repo, entries) in enumerate(groups.items()):
        if "/" not in repo:
            continue
        owner, name = repo.split("/", 1)
        if not REPO_NAME.fullmatch(owner) or not REPO_NAME.fullmatch(name):
            continue
        fields = " ".join(
            f'{alias}: issueOrPullRequest(number: {number}) '
            "{ __typename ... on Issue { state milestone { title } } "
            "... on PullRequest { state merged milestone { title } } }"
            for alias, number in entries
        )
        repo_blocks.append(f'r{index}: repository(owner: "{owner}", name: "{name}") {{ {fields} }}')
    if not repo_blocks:
        return {}
    query = "query { " + " ".join(repo_blocks) + " }"
    cmd = list(cmd_prefix) + ["api", "graphql", "-f", f"query={query}"]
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
        raise RuntimeError("roadmap status query timed out") from exc
    if result.returncode != 0:
        detail = (result.stderr or "").strip() or (result.stdout or "").strip()
        raise RuntimeError(f"gh api graphql failed: {detail or f'exit code {result.returncode}'}")
    try:
        payload = json.loads(result.stdout or "")
    except ValueError as exc:
        raise RuntimeError(f"Failed to parse gh api graphql JSON output: {exc}") from exc
    if payload.get("errors"):
        messages = "; ".join(str(item.get("message", item)) for item in payload["errors"])
        raise RuntimeError(f"GraphQL returned errors: {messages}")
    statuses: dict[tuple[str, int], tuple[str, str]] = {}
    data = payload.get("data")
    if not isinstance(data, dict):
        return statuses
    for repo_block in data.values():
        if not isinstance(repo_block, dict):
            continue
        for alias, node in repo_block.items():
            key = alias_map.get(alias)
            if key is not None:
                statuses[key] = _status_node(node)
    return statuses


def updated_at(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def audit_rows(
    repo: str,
    issues: list[dict],
    refs: dict[tuple[str, int], bool],
    statuses: dict[tuple[str, int], tuple[str, str]],
    require_milestone: bool,
    roadmap_exists: bool,
    now: datetime,
) -> list[dict]:
    """Return one row per ticket with its milestone and problem tags."""
    rows: dict[tuple[str, int], dict] = {}

    def add(key: tuple[str, int], label: str, milestone: str, tag: str) -> None:
        row = rows.setdefault(key, {"label": label, "milestone": milestone or "", "tags": []})
        if tag not in row["tags"]:
            row["tags"].append(tag)

    issue_by_key = {
        (repo.lower(), issue["number"]): issue
        for issue in issues
        if isinstance(issue.get("number"), int)
    }
    covered_milestones = {
        str(issue.get("milestone") or "")
        for issue in issues
        if isinstance(issue.get("number"), int)
        and str(issue.get("milestone") or "")
        and (repo.lower(), issue["number"]) in refs
    }
    cutoff = now - timedelta(days=STALE_DAYS)
    for issue in issues:
        number = issue.get("number")
        if not isinstance(number, int) or str(issue.get("state") or "").lower() != "open":
            continue
        key = (repo.lower(), number)
        label = f"#{number}"
        if issue.get("title"):
            label += f" {issue['title']}"
        milestone = str(issue.get("milestone") or "")
        if require_milestone and not milestone:
            add(key, label, milestone, TAG_NO_MILESTONE)
        if roadmap_exists and milestone and key not in refs and milestone not in covered_milestones:
            add(key, label, milestone, TAG_NOT_IN_ROADMAP)
        stamp = updated_at(issue.get("updated_at")) or updated_at(issue.get("created_at"))
        if stamp is not None and stamp < cutoff:
            add(key, label, milestone, TAG_STALE)

    if roadmap_exists:
        for key, unfinished in refs.items():
            if not unfinished:
                continue
            if key in issue_by_key:
                status = str(issue_by_key[key].get("state") or "").lower()
                milestone = str(issue_by_key[key].get("milestone") or "")
            else:
                status, milestone = statuses.get(key, ("", ""))
            if status not in ("closed", "merged"):
                continue
            repo_name, number = key
            label = f"#{number}" if repo_name == repo.lower() else f"{repo_name}#{number}"
            title = issue_by_key.get(key, {}).get("title")
            if title and repo_name == repo.lower():
                label += f" {title}"
            add(key, label, milestone, TAG_NOT_COMPLETE)

    result = []
    for key, row in rows.items():
        result.append({
            "repo": key[0],
            "number": key[1],
            "label": row["label"],
            "milestone": row["milestone"],
            "tags": list(row["tags"]),
        })
    return result
