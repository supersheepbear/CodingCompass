"""`agy-task.py roundtable` subcommand."""
import sys

from ..roundtable import cmd_roundtable

NAME = "roundtable"


def register(subparsers):
    p = subparsers.add_parser(NAME, help="Ask multiple models the same question in parallel")
    p.add_argument("--question", required=True, help="Path to question file")
    p.add_argument("--models", default=None, help="Comma-separated model names (default: roles.roundtable from agents.json)")
    p.add_argument("--why", required=True, help="Reason for running roundtable")
    p.add_argument("--rounds", type=int, default=2, help="Number of rounds (at most 2, default: 2)")
    p.add_argument("--anonymous", action="store_true", default=False, help="Enable anonymous cross-review in round 2")
    p.add_argument(
        "--allow-no-strong",
        action="store_true",
        default=False,
        help="Allow a roundtable without any strong model seat (only for non-money research-tool audits)",
    )
    p.add_argument("--network", action="store_true", default=True, help="Enable network access for codex/opencode seats (enabled by default; agy/pi/commandcode already have network access)")
    p.add_argument("--group", default=None, help="Group name")
    p.add_argument("--ticket", action="append", default=[], help="Tracker ticket(s) (owner/repo#N, repeatable)")
    p.add_argument("--block", default=None, help="Optional block/stage name for segmented repair clock")
    p.add_argument("--id", default=None, help="Roundtable ID")
    p.add_argument("--cwd", default=None, help="Working directory")
    p.add_argument("--timeout", default=None, help="Timeout per worker")
    p.add_argument("--runs-dir", default=None, help="Runs output root directory")


def run(args):
    rc = cmd_roundtable(args)
    if rc:
        sys.exit(rc)
