"""Git-aware baseline and content-hash exemption helpers for line_limit.py."""

import hashlib
import json
import os
from pathlib import Path
import subprocess
from typing import Callable


def _get_git_toplevel(ws: Path) -> Path | None:
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=str(ws),
            capture_output=True,
            text=True,
            check=True,
        )
        return Path(proc.stdout.strip()) if proc.stdout.strip() else None
    except Exception:
        return None


def _fingerprint_bytes(raw: bytes, count_lines: Callable[[str], int]) -> tuple[str, int, int]:
    return hashlib.sha256(raw).hexdigest(), count_lines(raw.decode("utf-8", errors="replace")), len(raw)


def _read_fingerprint(fp: Path, count_lines: Callable[[str], int]) -> tuple[str, int, int] | None:
    try:
        return _fingerprint_bytes(fp.read_bytes(), count_lines)
    except Exception:
        return None


def _parse_porcelain_z(raw: bytes) -> list[tuple[str, str]]:
    tokens = [t for t in raw.decode("utf-8", errors="replace").split("\0") if t]
    entries: list[tuple[str, str]] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if len(tok) >= 4 and tok[2] == " ":
            status, rel_path = tok[:2], tok[3:]
            if ("R" in status or "C" in status) and i + 1 < len(tokens):
                i += 1
            entries.append((status, rel_path))
        i += 1
    return entries


def _iter_dirty_in_scope_files(
    ws: Path, is_in_scope: Callable[..., bool]
) -> tuple[Path, list[tuple[str, Path]]] | None:
    repo_root = _get_git_toplevel(ws)
    if repo_root is None:
        return None
    try:
        proc = subprocess.run(
            ["git", "status", "--porcelain", "-z", "--untracked-files=all", "--", "."],
            cwd=str(ws),
            capture_output=True,
            check=True,
        )
    except Exception:
        return None
    has_skills_dir = (repo_root / "skills").is_dir()
    files: list[tuple[str, Path]] = []
    for status, rel_path in _parse_porcelain_z(proc.stdout):
        norm_path = Path(rel_path).as_posix()
        if not is_in_scope(norm_path, skill_filter=has_skills_dir):
            continue
        if "D" in status:
            continue
        fp = repo_root / norm_path
        if fp.is_file():
            files.append((norm_path, fp))
    return repo_root, files


def _extract_baseline_files(baseline: dict | None, repo_root: Path) -> dict[str, dict]:
    if not isinstance(baseline, dict):
        return {}
    if isinstance(baseline.get("files"), dict):
        b_root = baseline.get("repo_root")
        if b_root:
            try:
                if os.path.normcase(str(Path(b_root).resolve())) != os.path.normcase(str(repo_root.resolve())):
                    return {}
            except Exception:
                return {}
        return baseline["files"]
    return baseline


def _head_blob_shas_for_sizes(repo_root: Path, target_sizes: set[int]) -> set[str]:
    """Return sha256 digests of tracked HEAD blobs whose byte size is in target_sizes."""
    if not target_sizes:
        return set()
    try:
        ls_proc = subprocess.run(
            ["git", "ls-tree", "-r", "-l", "-z", "HEAD"],
            cwd=str(repo_root),
            capture_output=True,
            check=True,
        )
    except Exception:
        return set()

    oids: list[str] = []
    seen_oids: set[str] = set()
    for rec in ls_proc.stdout.split(b"\0"):
        if not rec:
            continue
        header, sep, _ = rec.partition(b"\t")
        if not sep:
            continue
        parts = header.decode("utf-8", errors="replace").split()
        if len(parts) < 4 or parts[1] != "blob" or not parts[3].isdigit():
            continue
        if int(parts[3]) in target_sizes and parts[2] not in seen_oids:
            seen_oids.add(parts[2])
            oids.append(parts[2])
    if not oids:
        return set()

    try:
        cat_proc = subprocess.run(
            ["git", "cat-file", "--batch"],
            cwd=str(repo_root),
            input=("\n".join(oids) + "\n").encode("utf-8"),
            capture_output=True,
            check=True,
        )
    except Exception:
        return set()

    shas: set[str] = set()
    raw = cat_proc.stdout
    pos = 0
    while pos < len(raw):
        nl = raw.find(b"\n", pos)
        if nl == -1:
            break
        parts = raw[pos:nl].decode("utf-8", errors="replace").split()
        pos = nl + 1
        if len(parts) >= 3 and parts[1] == "blob" and parts[2].isdigit():
            size = int(parts[2])
            shas.add(hashlib.sha256(raw[pos : pos + size]).hexdigest())
            pos += size + 1
    return shas


