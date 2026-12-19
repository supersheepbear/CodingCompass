"""Safe git worktree garbage collection (`agy-task.py worktree gc`)."""

from __future__ import annotations

import os
import subprocess
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .heavy_job_status import describe_processes
from .run_folders import get_default_runs_dir
from .ship_git import get_git_cmd, safe_delete_merged_branch
from .worktree_archive import (
    archive_abandoned_worktree, archive_destination, archive_ignored_entries,
    expire_archives, list_archivable_ignored, list_dirty_changes, pick_archive_branch,
)
from .worktree_inspect import (
    dir_size_bytes, find_active_pids, find_protected_runs, is_desktop_worktree, is_within,
    load_keep_patterns, match_keep_rule, one_line, parse_worktree_porcelain, TargetRefNotFound,
    scan_live_processes, scan_protected_run_dirs,
)


@dataclass
class WorktreeDecision:
    path: str
    branch: str | None
    detached: bool
    head: str | None
    bytes: int
    action: str
    reason: str
    archive_files: list[str] = field(default_factory=list)
    archive_dir: str = ""
    archive_branch: str = ""
    branch_deleted: bool = False
    branch_note: str = ""


@dataclass
class GCResult:
    mode: str  # "dry-run" | "apply" | "abandon"
    repo: str
    target: str
    target_sha: str
    keep_patterns: list[str]
    items: list[WorktreeDecision]
    reclaimable_bytes: int
    freed_bytes: int
    removed_count: int
    failed_count: int
    branches_deleted: int
    exit_code: int
    expired_archives: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


def _git_run(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [*get_git_cmd(), "-C", str(repo), *args],
        check=False, capture_output=True, text=True, encoding="utf-8", errors="replace",
    )


def resolve_target_ref(repo: Path, target: str | None) -> tuple[str, str]:
    if target:
        candidates = [target]
    else:
        sym = _git_run(repo, "symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD")
        origin_head = sym.stdout.strip() if sym.returncode == 0 else ""
        candidates = list(dict.fromkeys(r for r in (origin_head, "origin/main", "origin/master", "main", "master") if r))
    for ref in candidates:
        res = _git_run(repo, "rev-parse", "--verify", f"{ref}^{{commit}}")
        if res.returncode == 0 and res.stdout.strip():
            return ref, res.stdout.strip()
    if target:
        raise TargetRefNotFound(f"target branch/ref '{target}' not found in repository '{repo}'")
    raise TargetRefNotFound(f"could not auto-detect target branch (tried {', '.join(candidates)}) in '{repo}'; pass --target")


def _process_reason(wt_path: Path, pids: list[int], procs: list[tuple] | None, protected, ended) -> str:
    real = Path(os.path.realpath(wt_path))
    hit = lambda snap: any(any(is_within(p, real) for p in ps) for _r, _s, ps in snap)
    return describe_processes(pids, procs) + ("；所属运行已结束，确认后可手动停止" if hit(ended) and not hit(protected) else "")


def _status_dirty_count(wt_path: Path) -> tuple[bool, int, str]:
    res = _git_run(wt_path, "status", "--porcelain", "--untracked-files=normal")
    if res.returncode != 0:
        return True, 0, f"git status failed: {one_line(res.stderr or res.stdout)}"
    lines = [line for line in res.stdout.splitlines() if line.strip()]
    return bool(lines), len(lines), ""


