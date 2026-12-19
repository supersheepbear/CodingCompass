"""`agy-task.py worktree` subcommand (currently `worktree gc`)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

from ..worktree_gc import GCResult, run_worktree_gc

NAME = "worktree"


def format_bytes(size: int) -> str:
    value = float(max(0, size))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024.0 or unit == "TB":
            return f"{int(value)} {unit}" if unit == "B" else f"{value:.2f} {unit}"
        value /= 1024.0
    return f"{size} B"


def format_gc_text(result: GCResult) -> str:
    lines = [
        f"Worktree GC ({result.mode.upper()}): repo={result.repo} target={result.target} ({result.target_sha[:8]})",
        f"Keep rules: {', '.join(result.keep_patterns) if result.keep_patterns else '(none)'}",
    ]
    for item in result.items:
        ref_label = item.branch if item.branch else ("detached" if item.detached else "unknown")
        extra = ""
        if item.action == "removed" and item.branch_deleted:
            extra += f" [branch -d '{item.branch}' deleted]"
        elif item.branch_note:
            extra += f" [{item.branch_note}]"
        if item.archive_files:
            verb = "will archive" if result.mode == "dry-run" else "archived"
            files_preview = ", ".join(item.archive_files)
            extra += f" [{verb} -> {item.archive_dir}: {files_preview}]"
        lines.append(
            f"[{item.action.upper()}] {item.path} | {ref_label} | {format_bytes(item.bytes)} | {item.reason}{extra}"
        )

    candidates = sum(1 for i in result.items if i.action in ("remove", "removed", "failed"))
    kept = sum(1 for i in result.items if i.action == "keep")
    kept_bytes = sum(i.bytes for i in result.items if i.action == "keep")
    if result.mode == "dry-run":
        lines.append(
            f"Summary: Reclaimable {format_bytes(result.reclaimable_bytes)} across {candidates} worktree(s); "
            f"kept {kept} ({format_bytes(kept_bytes)}). Run with --apply to remove."
        )
    else:
        lines.append(
            f"Summary: Removed {result.removed_count}/{candidates} ({format_bytes(result.freed_bytes)} freed), "
            f"failed {result.failed_count}, kept {kept} ({format_bytes(kept_bytes)}), "
            f"branches deleted (-d) {result.branches_deleted}."
        )
    return "\n".join(lines)


def register(subparsers):
    parser = subparsers.add_parser(NAME, help="Manage and safely garbage-collect git worktrees")
    wt_sub = parser.add_subparsers(dest="worktree_action", required=True)

    p_gc = wt_sub.add_parser(
        "gc",
        help="Safely audit or remove merged, clean, idle registered git worktrees",
    )
    mode = p_gc.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run",
        dest="dry_run",
        action="store_true",
        default=False,
        help="Report decisions, reasons, reclaimable space, and files to archive without deleting (default)",
    )
    mode.add_argument(
        "--apply",
        dest="apply",
        action="store_true",
        default=False,
        help="Archive non-cache ignored files, remove eligible worktrees via `git worktree remove`, and safe-delete branches with `-d`",
    )
    p_gc.add_argument("--repo", default=".", help="Path to git repository or worktree (default: current directory)")
    p_gc.add_argument("--target", default=None, help="Target branch/ref to check merge ancestry against (default: main/master)")
    p_gc.add_argument("--runs-dir", default=None, help="Runs directory for active/unread run checks and archive root (default: ~/.agent-runs)")
    p_gc.add_argument(
        "--keep",
        action="append",
        default=[],
        help="Additional keep pattern (substring/glob on dir name, or path fragment with '/'; repeatable)",
    )
    p_gc.add_argument(
        "--keep-config",
        default=None,
        help="Path to JSON keep-rule config (default: <main-worktree>/.worktree-gc.json if present)",
    )
    p_gc.add_argument("--json", dest="as_json", action="store_true", default=False, help="Output machine-readable JSON")


def run(args):
    if getattr(args, "worktree_action", None) != "gc":
        sys.stderr.write("Error: unknown worktree subcommand\n")
        sys.exit(2)
    try:
        result = run_worktree_gc(
            repo=Path(args.repo),
            target=args.target,
            apply=bool(args.apply),
            keep=list(args.keep or []),
            keep_config=Path(args.keep_config) if args.keep_config else None,
            runs_dir=Path(args.runs_dir) if args.runs_dir else None,
        )
    except KeyboardInterrupt:
        sys.stderr.write("Interrupted.\n")
        sys.exit(130)
    except ValueError as exc:
        sys.stderr.write(f"Error: {exc}\n")
        sys.exit(2)

    if args.as_json:
        print(json.dumps(result.to_dict(), indent=2, ensure_ascii=False))
    else:
        print(format_gc_text(result))
    sys.exit(result.exit_code)
