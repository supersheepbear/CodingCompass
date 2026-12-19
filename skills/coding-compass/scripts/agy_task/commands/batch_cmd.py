"""`agy-task.py batch` subcommand."""

from pathlib import Path
import sys

from ..batch import (
    BatchError,
    BatchOptions,
    DEFAULT_FULL_TEST_CMD,
    DEFAULT_MAX_PARALLEL,
    ManifestError,
    run_batch,
)
from ..tickets import parse_timeout

NAME = "batch"


def register(subparsers):
    parser = subparsers.add_parser(
        NAME,
        help="Run a batch manifest: dependency gates, integration, independent review, one repair, frozen-SHA validation",
    )
    sub = parser.add_subparsers(dest="batch_command", required=True)
    run_parser = sub.add_parser("run", help="Advance a batch manifest; resumable and stops only at gates")
    run_parser.add_argument("manifest", help="JSON array of {id,title,brief,deps,reviewers}; files come from brief line 3")
    run_parser.add_argument("--spec", default=None, help="Single issue owner/repo#N linked to every slice with --ticket")
    run_parser.add_argument("--worktree", required=True, help="Integration worktree already checked out on --into")
    run_parser.add_argument("--into", required=True, help="Integration branch (never task/*)")
    run_parser.add_argument(
        "--worktree-root",
        default=None,
        help="Task worktree root (default: under the state directory, outside the repo)",
    )
    run_parser.add_argument(
        "--agent",
        default=None,
        help="Worker agent (default: roles.worker from agents.json)",
    )
    run_parser.add_argument(
        "--model",
        default=None,
        help="Worker model (default: roles.worker from agents.json)",
    )
    run_parser.add_argument(
        "--max-parallel",
        type=int,
        default=DEFAULT_MAX_PARALLEL,
        help=f"Total active workers+reviewers+validation (default: {DEFAULT_MAX_PARALLEL}; agent and profile limits also apply)",
    )
    run_parser.add_argument(
        "--state-file",
        default=None,
        help="Resumable state file (default: <runs-dir>/_batch/<batch>/state.json)",
    )
    run_parser.add_argument(
        "--probe-cmd",
        default=None,
        help="Relevant-subset probe command run on the frozen SHA (default: skipped)",
    )
    run_parser.add_argument(
        "--smoke-cmd",
        default=None,
        help="Smoke command run after the probe on the frozen SHA (default: skipped)",
    )
    run_parser.add_argument(
        "--full-test-cmd",
        default=DEFAULT_FULL_TEST_CMD,
        help=f"Final full test, run once per frozen SHA (default: {DEFAULT_FULL_TEST_CMD})",
    )
    run_parser.add_argument("--runs-dir", default=None, help="Runs root (default: AGY_TASK_RUNS_DIR or ~/.agent-runs)")
    run_parser.add_argument("--wait-timeout", default=None, help="Optional per-wait timeout (e.g. 90m)")
    run_parser.add_argument("--verbose", action="store_true", default=False, help="Show validation command output")


def run(args):
    if getattr(args, "batch_command", None) != "run":
        sys.stderr.write("Error: expected 'batch run <manifest.json>'\n")
        sys.exit(2)

    try:
        wait_timeout = parse_timeout(args.wait_timeout)
    except Exception:
        sys.stderr.write("Error: invalid --wait-timeout\n")
        sys.exit(2)

    options = BatchOptions(
        manifest=Path(args.manifest).resolve(),
        worktree=Path(args.worktree).resolve(),
        into=args.into,
        spec=args.spec,
        worktree_root=Path(args.worktree_root).resolve() if args.worktree_root else None,
        agent=args.agent,
        model=args.model,
        max_parallel=args.max_parallel,
        state_file=Path(args.state_file).resolve() if args.state_file else None,
        probe_cmd=args.probe_cmd,
        smoke_cmd=args.smoke_cmd,
        full_test_cmd=args.full_test_cmd,
        runs_dir=Path(args.runs_dir).resolve() if args.runs_dir else None,
        wait_timeout=wait_timeout,
        verbose=args.verbose,
    )
    try:
        code, summary = run_batch(options)
    except ManifestError as exc:
        print("Result: REFUSED")
        for line in exc.errors[:12]:
            print(f"- {line}")
        sys.exit(2)
    except BatchError as exc:
        print("Result: BLOCKED")
        print(f"Decision: {exc}")
        sys.exit(2)
    print(summary)
    sys.exit(code)
