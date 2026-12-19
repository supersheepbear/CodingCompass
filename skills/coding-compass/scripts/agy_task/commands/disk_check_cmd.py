"""`agy-task.py disk-check`: read-only check of disks, worktrees, temp dirs, logs, and orphan test processes."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

import platform_ops

from ..ship_git import get_git_cmd
from ..run_folders import get_default_runs_dir
from ..ticket_temp import COMPASS_TEMP_SUBDIR
from ..worktree_inspect import dir_size_bytes, is_within, one_line, parse_worktree_porcelain
from .worktree_cmd import format_bytes

NAME, DISK_WARN_PCT, LOG_MIN_BYTES, OLD_DAYS = "disk-check", 70.0, 1024 ** 3, 7.0
WT_WARN_COUNT, COMPASS_WARN_BYTES, ARCHIVE_WARN_BYTES = 30, 20 * 1024 ** 3, 5 * 1024 ** 3


def _disk_items(system_path: str | None = None, data_path: str | None = None) -> list[dict]:
    sys_p = system_path or ((os.environ.get("SystemDrive", "C:") + "\\") if sys.platform == "win32" else "/")
    cand = data_path or ("D:\\" if sys.platform == "win32" else "/data")
    targets, same = [("system", sys_p)], False
    if cand:
        try:
            if Path(cand).exists():
                same = cand.casefold() == sys_p.casefold() if sys.platform == "win32" else (data_path is None and os.stat(cand).st_dev == os.stat(sys_p).st_dev)
        except OSError:
            pass
        if not same:
            targets.append(("data", cand))
    out = []
    for label, path in targets:
        try:
            if not Path(path).exists():
                out.append({"label": label, "path": path, "skipped": True, "reason": "not found"})
                continue
            u = shutil.disk_usage(path)
        except OSError as exc:
            out.append({"label": label, "path": path, "skipped": True, "reason": one_line(str(exc))})
            continue
        pct = round(u.used / u.total * 100.0, 1) if u.total > 0 else 0.0
        out.append({"label": label, "path": path, "total": u.total, "used": u.used, "free": u.free, "used_pct": pct, "over_70": pct > DISK_WARN_PCT})
    return out


def _worktree_summary(repo: Path) -> dict:
    res = subprocess.run([*get_git_cmd(), "-C", str(repo), "worktree", "list", "--porcelain"],
                         check=False, capture_output=True, text=True, encoding="utf-8", errors="replace")
    entries = parse_worktree_porcelain(res.stdout) if res.returncode == 0 else []
    dirs = list(dict.fromkeys(Path(os.path.realpath(e["path"])) for e in entries if os.path.isdir(e["path"])))
    top = [p for p in dirs if not any(o != p and is_within(p, o) for o in dirs)]
    return {"count": len(entries), "total_bytes": sum(dir_size_bytes(p) for p in top)}


def _temp_summary(temp_root: Path, now: float) -> dict:
    base = {"root": str(temp_root), "compass_bytes": 0, "old_other_count": 0, "old_other_bytes": 0}
    try:
        if not temp_root.is_dir():
            return {**base, "skipped": "not found"}
        raw_entries = list(os.scandir(temp_root))
        cdir = temp_root / COMPASS_TEMP_SUBDIR
        cbytes = dir_size_bytes(cdir) if cdir.is_dir() and not cdir.is_symlink() else 0
    except OSError as exc:
        return {**base, "skipped": one_line(str(exc))}
    old_n, old_b, cutoff = 0, 0, now - OLD_DAYS * 86400.0
    for e in raw_entries:
        if e.name != COMPASS_TEMP_SUBDIR:
            try:
                if e.is_dir(follow_symlinks=False) and e.stat(follow_symlinks=False).st_mtime <= cutoff:
                    old_n, old_b = old_n + 1, old_b + dir_size_bytes(Path(e.path))
            except OSError:
                continue
    return {**base, "compass_bytes": cbytes, "old_other_count": old_n, "old_other_bytes": old_b}


def _large_logs(log_dir: Path | None, min_bytes: int) -> tuple[list[dict], str]:
    if not log_dir:
        return [], ""
    try:
        if not log_dir.is_dir():
            return [], f"not found ({log_dir})"
        os.listdir(log_dir)
    except OSError as exc:
        return [], f"cannot read {log_dir}: {one_line(str(exc))}"
    hits, unread = [], [0]
    for root, _, files in os.walk(log_dir, followlinks=False, onerror=lambda _e: unread.__setitem__(0, unread[0] + 1)):
        for name in files:
            p = os.path.join(root, name)
            try:
                if not os.path.islink(p) and (sz := os.lstat(p).st_size) > min_bytes:
                    hits.append({"path": p, "bytes": sz})
            except OSError:
                continue
    return sorted(hits, key=lambda x: (-x["bytes"], x["path"])), (f"skipped {unread[0]} unreadable dir(s)" if unread[0] else "")


def _orphan_procs(proc_root: Path, now: float, clk_tck: float | None = None) -> list[dict]:
    if not proc_root.is_dir():
        return []
    try:
        btime = next(float(l.split()[1]) for l in (proc_root / "stat").read_text(encoding="utf-8", errors="replace").splitlines() if l.startswith("btime "))
        entries = [p for p in proc_root.iterdir() if p.name.isdigit()]
    except (OSError, StopIteration, ValueError):
        return []
    tck, systemd_users, orphans = clk_tck or float(getattr(os, "sysconf", lambda _: 100)("SC_CLK_TCK")), set(), []
    for p in entries:
        try:
            if (p / "comm").read_text(encoding="utf-8", errors="replace").strip() == "systemd" and b"--user" in (p / "cmdline").read_bytes().split(b"\0"):
                systemd_users.add(int(p.name))
        except (OSError, ValueError):
            continue
    for p in entries if systemd_users else []:
        try:
            st = (p / "stat").read_text(encoding="utf-8", errors="replace")
            f = st[st.rfind(")") + 2 :].split()
            if len(f) <= 19 or f[0] == "Z" or int(f[1]) not in systemd_users:
                continue
            age = (now - (btime + int(f[19]) / tck)) / 86400.0
            cmd = " ".join(x.decode("utf-8", "replace") for x in (p / "cmdline").read_bytes().split(b"\0") if x)
            if age >= OLD_DAYS and "multiprocessing" in cmd and ("spawn_main" in cmd or "resource_tracker" in cmd):
                orphans.append({"pid": int(p.name), "ppid": int(f[1]), "age_days": round(age, 1), "cmdline": cmd[:120]})
        except (OSError, ValueError):
            continue
    return sorted(orphans, key=lambda x: (-x["age_days"], x["pid"]))


def run_disk_check(
    *, repo: Path | None = None, system_path: str | None = None, data_path: str | None = None,
    temp_root: Path | None = None, log_dir: Path | None = None, min_log_bytes: int = LOG_MIN_BYTES,
    proc_root: Path = Path("/proc"), now: float | None = None, clk_tck: float | None = None,
    runs_dir: Path | None = None,
) -> dict:
    cur = time.time() if now is None else now
    t_root = (temp_root or platform_ops.temp_dir()).expanduser().resolve()
    archive_root = ((Path(runs_dir) if runs_dir else get_default_runs_dir()).expanduser().resolve()
                    / "_worktree-archive")
    l_dir = log_dir if log_dir is not None else (None if sys.platform == "win32" else Path("/var/log"))
    logs, log_note = _large_logs(l_dir, min_log_bytes)
    res = {
        "disks": _disk_items(system_path, data_path),
        "worktrees": _worktree_summary((repo or Path.cwd()).resolve()),
        "temp_dir": _temp_summary(t_root, cur),
        "archive": {"root": str(archive_root), "bytes": dir_size_bytes(archive_root)
                    if archive_root.is_dir() and not archive_root.is_symlink() else 0},
        "large_logs": logs,
        "orphan_processes": _orphan_procs(proc_root, cur, clk_tck),
    }
    return {**res, "large_logs_note": log_note} if log_note else res


def format_disk_check(data: dict) -> str:
    lines = ["Disk Check (read-only):"]
    for d in data["disks"]:
        lines.append(f"  disk[{d['label']}] {d['path']}: skipped ({d['reason']})" if d.get("skipped") else
                     f"  disk[{d['label']}] {d['path']}: {d['used_pct']:.1f}% ({format_bytes(d['used'])}/{format_bytes(d['total'])}, free {format_bytes(d['free'])}){' [>70%]' if d['over_70'] else ''}")
    wt, td, logs, orph, ln = data["worktrees"], data["temp_dir"], data["large_logs"], data["orphan_processes"], data.get("large_logs_note", "")
    lines.append(f"  worktrees: {wt['count']} ({format_bytes(wt['total_bytes'])})")
    lines.append(f"  temp({td['root']}): skipped ({td['skipped']})" if td.get("skipped") else
                 f"  temp({td['root']}): compass {format_bytes(td['compass_bytes'])}; other >7d: {td['old_other_count']} ({format_bytes(td['old_other_bytes'])})")
    ar = data.get("archive") or {}
    if wt["count"] > WT_WARN_COUNT:
        lines.append(f"  WARN: worktrees {wt['count']} > {WT_WARN_COUNT}")
    if td.get("compass_bytes", 0) > COMPASS_WARN_BYTES:
        lines.append(f"  WARN: temp compass {format_bytes(td['compass_bytes'])} > {format_bytes(COMPASS_WARN_BYTES)}")
    if ar.get("bytes", 0) > ARCHIVE_WARN_BYTES:
        lines.append(f"  WARN: worktree archive {format_bytes(ar['bytes'])} > {format_bytes(ARCHIVE_WARN_BYTES)}")
    lines.append(f"  /var/log >1G: skipped ({ln})" if (ln and not logs and not ln.startswith("skipped ")) else
                 f"  /var/log >1G: {len(logs)}" + ("" if not logs else " — " + ", ".join(f"{x['path']} ({format_bytes(x['bytes'])})" for x in logs)) + (f" ({ln})" if ln else ""))
    lines.append(f"  orphan test procs >7d: {len(orph)}" + ("" if not orph else " — " + ", ".join(f"PID {x['pid']} ({x['age_days']}d)" for x in orph)))
    return "\n".join(lines)


def register(subparsers):
    p = subparsers.add_parser(NAME, help="Read-only check of disks, worktrees, temp dirs, large /var/log files, and old orphan test processes")
    p.add_argument("--repo", default=".", help="Git repository path (default: current directory)")
    p.add_argument("--json", dest="as_json", action="store_true", default=False, help="Output JSON")


def run(args):
    data = run_disk_check(repo=Path(args.repo))
    print(json.dumps(data, indent=2, ensure_ascii=False) if args.as_json else format_disk_check(data))
    sys.exit(0)
