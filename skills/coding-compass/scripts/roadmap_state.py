"""Shared roadmap-audit daily markers and roadmap-path lookup for CLI and hooks."""

import hashlib
import re
import subprocess
import tomllib
from datetime import date
from pathlib import Path

ROADMAP_DEFAULT = "docs/roadmap.md"


def _has_git_marker(directory: Path) -> bool:
    git = directory / ".git"
    return git.is_file() or (git.is_dir() and (git / "HEAD").is_file())


def project_root(cwd: str | Path) -> Path:
    """Return the Git worktree root, else the nearest ancestor holding project config."""
    start = Path(cwd).expanduser().resolve()
    for directory in (start, *start.parents):
        if _has_git_marker(directory):
            return directory
    for directory in (start, *start.parents):
        if (directory / "pyproject.toml").is_file() or (directory / ".coding-compass.toml").is_file():
            return directory
    return start


def _config_value(root: Path, key: str) -> object | None:
    for fname in ("pyproject.toml", ".coding-compass.toml"):
        path = root / fname
        try:
            data = tomllib.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, tomllib.TOMLDecodeError):
            continue
        if fname == "pyproject.toml":
            tool = data.get("tool")
            section = tool.get("coding-compass") if isinstance(tool, dict) else None
        else:
            section = data
        if isinstance(section, dict) and key in section:
            return section[key]
    return None


def roadmap_path(cwd: str | Path) -> Path:
    """Resolve the configured roadmap_path, defaulting to docs/roadmap.md."""
    root = project_root(cwd)
    raw = _config_value(root, "roadmap_path")
    rel = ROADMAP_DEFAULT
    if isinstance(raw, str) and raw.strip():
        text = raw.replace("\\", "/").strip()
        while text.startswith("./"):
            text = text[2:]
        parts = Path(text).parts
        if text and not Path(text).is_absolute() and ".." not in parts:
            rel = text
    return root / rel


def state_dir(home: Path | None = None) -> Path:
    """Return the configured hook state folder (same default as the reread hook)."""
    import compass_local

    base_home = home or Path.home()
    default = base_home / ".claude" / "hooks" / "state"
    try:
        cfg = compass_local.load_local_config(home)
    except compass_local.LocalConfigError:
        return default
    hooks = cfg.get("hooks") if cfg else None
    if not isinstance(hooks, dict) or "state_dir" not in hooks:
        return default
    value = hooks["state_dir"]
    if not isinstance(value, str) or not value.strip():
        return default
    try:
        return compass_local.local_path(value, base_home)
    except (AttributeError, ValueError, TypeError):
        return default


def command_cwd(command: str, fallback: str | Path) -> Path:
    """Resolve the --cwd path a decision command passes, relative to its caller."""
    match = re.search(
        r"--cwd(?:=|\s+)(?:'([^']*)'|\"([^\"]*)\"|([^\s;&|]+))",
        str(command or ""),
    )
    value = next((part for part in (match.groups() if match else ()) if part), "")
    if not value:
        return Path(fallback).expanduser()
    path = Path(value).expanduser()
    return path if path.is_absolute() else Path(fallback).expanduser() / path


def _git_output(cwd: Path, *args: str) -> str:
    try:
        import platform_ops

        flags = platform_ops.no_window_creationflags()
    except ImportError:
        flags = 0
    try:
        result = subprocess.run(
            ["git", "-C", str(cwd), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=2.0,
            check=False,
            creationflags=flags,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""


def _repo_identity(cwd: str | Path) -> str:
    root = project_root(cwd)
    remote = _git_output(root, "remote", "get-url", "origin")
    match = re.search(r"github\.com[:/]+([^/\s]+)/([^/\s]+?)(?:\.git)?$", remote, re.IGNORECASE)
    if match:
        return f"github:{match.group(1)}/{match.group(2)}".lower()
    common = _git_output(root, "rev-parse", "--git-common-dir")
    if common:
        path = Path(common).expanduser()
        if not path.is_absolute():
            path = (root / path).resolve()
        return f"common:{path.as_posix()}"
    return f"path:{root}"


def _repo_key(cwd: str | Path) -> str:
    return hashlib.sha1(_repo_identity(cwd).encode("utf-8")).hexdigest()[:12]


def ran_marker(state: Path, cwd: str | Path) -> Path:
    return state / f"roadmap-audit-{_repo_key(cwd)}.ran"


def reminded_marker(state: Path, cwd: str | Path) -> Path:
    return state / f"roadmap-audit-{_repo_key(cwd)}.reminded"


def _day(now: date | None = None) -> str:
    return (now or date.today()).isoformat()


def _read_day(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        return ""


def _write_day(path: Path, day: str) -> bool:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(day + "\n", encoding="utf-8")
        return True
    except OSError:
        return False


def mark_ran(state: Path, cwd: str | Path, now: date | None = None) -> bool:
    """Record that roadmap-audit succeeded today for this project."""
    return _write_day(ran_marker(state, cwd), _day(now))


def daily_note(
    state: Path,
    cwd: str | Path,
    caller_cwd: str | Path | None = None,
    now: date | None = None,
) -> str | None:
    """Return one reminder per repository and local date until the audit runs."""
    day = _day(now)
    if _read_day(ran_marker(state, cwd)) == day:
        return None
    reminded = reminded_marker(state, cwd)
    if _read_day(reminded) == day:
        return None
    _write_day(reminded, day)
    path = roadmap_path(cwd)
    target = path.as_posix() if path.is_file() else f"{path.as_posix()}（文件不存在）"
    command = "agy-task.py roadmap-audit"
    if caller_cwd is not None and project_root(cwd) != project_root(caller_cwd):
        arg = Path(cwd).expanduser().as_posix()
        if " " in arg:
            arg = f'"{arg}"'
        command += f" --cwd {arg}"
    return (
        f"今天还没跑 `{command}`。决策前先跑一次，"
        f"并把项目路线图 {target} 一起重读。"
    )
