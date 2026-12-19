#!/usr/bin/env python3
"""
line_limit.py - Project-configured line-limit checker, pre-commit hook installer, and scanner.
"""

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tomllib

_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import line_limit_git

LINE_LIMIT = 600
IN_SCOPE_EXTENSIONS = {".py", ".html", ".css", ".js"}
IN_SCOPE_SKILLS = ("skills/coding-compass",)
EXCLUDED_PARTS = {"__pycache__", "fixtures"}

HOOK_MARKER = "# coding-compass: line-limit pre-commit hook"



def count_lines(content: str) -> int:
    """Return the number of lines in a text string."""
    return len(content.splitlines())


def is_in_scope(path_str: str | Path, skill_filter: bool = True) -> bool:
    """Determine if a file path is within scope of the line limit check."""
    norm = Path(path_str).as_posix()
    parts = set(norm.split("/"))
    if parts & EXCLUDED_PARTS:
        return False
    suffix = Path(path_str).suffix.lower()
    if suffix not in IN_SCOPE_EXTENSIONS:
        return False
    if skill_filter:
        if not any(skill in norm for skill in IN_SCOPE_SKILLS):
            return False
    return True


def _is_git_root(path: Path) -> bool:
    git_entry = path / ".git"
    return git_entry.is_file() or (git_entry / "HEAD").is_file()


def find_repo_root(start: Path | None = None) -> Path:
    """Locate the root of the repository starting from start or cwd."""
    cur = (start or Path.cwd()).resolve()
    for p in [cur, *cur.parents]:
        if _is_git_root(p):
            return p
    for p in [cur, *cur.parents]:
        if (p / "pyproject.toml").is_file():
            return p
    return cur


def read_max_file_lines(repo_root: Path | None) -> int | None:
    """Read [tool.python-package-development].max_file_lines from pyproject.toml, or None."""
    if repo_root is None:
        return None
    pyproject = Path(repo_root) / "pyproject.toml"
    if not pyproject.is_file():
        return None
    try:
        data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise ValueError(f"Invalid pyproject.toml in {repo_root}: {e}") from e
    tool = data.get("tool")
    if tool is None:
        return None
    if not isinstance(tool, dict):
        raise ValueError(f"Invalid pyproject.toml in {repo_root}: [tool] must be a table")
    cfg = tool.get("python-package-development")
    if cfg is None:
        return None
    if not isinstance(cfg, dict):
        raise ValueError(f"Invalid pyproject.toml in {repo_root}: [tool.python-package-development] must be a table")
    val = cfg.get("max_file_lines")
    if val is None:
        return None
    if isinstance(val, bool) or not isinstance(val, int) or val <= 0:
        raise ValueError(f"Invalid [tool.python-package-development].max_file_lines: {val!r}")
    return val


def resolve_line_limit(repo_root: Path | None) -> tuple[int, bool]:
    """Return (effective_limit, is_enforced) for repo_root."""
    configured = read_max_file_lines(repo_root)
    return (configured, True) if configured is not None else (LINE_LIMIT, False)


def get_git_common_dir(repo_path: Path) -> Path:
    """Resolve the git common directory (works in regular repos and worktrees)."""
    proc = subprocess.run(["git", "rev-parse", "--git-common-dir"], cwd=str(repo_path), capture_output=True, text=True, check=True)
    p = Path(proc.stdout.strip())
    return (repo_path / p).resolve() if not p.is_absolute() else p


def to_repo_rel(path: Path, repo_root: Path | None) -> str:
    """Convert path to repo-relative POSIX path if possible, else POSIX path."""
    if repo_root:
        try:
            return path.resolve().relative_to(repo_root.resolve()).as_posix()
        except Exception:
            pass
    return path.as_posix()


def check_file(file_path: Path, repo_root: Path | None = None, limit: int | None = None) -> tuple[str, int] | None:
    """Check a single file against line limit. Returns (display_path, count) or None."""
    if limit is None:
        limit, _ = resolve_line_limit(repo_root or find_repo_root(file_path.parent))
    try:
        content = file_path.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return None
    count = count_lines(content)
    return (to_repo_rel(file_path, repo_root), count) if count > limit else None


def _walk_files(root: Path):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in EXCLUDED_PARTS]
        for f in filenames:
            yield Path(dirpath) / f


