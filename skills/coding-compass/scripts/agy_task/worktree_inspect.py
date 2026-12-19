"""Host, run-folder, and keep-rule inspection helpers for worktree gc."""

from __future__ import annotations

import fnmatch
import importlib
import json
import os
from pathlib import Path

import platform_process


class TargetRefNotFound(ValueError):
    """The repository has no usable target branch/ref."""


DEFAULT_KEEP_PATTERNS: tuple[str, ...] = ("deploy", "shadow", ".claude/worktrees")
DEFAULT_CONFIG_FILENAME = ".worktree-gc.json"
ACTIVE_RUN_STATUSES: frozenset[str] = frozenset({
    "",
    "RUNNING",
    "WAITING_QUOTA",
    "DISPATCHED",
    "QUEUED",
    "PENDING",
    "STARTING",
})


def one_line(text: str, limit: int = 160) -> str:
    return " ".join((text or "").split())[:limit]


def parse_worktree_porcelain(porcelain: str) -> list[dict]:
    entries: list[dict] = []
    current: dict | None = None
    for line in porcelain.splitlines():
        if not line.strip():
            if current:
                entries.append(current)
                current = None
        elif line.startswith("worktree "):
            if current:
                entries.append(current)
            current = {"path": line[len("worktree "):].strip()}
        elif current is None:
            continue
        elif line.startswith("HEAD "):
            current["head"] = line[len("HEAD "):].strip()
        elif line.startswith("branch "):
            current["branch"] = line[len("branch "):].strip().removeprefix("refs/heads/")
        elif line == "detached":
            current["detached"] = True
        elif line == "bare":
            current["bare"] = True
        elif line == "locked" or line.startswith("locked "):
            current["locked"] = True
        elif line == "prunable" or line.startswith("prunable "):
            current["prunable"] = True
    if current:
        entries.append(current)
    return entries


