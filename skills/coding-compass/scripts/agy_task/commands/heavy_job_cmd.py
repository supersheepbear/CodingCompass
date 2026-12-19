"""Queue a heavy command behind the fixed host lease, or inspect lease status."""

import argparse
import json
from pathlib import Path
import sys

import platform_ops

from ..heavy_job import DEFAULT_QUEUE_TIMEOUT, DEFAULT_WAIT_MINUTES, PURPOSES, run_heavy
from ..heavy_job_status import format_status_text, inspect_lease
from ..repair_guard import RepairPhaseRefusal

NAME = "heavy-job"


def register(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser(NAME, help="Run one heavy command under the host-wide lease")
    actions = parser.add_subparsers(dest="heavy_action", required=True)
    run = actions.add_parser("run")
    run.add_argument("--purpose", required=True, choices=PURPOSES)
    wait = run.add_mutually_exclusive_group()
    wait.add_argument("--wait-minutes", type=float, default=None,
                      help=f"Queue wait limit in minutes (default: {DEFAULT_WAIT_MINUTES})")
    wait.add_argument("--queue-timeout", type=float, default=None,
                      help=f"Queue deadline in seconds (legacy alias; default: {DEFAULT_QUEUE_TIMEOUT})")
    run.add_argument("--output-dir", type=Path, help="Write host-idle evidence beside command output")
    run.add_argument("--allow-in-repair", action="store_true", default=False,
                     help="Allow running during repair phase and record an explicit override")
    run.add_argument("--runs-dir", type=Path, default=None, help="Runs root directory for ticket phase lookup")
    run.add_argument("--ticket", default=None, help="Optional owner/repo#N ticket override")
    if not platform_ops.IS_WINDOWS:
        run.add_argument("--cache", choices=("warm", "cold"), default="warm",
                         help="Timing cache state (default: warm, one untimed warm-up)")
    run.add_argument("command", nargs=argparse.REMAINDER)

    status = actions.add_parser("status", help="Show current host lease holder and queued waiters")
    status.add_argument("--format", choices=("text", "json"), default="text", help="Output format (default: text)")


def _resolve_timeout(args: argparse.Namespace) -> float:
    if args.queue_timeout is not None:
        return args.queue_timeout
    if args.wait_minutes is not None:
        return args.wait_minutes * 60.0
    return float(DEFAULT_QUEUE_TIMEOUT)


def run(args: argparse.Namespace) -> None:
    if args.heavy_action == "status":
        info = inspect_lease()
        if args.format == "json":
            print(json.dumps(info, ensure_ascii=False, indent=2))
        else:
            print(format_status_text(info))
        raise SystemExit(0)

    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command:
        raise SystemExit("heavy-job requires -- <command...>")
    try:
        queue_timeout = _resolve_timeout(args)
        common_kw = {
            "purpose": args.purpose,
            "queue_timeout": queue_timeout,
            "output_dir": args.output_dir,
            "allow_in_repair": args.allow_in_repair,
            "runs_dir": args.runs_dir,
            "ticket": args.ticket,
        }
        if not platform_ops.IS_WINDOWS:
            common_kw["cache"] = args.cache
        code = run_heavy(command, **common_kw)
    except KeyboardInterrupt:
        code = 130
    except RepairPhaseRefusal as exc:
        print(f"Refusal: {exc}", file=sys.stderr)
        code = exc.exit_code
    except TimeoutError as exc:
        print(f"Refusal (timeout): {exc}", file=sys.stderr)
        code = 124
    except (OSError, ValueError) as exc:
        print(f"Refusal: {exc}", file=sys.stderr)
        code = 1
    raise SystemExit(code)
