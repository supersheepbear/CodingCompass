"""Git-ignored file classification, abandon archiving, and write-then-verify helpers."""

from __future__ import annotations

import io
import os
from pathlib import Path
import shutil
import subprocess
import tarfile
import time

from .ship_git import get_git_cmd

ARCHIVE_RETENTION_DAYS = 30

DISPOSABLE_IGNORED_DIRS: frozenset[str] = frozenset({
    ".venv",
    "target",
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
    "node_modules",
    ".mypy_cache",
})


def _one_line(text: str, limit: int = 160) -> str:
    return " ".join((text or "").split())[:limit]


def list_archivable_ignored(wt_path: Path) -> tuple[list[str], str]:
    """List git-ignored entries excluding disposable build/cache dirs."""
    res = subprocess.run(
        [*get_git_cmd(), "-C", str(wt_path), "status", "--porcelain=v1", "--ignored=matching", "-z"],
        check=False,
        capture_output=True,
    )
    if res.returncode != 0:
        err = res.stderr.decode("utf-8", "replace") or res.stdout.decode("utf-8", "replace")
        return [], f"git status --ignored failed: {_one_line(err)}"
    archivable: list[str] = []
    for raw in res.stdout.split(b"\0"):
        if not raw or not raw.startswith(b"!! "):
            continue
        rel = raw[3:].decode("utf-8", "replace")
        parts = Path(rel.rstrip("/")).parts
        if any(part in DISPOSABLE_IGNORED_DIRS for part in parts):
            continue
        archivable.append(rel)
    return sorted(archivable), ""


def archive_destination(runs_dir: Path, repo_name: str, wt_path: Path, head_sha: str | None) -> Path:
    base = runs_dir / "_worktree-archive" / (repo_name or "repo") / wt_path.name
    if not base.exists():
        return base
    suffix = (head_sha or "wt")[:8]
    cand = base.with_name(f"{base.name}-{suffix}")
    idx = 2
    while cand.exists():
        cand = base.with_name(f"{base.name}-{suffix}-{idx}")
        idx += 1
    return cand


def expire_archives(runs_dir: Path, repo_name: str, apply: bool, now: float | None = None) -> list[str]:
    """Return (and on apply, delete) archive entries older than ARCHIVE_RETENTION_DAYS."""
    base = runs_dir / "_worktree-archive" / (repo_name or "repo")
    cutoff = (time.time() if now is None else now) - ARCHIVE_RETENTION_DAYS * 86400.0
    try:
        entries = list(base.iterdir()) if base.is_dir() and not base.is_symlink() else []
    except OSError:
        return []
    expired = []
    for entry in entries:
        try:
            if not entry.is_dir() or entry.is_symlink() or entry.stat().st_mtime >= cutoff:
                continue
        except OSError:
            continue
        if apply:
            try:
                shutil.rmtree(entry)
            except OSError:
                continue
        expired.append(str(entry))
    return expired


def _copy_and_verify_item(src: Path, dst: Path) -> None:
    if src.is_symlink():
        dst.parent.mkdir(parents=True, exist_ok=True)
        link_target = os.readlink(src)
        if dst.exists() or dst.is_symlink():
            dst.unlink()
        os.symlink(link_target, dst)
        if os.readlink(dst) != link_target:
            raise OSError(f"symlink verification failed for {dst}")
        return
    if src.is_dir():
        dst.mkdir(parents=True, exist_ok=True)
        for child in sorted(src.iterdir(), key=lambda p: p.name):
            if child.name in DISPOSABLE_IGNORED_DIRS:
                continue
            _copy_and_verify_item(child, dst / child.name)
        return
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst)
    if not dst.is_file() or dst.stat().st_size != src.stat().st_size:
        raise OSError(f"copied file verification failed for {dst}")


def archive_ignored_entries(wt_path: Path, rel_entries: list[str], dest_dir: Path) -> None:
    dest_dir.mkdir(parents=True, exist_ok=True)
    for rel in rel_entries:
        clean_rel = rel.rstrip("/")
        src = wt_path / clean_rel
        if not src.exists() and not src.is_symlink():
            continue
        _copy_and_verify_item(src, dest_dir / clean_rel)


