"""Scoped run history query, formatting, and history CLI subcommand."""

import json
import os
import re
import sys
from pathlib import Path

from .briefs import WORKER_BRIEF_HEADER_END, get_reply_contract, has_worker_brief_header
from .run_folders import get_default_runs_dir, is_reserved_runs_entry
from .tickets import format_ticket_labels


def load_run_history_module():
    """Import and return the shared run_history library package."""
    scripts_dir = str(Path(__file__).resolve().parent.parent)
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import run_history
    return run_history


def _recorded_body_offset(run: dict, turn_num: int) -> int | None:
    if turn_num == 1:
        return run.get("brief_body_offset")
    offsets = run.get("brief_body_offsets")
    return offsets.get(str(turn_num)) if isinstance(offsets, dict) else None


def get_scoped_history(
    run_id: str, runs_dir: Path | str | None = None, *, include_body_offsets: bool = False
) -> dict:
    """Build scoped history for a given run ID using the run_history index.

    Scope rules:
    (a) this run's own turns: brief and reply text with status;
    (b) if the parent is a worker run: that parent run's turn briefs only, never its replies or tool steps;
    (c) the latest reply and status of each worker run whose parent_run_id is this run.
    Excludes siblings, unrelated runs, and supervisor transcript text.
    """
    if runs_dir is None:
        runs_dir = get_default_runs_dir()
    runs_dir = Path(runs_dir).expanduser().resolve()

    rh = load_run_history_module()
    history = rh.build_history(runs_dir=runs_dir)
    runs = history.get("runs", {})

    target_run = runs.get(run_id)
    if not target_run:
        raise KeyError(f"Run '{run_id}' not found in '{runs_dir}'")

    # The index may return compact summaries; CLI history needs full turns.
    # Load only the target and its immediate relatives, preserving stored ticket links.
    def detail(indexed):
        return rh.parse_worker_run(runs_dir / indexed["run_id"]) or indexed

    target_run = detail(target_run)

    # (a) This run's own turns
    own_turns = []
    for t in target_run.get("turns", []):
        own_turns.append({
            "turn_num": t.get("turn_num", 1),
            "brief": t.get("brief", {}).get("text", ""),
            "reply": t.get("reply", {}).get("text", ""),
            "status": t.get("reply", {}).get("status", target_run.get("latest_status", "UNKNOWN")),
        })
        if include_body_offsets:
            own_turns[-1]["brief_body_offset"] = _recorded_body_offset(target_run, t.get("turn_num", 1))

    # (b) Parent worker run's turn briefs only (if parent is a worker run)
    parent_run_id = target_run.get("parent_run_id")
    parent_data = None
    if parent_run_id and parent_run_id in runs:
        parent_worker = detail(runs[parent_run_id])
        parent_briefs = []
        for pt in parent_worker.get("turns", []):
            parent_briefs.append({
                "turn_num": pt.get("turn_num", 1),
                "brief": pt.get("brief", {}).get("text", ""),
            })
            if include_body_offsets:
                parent_briefs[-1]["brief_body_offset"] = _recorded_body_offset(
                    parent_worker, pt.get("turn_num", 1),
                )
        parent_data = {
            "run_id": parent_run_id,
            "title": parent_worker.get("title", parent_run_id),
            "ticket_links": parent_worker.get("ticket_links", []),
            "briefs": parent_briefs,
        }

    # (c) Child runs' latest reply and status
    children = []
    for r_id, r in sorted(runs.items()):
        if r.get("parent_run_id") == run_id:
            r = detail(r)
            c_turns = r.get("turns", [])
            if c_turns:
                latest_t = c_turns[-1]
                children.append({
                    "run_id": r_id,
                    "title": r.get("title", r_id),
                    "turn_num": latest_t.get("turn_num", len(c_turns)),
                    "reply": latest_t.get("reply", {}).get("text", ""),
                    "status": latest_t.get("reply", {}).get("status", r.get("latest_status", "UNKNOWN")),
                    "ticket_links": r.get("ticket_links", []),
                })

    return {
        "run_id": run_id,
        "title": target_run.get("title", run_id),
        "status": target_run.get("latest_status", "UNKNOWN"),
        "ticket_links": target_run.get("ticket_links", []),
        "parent": parent_data,
        "turns": own_turns,
        "children": children,
    }