def load_keep_patterns(
    main_worktree: Path,
    cli_keeps: list[str] | None = None,
    keep_config: Path | None = None,
) -> list[str]:
    use_defaults = True
    file_patterns: list[str] = []
    cfg_path: Path | None = None
    explicit = keep_config is not None
    if keep_config is not None:
        cfg_path = Path(keep_config).expanduser()
        if not cfg_path.is_file():
            raise ValueError(f"keep config file not found: {cfg_path}")
    else:
        candidate = main_worktree / DEFAULT_CONFIG_FILENAME
        if candidate.is_file():
            cfg_path = candidate

    if cfg_path is not None:
        try:
            raw = json.loads(cfg_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ValueError(f"invalid keep config '{cfg_path}': {exc}") from exc
        if not isinstance(raw, dict):
            raise ValueError(f"keep config '{cfg_path}' must be a JSON object")
        if "use_defaults" in raw:
            if not isinstance(raw["use_defaults"], bool):
                raise ValueError(f"'use_defaults' in '{cfg_path}' must be a boolean")
            use_defaults = raw["use_defaults"]
        key = "keep" if "keep" in raw else ("keep_patterns" if "keep_patterns" in raw else None)
        if key is not None:
            vals = raw[key]
            if not isinstance(vals, list) or not all(isinstance(v, str) for v in vals):
                raise ValueError(f"'{key}' in '{cfg_path}' must be a list of strings")
            file_patterns = [v.strip() for v in vals if v.strip()]
        elif explicit and "use_defaults" not in raw:
            raise ValueError(f"keep config '{cfg_path}' must contain 'keep' or 'keep_patterns'")

    merged: list[str] = []
    if use_defaults:
        merged.extend(DEFAULT_KEEP_PATTERNS)
    merged.extend(file_patterns)
    merged.extend(p.strip() for p in (cli_keeps or []) if str(p).strip())
    return list(dict.fromkeys(merged))


def is_desktop_worktree(branch: str | None, *paths: Path) -> bool:
    return (branch or "").startswith("claude/") or any(
        "/.claude/worktrees/" in str(p).replace("\\", "/").casefold().rstrip("/") + "/"
        for p in paths
    )


def match_keep_rule(path: Path, _branch: str | None, patterns: list[str]) -> str | None:
    posix = path.as_posix().casefold().rstrip("/")
    name = path.name.casefold()
    for raw_pat in patterns:
        pat = raw_pat.replace("\\", "/").strip().casefold()
        if not pat:
            continue
        has_glob = any(ch in pat for ch in ("*", "?", "["))
        if "/" in pat:
            clean = pat.strip("/")
            if has_glob:
                if fnmatch.fnmatch(posix, pat) or fnmatch.fnmatch(posix, f"*{pat}*"):
                    return raw_pat
            elif f"/{clean}/" in f"{posix}/":
                return raw_pat
        elif has_glob:
            if fnmatch.fnmatch(name, pat):
                return raw_pat
        elif pat in name:
            return raw_pat
    return None


def dir_size_bytes(root: Path) -> int:
    total = 0
    seen_inodes: set[tuple[int, int]] = set()
    stack: list[Path] = [root]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(Path(entry.path))
                        else:
                            st = entry.stat(follow_symlinks=False)
                            if st.st_nlink > 1 and st.st_ino:
                                key = (st.st_dev, st.st_ino)
                                if key in seen_inodes:
                                    continue
                                seen_inodes.add(key)
                            total += st.st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return total


def is_within(candidate: Path, root: Path) -> bool:
    return candidate == root or root in candidate.parents


def scan_live_processes() -> list[tuple[int, list[Path], str, float | None]] | None:
    """Return [(pid, [resolved cwd/exe paths], command, start epoch)] for live processes, or None if unavailable."""
    self_pid = os.getpid()
    proc_root = Path("/proc")
    if proc_root.is_dir():
        snapshot: list[tuple[int, list[Path], str, float | None]] = []
        try:
            entries = list(proc_root.iterdir())
        except OSError:
            return None
        for entry in entries:
            if not entry.name.isdigit():
                continue
            pid = int(entry.name)
            if pid == self_pid:
                continue
            try:
                status_text = (entry / "status").read_text(encoding="utf-8", errors="replace")
                if "\nState:\tZ" in status_text or status_text.startswith("State:\tZ"):
                    continue
            except OSError:
                continue
            paths: list[Path] = []
            for link in ("cwd", "exe"):
                try:
                    raw = os.readlink(entry / link).removesuffix(" (deleted)")
                    paths.append(Path(os.path.realpath(raw)))
                except (OSError, ValueError):
                    continue
            if paths:
                try:
                    cmd = " ".join(platform_process.process_cmdline(pid))
                except OSError:
                    cmd = ""
                try:
                    started = platform_process.process_create_time(pid)
                except OSError:
                    started = None
                snapshot.append((pid, paths, cmd, started))
        return snapshot

    try:
        psutil = importlib.import_module("psutil")
    except ImportError:
        return None
    snapshot = []
    for proc in psutil.process_iter(["pid", "cwd", "exe", "cmdline", "create_time"]):
        try:
            pid = int(proc.info["pid"])
            if pid == self_pid:
                continue
            paths = [Path(os.path.realpath(proc.info[k])) for k in ("cwd", "exe") if proc.info.get(k)]
            command, created = " ".join(proc.info.get("cmdline") or []), proc.info.get("create_time")
            if paths:
                snapshot.append((pid, paths, command, created))
        except (OSError, ValueError, TypeError, KeyError, psutil.Error):
            continue
    return snapshot


def find_active_pids(wt_path: Path, snapshot: list[tuple] | None) -> list[int] | None:
    if snapshot is None:
        return None
    real_wt = Path(os.path.realpath(wt_path))
    return sorted(int(entry[0]) for entry in snapshot if any(is_within(p, real_wt) for p in entry[1]))


def _turn_covered(marker: object, turn: int) -> bool:
    if not marker:
        return False
    if isinstance(marker, dict):
        m_turn = marker.get("turn")
        if m_turn is None:
            return True
        if isinstance(m_turn, bool):
            return False
        try:
            return int(m_turn) >= turn
        except (TypeError, ValueError):
            return False
    return True


def _run_current_turn(run_dir: Path, data: dict) -> int:
    try:
        turn = max(1, int(data.get("turn_count") or 1))
    except (TypeError, ValueError):
        turn = 1
    tdir = run_dir / "turns"
    if tdir.is_dir():
        try:
            digits = [int(d.name) for d in tdir.iterdir() if d.is_dir() and d.name.isdigit()]
            if digits:
                turn = max(turn, max(digits))
        except OSError:
            pass
    return turn


def _run_is_handled(run_dir: Path, data: dict, turn: int) -> bool:
    if _turn_covered(data.get("dismissed"), turn):
        return True
    if str(data.get("group") or "").strip().lower() == "roundtable":
        return True
    stamp = run_dir / "receipt_read.json"
    if stamp.is_file():
        try:
            if _turn_covered(json.loads(stamp.read_text(encoding="utf-8")), turn):
                return True
        except (OSError, ValueError):
            pass
    return False


def scan_protected_run_dirs(runs_dir: Path | None, include_ended: bool = False) -> list[tuple[str, str, list[Path]]]:
    """Return [(run_id, state, [paths])] for active, queued, or unread-finished runs (plus ended when asked)."""
    if not runs_dir or not runs_dir.is_dir():
        return []
    protected: list[tuple[str, str, list[Path]]] = []
    try:
        entries = sorted(runs_dir.iterdir(), key=lambda p: p.name)
    except OSError:
        return []
    for run_dir in entries:
        if not run_dir.is_dir() or run_dir.name.startswith("_"):
            continue
        rj = run_dir / "run.json"
        if not rj.is_file():
            continue
        try:
            data = json.loads(rj.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        run_id = str(data.get("run_id") or run_dir.name)
        status = str(data.get("latest_status") or "").strip().upper()
        turn = _run_current_turn(run_dir, data)
        tdir = run_dir / "turns"
        res_path = (tdir / f"{turn:03d}" / "result.json") if tdir.is_dir() else (run_dir / "result.json")
        has_result = res_path.is_file()
        has_steer = (run_dir / "steer").is_dir() and any((run_dir / "steer").rglob("*.md"))

        state: str | None = None
        if has_steer or (not has_result and status in ACTIVE_RUN_STATUSES):
            state = status or "STARTING"
        else:
            eff = status
            if has_result:
                try:
                    rd = json.loads(res_path.read_text(encoding="utf-8"))
                    if isinstance(rd, dict) and rd.get("status"):
                        eff = str(rd["status"]).strip().upper()
                except (OSError, ValueError):
                    pass
            if eff != "STOPPED" and not _run_is_handled(run_dir, data, turn):
                state = f"unread:{eff or 'UNKNOWN'}"
        if not state and not include_ended:
            continue
        paths: list[Path] = []
        for key in ("cwd", "worktree", "project", "temp_dir"):
            val = data.get(key)
            if isinstance(val, str) and val.strip():
                try:
                    paths.append(Path(os.path.realpath(val.strip())))
                except (OSError, ValueError):
                    continue
        protected.append((run_id, state or "ENDED", paths))
    return protected


def find_protected_runs(wt_path: Path, run_snapshot: list[tuple[str, str, list[Path]]]) -> list[str]:
    real_wt = Path(os.path.realpath(wt_path))
    return [
        f"{run_id} ({state})"
        for run_id, state, paths in run_snapshot
        if any(is_within(p, real_wt) for p in paths)
    ]
