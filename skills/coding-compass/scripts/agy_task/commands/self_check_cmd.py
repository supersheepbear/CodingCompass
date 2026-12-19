"""Run or verify project-declared self-check receipts for ship."""

import argparse
import subprocess
import sys
from pathlib import Path

from ..heavy_job import DEFAULT_WAIT_MINUTES
from ..repair_guard import RepairPhaseRefusal
from ..self_check import check_self_check_records, run_and_record_self_check
from ..ship_git import get_git_branch_sha

NAME = "self-check"


def register(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser(
        NAME,
        help="Run a project-declared self-check and record a commit-scoped receipt, or verify receipts with --check",
    )
    parser.add_argument("--cwd", type=Path, default=None, help="Repository/worktree path (default: current directory)")
    parser.add_argument("--name", default=None, help="Declared self-check rule name to run and record")
    parser.add_argument("--cmd", default=None, help="Optional shell command override (defaults to configured rule command)")
    parser.add_argument("--check", action="store_true", default=False,
                        help="Read-only check: verify all changed declared paths have valid receipts for HEAD")
    parser.add_argument("--base", default="main", help="Base branch for changed-path comparison (default: main)")
    parser.add_argument("--commit", default="HEAD", help="Target commit ref for --check (default: HEAD)")
    parser.add_argument("--heavy", action="store_true", default=False,
                        help="Acquire the host heavy-job lease while running the self-check")
    parser.add_argument("--wait-minutes", type=float, default=DEFAULT_WAIT_MINUTES,
                        help=f"Queue wait limit in minutes when --heavy is set (default: {DEFAULT_WAIT_MINUTES})")
    parser.add_argument("--allow-in-repair", action="store_true", default=False,
                        help="Allow --heavy during repair phase and record an explicit override")
    parser.add_argument("--runs-dir", type=Path, default=None, help="Runs root directory for --heavy repair lookup")
    parser.add_argument("--ticket", default=None, help="Optional owner/repo#N ticket override for --heavy")


def run(args: argparse.Namespace) -> None:
    cwd = (args.cwd.expanduser().resolve() if args.cwd else Path.cwd().resolve())

    if args.check:
        try:
            commit_sha = get_git_branch_sha(cwd, args.commit)
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            sys.stderr.write(f"Refusal: Failed to resolve commit '{args.commit}': {exc}\n")
            sys.exit(1)
        ok, msg = check_self_check_records(cwd, args.base, commit_sha)
        if not ok:
            sys.stderr.write(f"{msg.strip()}\n")
            sys.exit(1)
        print(f"Self-check gate OK for commit {commit_sha}")
        sys.exit(0)

    if not args.name:
        sys.stderr.write("Refusal: --name is required unless --check is set\n")
        sys.exit(2)

    try:
        rc, msg = run_and_record_self_check(
            cwd,
            name=args.name,
            command=args.cmd,
            base_branch=args.base,
            use_heavy_lease=bool(args.heavy),
            wait_minutes=args.wait_minutes,
            allow_in_repair=bool(args.allow_in_repair),
            runs_dir=args.runs_dir,
            ticket=args.ticket,
        )
    except RepairPhaseRefusal as exc:
        sys.stderr.write(f"Refusal: {exc}\n")
        sys.exit(exc.exit_code)
    except TimeoutError as exc:
        sys.stderr.write(f"Refusal (timeout): self-check was not launched: {exc}\n")
        sys.exit(124)

    if rc != 0:
        sys.stderr.write(f"{msg.strip()}\n")
        sys.exit(rc)
    print(msg.strip())
    sys.exit(0)
