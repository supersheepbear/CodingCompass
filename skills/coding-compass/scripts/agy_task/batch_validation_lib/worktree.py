"""Detached, read-only worktrees and external scratch directories."""

from pathlib import Path
import os
import re
import shutil
import stat
import subprocess

from .models import CommandResult


class ValidationError(RuntimeError):
    """Raised before any command runs when a frozen validation cannot start."""


def _git(repo: Path, *args: str, timeout: float | None = 30.0) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def resolve_sha(repo: Path, sha: str) -> str:
    """Resolve a possibly short SHA to the full 40-character commit SHA."""
    res = _git(Path(repo), "rev-parse", "--verify", f"{sha}^{{commit}}")
    if res.returncode != 0:
        raise ValidationError(f"Unknown commit '{sha}': {(res.stderr or res.stdout).strip()}")
    return res.stdout.strip()


def git_head(repo: Path) -> str:
    res = _git(Path(repo), "rev-parse", "HEAD")
    if res.returncode != 0:
        raise ValidationError(f"Not a git worktree: {repo}")
    return res.stdout.strip()


def ensure_disjoint(first: Path, second: Path) -> None:
    """Refuse validation and integration sharing a directory or nested paths."""
    a = Path(first).expanduser().resolve()
    b = Path(second).expanduser().resolve()
    if a == b or a in b.parents or b in a.parents:
        raise ValidationError(
            f"Validation directory '{b}' must be separate from merge directory '{a}'"
        )


def make_read_only(root: Path) -> None:
    """Best-effort read-only snapshot; failures are non-fatal on Windows volumes."""
    root = Path(root)
    for path in sorted(root.rglob("*"), key=lambda p: len(p.parts), reverse=True):
        try:
            mode = path.stat().st_mode
            path.chmod(mode & ~(stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH))
        except OSError:
            pass
    try:
        mode = root.stat().st_mode
        root.chmod(mode & ~(stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH))
    except OSError:
        pass


def restore_writable(root: Path) -> None:
    root = Path(root)
    if not root.exists():
        return
    try:
        mode = root.stat().st_mode
        root.chmod(mode | stat.S_IWUSR)
    except OSError:
        pass
    for path in root.rglob("*"):
        try:
            mode = path.stat().st_mode
            path.chmod(mode | stat.S_IWUSR)
        except OSError:
            pass


def _venv(repo: Path, sha: str, root: Path) -> tuple[Path, Path, Path]:
    base = Path(root).expanduser().resolve() / sha[:12]
    worktree = base / "worktree"
    tmp_dir = base / "tmp"
    cache_dir = base / "cache"
    ensure_disjoint(Path(repo), worktree)
    for directory in (tmp_dir, cache_dir):
        directory.mkdir(parents=True, exist_ok=True)
    return worktree, tmp_dir, cache_dir


def _validation_env(tmp_dir: Path, cache_dir: Path) -> dict:
    env = os.environ.copy()
    env.update(
        {
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONPYCACHEPREFIX": str(cache_dir / "pycache"),
            "TMP": str(tmp_dir),
            "TEMP": str(tmp_dir),
            "TMPDIR": str(tmp_dir),
            "XDG_CACHE_HOME": str(cache_dir),
            "PIP_CACHE_DIR": str(cache_dir / "pip"),
            "GIT_OPTIONAL_LOCKS": "0",
        }
    )
    return env


def freeze_worktree(repo: Path, sha: str, dest: Path) -> str:
    """Create (or reuse) a detached worktree at sha and make the source read-only."""
    repo = Path(repo).expanduser().resolve()
    dest = Path(dest).expanduser().resolve()
    full = resolve_sha(repo, sha)
    if dest.exists():
        try:
            if git_head(dest) == full:
                make_read_only(dest)
                return full
        except ValidationError:
            pass
        raise ValidationError(f"Validation worktree already exists at a different SHA: {dest}")

    dest.parent.mkdir(parents=True, exist_ok=True)
    res = _git(repo, "worktree", "add", "--detach", str(dest), full)
    if res.returncode != 0:
        raise ValidationError(
            f"git worktree add failed for {full}: {(res.stderr or res.stdout).strip()}"
        )
    make_read_only(dest)
    return full


def _run_command(command: str, cwd: Path, log_path: Path, env: dict, timeout: float | None) -> CommandResult:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with log_path.open("w", encoding="utf-8", errors="replace") as log:
            proc = subprocess.run(
                command,
                cwd=str(cwd),
                shell=True,
                stdout=log,
                stderr=subprocess.STDOUT,
                text=True,
                env=env,
                timeout=timeout,
            )
        exit_code = proc.returncode
    except subprocess.TimeoutExpired:
        exit_code = 124
    except OSError as exc:
        with log_path.open("a", encoding="utf-8", errors="replace") as log:
            log.write(f"\ncommand failed to start: {exc}\n")
        exit_code = 127

    text = ""
    try:
        lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
        text = "\n".join(lines[-8:])
    except OSError:
        pass
    return CommandResult(command, exit_code, str(log_path.resolve()), text)


def _cleanup_worktree(repo: Path, worktree: Path) -> None:
    restore_writable(worktree)
    res = _git(repo, "worktree", "remove", "--force", str(worktree))
    if res.returncode != 0 and worktree.exists():
        shutil.rmtree(worktree, ignore_errors=True)
        _git(repo, "worktree", "prune")
