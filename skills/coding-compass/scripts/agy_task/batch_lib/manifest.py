"""Manifest parsing and validation for batch scheduling."""

from dataclasses import dataclass
import json
from pathlib import Path
import re


DEFAULT_MAX_PARALLEL = 10


@dataclass(frozen=True)
class Ticket:
    id: str
    title: str
    brief: Path
    deps: tuple[str, ...]
    reviewers: int
    files: tuple[str, ...]
    risk: str | None = None


@dataclass
class BatchOptions:
    manifest: Path
    worktree: Path
    into: str
    spec: str | None = None
    worktree_root: Path | None = None
    agent: str | None = None
    model: str | None = None
    max_parallel: int = DEFAULT_MAX_PARALLEL
    state_file: Path | None = None
    probe_cmd: str | None = None
    smoke_cmd: str | None = None
    full_test_cmd: str = "python skills/coding-compass/tests/run_full.py"
    runs_dir: Path | None = None
    wait_timeout: float | None = None
    verbose: bool = False


_FILES_RE = re.compile(r"^\s*files?\s*[:：]\s*(.*)$", re.I)


def parse_files_from_brief(brief_text: str) -> tuple[str, ...]:
    """Read a ticket's file list from line 3 of its brief, tolerating a BOM/blank line."""
    lines = brief_text.splitlines()
    raw = None
    if len(lines) >= 3:
        match = _FILES_RE.match(lines[2])
        if match:
            raw = match.group(1)
    if raw is None:
        for line in lines[:8]:
            match = _FILES_RE.match(line)
            if match:
                raw = match.group(1)
                break
    if raw is None:
        return ()
    parts = [part.strip().strip("`'\"") for part in re.split(r"[,，;；\s]+", raw)]
    return tuple(part for part in parts if part)


def _manifest_errors(raw) -> list[str]:
    errors: list[str] = []
    if not isinstance(raw, list):
        return ["Manifest must be a JSON array"]
    if not raw:
        return ["Manifest must contain at least one ticket"]
    seen: set[str] = set()
    for index, item in enumerate(raw):
        where = f"ticket #{index + 1}"
        if not isinstance(item, dict):
            errors.append(f"{where} must be a JSON object")
            continue
        ticket_id = item.get("id")
        if not isinstance(ticket_id, str) or not ticket_id.strip():
            errors.append(f"{where} has no non-empty string 'id'")
        elif not re.match(r"^[A-Za-z0-9][A-Za-z0-9._-]*$", ticket_id):
            errors.append(f"{where} id '{ticket_id}' has unsafe characters")
        elif ticket_id in seen:
            errors.append(f"duplicate ticket id '{ticket_id}'")
        else:
            seen.add(ticket_id)
        title = item.get("title")
        if not isinstance(title, str) or not title.strip():
            errors.append(f"{where} has no non-empty string 'title'")
        brief = item.get("brief")
        if not isinstance(brief, str) or not brief.strip():
            errors.append(f"{where} has no non-empty string 'brief'")
        deps = item.get("deps", [])
        if not isinstance(deps, list) or any(not isinstance(dep, str) or not dep.strip() for dep in deps):
            errors.append(f"{where} 'deps' must be a list of ticket ids")
        reviewers = item.get("reviewers", 1)
        if isinstance(reviewers, bool) or not isinstance(reviewers, int) or reviewers not in (1, 2):
            errors.append(f"{where} 'reviewers' must be 1 or 2")
        if "risk" in item and item["risk"] is not None:
            risk = item["risk"]
            if not isinstance(risk, str) or risk.strip().lower() not in ("high", "medium", "low", "structural"):
                errors.append(f"{where} 'risk' must be high, medium, low, or structural")
    return errors


def load_manifest(path: Path) -> list[Ticket]:
    """Parse a batch manifest and reject structural mistakes before any side effect."""
    path = Path(path).expanduser().resolve()
    if not path.is_file():
        from .errors import ManifestError

        raise ManifestError([f"Manifest not found: {path}"])
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        from .errors import ManifestError

        raise ManifestError([f"Cannot parse manifest: {exc}"])
    errors = _manifest_errors(raw)
    if errors:
        from .errors import ManifestError

        raise ManifestError(errors)

    tickets: list[Ticket] = []
    base = path.parent
    for item in raw:
        brief = Path(item["brief"]).expanduser()
        if not brief.is_absolute():
            brief = base / brief
        brief = brief.resolve()
        if not brief.is_file():
            errors.append(f"ticket '{item['id']}' brief file not found: {brief}")
            text = ""
        else:
            text = brief.read_text(encoding="utf-8", errors="replace")
        tickets.append(
            Ticket(
                id=item["id"].strip(),
                title=item["title"].strip(),
                brief=brief,
                deps=tuple(dep.strip() for dep in item.get("deps", [])),
                reviewers=int(item.get("reviewers", 1)),
                files=parse_files_from_brief(text),
                risk=item["risk"].strip().lower() if isinstance(item.get("risk"), str) else None,
            )
        )
    if errors:
        from .errors import ManifestError

        raise ManifestError(errors)
    return tickets


def _reachable(graph: dict[str, list[str]], start: str) -> set[str]:
    seen: set[str] = set()
    stack = list(graph.get(start, []))
    while stack:
        node = stack.pop()
        if node in seen:
            continue
        seen.add(node)
        stack.extend(graph.get(node, []))
    return seen


def validate_manifest(tickets: list[Ticket]) -> list[str]:
    """Reject unknown/cyclic dependencies, bad reviewer counts, and unordered file overlap."""
    errors: list[str] = []
    ids = [ticket.id for ticket in tickets]
    known = set(ids)
    for ticket in tickets:
        for dep in ticket.deps:
            if dep == ticket.id:
                errors.append(f"ticket '{ticket.id}' depends on itself")
            elif dep not in known:
                errors.append(f"ticket '{ticket.id}' has unknown dependency '{dep}'")
        if ticket.reviewers not in (1, 2):
            errors.append(f"ticket '{ticket.id}' reviewers must be 1 or 2")
        if ticket.risk is not None and ticket.risk not in ("high", "medium", "low", "structural"):
            errors.append(f"ticket '{ticket.id}' risk must be high, medium, low, or structural")

    graph = {ticket.id: [dep for dep in ticket.deps if dep in known] for ticket in tickets}
    colour = {ticket_id: 0 for ticket_id in ids}

    def visit(node: str) -> bool:
        colour[node] = 1
        for dep in graph.get(node, []):
            if colour.get(dep) == 1:
                return True
            if colour.get(dep) == 0 and visit(dep):
                return True
        colour[node] = 2
        return False

    for ticket_id in ids:
        if colour[ticket_id] == 0 and visit(ticket_id):
            errors.append("dependency cycle detected")
            break

    for index, first in enumerate(tickets):
        first_reach = _reachable(graph, first.id)
        for second in tickets[index + 1:]:
            if not set(first.files).intersection(second.files):
                continue
            second_reach = _reachable(graph, second.id)
            if second.id not in first_reach and first.id not in second_reach:
                errors.append(
                    f"tickets '{first.id}' and '{second.id}' touch the same file without a dependency chain"
                )
    return errors
