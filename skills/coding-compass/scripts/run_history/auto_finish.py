"""Auto-finished status derivation for old unfinished worker runs."""

import json
import os
from pathlib import Path
import re
import subprocess
from typing import Optional, Tuple

import platform_ops


def check_auto_finished(
    run_folder: Path,
    metadata: Optional[dict] = None,
    runs_dir: Optional[Path] = None,
) -> Tuple[bool, Optional[str]]:
    """Determine if an unfinished run counts as finished automatically.

    A worker run with no final result counts as finished when:
      1. Its associated ticket is marked 'closed' in the local ticket cache (_tickets/).
      2. A newer run exists for the same ticket in the runs directory.
      3. Its group/batch/task git branch has already been merged into the repository tip.

    Returns (is_finished, reason_or_signal_name).
    """
    if not run_folder or not run_folder.is_dir():
        return False, None

    r_dir = Path(runs_dir).resolve() if runs_dir else run_folder.parent.resolve()
    meta = dict(metadata or {})
    if not meta:
        rj = run_folder / "run.json"
        if rj.is_file():
            try:
                meta = json.loads(rj.read_text(encoding="utf-8", errors="replace"))
            except Exception:
                pass

    run_id = meta.get("run_id") or run_folder.name
    ticket_nums = _extract_ticket_numbers(meta, run_id)

    # Signal 1: Associated ticket is closed in the ticket cache
    if ticket_nums:
        if _is_ticket_closed_in_cache(r_dir, ticket_nums):
            return True, "ticket_closed"

    # Signal 2: A newer run exists for the same ticket
    if ticket_nums:
        if _has_newer_run_for_ticket(r_dir, run_folder, run_id, meta, ticket_nums):
            return True, "newer_run_exists"

    # Signal 3: Group/batch/task branch was merged
    if _is_branch_merged(meta, run_id):
        return True, "branch_merged"

    return False, None


def _extract_ticket_numbers(meta: dict, run_id: str) -> list[int]:
    """Extract all referenced ticket numbers from metadata and run identifier."""
    nums: set[int] = set()
    links = meta.get("ticket_links") or []
    for lnk in links:
        if isinstance(lnk, dict) and lnk.get("number"):
            try:
                nums.add(int(lnk["number"]))
            except (ValueError, TypeError):
                pass

    title = meta.get("title") or ""
    for text in (title, run_id):
        for m in re.findall(r"#(\d+)", text):
            try:
                nums.add(int(m))
            except ValueError:
                pass
    return sorted(nums)


def _is_ticket_closed_in_cache(runs_dir: Path, ticket_nums: list[int]) -> bool:
    """Check if any of the target tickets are marked 'closed' in _tickets/*.json."""
    tickets_dir = runs_dir / "_tickets"
    if not tickets_dir.is_dir():
        return False

    for item in tickets_dir.glob("*.json"):
        if not item.is_file():
            continue
        try:
            data = json.loads(item.read_text(encoding="utf-8", errors="replace"))
            if not isinstance(data, dict):
                continue
            for t in data.get("tickets") or []:
                if isinstance(t, dict) and t.get("number") in ticket_nums:
                    st = str(t.get("state") or "").lower()
                    if st == "closed":
                        return True
        except Exception:
            continue
    return False


def _has_newer_run_for_ticket(
    runs_dir: Path,
    current_run_folder: Path,
    current_run_id: str,
    meta: dict,
    ticket_nums: list[int],
) -> bool:
    """Check if a newer peer run in runs_dir references the same ticket."""
    my_created_at = meta.get("created_at") or ""
    my_mtime = current_run_folder.stat().st_mtime

    for peer in runs_dir.iterdir():
        if not peer.is_dir() or peer.name == current_run_id or peer.name.startswith("_"):
            continue

        peer_meta = {}
        peer_rj = peer / "run.json"
        if peer_rj.is_file():
            try:
                peer_meta = json.loads(peer_rj.read_text(encoding="utf-8", errors="replace"))
            except Exception:
                pass

        peer_nums = _extract_ticket_numbers(peer_meta, peer.name)
        if any(tn in peer_nums for tn in ticket_nums):
            peer_created_at = peer_meta.get("created_at") or ""
            if my_created_at and peer_created_at:
                if peer_created_at > my_created_at:
                    return True
            else:
                if peer.stat().st_mtime > my_mtime:
                    return True
    return False


_MERGED_CACHE: dict[Tuple[str, str], bool] = {}


def _is_branch_merged(meta: dict, run_id: str) -> bool:
    """Check if the run's branch is merged into HEAD in cwd."""
    cwd = meta.get("cwd") or os.getcwd()
    try:
        p_cwd = Path(cwd)
        if not (p_cwd / ".git").exists() and not any((p / ".git").exists() for p in p_cwd.parents):
            return False
    except Exception:
        return False

    candidates = []
    if meta.get("branch"):
        candidates.append(str(meta["branch"]))
    if meta.get("group"):
        candidates.append(f"task/{meta['group']}")
        candidates.append(f"batch/{meta['group']}")
        candidates.append(str(meta["group"]))
    if run_id:
        candidates.append(f"task/{run_id}")

    seen = set()
    for branch in candidates:
        if not branch or branch in seen:
            continue
        seen.add(branch)
        cache_key = (str(cwd), branch)
        if cache_key in _MERGED_CACHE:
            if _MERGED_CACHE[cache_key]:
                return True
            continue
        try:
            res = subprocess.run(
                ["git", "merge-base", "--is-ancestor", branch, "HEAD"],
                cwd=cwd,
                capture_output=True,
                check=False,
                creationflags=platform_ops.no_window_creationflags(),
            )
            if res.returncode == 0:
                _MERGED_CACHE[cache_key] = True  # only "merged" is final; "not yet merged" is re-checked
                return True
        except Exception:
            pass
    return False
