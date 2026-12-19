"""Index builder: aggregates worker runs, transcripts, and session hierarchies."""

import logging
import os
from pathlib import Path
from typing import Dict, List, Optional, Union

from .common import is_reserved_runs_entry, with_index_lock
from .summaries import read_run_summary
from .transcripts import (
    command_matches_run,
    extract_transcript_commands,
    parse_claude_transcript,
)

logger = logging.getLogger(__name__)

@with_index_lock
def build_history(
    runs_dir: Optional[Union[str, Path]] = None,
    claude_projects_dir: Optional[Union[str, Path]] = None,
    stall_min: float = 10.0,
) -> dict:
    """Build the run history index model from runs_dir and claude_projects_dir."""
    if runs_dir is None:
        runs_dir = os.environ.get("AGY_TASK_RUNS_DIR") or (Path.home() / ".agent-runs")
    runs_p = Path(runs_dir).expanduser().resolve()

    if claude_projects_dir is None:
        claude_projects_dir = Path.home() / ".claude" / "projects"
    claude_p = Path(claude_projects_dir).expanduser().resolve()

    stall_sec = float(stall_min) * 60.0

    runs_by_id: Dict[str, dict] = {}
    if runs_p.exists() and runs_p.is_dir():
        for entry in os.scandir(runs_p):
            item = Path(entry.path)
            if entry.is_dir() and not is_reserved_runs_entry(item.name):
                try:
                    parsed = read_run_summary(item, stall_threshold_seconds=stall_sec)
                except Exception:
                    logger.exception("Skipping unreadable run %s", item.name)
                    continue
                if parsed:
                    runs_by_id[parsed["run_id"]] = parsed

    transcript_files: Dict[str, Path] = {}
    if claude_p.exists() and claude_p.is_dir():
        try:
            for proj_dir in claude_p.iterdir():
                if proj_dir.is_dir():
                    for f in proj_dir.glob("*.jsonl"):
                        transcript_files[f.stem] = f
        except Exception:
            pass

    if transcript_files:
        for run_id, run_data in runs_by_id.items():
            if not run_data.get("parent_session_id"):
                inferred_sid = None
                for sid, tpath in transcript_files.items():
                    cmds = extract_transcript_commands(tpath)
                    if any(command_matches_run(cmd, run_id) for cmd in cmds):
                        inferred_sid = sid
                        break
                if inferred_sid:
                    run_data["parent_session_id"] = inferred_sid
                    run_data["link_inferred"] = True
                    run_data["inferred"] = True

    for rid, run in runs_by_id.items():
        children = [r for r in runs_by_id.values() if r.get('parent_run_id') == rid]
        run['nested_runs'] = [r['run_id'] for r in children]
        run['timeline'] = [dict(t, type='turn') for t in run.get('turns', [])]

    session_all_runs: Dict[str, List[dict]] = {}
    unlinked_runs: List[dict] = []
    for run_data in runs_by_id.values():
        current, visited = run_data, set()
        psid = current.get('parent_session_id')
        while not psid and current.get('parent_run_id') in runs_by_id:
            pid = current['parent_run_id']
            if pid in visited: break
            visited.add(pid)
            current = runs_by_id[pid]
            psid = current.get('parent_session_id')
        if psid: session_all_runs.setdefault(psid, []).append(run_data)
        else: unlinked_runs.append(run_data)

    sessions_by_id: Dict[str, dict] = {}
    session_ids = set(session_all_runs)

    for sid in list(session_ids):
        all_list = session_all_runs.get(sid, [])

        tfile = transcript_files.get(sid)
        sdata = parse_claude_transcript(tfile) if tfile else None
        sdata = sdata or {"title": sid, "project": (all_list[0].get("project") if all_list else None)}

        last_act = sdata.get("last_activity_at")
        for r in all_list:
            rc_ts = r.get("updated_at") or r.get("created_at")
            if rc_ts and (not last_act or rc_ts > last_act):
                last_act = rc_ts

        active_runs = [r for r in all_list if r.get("status") in ("running", "waiting", "stalled")]
        has_active_run = len(active_runs) > 0
        active_status = active_runs[0].get("status") if active_runs else None

        sessions_by_id[sid] = {
            "id": sid,
            "title": sdata.get("title", sid),
            "project": sdata.get("project", "unknown"),
            "started_at": sdata.get("started_at"),
            "last_activity_at": last_act,
            "run_ids": [r["run_id"] for r in all_list],
            "has_active_run": has_active_run,
            "active_status": active_status,
            "summary": sdata.get("summary"),
            "recap": sdata.get("recap"),
        }

    if unlinked_runs:
        earliest_c = None
        latest_c = None
        unlinked_proj = "Unlinked"

        for r in unlinked_runs:
            c_at = r.get("created_at") or ""
            if c_at:
                if earliest_c is None or c_at < earliest_c:
                    earliest_c = c_at
                if latest_c is None or c_at > latest_c:
                    latest_c = c_at
            if unlinked_proj == "Unlinked" and r.get("project"):
                unlinked_proj = r["project"]

        active_unlinked = [r for r in unlinked_runs if r.get("status") in ("running", "waiting", "stalled")]
        sessions_by_id["unlinked"] = {
            "id": "unlinked",
            "title": "Unlinked Runs",
            "project": unlinked_proj,
            "started_at": earliest_c,
            "last_activity_at": latest_c,
            "run_ids": [r["run_id"] for r in unlinked_runs],
            "has_active_run": len(active_unlinked) > 0,
            "active_status": active_unlinked[0].get("status") if active_unlinked else None,
            "summary": None,
            "recap": None,
        }

    return {
        "runs": runs_by_id,
        "sessions": sessions_by_id,
    }
