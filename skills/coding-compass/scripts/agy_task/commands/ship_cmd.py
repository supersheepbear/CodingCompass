"""`agy-task.py ship` subcommand."""

from pathlib import Path
import sys

from ..ship import (
    LARGE_DIFFSTAT_THRESHOLD,
    parse_body_file_or_text,
    ship_commit,
)
from ..ship_checks import add_pr_writer_run_argument


NAME = "ship"


def register(subparsers):
    p = subparsers.add_parser(NAME, help="Verify gates, push branch, create/edit PR; merge only with --merge")
    p.add_argument("--body", default=None, help="PR body text or path to PR body file")
    p.add_argument("--body-file", default=None, help="Path to PR body file")
    p.add_argument("--spec", default=None, help="Spec ticket (defaults to the first --ticket)")
    p.add_argument(
        "--ticket",
        action="append",
        default=[],
        help="Tracker ticket(s) implemented (repeatable, e.g. #70)",
    )
    p.add_argument(
        "--review",
        action="append",
        default=[],
        help="Round-1 and follow-up review run IDs (repeatable; explicit VERDICT required)",
    )
    p.add_argument(
        "--large",
        action="store_true",
        default=False,
        help="Flag change as large (checks configured review lineup and PASS verdicts)",
    )
    p.add_argument(
        "--risk",
        choices=["high", "medium", "low", "structural"],
        default="high",
        help="Risk tier for formal review lineup check (default: high)",
    )
    p.add_argument(
        "--allow-test-growth",
        default=None,
        metavar="REASON",
        help="Skip the test-growth gate and log this reason",
    )
    p.add_argument(
        "--skip-retro",
        default=None,
        metavar="REASON",
        help="Skip the post-bounce/multi-round retro warning and record this reason",
    )
    p.add_argument(
        "--threshold",
        type=int,
        default=LARGE_DIFFSTAT_THRESHOLD,
        help=f"Diffstat line threshold for large change (default: {LARGE_DIFFSTAT_THRESHOLD})",
    )
    p.add_argument("--base", default="main", help="Base branch for PR (default: main)")
    p.add_argument("--branch", default=None, help="Head branch to publish (default: current branch)")
    p.add_argument("--remote", default="origin", help="Git remote (default: origin)")
    p.add_argument("--title", default=None, help="PR title (default: derived from body or branch)")
    p.add_argument("--strategy", default="merge", choices=["merge", "squash", "rebase"], help="PR merge strategy")
    p.add_argument(
        "--merge",
        action="store_true",
        help="Merge the PR when merge permission is granted (see references/gates.md)",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Evaluate every gate, list all blockers, and never push or mutate PR/repo settings",
    )
    p.add_argument(
        "--fix-body-head",
        action="store_true",
        default=False,
        help="Rewrite the PR body HEAD line to this branch's commit when it names another commit",
    )
    p.add_argument("--no-cleanup", action="store_true", help="Keep the remote branch, merged worktrees, and run temp folders")
    p.add_argument(
        "--keep-ticket-open",
        action="store_true",
        default=False,
        help="Accept Refs #N for a same-repo ticket and keep its temp folders after merge (multi-card ticket)",
    )
    p.add_argument("--runs-dir", default=None, help="Runs output root directory")
    p.add_argument("--cwd", default=None, help="Working directory (default: current directory)")
    p.add_argument("--why", default=None, help="Optional reason for shipping")
    add_pr_writer_run_argument(p)


def run(args):
    cwd = Path(args.cwd).resolve() if args.cwd else Path.cwd().resolve()
    body = parse_body_file_or_text(args.body, args.body_file)
    runs_dir = Path(args.runs_dir).resolve() if args.runs_dir else None

    if args.allow_test_growth:
        sys.stderr.write(f"Test-growth override: {args.allow_test_growth}\n")

    rc, msg = ship_commit(
        repo_path=cwd,
        body=body,
        spec=args.spec,
        tickets=args.ticket,
        reviews=args.review,
        is_large=args.large,
        allow_test_growth=args.allow_test_growth,
        threshold=args.threshold,
        base_branch=args.base,
        head_branch=args.branch,
        remote=args.remote,
        title=args.title,
        merge_strategy=args.strategy,
        runs_dir=runs_dir,
        merge=args.merge,
        no_cleanup=args.no_cleanup,
        keep_ticket_open=args.keep_ticket_open,
        dry_run=args.dry_run,
        fix_body_head=args.fix_body_head,
        risk=args.risk,
        skip_retro=args.skip_retro,
        pr_writer_run=args.pr_writer_run,
    )

    if rc != 0:
        # One clear line refusal
        sys.stderr.write(f"{msg.strip()}\n")
        sys.exit(rc)

    print(msg.strip())
    sys.exit(0)