def _evaluate_entry(
    *, index: int, entry: dict, repo_root: Path, repo_name: str, cwd_path: Path,
    target_ref: str, target_sha: str, target_short: str, keep_patterns: list[str],
    proc_snapshot: list[tuple] | None,
    run_snapshot: list[tuple[str, str, list[Path]]], ended_snapshot: list[tuple[str, str, list[Path]]], runs_dir: Path, abandon: bool = False,
) -> WorktreeDecision:
    raw_path = Path(entry["path"])
    branch, detached, head = entry.get("branch"), bool(entry.get("detached")), entry.get("head")

    def keep(reason: str, size: int = 0, path_str: str | None = None) -> WorktreeDecision:
        return WorktreeDecision(path_str or str(raw_path), branch, detached, head, size, "keep", reason)

    if index == 0:
        return keep("main worktree", dir_size_bytes(raw_path) if raw_path.is_dir() else 0)
    if entry.get("bare"):
        return keep("bare worktree")
    if entry.get("prunable") or not raw_path.exists():
        return keep("missing or prunable directory; skipped (worktree remove requires an existing directory)")
    try:
        resolved = raw_path.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        return keep(f"cannot resolve worktree path: {one_line(str(exc))}")

    size = dir_size_bytes(resolved)
    if entry.get("locked"):
        return keep("worktree is locked", size, str(resolved))
    if resolved == repo_root or is_within(cwd_path, resolved):
        return keep("current worktree", size, str(resolved))
    if matched := match_keep_rule(resolved, branch, keep_patterns):
        return keep(f"protected by keep rule '{matched}'", size, str(resolved))
    if is_desktop_worktree(branch, raw_path, resolved):
        return keep("desktop session worktree", size, str(resolved))
    if branch and branch == target_short:
        return keep(f"checked out on target branch '{target_short}'", size, str(resolved))

    head_sha = head
    if not head_sha:
        hr = _git_run(resolved, "rev-parse", "--verify", "HEAD^{commit}")
        head_sha = hr.stdout.strip() if hr.returncode == 0 else None
    if not head_sha:
        return keep("cannot resolve HEAD commit", size, str(resolved))
    is_merged = _git_run(repo_root, "merge-base", "--is-ancestor", head_sha, target_sha).returncode == 0
    if not abandon:
        if not is_merged:
            return keep(f"HEAD {head_sha[:8]} is not merged into {target_ref}", size, str(resolved))
        dirty, count, err = _status_dirty_count(resolved)
        if err or dirty:
            return keep(f"dirty working tree ({err or f'{count} uncommitted/untracked item(s)'})", size, str(resolved))

    pids = find_active_pids(resolved, proc_snapshot)
    if pids is None:
        return keep("cannot inspect active processes on this host", size, str(resolved))
    if pids:
        detail = _process_reason(resolved, pids, proc_snapshot, run_snapshot, ended_snapshot)
        return keep(f"active process(es) inside directory ({detail})", size, str(resolved))
    active_runs = find_protected_runs(resolved, run_snapshot)
    if active_runs:
        return keep(f"used by active/unread worker run(s): {', '.join(active_runs[:5])}", size, str(resolved))

    arch_files, arch_err = list_archivable_ignored(resolved)
    if arch_err:
        return keep(f"cannot inspect ignored files ({arch_err})", size, str(resolved))
    arch_br = ""
    if abandon:
        dirty_p, diff_b, d_err = list_dirty_changes(resolved)
        if d_err:
            return keep(f"cannot inspect changes ({d_err})", size, str(resolved))
        arch_br = "" if is_merged else pick_archive_branch(repo_root, branch, resolved.name, head_sha)
        arch_dir = str(archive_destination(runs_dir, repo_name, resolved, head_sha) / "changes.tar.gz") if (dirty_p or diff_b or arch_files) else ""
        notes = ([f"archive branch '{arch_br}'"] if arch_br else []) + (["bundle changes"] if arch_dir else [])
        reason = "abandon" + (f" ({', '.join(notes)})" if notes else f" (merged into {target_ref}, clean)")
        return WorktreeDecision(str(resolved), branch, detached, head_sha, size, "remove", reason, arch_files, arch_dir, arch_br)

    arch_dir = str(archive_destination(runs_dir, repo_name, resolved, head_sha)) if arch_files else ""
    return WorktreeDecision(
        str(resolved), branch, detached, head_sha, size, "remove",
        f"merged into {target_ref}, clean, no active processes or runs", arch_files, arch_dir,
    )


