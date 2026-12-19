"""`agy-task.py roles` subcommand: print model role assignments from agents.json."""

from collections import Counter
import json
from pathlib import Path
import sys

from ..agent_config import get_max_parallel_tickets, load_agent_config

NAME = "roles"
SEAT_LIST_ROLES = frozenset({
    "pre_reviewers",
    "round1_reviewers",
    "round1_reviewers_medium",
    "round1_reviewers_low",
    "round1_reviewers_structural",
    "roundtable",
    "roundtable_optional",
})


def register(subparsers) -> None:
    parser = subparsers.add_parser(
        NAME,
        help="Print model role assignments configured in agents.json",
    )
    parser.add_argument(
        "--role",
        default=None,
        help="Print targets for a single role (one agent/model per line)",
    )
    parser.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        default=False,
        help="Output configured roles as JSON",
    )


def _format_targets(name: str, value) -> tuple[int, str]:
    if isinstance(value, str):
        return 1, value
    if not value:
        return 0, "(none)"
    if isinstance(value, dict):
        return len(value), "; ".join(f"{seat} -> {', '.join(targets)}" for seat, targets in value.items())
    if name in SEAT_LIST_ROLES:
        counts = Counter(value)
        return len(value), ", ".join(f"{n}x {target}" for target, n in counts.items())
    return len(value), ", ".join(value)


def cmd_roles(args=None, config_path: Path | None = None) -> int:
    """Print the role assignments configured in agents.json."""
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")

    try:
        cfg = load_agent_config(config_path)
    except (OSError, ValueError) as exc:
        sys.stderr.write(f"Error: {exc}\n")
        sys.exit(2)
    roles = cfg.get("roles", {})
    selected = getattr(args, "role", None) if args is not None else None
    as_json = bool(getattr(args, "as_json", False)) if args is not None else False

    if selected is not None:
        if selected not in roles:
            valid = ", ".join(roles.keys())
            sys.stderr.write(f"Error: Unknown role '{selected}'. Available roles: {valid}\n")
            sys.exit(2)
        value = roles[selected]
        if as_json:
            print(json.dumps(value, ensure_ascii=False, indent=2))
        elif isinstance(value, dict):
            for seat, targets in value.items():
                print(f"{seat} -> {', '.join(targets)}")
        elif isinstance(value, list):
            for target in value:
                print(target)
        else:
            print(value)
        return 0

    if as_json:
        print(json.dumps(roles, ensure_ascii=False, indent=2))
        return 0

    headers = ["role", "seats", "targets"]
    rows = []
    for name, value in roles.items():
        seats, summary = _format_targets(name, value)
        rows.append([name, str(seats), summary])

    widths = [len(h) for h in headers]
    for row in rows:
        for idx, cell in enumerate(row):
            widths[idx] = max(widths[idx], len(cell))

    print(f"{headers[0].ljust(widths[0])}  {headers[1].rjust(widths[1])}  {headers[2]}")
    print(f"{'-' * widths[0]}  {'-' * widths[1]}  {'-' * widths[2]}")
    for name, seats, summary in rows:
        print(f"{name.ljust(widths[0])}  {seats.rjust(widths[1])}  {summary}")
    limit = get_max_parallel_tickets(config_path)
    print(f"\nmax_parallel_tickets: {limit}（同时实施的工单上限）")
    agent_limits = "  ".join(
        f"{name}={info.get('max_parallel')}"
        for name, info in sorted(cfg.get("agents", {}).items())
    )
    print(f"max_parallel: {agent_limits}（各通道同时运行上限，本机可覆盖）")
    return 0


def run(args) -> None:
    cmd_roles(args)