def capture_changed_baseline(
    workspace: Path | str, *, count_lines: Callable[[str], int], is_in_scope: Callable[..., bool]
) -> dict | None:
    """Capture sha256 and line counts for existing uncommitted/untracked in-scope files."""
    dirty = _iter_dirty_in_scope_files(Path(workspace), is_in_scope)
    if dirty is None:
        return None
    repo_root, files = dirty
    recorded: dict[str, dict] = {}
    for norm_path, fp in files:
        info = _read_fingerprint(fp, count_lines)
        if info is not None:
            recorded[norm_path] = {"sha256": info[0], "lines": info[1]}
    return {"repo_root": str(repo_root.resolve()), "files": recorded}


def save_turn_baseline(
    workspace: Path | str,
    turn_dir: Path,
    *,
    count_lines: Callable[[str], int],
    is_in_scope: Callable[..., bool],
) -> Path | None:
    """Persist turn-start baseline snapshot into turn_dir if workspace is a git repo."""
    baseline = capture_changed_baseline(workspace, count_lines=count_lines, is_in_scope=is_in_scope)
    if baseline is None:
        return None
    out = Path(turn_dir) / "line_limit_baseline.json"
    out.write_text(json.dumps(baseline, ensure_ascii=False), encoding="utf-8")
    return out


def load_turn_baseline(baseline_path: Path | None) -> dict | None:
    """Load a persisted turn-start baseline JSON file if readable."""
    if not baseline_path or not baseline_path.is_file():
        return None
    try:
        data = json.loads(baseline_path.read_text(encoding="utf-8", errors="replace"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def scan_changed_files(
    workspace: Path | str,
    baseline: dict | None,
    *,
    line_limit: int,
    count_lines: Callable[[str], int],
    is_in_scope: Callable[..., bool],
    to_repo_rel: Callable[[Path, Path | None], str],
    scan_workspace: Callable[[Path | str], list[tuple[str, int]]],
) -> list[tuple[str, int]]:
    """Scan dirty files > line_limit, exempting non-grown snapshots or exact turn-start content matches."""
    ws = Path(workspace)
    dirty = _iter_dirty_in_scope_files(ws, is_in_scope)
    if dirty is None:
        return scan_workspace(ws)
    repo_root, files = dirty
    base_files = _extract_baseline_files(baseline, repo_root)

    candidates: list[tuple[Path, str, int, int]] = []
    for norm_path, fp in files:
        info = _read_fingerprint(fp, count_lines)
        if info is None:
            continue
        sha, count, size = info
        if count <= line_limit:
            continue
        prev = base_files.get(norm_path)
        prev_lines = prev.get("lines") if isinstance(prev, dict) else None
        if isinstance(prev_lines, int) and not isinstance(prev_lines, bool) and count <= prev_lines:
            continue
        candidates.append((fp, sha, count, size))

    if not candidates:
        return []

    known_shas = {
        entry["sha256"]
        for entry in base_files.values()
        if isinstance(entry, dict) and isinstance(entry.get("sha256"), str) and entry["sha256"]
    }
    known_shas |= _head_blob_shas_for_sizes(repo_root, {size for _, _, _, size in candidates})

    return [
        (to_repo_rel(fp, repo_root), count)
        for fp, sha, count, _ in candidates
        if sha not in known_shas
    ]