def _recheck_before_remove(
    *, wt_path: Path, repo_root: Path, target_ref: str, target_sha: str, target_short: str,
    scanner: Callable[[], list[tuple] | None], runs_dir: Path, ended_snapshot: list[tuple[str, str, list[Path]]], abandon: bool = False,
) -> str | None:
    if not wt_path.is_dir():
        return "skipped on apply: directory no longer exists"
    proc_snapshot = scanner()
    live_pids = find_active_pids(wt_path, proc_snapshot)
    if live_pids is None or live_pids:
        detail = "cannot inspect active processes" if live_pids is None else _process_reason(wt_path, live_pids, proc_snapshot, scan_protected_run_dirs(runs_dir), ended_snapshot)
        return f"skipped on apply: active process ({detail})"
    active_runs = find_protected_runs(wt_path, scan_protected_run_dirs(runs_dir))
    if active_runs:
        return f"skipped on apply: used by active/unread worker run(s): {', '.join(active_runs[:5])}"
    br_res = _git_run(wt_path, "symbolic-ref", "--quiet", "--short", "HEAD")
    cur_br = br_res.stdout.strip() if br_res.returncode == 0 else None
    if is_desktop_worktree(cur_br, wt_path):
        return "skipped on apply: desktop session worktree"
    if cur_br and cur_br == target_short:
        return f"skipped on apply: checked out on target branch '{target_short}'"
    head_res = _git_run(wt_path, "rev-parse", "--verify", "HEAD^{commit}")
    if head_res.returncode != 0 or not head_res.stdout.strip():
        return "skipped on apply: cannot resolve current HEAD commit"
    if not abandon:
        current_head = head_res.stdout.strip()
        if _git_run(repo_root, "merge-base", "--is-ancestor", current_head, target_sha).returncode != 0:
            return f"skipped on apply: HEAD {current_head[:8]} is not merged into {target_ref}"
        dirty, count, err = _status_dirty_count(wt_path)
        if err or dirty:
            return f"skipped on apply: dirty working tree ({err or f'{count} item(s)'})"
    return None


