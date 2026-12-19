"""Per-turn and ticket-baseline git diff classification via commit-range numstat."""

import hashlib
import os
from pathlib import Path
import re
import subprocess

_CATEGORY_ORDER = ("src", "tests", "tools", "other")


def _run_git(cwd: Path, args: list[str], *, text: bool = True) -> subprocess.CompletedProcess:
    kwargs: dict = {"capture_output": True, "text": text, "timeout": 10, "check": False}
    if text:
        kwargs["encoding"] = "utf-8"
        kwargs["errors"] = "replace"
    return subprocess.run(["git", "-C", str(cwd), *args], **kwargs)


def _parse_gitfile(dot_git: Path) -> Path | None:
    try:
        first_line = dot_git.read_text(encoding="utf-8", errors="replace").splitlines()[0].strip()
    except (OSError, IndexError):
        return None
    if not first_line.lower().startswith("gitdir:"):
        return None
    raw = first_line[len("gitdir:"):].strip()
    if not raw:
        return None
    target = Path(raw)
    if not target.is_absolute():
        target = dot_git.parent / target
    try:
        return target.resolve()
    except OSError:
        return None


def is_main_worktree(cwd: Path) -> bool:
    """Return True when cwd is inside a non-bare git repository's main worktree."""
    try:
        resolved = cwd.resolve()
    except OSError:
        return False
    for candidate in (resolved, *resolved.parents):
        if candidate.name == ".git" and (candidate / "HEAD").is_file():
            return False
        dot_git = candidate / ".git"
        if dot_git.is_dir():
            if (dot_git / "HEAD").is_file():
                return True
            continue
        if dot_git.is_file():
            git_dir = _parse_gitfile(dot_git)
            if git_dir is None or not (git_dir / "HEAD").is_file():
                return False
            # Linked worktrees always have a `commondir` file pointing back to the main .git dir.
            return not (git_dir / "commondir").is_file()
    return False


def _norm_rel(path: str) -> str:
    norm = path.replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    return norm.lstrip("/")


def _file_wt_sha256(path: Path) -> str | None:
    try:
        if path.is_symlink():
            target = os.readlink(path)
            return "symlink:" + hashlib.sha256(target.encode("utf-8", errors="surrogateescape")).hexdigest()
        if not path.is_file():
            return None
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def fingerprint_repo_paths(cwd: Path, paths: list[str]) -> dict[str, dict[str, str | None]]:
    """Return {repo_rel_path: {'wt_sha256': ..., 'index_sha': ...}} for the given paths."""
    norm_paths = sorted({_norm_rel(p) for p in paths if p})
    if not norm_paths:
        return {}
    try:
        top = _run_git(cwd, ["rev-parse", "--show-toplevel"])
    except Exception:
        return {}
    if top.returncode != 0 or not top.stdout.strip():
        return {}
    repo_root = Path(top.stdout.strip()).resolve()
    index_shas: dict[str, str] = {}
    try:
        specs = [f":(literal,top){p}" for p in norm_paths]
        ls = _run_git(cwd, ["ls-files", "--stage", "-z", "--", *specs], text=False)
        if ls.returncode == 0 and ls.stdout:
            for rec in ls.stdout.decode("utf-8", errors="replace").split("\0"):
                if "\t" not in rec:
                    continue
                meta, rel = rec.split("\t", 1)
                parts = meta.split()
                if len(parts) >= 2:
                    rel_norm = _norm_rel(rel)
                    sha = parts[1]
                    stage = parts[2] if len(parts) >= 3 else "0"
                    prev = index_shas.get(rel_norm)
                    index_shas[rel_norm] = f"{prev},{stage}:{sha}" if prev else f"{stage}:{sha}"
    except Exception:
        pass
    return {
        p: {
            "wt_sha256": _file_wt_sha256(repo_root / p),
            "index_sha": index_shas.get(p),
        }
        for p in norm_paths
    }


def capture_start_dirty_snapshot(cwd: Path, *, ignore: tuple[str, ...] = ()) -> dict:
    """Capture pre-existing untracked and dirty tracked files (with fingerprints) at turn start."""
    from .backends.commit import parse_porcelain_entries

    try:
        st = _run_git(cwd, ["status", "--porcelain", "-uall"])
    except Exception:
        return {}
    if st.returncode != 0 or not st.stdout.strip():
        return {}
    ignored = {_norm_rel(p) for p in ignore}
    untracked: set[str] = set()
    tracked_xy: dict[str, str] = {}
    for x, y, paths in parse_porcelain_entries(st.stdout):
        xy = f"{x}{y}"
        for p in paths:
            if p in ignored:
                continue
            if xy == "??":
                untracked.add(p)
            else:
                tracked_xy[p] = xy
    all_paths = sorted(untracked | set(tracked_xy))
    if not all_paths:
        return {}
    fps = fingerprint_repo_paths(cwd, sorted(tracked_xy))
    tracked_map = {
        p: {"xy": tracked_xy[p], **fps.get(p, {"wt_sha256": None, "index_sha": None})}
        for p in sorted(tracked_xy)
    }
    return {
        "version": 2,
        "paths": all_paths,
        "untracked": sorted(untracked),
        "tracked": tracked_map,
    }


