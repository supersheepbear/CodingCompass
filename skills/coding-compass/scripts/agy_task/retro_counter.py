"""Merge counter and periodic-retro reminder state under the runs folder."""

from pathlib import Path

from compass_local import LocalConfigError, load_local_config

from retro_state import (
    COUNTER_SCHEMA_VERSION,
    DEFAULT_EVERY_MERGED,
    REMINDER_TEMPLATE,
    _count,
    clear_suppression,
    now_iso,
    read_counter,
    repo_from_cwd,
    threshold_from_config,
    ticket_repo_key,
    write_counter,
)

from .tickets import parse_ticket


def retro_threshold() -> int:
    """Return retro.every_merged from local config, defaulting to 8; 0 disables."""
    try:
        return threshold_from_config(load_local_config())
    except ValueError as exc:
        raise LocalConfigError(str(exc)) from exc


def _ticket_identity(label: str, repo_hint: str | None) -> tuple[str, str]:
    """Return a stable key and a display label for a ticket argument."""
    parsed = parse_ticket(label)
    if parsed:
        return (
            f"{parsed['repo'].casefold()}#{parsed['number']}",
            f"{parsed['repo']}#{parsed['number']}",
        )
    number = label[1:] if label.startswith("#") else label
    if repo_hint and number.isdigit():
        return (
            f"{repo_hint.casefold()}#{int(number)}",
            f"{repo_hint}#{int(number)}",
        )
    return label.casefold(), label


def record_merged(
    runs_dir: Path,
    tickets: list[str],
    *,
    repo_hint: str | None = None,
    at: str | None = None,
    pr_url: str | None = None,
) -> int:
    """Add only tickets not already counted and return how many were new."""
    labels = [str(ticket).strip() for ticket in tickets or [] if str(ticket).strip()]
    if not labels:
        return 0
    data = read_counter(runs_dir)
    counted = data.get("merged_tickets")
    seen = (
        {str(key).casefold() for key in counted} if isinstance(counted, list) else set()
    )
    new_keys, new_labels = [], []
    for label in labels:
        key, display = _ticket_identity(label, repo_hint)
        if key in seen:
            continue
        seen.add(key)
        new_keys.append(key)
        new_labels.append(display)
    if not new_keys:
        return 0
    merged = [*(counted if isinstance(counted, list) else []), *new_keys]
    stamp = at or now_iso()
    payload = {
        **data,
        "schema_version": COUNTER_SCHEMA_VERSION,
        "count": len(merged),
        "updated_at": stamp,
        "last_merged": new_labels,
        "last_merged_at": stamp,
        "merged_tickets": merged,
    }
    if pr_url:
        payload["last_merged_pr"] = str(pr_url)
    write_counter(runs_dir, payload)
    return len(new_keys)


def mark_retro_done(
    runs_dir: Path, note: str, *, at: str | None = None, cwd: Path | None = None,
) -> dict:
    """Reset the current repo's tickets, restart the 24-hour clock, drop block/skip markers."""
    stamp = at or now_iso()
    data = clear_suppression(read_counter(runs_dir))
    repo = repo_from_cwd(cwd)
    entries = data.get("merged_tickets")
    entries = entries if isinstance(entries, list) else []
    if repo:
        target = repo.strip().casefold()
        remaining = []
        for item in entries:
            key = ticket_repo_key(item)
            if key is not None and key != target:
                remaining.append(item)
    else:
        remaining = list(entries)
    payload = {
        **data,
        "schema_version": COUNTER_SCHEMA_VERSION,
        "count": len(remaining),
        "updated_at": stamp,
        "done_at": stamp,
        "done_note": note,
        "merged_tickets": remaining,
    }
    write_counter(runs_dir, payload)
    return payload


def reminder_line(
    runs_dir: Path, threshold: int, *, repo: str | None = None,
) -> str | None:
    """Return the one-line reminder when the current repo has reached threshold."""
    if threshold <= 0:
        return None
    data = read_counter(runs_dir)
    count = _count(data, repo)
    if count < threshold:
        return None
    return REMINDER_TEMPLATE.format(count=count)


__all__ = [
    "DEFAULT_EVERY_MERGED",
    "mark_retro_done",
    "read_counter",
    "record_merged",
    "reminder_line",
    "retro_threshold",
]
