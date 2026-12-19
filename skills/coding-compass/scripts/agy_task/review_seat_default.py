"""Default model selection for a formal review seat with no registered run."""

from __future__ import annotations

from argparse import Namespace
from pathlib import Path

from .agent_config import load_agent_config
from .review_snapshot import (
    _lineup_for,
    _match_activities,
    _read_activities,
    _safe_id,
    _validate_snapshot,
)
from .run_folders import get_default_runs_dir
from .tickets import parse_ticket


def _seat_target(
    runs_dir: Path,
    *,
    config: dict,
    ticket: object,
    review_sequence: tuple[int, int],
    activity_id: str | None = None,
    risk: str | None = None,
) -> str | None:
    """Return the target for one seat, preferring the opened activity snapshot."""
    k, m = review_sequence
    requested = _safe_id(activity_id) if activity_id is not None else None
    activity = None
    lineup = None
    try:
        activities = _read_activities(Path(runs_dir) / "_review_activities")
        if requested is not None:
            activity = next(
                (item for item in activities if item.get("activity_id") == requested),
                None,
            )
        elif ticket is not None:
            matches = _match_activities(activities, ticket, m, risk)
            activity = matches[0] if len(matches) == 1 else None
        if activity is not None:
            slots = activity.get("slot_runs")
            if isinstance(slots, dict) and str(k) in slots:
                return None
            lineup = _validate_snapshot(activity.get("snapshot")).get("ordered_lineup")
        elif k == 1:
            lineup = _lineup_for(config, risk if risk is not None else "high")
    except ValueError:
        return None
    if not isinstance(lineup, list):
        return None
    if m != len(lineup):
        raise ValueError(f"名单 {len(lineup)} 席，--review {k}/{m} 不符")
    if not 1 <= k <= len(lineup):
        return None
    return str(lineup[k - 1])


def review_seat_model(
    args: Namespace,
    group: str | None,
    review: tuple[int, int] | None,
    purpose: str,
) -> str | None:
    """Return the seat target for a formal review that omitted --agent/--model."""
    if group != "review" or review is None or purpose != "reviewer":
        return None
    if getattr(args, "agent", None) is not None or getattr(args, "model", None) is not None:
        return None
    if getattr(args, "replaces_seat", None):
        return None
    raw_tickets = getattr(args, "ticket", None) or []
    parsed = parse_ticket(raw_tickets[0]) if raw_tickets else None
    ticket = f"{parsed['repo']}#{parsed['number']}" if parsed else None
    runs_dir = (
        Path(args.runs_dir).expanduser().resolve()
        if getattr(args, "runs_dir", None)
        else get_default_runs_dir()
    )
    return _seat_target(
        runs_dir,
        config=load_agent_config(),
        ticket=ticket,
        review_sequence=review,
        activity_id=getattr(args, "review_activity", None),
        risk=getattr(args, "review_risk", None),
    )
