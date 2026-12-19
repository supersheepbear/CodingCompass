"""Raise review risk when a declared high-risk project path changes."""

from pathlib import Path
import re
import subprocess

from .compass_config import load_compass_config_value, normalize_rel_path
from .ship_git import get_git_cmd, resolve_base_ref

_SYSTEMD_UNIT_SUFFIXES = (".service", ".slice", ".timer")


def _parse_paths(raw: object, source: str) -> tuple[list[str], list[str], str | None]:
    if not isinstance(raw, list):
        return [], [], f"Refusal: Invalid high_risk_paths in {source}: expected a list of relative path strings"
    files, dirs = [], []
    for idx, item in enumerate(raw):
        if not isinstance(item, str) or not item.strip():
            return [], [], f"Refusal: Invalid high_risk_paths[{idx}] in {source}: expected a non-empty relative path string"
        norm = normalize_rel_path(item)
        why = None
        if not norm or norm == ".":
            why = "path is empty"
        elif Path(norm).is_absolute() or re.match(r"^[A-Za-z]:", norm):
            why = "must be relative"
        elif ".." in Path(norm).parts:
            why = "escapes repository root"
        elif re.search(r"[*?\[\]]", norm):
            why = "wildcards are not allowed"
        if why:
            return [], [], f"Refusal: Invalid high_risk_paths[{idx}] '{item}' in {source}: {why}"
        (dirs if norm.endswith("/") else files).append(norm)
    return files, dirs, None


def _matches_high_risk(path: str, files: list[str], dirs: list[str]) -> bool:
    return path in files or any(path == d.rstrip("/") or path.startswith(d) for d in dirs)


def _changed_paths(repo_path: Path, base_branch: str, commit_sha: str) -> tuple[list[str], str | None]:
    base_ref = resolve_base_ref(repo_path, base_branch, prefer_origin=True)
    if not base_ref:
        return [], f"Refusal: Cannot resolve base branch '{base_branch}' for high-risk check"
    return _diff_paths(repo_path, base_ref, commit_sha)


def _diff_paths(repo_path: Path, base_ref: str, commit_sha: str) -> tuple[list[str], str | None]:
    cmd = ["-C", str(repo_path), "diff", "--no-renames", "--name-only", "-z"]
    for rev in (f"{base_ref}...{commit_sha}", (base_ref, commit_sha)):
        extra = [rev] if isinstance(rev, str) else list(rev)
        res = subprocess.run(
            get_git_cmd() + cmd + extra,
            check=False, capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
        if res.returncode == 0:
            return [normalize_rel_path(p) for p in res.stdout.split("\0") if p], None
    return [], f"Refusal: Failed to list changed files against base '{base_ref}' for high-risk check"


def _raised_risk(changed: list[str], files: list[str], dirs: list[str], requested: str) -> tuple[str, str | None]:
    hit = next((path for path in changed if _matches_high_risk(path, files, dirs)), None)
    if hit is None:
        return requested, None
    return ("structural" if requested == "structural" else "high"), hit


def changed_paths_since_main(repo_path: Path) -> list[str]:
    """Return paths changed from the merge-base with main to HEAD, or [] when unknown."""
    from .repair_diff import resolve_baseline_ref

    base_ref, _label = resolve_baseline_ref(repo_path, "")
    if not base_ref:
        return []
    changed, err = _diff_paths(repo_path, base_ref, "HEAD")
    return [] if err else changed


def systemd_low_risk_warning(changed: list[str], requested: str | None) -> str | None:
    """Suggest a higher review risk when a low first review touches system services."""
    if (requested or "").strip().lower() != "low":
        return None
    hit = next(
        (path for path in changed if "systemd" in path or path.endswith(_SYSTEMD_UNIT_SUFFIXES)),
        None,
    )
    if hit is None:
        return None
    return (
        f"参数提醒：--review-risk low 但本次改动涉及系统服务文件 {hit}，"
        "建议改用 --review-risk medium（会改到系统服务或运行状态）；只提醒不拦。"
    )


def declared_high_risk_paths(repo_path: Path) -> tuple[list[str], list[str], str | None]:
    """Return declared high-risk files and directories, or an empty pair without config."""
    raw, source, err = load_compass_config_value(repo_path, "high_risk_paths")
    if err:
        return [], [], err
    if raw is None:
        return [], [], None
    return _parse_paths(raw, source)


def effective_review_risk(
    repo_path: Path, base_branch: str, commit_sha: str, requested: str
) -> tuple[str, str | None, str | None]:
    """Return (tier, matched high-risk path, error) for a commit."""
    raw, source, err = load_compass_config_value(repo_path, "high_risk_paths", commit_sha=commit_sha)
    if err:
        return "", None, err
    if raw is None:
        return requested, None, None
    files, dirs, err = _parse_paths(raw, source)
    if err:
        return "", None, err
    if not files and not dirs:
        return requested, None, None
    changed, err = _changed_paths(repo_path, base_branch, commit_sha)
    if err:
        return "", None, err
    tier, hit = _raised_risk(changed, files, dirs, requested)
    return tier, hit, None


def effective_review_risk_for_diff(
    repo_path: Path, base_ref: str, commit_sha: str, requested: str
) -> tuple[str, str | None, str | None]:
    """Return (tier, matched high-risk path, error) for a pending diff from a resolved baseline."""
    files, dirs, err = declared_high_risk_paths(repo_path)
    if err:
        return "", None, err
    if not files and not dirs:
        return requested, None, None
    changed, err = _diff_paths(repo_path, base_ref, commit_sha)
    if err:
        return "", None, err
    tier, hit = _raised_risk(changed, files, dirs, requested)
    return tier, hit, None