def _git_bin(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run([*get_git_cmd(), "-C", str(cwd), *args], check=False, capture_output=True)


def _ref_sha(main_wt: Path, ref: str) -> str:
    res = _git_bin(main_wt, "rev-parse", "--verify", f"refs/heads/{ref}^{{commit}}")
    return res.stdout.decode("utf-8", "replace").strip() if res.returncode == 0 else ""


def pick_archive_branch(main_wt: Path, branch: str | None, wt_name: str, head_sha: str) -> str:
    base = f"archive/{branch.removeprefix('archive/')}" if branch else f"archive/{wt_name}-{head_sha[:8]}"
    cand, idx = base, 2
    while (cur := _ref_sha(main_wt, cand)) and cur != head_sha:
        cand = f"{base}-{head_sha[:8]}" if idx == 2 else f"{base}-{head_sha[:8]}-{idx}"
        idx += 1
    return cand


def list_dirty_changes(wt_path: Path) -> tuple[list[str], bytes, str]:
    st = _git_bin(wt_path, "status", "--porcelain=v1", "--untracked-files=all", "-z")
    if st.returncode != 0:
        return [], b"", _one_line((st.stderr or st.stdout).decode("utf-8", "replace"))
    parts, paths, i = st.stdout.split(b"\0"), [], 0
    while i < len(parts):
        raw, i = parts[i], i + 1
        if len(raw) < 4:
            continue
        if b"R" in raw[:2] or b"C" in raw[:2]:
            i += 1
        rel = raw[3:].decode("utf-8", "replace")
        if (wt_path / rel).exists() or (wt_path / rel).is_symlink():
            paths.append(rel)
    diff = _git_bin(wt_path, "diff", "HEAD")
    return sorted(dict.fromkeys(paths)), (diff.stdout if diff.returncode == 0 else b""), ""


def archive_abandoned_worktree(
    main_wt: Path, wt_path: Path, branch: str | None, head_sha: str | None,
    target_sha: str, runs_dir: Path, repo_name: str,
) -> tuple[str, str, bool, str]:
    """Archive unmerged commits to `archive/<branch>` and bundle dirty/ignored files."""
    is_merged = bool(head_sha) and _git_bin(main_wt, "merge-base", "--is-ancestor", head_sha, target_sha).returncode == 0
    arch_br = ""
    if head_sha and not is_merged:
        arch_br = pick_archive_branch(main_wt, branch, wt_path.name, head_sha)
        if not _ref_sha(main_wt, arch_br):
            mk = _git_bin(main_wt, "branch", arch_br, head_sha)
            if mk.returncode != 0:
                return "", "", False, f"archive branch failed: {_one_line((mk.stderr or mk.stdout).decode('utf-8', 'replace'))}"
        if _ref_sha(main_wt, arch_br) != head_sha:
            return "", "", False, f"archive branch verification failed for '{arch_br}'"

    dirty, diff_bytes, d_err = list_dirty_changes(wt_path)
    ignored, i_err = list_archivable_ignored(wt_path)
    if d_err or i_err:
        return arch_br, "", False, f"cannot inspect changes ({d_err or i_err})"
    all_paths, bundle_str = sorted(dict.fromkeys(dirty + ignored)), ""
    if all_paths or diff_bytes:
        dest = archive_destination(runs_dir, repo_name, wt_path, head_sha)
        dest.mkdir(parents=True, exist_ok=True)
        bundle = dest / "changes.tar.gz"
        skip = lambda ti: None if any(p in DISPOSABLE_IGNORED_DIRS for p in Path(ti.name).parts) else ti
        try:
            with tarfile.open(bundle, "w:gz") as tf:
                for rel in all_paths:
                    src = wt_path / (clean := rel.rstrip("/"))
                    if src.exists() or src.is_symlink():
                        tf.add(src, arcname=clean, filter=skip)
                if diff_bytes:
                    info = tarfile.TarInfo("diff.patch")
                    info.size = len(diff_bytes)
                    tf.addfile(info, io.BytesIO(diff_bytes))
            with tarfile.open(bundle, "r:gz") as tf:
                if not tf.getnames():
                    raise OSError("archive bundle is empty")
        except OSError as exc:
            return arch_br, "", False, f"archive bundle failed: {_one_line(str(exc))}"
        bundle_str = str(bundle)
    return arch_br, bundle_str, bool(dirty or diff_bytes), ""