def capture_dirty_paths(cwd: Path, *, ignore: tuple[str, ...] = ()) -> list[str]:
    """Return sorted repo-relative dirty paths for cwd, or [] if not a git repo."""
    from .backends.commit import parse_porcelain_entries

    try:
        st = _run_git(cwd, ["status", "--porcelain", "-uall"])
    except Exception:
        return []
    if st.returncode != 0 or not st.stdout.strip():
        return []
    ignored = {_norm_rel(p) for p in ignore}
    found: set[str] = set()
    for _x, _y, paths in parse_porcelain_entries(st.stdout):
        for p in paths:
            if p not in ignored:
                found.add(p)
    return sorted(found)


def capture_turn_baseline_state(cwd: Path) -> tuple[str | None, bool]:
    """Capture HEAD SHA and whether the worktree already had uncommitted changes."""
    try:
        res = _run_git(cwd, ["rev-parse", "HEAD"])
        sha = res.stdout.strip() if res.returncode == 0 and res.stdout.strip() else None
    except Exception:
        sha = None
    dirty = False
    try:
        st = _run_git(cwd, ["status", "--porcelain"])
        dirty = st.returncode == 0 and bool(st.stdout.strip())
    except Exception:
        pass
    return sha, dirty


def resolve_baseline_ref(cwd: Path, text: str = "") -> tuple[str | None, str]:
    """Resolve baseline SHA and a human-readable source label."""
    if match := re.search(r"^\s*Baseline:\s*([^\s`]+)", text or "", re.MULTILINE | re.IGNORECASE):
        cand = match.group(1)
        try:
            res = _run_git(cwd, ["rev-parse", "--verify", f"{cand}^{{commit}}"])
            if res.returncode == 0 and res.stdout.strip():
                return res.stdout.strip(), f"Baseline {cand}"
        except Exception:
            pass
    for branch in ("origin/main", "main", "origin/master", "master"):
        try:
            res = _run_git(cwd, ["merge-base", "HEAD", branch])
            if res.returncode == 0 and res.stdout.strip():
                return res.stdout.strip(), f"回退基线 merge-base({branch})"
        except Exception:
            continue
    sha, _ = capture_turn_baseline_state(cwd)
    return sha, "回退基线 HEAD"


def _classify_path(rel_path: str, path_prefixes: dict[str, list[str]]) -> str:
    norm = _norm_rel(rel_path)
    ordered = [*(_ for _ in ("src", "tests", "tools") if _ in path_prefixes),
               *(k for k in path_prefixes if k not in ("src", "tests", "tools"))]
    for cat in ordered:
        for prefix in path_prefixes.get(cat) or []:
            p = _norm_rel(prefix)
            if p and ((p.endswith("/") and norm.startswith(p)) or (not p.endswith("/") and (norm == p or norm.startswith(p + "/")))):
                return cat
    return "other"


def compute_diff_numstat(
    cwd: Path, base_ref: str | None, path_prefixes: dict[str, list[str]],
    *, end_ref: str | None = None, dirty_baseline: bool = False,
) -> dict | None:
    """Count added/deleted/net lines via git diff --numstat between commits (or vs working tree)."""
    if not base_ref:
        return None
    buckets: dict[str, object] = {cat: {"added": 0, "deleted": 0, "net": 0} for cat in (*_CATEGORY_ORDER, *path_prefixes)}
    args = ["diff", "--numstat", "-z", "--no-renames", base_ref, *([end_ref] if end_ref else [])]
    try:
        res = _run_git(cwd, args, text=False)
    except Exception:
        return None
    if res.returncode != 0:
        return None
    for entry in res.stdout.decode("utf-8", errors="replace").split("\0"):
        parts = entry.split("\t", 2)
        if len(parts) == 3:
            add_s, del_s, rel = parts
            cat = _classify_path(rel, path_prefixes)
            a, d = (int(add_s) if add_s.isdigit() else 0), (int(del_s) if del_s.isdigit() else 0)
            buckets[cat]["added"] += a
            buckets[cat]["deleted"] += d
            buckets[cat]["net"] += a - d
    tot_a = sum(b["added"] for b in buckets.values() if isinstance(b, dict))
    tot_d = sum(b["deleted"] for b in buckets.values() if isinstance(b, dict))
    buckets["total"] = {"added": tot_a, "deleted": tot_d, "net": tot_a - tot_d}
    if dirty_baseline:
        buckets["dirty_baseline"] = True
    return buckets


def format_diff_summary(diff: dict | None) -> str:
    """Render per-category added/deleted/net diff summary string."""
    if not diff:
        return "无 diff 统计"
    order = (*_CATEGORY_ORDER, *(k for k in diff if k not in (*_CATEGORY_ORDER, "total") and isinstance(diff[k], dict)), "total")
    text = ", ".join(
        f"{c} +{diff[c]['added']}/-{diff[c]['deleted']}(net {diff[c]['net']:+d})"
        for c in order if isinstance(diff.get(c), dict)
    )
    return f"{text}（含上轮遗留改动，仅供参考）" if diff.get("dirty_baseline") else text