def truncate_text(text: str, max_chars: int) -> str:
    if not text or max_chars <= 0 or len(text) <= max_chars:
        return text
    return f"{text[:max_chars]}\n... [truncated, {len(text)} total characters]"


def _brief_preview(brief: dict, max_chars: int) -> str:
    """Use the recorded body start, with compatibility for older turn records."""
    text = brief.get("brief", "")
    offset = brief.get("brief_body_offset")
    if max_chars > 0 and type(offset) is int and 0 <= offset <= len(text):
        return truncate_text(text[offset:], max_chars)

    if max_chars <= 0 or not has_worker_brief_header(text):
        return truncate_text(text, max_chars)

    _, end, body = text.partition(f"\n{WORKER_BRIEF_HEADER_END}\n")
    if not end:
        # Older saved briefs ended the header with this instruction and an optional contract.
        legacy_end = re.search(r"^- `## Validation`: breadth: smallest[^\n]*\n", text, re.MULTILINE)
        if legacy_end is None:
            return truncate_text(text, max_chars)
        body = text[legacy_end.end():].lstrip()
        if body.startswith("Reply contract:"):
            body = body.removeprefix(get_reply_contract())

    heading = re.search(r"^## ", body, re.MULTILINE)
    return truncate_text(body[heading.start():] if heading else body.lstrip(), max_chars)


def format_scoped_history_text(scoped: dict, max_chars: int = 1000) -> str:
    lines = []
    run_id = scoped["run_id"]
    status = scoped.get("status", "UNKNOWN")
    title = scoped.get("title", run_id)
    lines.append(f"# Run History: {run_id} ({title}) [status: {status}]")
    ticket_links = scoped.get("ticket_links", [])
    if ticket_links:
        ticket_labels = format_ticket_labels(ticket_links)
        if ticket_labels:
            lines.append(f"Tickets: {', '.join(ticket_labels)}")
    lines.append("")

    parent = scoped.get("parent")
    if parent and parent.get("briefs"):
        p_id = parent["run_id"]
        lines.append(f"## Parent Briefs ({p_id})")
        p_tickets = parent.get("ticket_links", [])
        if p_tickets:
            parent_ticket_labels = format_ticket_labels(p_tickets)
            if parent_ticket_labels:
                lines.append(f"Tickets: {', '.join(parent_ticket_labels)}")
        for b in parent["briefs"]:
            lines.append(f"### Turn {b['turn_num']} Brief")
            lines.append(_brief_preview(b, max_chars))
            lines.append("")

    lines.append(f"## Current Run ({run_id})")
    for t in scoped.get("turns", []):
        t_num = t.get("turn_num", 1)
        t_status = t.get("status", "UNKNOWN")
        lines.append(f"### Turn {t_num} [status: {t_status}]")
        lines.append("#### Brief")
        lines.append(_brief_preview(t, max_chars))
        lines.append("#### Reply")
        lines.append(truncate_text(t.get("reply", ""), max_chars))
        lines.append("")

    children = scoped.get("children", [])
    if children:
        lines.append("## Child Runs")
        for c in children:
            c_id = c["run_id"]
            c_turn = c.get("turn_num", 1)
            c_status = c.get("status", "UNKNOWN")
            lines.append(f"### Child: {c_id} (Turn {c_turn}) [status: {c_status}]")
            c_tickets = c.get("ticket_links", [])
            if c_tickets:
                child_ticket_labels = format_ticket_labels(c_tickets)
                if child_ticket_labels:
                    lines.append(f"Tickets: {', '.join(child_ticket_labels)}")
            lines.append("#### Latest Reply")
            lines.append(truncate_text(c.get("reply", ""), max_chars))
            lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def cmd_history(args):
    """Show scoped run history (delegated to status --history)."""
    setattr(args, "history", True)
    from .status import cmd_status
    return cmd_status(args)
