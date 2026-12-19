"""Safe automatic cleanup after a successful `ship --merge`."""

from __future__ import annotations

import os
from pathlib import Path
import re
import subprocess

from .integrate import cleanup_task_worktree_and_branch
from .ship_checks import extract_ticket_number
from .ship_git import get_git_cmd
from .ticket_cleanup import run_ticket_cleanup
from .worktree_inspect import is_desktop_worktree, is_within, one_line, parse_worktree_porcelain


def _ticket_repo(ticket: str) -> str | None:
    prefix = str(ticket).split("#", 1)[0].strip().rstrip("/")
    prefix = re.sub(r"^(?:https?://)?(?:www\.)?github\.com[/:]", "", prefix, flags=re.IGNORECASE)
    return prefix.lower() if re.fullmatch(r"[\w.-]+/[\w.-]+", prefix) else None


def _repo_slug(repo: Path) -> str | None:
    try:
        from git_remotes import resolve_git_github_repo
        return resolve_git_github_repo(repo)
    except Exception:
        return None


def _apply_ticket_cleanups(
    tickets: list[str], repo: Path, target_ref: str, runs_dir: Path | None,
    removed: list[str], kept: list[str], keep_ticket_temp: bool = False,
) -> tuple[bool, set[Path]]:
    repo_slug = _repo_slug(repo)
    resolved = list(dict.fromkeys(
        f"{_ticket_repo(str(t)) or repo_slug}#{int(n)}"
        for t in tickets
        if (n := extract_ticket_number(str(t))) and (_ticket_repo(str(t)) or repo_slug)
    ))
    if not resolved:
        return False, set()
    res = run_ticket_cleanup(
        tickets=resolved, apply=True, abandon=not keep_ticket_temp, discover=not keep_ticket_temp,
        target=target_ref, runs_dir=runs_dir, keep_ticket_temp=keep_ticket_temp,
    )
    handled: set[Path] = set()
    for gc in res["worktree_results"]:
        for i in gc["items"]:
            handled.add(Path(i["path"]).resolve())
            label = f"worktree+branch '{i['branch']}'" if i.get("branch_deleted") else f"worktree '{i.get('branch') or i['path']}'"
            if i["action"] == "removed":
                note = f" (archived -> {i['archive_dir']})" if i.get("archive_dir") else ""
                removed.append(f"{label}{note}")
                if i.get("branch_note"):
                    kept.append(i["branch_note"])
            else:
                kept.append(f"worktree '{i['path']}': {i['reason']}")
    for t in res["temp_items"]:
        name = Path(t["path"]).name
        (removed if t["action"] == "removed" else kept).append(
            f"temp '{name}'" if t["action"] == "removed" else f"temp '{name}': {t['reason']}"
        )
    return True, handled