def _check_paths_detailed(
    paths: list[str | Path], repo_root: Path | None = None
) -> list[tuple[str, int, int, bool]]:
    """Check paths against each file's project limit, resolving each root once."""
    oversized: list[tuple[str, int, int, bool]] = []
    cache: dict[Path | None, tuple[int, bool]] = {}
    for p_str in paths:
        p = Path(p_str)
        if not p.exists():
            continue
        root = repo_root or find_repo_root(p if p.is_dir() else p.parent)
        if root not in cache:
            cache[root] = resolve_line_limit(root)
        limit, enforced = cache[root]
        has_skills_dir = (root / "skills").is_dir() if root else False
        candidates = [p] if p.is_file() else (_walk_files(p) if p.is_dir() else [])
        for fp in candidates:
            if not is_in_scope(to_repo_rel(fp, root), skill_filter=has_skills_dir):
                continue
            res = check_file(fp, root, limit=limit)
            if res:
                oversized.append((res[0], res[1], limit, enforced))
    return oversized


def check_paths(paths: list[str | Path], repo_root: Path | None = None) -> list[tuple[str, int]]:
    """Check specified paths (files or directories) against line limit."""
    return [(p, c) for p, c, _, _ in _check_paths_detailed(paths, repo_root=repo_root)]


def _scan_workspace_detailed(
    workspace: Path | str, limit_info: tuple[int, bool] | None = None
) -> list[tuple[str, int, int, bool]]:
    ws = Path(workspace)
    limit, enforced = limit_info if limit_info is not None else resolve_line_limit(ws)
    oversized: list[tuple[str, int, int, bool]] = []
    for target_dir in (ws / skill for skill in IN_SCOPE_SKILLS if (ws / skill).is_dir()):
        for fp in _walk_files(target_dir):
            if fp.suffix.lower() in IN_SCOPE_EXTENSIONS:
                res = check_file(fp, ws, limit=limit)
                if res:
                    oversized.append((res[0], res[1], limit, enforced))
    return oversized


def scan_workspace(workspace: Path | str) -> list[tuple[str, int]]:
    """Fast scan of in-scope skills in a workspace path."""
    return [(p, c) for p, c, _, _ in _scan_workspace_detailed(workspace)]


def capture_changed_baseline(workspace: Path | str) -> dict | None:
    """Capture sha256 and line counts for existing uncommitted/untracked in-scope files."""
    return line_limit_git.capture_changed_baseline(workspace, count_lines=count_lines, is_in_scope=is_in_scope)


def save_turn_baseline(workspace: Path | str, turn_dir: Path) -> Path | None:
    """Persist turn-start baseline snapshot into turn_dir if workspace is a git repo."""
    return line_limit_git.save_turn_baseline(workspace, turn_dir, count_lines=count_lines, is_in_scope=is_in_scope)


def load_turn_baseline(baseline_path: Path | None) -> dict | None:
    """Load a persisted turn-start baseline JSON file if readable."""
    return line_limit_git.load_turn_baseline(baseline_path)


def scan_changed_files_detailed(
    workspace: Path | str, baseline: dict | None = None
) -> list[tuple[str, int, int, bool]]:
    """Return (path, count, limit, enforced) for newly oversized files, resolving config once."""
    ws = Path(workspace)
    root = line_limit_git._get_git_toplevel(ws) or find_repo_root(ws)
    limit, enforced = resolve_line_limit(root)
    found = line_limit_git.scan_changed_files(
        workspace,
        baseline,
        line_limit=limit,
        count_lines=count_lines,
        is_in_scope=is_in_scope,
        to_repo_rel=to_repo_rel,
        scan_workspace=lambda w: [(p, c) for p, c, _, _ in _scan_workspace_detailed(w, (limit, enforced))],
    )
    return [(path, count, limit, enforced) for path, count in found]


def scan_changed_files(workspace: Path | str, baseline: dict | None = None) -> list[tuple[str, int]]:
    """Scan newly modified/untracked files > configured limit (or advisory 600), skipping baseline-unchanged files."""
    return [(p, c) for p, c, _, _ in scan_changed_files_detailed(workspace, baseline)]


def _check_staged_detailed(repo_path: Path | str | None = None) -> list[tuple[str, int, int, bool]]:
    repo = Path(repo_path) if repo_path else find_repo_root()
    limit, enforced = resolve_line_limit(repo)
    proc = subprocess.run(["git", "diff", "--cached", "--name-only", "--diff-filter=d"], cwd=str(repo), capture_output=True, text=True, check=True)
    staged_files = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    has_skills_dir = (repo / "skills").is_dir()
    oversized: list[tuple[str, int, int, bool]] = []
    for path_str in staged_files:
        norm_path = Path(path_str).as_posix()
        if not is_in_scope(norm_path, skill_filter=has_skills_dir):
            continue
        show_proc = subprocess.run(["git", "show", f":{norm_path}"], cwd=str(repo), capture_output=True, check=True)
        count = count_lines(show_proc.stdout.decode("utf-8", errors="replace"))
        if count > limit:
            oversized.append((norm_path, count, limit, enforced))
    return oversized


