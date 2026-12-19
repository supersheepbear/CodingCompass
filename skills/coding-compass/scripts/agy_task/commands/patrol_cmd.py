"""``agy-task.py patrol``: read-only supervisor gap check."""

import argparse
from pathlib import Path

from ..patrol import run_patrol

NAME = "patrol"


def register(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser(
        NAME,
        help="Compute open slots, roadmap differences and board gaps (read-only)",
    )
    parser.add_argument("--cwd", default=".", help="Project directory (default: current directory)")
    parser.add_argument(
        "--session",
        default=None,
        help="Supervisor session ID (default: CLAUDE_SESSION_ID or CLAUDE_CODE_SESSION_ID)",
    )


def run(args: argparse.Namespace) -> None:
    raise SystemExit(run_patrol(Path(args.cwd), args.session))