def cleanup_after_merge(
    repo: Path,
    base_branch: str,
    head_branch: str,
    remote: str = "origin",
    tickets: list[str] | None = None,
    runs_dir: Path | None = None,
    head_sha: str | None = None,
    keep_ticket_temp: bool = False,
) -> str:
    """Clean merged ticket worktrees/temp dirs (or PR head worktree when no tickets).

    Desktop session worktrees (`claude/*` or `.claude/worktrees`) are never touched.
    With `--ticket`, ticket worktrees are archived (`archive/<branch>` plus a change bundle
    under `_worktree-archive`) and removed even if unmerged or dirty, except with
    `keep_ticket_temp` where only merged, clean registered worktrees are removed. Discovery
    covers registered runs and unregistered worktrees under the ticket temp dir or whose
    branch/dir name contains the ticket number (>=100, digit-bounded), skipping worktrees
    used by other tickets' runs or temp dirs.
    """
    orig_repo = Path(repo).resolve()
    git = get_git_cmd()

    def git_in(cwd: Path, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            git + ["-C", str(cwd), *args],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
        )

    init_entries = parse_worktree_porcelain(git_in(orig_repo, "worktree", "list", "--porcelain").stdout)
    main_wt = Path(init_entries[0]["path"]).resolve() if init_entries else orig_repo
    if orig_repo != main_wt and is_within(Path(os.path.realpath(os.getcwd())), orig_repo):
        os.chdir(main_wt)
    git_cwd = main_wt

    def git_run(*args: str) -> subprocess.CompletedProcess:
        return git_in(git_cwd, *args)

    removed: list[str] = []
    kept: list[str] = []

    merged_sha = (head_sha or "").strip()
    if merged_sha:
        push_res = git_run(
            "push",
            f"--force-with-lease=refs/heads/{head_branch}:{merged_sha}",
            remote, "--delete", head_branch,
        )
        if push_res.returncode == 0:
            removed.append(f"remote {remote}/{head_branch}")
        else:
            still_there = git_run("ls-remote", "--heads", remote, head_branch)
            if still_there.returncode == 0 and not still_there.stdout.strip():
                removed.append(f"remote {remote}/{head_branch} (already deleted)")
            else:
                detail = one_line(push_res.stderr or push_res.stdout, 120) or "delete failed"
                kept.append(f"remote {remote}/{head_branch}: {detail}")
    else:
        kept.append(f"remote {remote}/{head_branch}: no merged head SHA; not deleting")

    fetch_res = git_run("fetch", remote, base_branch)
    target_ref = f"refs/remotes/{remote}/{base_branch}" if fetch_res.returncode == 0 else base_branch
    if git_run("rev-parse", "--verify", target_ref).returncode != 0:
        target_ref = base_branch

    ticket_cleanup_ran, handled_wt_paths = _apply_ticket_cleanups(
        tickets or [], git_cwd, target_ref, runs_dir, removed, kept, keep_ticket_temp,
    )

    entries = parse_worktree_porcelain(git_run("worktree", "list", "--porcelain").stdout)
    for index, entry in enumerate(entries):
        registered_path = Path(entry["path"])
        branch = entry.get("branch")
        try:
            path = registered_path.resolve(strict=True)
        except (OSError, RuntimeError) as error:
            reason = "desktop session worktree" if is_desktop_worktree(branch, registered_path) else (
                f"cannot resolve worktree path: {one_line(str(error), 120)}"
            )
            kept.append(f"worktree '{registered_path}': {reason}")
            continue
        if path in handled_wt_paths:
            continue
        if is_desktop_worktree(branch, registered_path, path):
            kept.append(f"worktree '{path}': desktop session worktree")
            continue
        if index == 0:
            kept.append(f"main checkout '{path}'")
            continue
        if path == git_cwd:
            kept.append(f"current worktree '{path}'")
            continue
        if entry.get("detached"):
            kept.append(f"detached HEAD '{path}'")
            continue
        if not branch:
            kept.append(f"no branch '{path}'")
            continue
        if branch == base_branch:
            kept.append(f"base branch '{branch}'")
            continue
        if ticket_cleanup_ran:
            kept.append(f"'{branch}' ({path}): not registered in ticket runs")
            continue
        if branch != head_branch:
            kept.append(f"'{branch}' ({path}): not this PR")
            continue
        if sum(other.get("branch") == branch for other in entries) > 1:
            kept.append(f"'{branch}' ({path}): multiple worktrees use this branch")
            continue
        reason = cleanup_task_worktree_and_branch(
            git_cwd, branch, target_ref=target_ref, approved_worktree=path,
        )
        if reason is None:
            removed.append(f"worktree+branch '{branch}'")
        else:
            kept.append(f"'{branch}': {' '.join(reason.split())}")

    removed_text = f"removed {len(removed)}" + (f" ({'; '.join(removed)})" if removed else "")
    kept_text = f"kept {len(kept)}" + (f" ({'; '.join(kept)})" if kept else "")
    return f"Cleanup: {removed_text}; {kept_text}."
