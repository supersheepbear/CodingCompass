"""`agy-task.py cleanup`: per-ticket worktree and temp directory cleanup."""

from __future__ import annotations

import json
from pathlib import Path
import sys

from ..ticket_cleanup import run_ticket_cleanup
from .worktree_cmd import format_bytes

NAME = "cleanup"


def register(subparsers):
    p = subparsers.add_parser(NAME, help="Audit, clean, or abandon a ticket's worktrees and temp directories")
    p.add_argument("--ticket", action="append", required=True, help="Ticket (owner/repo#N, repeatable)")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", default=False, help="Preview without deleting (default)")
    mode.add_argument("--apply", action="store_true", default=False, help="Remove eligible merged worktrees and temp dirs")
    p.add_argument("--abandon", action="store_true", default=False, help="Archive unmerged commits/changes and remove abandoned ticket worktrees")
    p.add_argument("--target", default=None, help="Target branch/ref (default: origin/main or main)")
    p.add_argument("--runs-dir", default=None, help="Runs root directory")
    p.add_argument("--keep", action="append", default=[], help="Extra keep pattern for worktree gc")
    p.add_argument("--keep-config", default=None, help="Keep-rule JSON config for worktree gc")
    p.add_argument("--json", dest="as_json", action="store_true", default=False, help="JSON output")


def run(args):
    do_apply = bool(args.apply) or (bool(args.abandon) and not bool(args.dry_run))
    try:
        res = run_ticket_cleanup(
            tickets=list(args.ticket or []), apply=do_apply, abandon=bool(args.abandon), target=args.target,
            runs_dir=Path(args.runs_dir) if args.runs_dir else None,
            keep=list(args.keep or []), keep_config=Path(args.keep_config) if args.keep_config else None,
        )
    except KeyboardInterrupt:
        sys.exit(130)
    except ValueError as exc:
        sys.stderr.write(f"Error: {exc}\n")
        sys.exit(2)
    if args.as_json:
        print(json.dumps(res, indent=2, ensure_ascii=False))
    else:
        lines = [f"Ticket Cleanup ({res['mode'].upper()}): {', '.join(res['tickets'])} | runs={len(res['matched_runs'])}"]
        for gc in res["worktree_results"]:
            for i in gc["items"]:
                extra = f" [branch -d '{i['branch']}']" if i.get("branch_deleted") else (f" [{i['branch_note']}]" if i.get("branch_note") else "")
                if i.get("archive_branch"):
                    extra += f" [archive:{i['archive_branch']}]"
                if i.get("archive_dir"):
                    extra += f" [bundle:{i['archive_dir']}]"
                lines.append(f"  [WT:{i['action'].upper()}] {i['path']} | {format_bytes(i['bytes'])} | {i['reason']}{extra}")
        for t in res["temp_items"]:
            lines.append(f"  [TEMP:{t['action'].upper()}] {t['path']} | {format_bytes(t['bytes'])} | {t['reason']}")
        if res.get("temp_note"):
            lines.append(f"Warning: {res['temp_note']}")
        if res.get("skipped_count"):
            lines.append(f"Warning: {res['skipped_count']} repo(s) skipped; ticket not marked cleaned")
        print("\n".join(lines if len(lines) > 1 else lines + ["  (nothing to clean)"]))
    sys.exit(res["exit_code"])
