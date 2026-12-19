"""Decide when a full-suite record is safe to reuse instead of rerunning."""

import json
from pathlib import Path
import subprocess

from .ship_checks import check_full_suite_record
from .ship_git import get_git_cmd, get_git_common_dir


def _worktree_is_clean(repo_path: Path) -> bool:
    """Ignore untracked files because a fresh full run would not change tracked state."""
    try:
        result = subprocess.run(
            [*get_git_cmd(), "-C", str(repo_path), "status", "--porcelain", "--untracked-files=no"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
        )
    except OSError:
        return False
    return result.returncode == 0 and not result.stdout.strip()


def reusable_record(repo_path: Path, commit_sha: str) -> dict | None:
    """Return the record only when a clean worktree and ship-acceptable evidence allow reuse."""
    if not _worktree_is_clean(repo_path):
        return None
    accepted, _reason = check_full_suite_record(repo_path, commit_sha)
    if not accepted:
        return None
    record_path = get_git_common_dir(repo_path) / "compass" / "full-suite" / f"{commit_sha}.json"
    try:
        data = json.loads(record_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    finished_at = data.get("finished_at")
    if data.get("ok") is not True or not isinstance(finished_at, str) or not finished_at.strip():
        return None
    return data
