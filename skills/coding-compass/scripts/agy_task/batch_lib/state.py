"""Atomic batch state and the <=15-line summary."""

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re

from .errors import BatchError


MAX_SUMMARY_LINES = 15


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _safe_slug(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "-", str(text)).strip("-") or "ticket"


def _new_progress() -> dict:
    return {
        "status": "pending",
        "worker_run": None,
        "worktree": None,
        "branch": None,
        "profile": None,
        "ticket_sha": None,
        "base_sha": None,
        "integration_sha": None,
        "integrated": False,
        "reviews": [],
        "review_round": 0,
        "repairs": 0,
        "validation_record": None,
        "report": None,
        "reason": None,
    }


class BatchState:
    """Atomic, resumable batch state."""

    VERSION = 1

    def __init__(self, path: Path, data: dict):
        self.path = Path(path)
        self.data = data

    @classmethod
    def load_or_init(
        cls,
        path: Path,
        manifest: Path,
        manifest_sha: str,
        tickets: list,
        worktree: Path,
        into: str,
    ) -> "BatchState":
        path = Path(path)
        if path.is_file():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except Exception as exc:
                raise BatchError(f"Cannot read state file {path}: {exc}")
            if data.get("version") != cls.VERSION:
                raise BatchError(f"Unsupported batch state version in {path}")
            if data.get("manifest_sha") != manifest_sha:
                raise BatchError("State file belongs to a different manifest; use a new --state-file")
            if Path(data.get("worktree", "")).resolve() != worktree.resolve():
                raise BatchError("State file belongs to a different integration worktree")
            if data.get("into") != into:
                raise BatchError("State file belongs to a different integration branch")
            wanted = {ticket.id for ticket in tickets}
            known = set(data.get("tickets", {}))
            if known != wanted:
                raise BatchError("State tickets do not match the manifest; use a new --state-file")
            for ticket_id in wanted:
                data["tickets"].setdefault(ticket_id, _new_progress())
            data.setdefault("active", {})
            return cls(path, data)

        state = cls(
            path,
            {
                "version": cls.VERSION,
                "manifest": str(manifest),
                "manifest_sha": manifest_sha,
                "worktree": str(worktree),
                "into": into,
                "created_at": _now(),
                "updated_at": _now(),
                "tickets": {ticket.id: _new_progress() for ticket in tickets},
                "active": {},
                "integration_sha": None,
                "final_sha": None,
                "release": None,
                "result": None,
                "decision": None,
            },
        )
        state.save()
        return state

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.data["updated_at"] = _now()
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps(self.data, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.path)


def format_summary(state: BatchState, max_lines: int = MAX_SUMMARY_LINES) -> str:
    data = state.data
    tickets = data.get("tickets", {})
    order = list(tickets)
    done = [ticket_id for ticket_id in order if tickets[ticket_id].get("status") == "done"]
    blocked = [ticket_id for ticket_id in order if tickets[ticket_id].get("status") == "blocked"]
    result = data.get("result") or ("SUCCESS" if len(done) == len(order) else "RUNNING")
    sha = data.get("final_sha") or data.get("integration_sha") or "-"
    header = [
        f"Result: {result}",
        f"SHA: {sha}",
        f"Status: {len(done)}/{len(order)} reviewed and integrated",
    ]
    if blocked:
        header.append("Blocked: " + ", ".join(blocked))
    tail = [f"Logs: {state.path}"]
    if data.get("decision"):
        tail.append(f"Decision: {data['decision']}")
    release = data.get("release") or {}
    if release.get("record"):
        tail.append(f"Report: {release['record']}")
    else:
        tail.append(f"Reports: {state.path.parent / 'records'}")
    budget = max(0, max_lines - len(header) - len(tail))
    ticket_lines = []
    truncated = False
    for ticket_id in order:
        progress = tickets[ticket_id]
        if progress.get("status") == "done":
            continue
        if len(ticket_lines) >= budget:
            truncated = True
            break
        reason = progress.get("reason") or ""
        ticket_lines.append(f"- {ticket_id}: {progress.get('status')} {reason}".rstrip())
    if truncated:
        if budget > 0:
            ticket_lines = ticket_lines[: budget - 1] + ["... more tickets omitted"]
        else:
            ticket_lines = []
    lines = header + ticket_lines + tail
    return "\n".join(lines[:max_lines])
