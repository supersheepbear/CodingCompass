"""`agy-task.py retro-done`: clear the periodic-retro merge counter."""

import sys
from pathlib import Path

from ..retro_counter import mark_retro_done
from ..run_folders import get_default_runs_dir

NAME = "retro-done"


def register(subparsers):
    parser = subparsers.add_parser(
        NAME, help="Reset the periodic-retro merge counter after a retro is done"
    )
    parser.add_argument(
        "--note", required=True, help="Link to the retro review comment"
    )
    parser.add_argument("--runs-dir", default=None, help="Runs root directory")


def run(args):
    note = str(args.note or "").strip()
    if not note:
        sys.stderr.write(
            "Error: --note must be a non-empty link to the retro comment\n"
        )
        sys.exit(2)
    runs_dir = (
        Path(args.runs_dir).expanduser().resolve()
        if args.runs_dir
        else get_default_runs_dir()
    )
    try:
        payload = mark_retro_done(runs_dir, note)
    except OSError as exc:
        sys.stderr.write(f"Error: could not write retro counter: {exc}\n")
        sys.exit(1)
    print(f"Retro done: count reset to 0 at {payload['done_at']}")
