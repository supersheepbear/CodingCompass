"""Load project-level [tool.coding-compass] or .coding-compass.toml settings."""

import re
import subprocess
import tomllib
from pathlib import Path

import git_remotes

from .ship_git import get_git_cmd


def normalize_rel_path(path: str) -> str:
    """Normalize a repository-relative path string with forward slashes."""
    norm = path.replace("\\", "/").strip()
    while norm.startswith("./"):
        norm = norm[2:]
    return norm


def _has_git_marker(directory: Path) -> bool:
    git = directory / ".git"
    return git.is_file() or (git.is_dir() and (git / "HEAD").is_file())


def _git_worktree_root(start: Path) -> Path | None:
    for directory in (start, *start.parents):
        if _has_git_marker(directory):
            return directory
    return None


def _config_root(path: Path) -> Path:
    """Resolve the config root: Git worktree root, else nearest ancestor with config."""
    start = path.expanduser().resolve()
    git_root = _git_worktree_root(start)
    if git_root is not None:
        return git_root
    for directory in (start, *start.parents):
        if (directory / "pyproject.toml").is_file() or (directory / ".coding-compass.toml").is_file():
            return directory
    return start


def _read_config_text(
    root: Path, fname: str, commit_sha: str | None, *, worktree_fallback: bool = True,
) -> str | None:
    if commit_sha and _has_git_marker(root):
        try:
            res = subprocess.run(
                get_git_cmd() + ["-C", str(root), "show", f"{commit_sha}:{fname}"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            if res.returncode == 0:
                return res.stdout
        except OSError:
            pass
        if not worktree_fallback:
            return None
    cfg = root / fname
    return cfg.read_text(encoding="utf-8") if cfg.is_file() else None


def _pyproject_section(data: dict, fname: str, key: str) -> tuple[dict, str | None]:
    tool = data.get("tool")
    if not isinstance(tool, dict):
        return {}, None
    section = tool.get("coding-compass")
    if section is None:
        return {}, None
    if not isinstance(section, dict):
        return {}, f"Refusal: Invalid [tool.coding-compass] in {fname} when loading {key}: expected a table"
    return section, None


def _standalone_section(data: dict, fname: str, key: str) -> tuple[dict, str | None]:
    if key not in data:
        tool = data.get("tool")
        if isinstance(tool, dict) and isinstance(tool.get("coding-compass"), dict):
            return {}, (
                f"Refusal: Invalid {fname}: project keys must be at the top level, "
                f"not under [tool.coding-compass] (loading {key})"
            )
    return data, None


def load_compass_config_value(
    repo_path: Path,
    key: str,
    *,
    commit_sha: str | None = None,
    worktree_fallback: bool = True,
) -> tuple[object | None, str, str | None]:
    """Load an optional key from [tool.coding-compass] or top-level .coding-compass.toml.

    The config root is the Git worktree root. In a non-Git tree the nearest ancestor
    holding a project config file is used. pyproject.toml wins per key; a missing key
    falls back to the standalone file. With commit_sha and worktree_fallback=False,
    a file missing from that commit is not read from the working tree.
    """
    root = _config_root(Path(repo_path))
    for fname in ("pyproject.toml", ".coding-compass.toml"):
        try:
            raw_text = _read_config_text(root, fname, commit_sha, worktree_fallback=worktree_fallback)
            if raw_text is None:
                continue
            data = tomllib.loads(raw_text)
        except (OSError, tomllib.TOMLDecodeError) as exc:
            return None, fname, f"Refusal: Invalid {fname} when loading {key}: {exc}"
        if fname == "pyproject.toml":
            section, shape_err = _pyproject_section(data, fname, key)
        else:
            section, shape_err = _standalone_section(data, fname, key)
        if shape_err:
            return None, fname, shape_err
        if isinstance(section, dict) and key in section:
            return section[key], fname, None
    return None, "", None


def load_read_only_dirs(repo_path: Path) -> tuple[dict[Path, Path], list[str]]:
    """Map declared OpenCode directories to their real paths and return warnings."""
    raw, source, err = load_compass_config_value(repo_path, "read_only_dirs")
    if err:
        raise ValueError(err)
    if raw is None:
        return {}, []
    if not isinstance(raw, list) or not all(isinstance(item, str) for item in raw):
        raise ValueError(f"Refusal: Invalid read_only_dirs in {source}: expected a list of path strings")

    directories: dict[Path, Path] = {}
    warnings = []
    for item in raw:
        path = Path(item)
        if not path.is_absolute():
            warnings.append(f"read_only_dirs in {source}: skipped {item!r} (expected an absolute path)")
            continue
        try:
            resolved = path.resolve(strict=True)
            is_dir = resolved.is_dir()
        except (OSError, RuntimeError, ValueError):
            is_dir = False
        if not is_dir:
            warnings.append(f"read_only_dirs in {source}: skipped {item!r} (directory unavailable)")
            continue
        # OpenCode interprets these characters as wildcards or a path separator.
        if any(char in path.as_posix() or char in resolved.as_posix() for char in "*?\\"):
            warnings.append(f"read_only_dirs in {source}: skipped {item!r} (unsupported path characters)")
            continue
        directories[resolved if ".." in path.parts else path] = resolved
    return directories, warnings


def load_verify_dir(repo_path: Path, *, commit_sha: str | None = None) -> tuple[Path | None, str | None]:
    """Load optional relative verify_dir from pyproject.toml or .coding-compass.toml."""
    raw, source, err = load_compass_config_value(repo_path, "verify_dir", commit_sha=commit_sha)
    if err:
        return None, err
    if raw is None:
        return None, None
    if not isinstance(raw, str) or not raw.strip():
        return None, f"Refusal: Invalid verify_dir in {source}: expected a non-empty relative path string"
    rel = normalize_rel_path(raw).rstrip("/")
    if not rel or rel == "." or Path(rel).is_absolute() or re.match(r"^[A-Za-z]:", rel) or ".." in Path(rel).parts:
        return None, f"Refusal: Invalid verify_dir '{raw}' in {source}: must be a relative subdirectory inside the repository"
    root = _config_root(Path(repo_path))
    candidate = (root / rel).resolve()
    try:
        candidate.relative_to(root)
    except ValueError:
        return None, f"Refusal: Invalid verify_dir '{raw}' in {source}: escapes repository root"
    if candidate == root:
        return None, f"Refusal: Invalid verify_dir '{raw}' in {source}: must be a subdirectory, not repo root"
    return Path(rel), None


ISSUE_WORKFLOW_PRIORITY_LABELS = ("P0", "P1", "P2", "P3")
ISSUE_WORKFLOW_STATE_LABELS = {
    "in_progress": "进行中",
    "needs_decision": "等你拍板",
    "triage": "待分诊",
}


def is_issue_workflow_enabled(repo_path: Path) -> bool:
    """Resolve the switch explicitly, or from whether the project has a GitHub origin."""
    raw, source, err = load_compass_config_value(repo_path, "issue_workflow_enabled")
    if err:
        raise ValueError(err)
    if raw is None:
        return git_remotes.resolve_git_github_repo(repo_path) is not None
    if type(raw) is not bool:
        raise ValueError(
            f"Refusal: Invalid issue_workflow_enabled in {source}: expected true or false"
        )
    return raw


def is_parallel_patrol_enabled(repo_path: Path) -> bool:
    """Resolve whether the background patrol should run (default true)."""
    raw, source, err = load_compass_config_value(repo_path, "parallel_patrol")
    if err:
        raise ValueError(err)
    if raw is None:
        return True
    if type(raw) is not bool:
        raise ValueError(
            f"Refusal: Invalid parallel_patrol in {source}: expected true or false"
        )
    return raw


def is_milestone_required(repo_path: Path) -> bool:
    """Resolve whether this project requires every ticket to carry a milestone."""
    raw, source, err = load_compass_config_value(repo_path, "require_milestone")
    if err:
        raise ValueError(err)
    if raw is None:
        return False
    if type(raw) is not bool:
        raise ValueError(
            f"Refusal: Invalid require_milestone in {source}: expected true or false"
        )
    return raw


def _workflow_text_list(repo_path: Path, key: str, default: tuple[str, ...]) -> list[str]:
    raw, source, err = load_compass_config_value(repo_path, key)
    if err:
        raise ValueError(err)
    if raw is None:
        return list(default)
    if not isinstance(raw, list) or not all(
        isinstance(item, str) and item.strip() for item in raw
    ):
        raise ValueError(
            f"Refusal: Invalid {key} in {source}: expected a list of non-empty strings"
        )
    return [item.strip() for item in raw]


def _workflow_state_labels(repo_path: Path) -> dict[str, str]:
    raw, source, err = load_compass_config_value(repo_path, "state_labels")
    if err:
        raise ValueError(err)
    merged = dict(ISSUE_WORKFLOW_STATE_LABELS)
    if raw is None:
        return merged
    if type(raw) is not dict:
        raise ValueError(
            f"Refusal: Invalid state_labels in {source}: expected a table of label names"
        )
    for key, value in raw.items():
        if key not in merged:
            raise ValueError(
                f"Refusal: Invalid state_labels in {source}: unknown key {key!r}"
            )
        if not isinstance(value, str) or not value.strip():
            raise ValueError(
                f"Refusal: Invalid state_labels in {source}: {key} must be a non-empty string"
            )
        merged[key] = value.strip()
    return merged


def load_issue_workflow_settings(repo_path: Path) -> dict:
    """Load the issue-workflow switch, milestone order, priorities and skip labels."""
    return {
        "enabled": is_issue_workflow_enabled(repo_path),
        "milestone_order": _workflow_text_list(repo_path, "milestone_order", ()),
        "priority_labels": _workflow_text_list(
            repo_path, "priority_labels", ISSUE_WORKFLOW_PRIORITY_LABELS
        ),
        "state_labels": _workflow_state_labels(repo_path),
        "next_skip_labels": _workflow_text_list(repo_path, "next_skip_labels", ()),
    }