def run_worktree_gc(
    *,
    repo: Path,
    target: str | None = None,
    apply: bool = False,
    keep: list[str] | None = None,
    keep_config: Path | None = None,
    runs_dir: Path | None = None,
    process_scanner=None,
    only_paths: set[Path] | None = None,
    abandon: bool = False,
) -> GCResult:
    repo_arg = Path(repo).expanduser()
    if not repo_arg.is_dir():
        raise ValueError(f"repository directory not found: {repo_arg}")
    top_res = _git_run(repo_arg, "rev-parse", "--show-toplevel")
    if top_res.returncode != 0 or not top_res.stdout.strip():
        raise ValueError(f"not a git repository: {repo_arg}")
    repo_root = Path(top_res.stdout.strip()).resolve()
    cwd_path = Path(os.path.realpath(os.getcwd()))
    resolved_runs_dir = (Path(runs_dir) if runs_dir else get_default_runs_dir()).expanduser().resolve()

    target_ref, target_sha = resolve_target_ref(repo_root, target)
    target_short = target_ref.removeprefix("refs/heads/").removeprefix("refs/remotes/")
    if target_short.startswith("origin/") or target_ref.startswith("refs/remotes/"):
        target_short = target_short.split("/", 1)[-1]

    list_res = _git_run(repo_root, "worktree", "list", "--porcelain")
    if list_res.returncode != 0:
        raise ValueError(f"git worktree list failed: {one_line(list_res.stderr or list_res.stdout)}")
    entries = parse_worktree_porcelain(list_res.stdout)
    main_wt = Path(entries[0]["path"]).resolve() if entries else repo_root
    repo_name = main_wt.name or "repo"
    keep_patterns = load_keep_patterns(main_wt, keep, keep_config)

    scanner = process_scanner or scan_live_processes
    proc_snapshot = scanner()
    all_runs = scan_protected_run_dirs(resolved_runs_dir, include_ended=True)
    run_snapshot = [run for run in all_runs if run[1] != "ENDED"]
    ended_snapshot = [run for run in all_runs if run[1] == "ENDED"]
    filter_paths = {Path(os.path.realpath(p)) for p in only_paths} if only_paths is not None else None
    items = [
        _evaluate_entry(
            index=idx, entry=entry, repo_root=repo_root, repo_name=repo_name, cwd_path=cwd_path,
            target_ref=target_ref, target_sha=target_sha, target_short=target_short,
            keep_patterns=keep_patterns, proc_snapshot=proc_snapshot,
            run_snapshot=run_snapshot, ended_snapshot=ended_snapshot, runs_dir=resolved_runs_dir, abandon=abandon,
        )
        for idx, entry in enumerate(entries)
        if filter_paths is None or Path(os.path.realpath(entry["path"])) in filter_paths
    ]

    reclaimable = sum(item.bytes for item in items if item.action == "remove")
    expired = expire_archives(resolved_runs_dir, repo_name, apply)
    if not apply:
        return GCResult(
            "dry-run", str(repo_root), target_ref, target_sha, keep_patterns,
            items, reclaimable, 0, 0, 0, 0, 0, expired_archives=expired,
        )

    branch_usage: dict[str, int] = {}
    for entry in entries:
        if br := entry.get("branch"):
            branch_usage[br] = branch_usage.get(br, 0) + 1

    freed = removed = failed = branches_deleted = 0
    for item in items:
        if item.action != "remove":
            continue
        wt_path = Path(item.path)
        skip_reason = _recheck_before_remove(
            wt_path=wt_path, repo_root=repo_root, target_ref=target_ref, target_sha=target_sha,
            target_short=target_short, scanner=scanner, runs_dir=resolved_runs_dir, ended_snapshot=ended_snapshot, abandon=abandon,
        )
        if skip_reason:
            item.action, item.reason, item.archive_files, item.archive_dir, item.archive_branch = "keep", skip_reason, [], "", ""
            continue

        force_rm = False
        if abandon:
            head_now = _git_run(wt_path, "rev-parse", "--verify", "HEAD^{commit}").stdout.strip() or item.head
            item.head = head_now
            arch_br, bundle_str, force_rm, err = archive_abandoned_worktree(
                repo_root, wt_path, item.branch, head_now, target_sha, resolved_runs_dir, repo_name,
            )
            item.archive_branch, item.archive_dir = arch_br, bundle_str
            if err:
                item.action, item.reason, failed = "failed", err, failed + 1
                continue
        else:
            arch_files, arch_err = list_archivable_ignored(wt_path)
            if arch_err:
                item.action, item.reason, failed = "failed", f"archive inspection failed: {arch_err}", failed + 1
                continue
            item.archive_files = arch_files
            if arch_files:
                dest = archive_destination(resolved_runs_dir, repo_name, wt_path, item.head)
                try:
                    archive_ignored_entries(wt_path, arch_files, dest)
                except OSError as exc:
                    item.action, item.reason, failed = "failed", f"archive ignored files failed: {one_line(str(exc))}", failed + 1
                    continue
                item.archive_dir = str(dest)
            else:
                item.archive_dir = ""

        rm_args = ["worktree", "remove", "--force", str(wt_path)] if force_rm else ["worktree", "remove", str(wt_path)]
        rm_res = _git_run(repo_root, *rm_args)
        if rm_res.returncode != 0:
            item.action, item.reason, failed = "failed", f"git worktree remove failed: {one_line(rm_res.stderr or rm_res.stdout)}", failed + 1
            continue

        item.action, removed, freed = "removed", removed + 1, freed + item.bytes
        if abandon:
            item.reason = "abandoned" + (f" (saved {item.archive_branch})" if item.archive_branch else "")
        if item.branch:
            branch_usage[item.branch] = max(0, branch_usage.get(item.branch, 1) - 1)
            if item.branch != target_short and branch_usage[item.branch] == 0:
                if item.archive_branch and item.head:
                    ver = _git_run(repo_root, "rev-parse", "--verify", f"refs/heads/{item.archive_branch}^{{commit}}")
                    if ver.returncode == 0 and ver.stdout.strip() == item.head:
                        upd = _git_run(repo_root, "update-ref", "-d", f"refs/heads/{item.branch}", item.head)
                        deleted, note = (upd.returncode == 0), ("" if upd.returncode == 0 else one_line(upd.stderr or upd.stdout))
                    else:
                        deleted, note = False, f"branch '{item.branch}' kept: archive branch mismatch"
                else:
                    deleted, note = safe_delete_merged_branch(repo_root, item.branch, target_ref)
                if deleted:
                    item.branch_deleted, branches_deleted = True, branches_deleted + 1
                else:
                    item.branch_note = note

    return GCResult(
        "abandon" if abandon else "apply", str(repo_root), target_ref, target_sha, keep_patterns,
        items, reclaimable, freed, removed, failed, branches_deleted, 1 if failed > 0 else 0,
        expired_archives=expired,
    )
