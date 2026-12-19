"""Per-ticket temp dir paths, safe temp dir cleanup, and rogue /tmp detection."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import shutil

import platform_ops

from .heavy_job_status import describe_processes
from .worktree_inspect import dir_size_bytes, find_active_pids, is_within, one_line, scan_protected_run_dirs

COMPASS_TEMP_SUBDIR, UNLINKED_TEMP_SUBDIR = "compass", "_unlinked"
_MANAGED_TEMP_NAMES = frozenset({COMPASS_TEMP_SUBDIR, "coding-compass"})


def ticket_temp_slug(repo: str, number: int) -> str:
    owner, name = repo.strip().split("/", 1)
    return f"{owner.strip().lower()}-{name.strip().lower()}-{int(number)}"


def run_temp_dir(run_id: str, ticket_links: list[dict] | None = None, temp_root: Path | None = None) -> Path:
    base = (temp_root or platform_ops.temp_dir()).resolve()
    for link in ticket_links or []:
        if isinstance(link, dict) and "/" in str(link.get("repo") or ""):
            try:
                num = int(link.get("number"))
            except (TypeError, ValueError):
                continue
            if num > 0:
                return base / COMPASS_TEMP_SUBDIR / ticket_temp_slug(str(link["repo"]), num) / run_id
    return base / COMPASS_TEMP_SUBDIR / UNLINKED_TEMP_SUBDIR / run_id


def protected_run_ids(runs_dir: Path) -> set[str]:
    return {rid for rid, _, _ in scan_protected_run_dirs(runs_dir)}


def _block_reason(path: Path, owners: set[str], temp_root: Path, compass_root: Path, run_snap, procs) -> str | None:
    if path.is_symlink() or not is_within(path, temp_root) or path in (temp_root, compass_root):
        return "unsafe path"
    blocked = sorted(f"{rid} ({st})" for rid, st, ps in run_snap if rid in owners or any(is_within(p, path) for p in ps))
    if blocked:
        return f"active/unread run(s): {', '.join(blocked[:5])}"
    pids = find_active_pids(path, procs)
    if pids is None:
        return "cannot inspect active processes on this host"
    return f"active process(es) inside directory ({describe_processes(pids, procs)})" if pids else None


def cleanup_ticket_temp_dirs(
    parsed_tickets: list[dict], runs: list[dict], runs_dir: Path, *, apply: bool, temp_root: Path, scanner
) -> list[dict]:
    compass_raw = temp_root / COMPASS_TEMP_SUBDIR
    compass_root, cands, seen, entries = compass_raw.resolve(), [], set(), []
    if not compass_raw.is_symlink() and compass_raw.is_dir():
        try:
            entries = sorted(compass_root.iterdir(), key=lambda p: p.name)
        except OSError:
            pass
    for t in parsed_tickets:
        tid, slug = (t["repo"].lower(), t["number"]), ticket_temp_slug(t["repo"], t["number"])
        owners = {r["run_id"] for r in runs if tid in r["ticket_ids"]}
        for e in entries:
            if e.name.casefold() == slug and e.is_dir() and not e.is_symlink() and (rp := e.resolve()) not in seen:
                seen.add(rp)
                cands.append((rp, f"ticket temp dir ({t['repo']}#{t['number']})", owners))
    for r in runs:
        leg = temp_root / r["run_id"]
        if leg.is_dir() and not leg.is_symlink() and (rp := leg.resolve()) not in seen and rp not in (temp_root, compass_root) and is_within(rp, temp_root):
            seen.add(rp)
            cands.append((rp, f"legacy run temp dir ({r['run_id']})", {r["run_id"]}))

    run_snap, procs, items = scan_protected_run_dirs(runs_dir), scanner(), []
    for path, label, owners in cands:
        size = dir_size_bytes(path)
        reason = _block_reason(path, owners, temp_root, compass_root, run_snap, procs)
        if not reason and apply:
            reason = _block_reason(path, owners, temp_root, compass_root, scan_protected_run_dirs(runs_dir), scanner())
        if reason:
            items.append({"path": str(path), "bytes": size, "action": "keep", "reason": reason})
        elif not apply:
            items.append({"path": str(path), "bytes": size, "action": "remove", "reason": label})
        else:
            try:
                shutil.rmtree(path)
                items.append({"path": str(path), "bytes": size, "action": "removed", "reason": label})
            except OSError as exc:
                items.append({"path": str(path), "bytes": size, "action": "failed", "reason": f"remove failed: {one_line(str(exc))}"})
    return items


def _iso_epoch(raw: object) -> float | None:
    try:
        dt = datetime.fromisoformat(str(raw).strip().replace("Z", "+00:00"))
        return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).timestamp()
    except (TypeError, ValueError):
        return None


def find_rogue_temp_entries(run_id: str, run_data: dict, result_data: dict, *, temp_root: Path | None = None) -> list[Path]:
    try:
        root = (Path(temp_root) if temp_root else platform_ops.temp_dir()).expanduser().resolve()
        entries = sorted(root.iterdir(), key=lambda p: p.name) if run_id and run_id.strip() and root.is_dir() else []
    except (OSError, RuntimeError):
        return []
    rd = run_data if isinstance(run_data, dict) else {}
    assigned = None
    if isinstance(rd.get("temp_dir"), str) and rd["temp_dir"].strip():
        try:
            assigned = Path(rd["temp_dir"].strip()).resolve()
        except (OSError, RuntimeError):
            pass
    is_pi = str(rd.get("agent") or "").lower() == "pi"
    started = _iso_epoch(result_data.get("started_at")) or _iso_epoch(rd.get("created_at"))
    ended = _iso_epoch(result_data.get("ended_at")) or _iso_epoch(rd.get("updated_at"))
    needle, found = run_id.strip().casefold(), []
    for entry in entries:
        lname = entry.name.casefold()
        if lname in _MANAGED_TEMP_NAMES or (assigned is None and not is_pi and lname == needle):
            continue
        if not (lname == needle or (len(needle) >= 4 and needle in lname)):
            continue
        try:
            if assigned is not None and entry.resolve() == assigned:
                continue
            if started is not None:
                mt = entry.stat(follow_symlinks=False).st_mtime
                if mt < started - 2.0 or (ended is not None and mt > ended + 10.0):
                    continue
        except (OSError, RuntimeError):
            continue
        found.append(entry)
    return found