def check_staged(repo_path: Path | str | None = None) -> list[tuple[str, int]]:
    """Check staged in-scope files in the git repository using git show :path."""
    return [(p, c) for p, c, _, _ in _check_staged_detailed(repo_path)]


def install_hook(repo_path: Path | str | None = None) -> bool:
    """Install .git/hooks/pre-commit into the target repository."""
    repo = Path(repo_path) if repo_path else find_repo_root()
    try:
        common_dir = get_git_common_dir(repo)
    except Exception as e:
        sys.stderr.write(f"Failed to find git directory: {e}\n")
        return False

    hooks_dir = common_dir / "hooks"
    hooks_dir.mkdir(parents=True, exist_ok=True)
    hook_file = hooks_dir / "pre-commit"

    if hook_file.exists() and HOOK_MARKER not in hook_file.read_text(encoding="utf-8", errors="replace"):
        sys.stderr.write(f"Refusing to overwrite existing foreign hook at {hook_file}\n")
        return False

    self_script = Path(__file__).resolve().as_posix()
    py_exec = Path(sys.executable).as_posix()
    hook_script_content = (
        f"#!/bin/sh\n"
        f"{HOOK_MARKER}\n"
        f"# Auto-generated by line_limit.py. Do not edit manually.\n\n"
        f'if [ -x "{py_exec}" ]; then\n'
        f'    PY_BIN="{py_exec}"\n'
        f"elif command -v python3 >/dev/null 2>&1; then\n"
        f"    PY_BIN=python3\n"
        f"elif command -v python >/dev/null 2>&1; then\n"
        f"    PY_BIN=python\n"
        f"else\n"
        f"    PY_BIN=py\n"
        f"fi\n\n"
        f'if [ -f "skills/coding-compass/scripts/line_limit.py" ]; then\n'
        f'    exec "$PY_BIN" "skills/coding-compass/scripts/line_limit.py" check-staged\n'
        f"else\n"
        f'    exec "$PY_BIN" "{self_script}" check-staged\n'
        f"fi\n"
    )

    hook_file.write_text(hook_script_content, encoding="utf-8")
    try:
        hook_file.chmod(hook_file.stat().st_mode | 0o111)
    except Exception:
        pass
    return True


def _print_oversized(items: list[tuple[str, int, int, bool]]) -> None:
    for path, count, limit, _ in items:
        print(f"Warning: {path}: {count} lines (limit {limit}) — check responsibilities first")


def main(argv: list[str] | None = None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    try:
        if args and args[0] == "resolve-limit":
            pargs = argparse.ArgumentParser(prog="line_limit.py resolve-limit")
            pargs.add_argument("--repo", default=None, help="Repository or workspace directory")
            repo_arg = pargs.parse_args(args[1:]).repo
            repo = find_repo_root(Path(repo_arg) if repo_arg else None)
            try:
                limit, enforced = resolve_line_limit(repo)
                print(json.dumps({"limit": limit, "enforced": enforced}))
            except ValueError as e:
                print(json.dumps({"limit": LINE_LIMIT, "enforced": False, "error": str(e)}))
            return 0

        if args and args[0] == "install-hook":
            pargs = argparse.ArgumentParser(prog="line_limit.py install-hook")
            pargs.add_argument("--repo", default=None, help="Target repository directory")
            return 0 if install_hook(pargs.parse_args(args[1:]).repo) else 1

        if args and args[0] == "check-staged":
            pargs = argparse.ArgumentParser(prog="line_limit.py check-staged")
            pargs.add_argument("--repo", default=None, help="Repository directory")
            repo_arg = pargs.parse_args(args[1:]).repo
            items = _check_staged_detailed(Path(repo_arg) if repo_arg else None)
            _print_oversized(items)
            return 1 if any(enforced for _, _, _, enforced in items) else 0

        parser = argparse.ArgumentParser(prog="line_limit.py")
        parser.add_argument("paths", nargs="*", help="Paths to check")
        parser.add_argument("--repo", default=None, help="Repository root")
        pargs = parser.parse_args(args)
        root_arg = Path(pargs.repo) if pargs.repo else None
        items = (
            _check_paths_detailed(pargs.paths, repo_root=root_arg)
            if pargs.paths
            else _scan_workspace_detailed(root_arg or find_repo_root())
        )
        _print_oversized(items)
        return 1 if any(enforced for _, _, _, enforced in items) else 0
    except ValueError as e:
        sys.stderr.write(f"Error: {e}\n")
        return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
