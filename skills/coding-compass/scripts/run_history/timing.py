"""Turn timing and status derivation for worker runs."""

from datetime import datetime, timezone
import json
from pathlib import Path
import time
from typing import Any, List, NamedTuple, Optional

from .common import is_pid_alive


class TurnTiming(NamedTuple):
    started_at: str
    ended_at: str
    approximate: bool
    open: bool
    duration: float


def derive_turn_status(
    turn_folder: Path,
    run_folder: Optional[Path] = None,
    stall_threshold_seconds: float = 600.0,
    now: Optional[float] = None,
) -> str:
    """Derive status for a single turn from its folder.

    Rules:
    - result.json status SUCCESS -> done;
    - any other status, non-zero exit_code or timed_out -> failed;
    - no result yet and run folder has state.json {"state":"waiting"} -> waiting;
    - no result yet and stream.ndjson modified within stall threshold -> running;
    - no result yet and stream silent longer than threshold -> stalled.
    """
    if now is None:
        now = time.time()

    res_file = turn_folder / "result.json"
    if not res_file.exists() and run_folder and run_folder != turn_folder:
        # A numbered turn without its own result is still in flight. The
        # run-level result.json belongs to a previous turn (resume does not
        # rotate it), so it must not mask the latest turn.
        is_numbered_turn = turn_folder.name.isdigit() and turn_folder.parent.name == "turns"
        if not is_numbered_turn and (run_folder / "result.json").exists():
            res_file = run_folder / "result.json"
    if res_file.exists():
        try:
            res_data = json.loads(res_file.read_text(encoding="utf-8", errors="replace"))
            status = res_data.get("status")
            exit_code = res_data.get("exit_code")
            timed_out = res_data.get("timed_out", False)

            if status == "INTERRUPTED":
                return "interrupted"
            if status == "NEEDS_APPROVAL":
                return "blocked"
            if status == "BLOCKED":
                return "blocked"
            if status == "SUCCESS" and exit_code in (0, None) and not timed_out:
                return "done"
            else:
                return "failed"
        except Exception:
            return "failed"

    rf = run_folder or turn_folder
    run_json = rf / "run.json"
    rj_data = {}
    if run_json.exists():
        try:
            rj_data = json.loads(run_json.read_text(encoding="utf-8", errors="replace"))
            if rj_data.get("latest_status") == "INTERRUPTED":
                return "interrupted"
            if rj_data.get("latest_status") == "NEEDS_APPROVAL":
                return "blocked"
            if rj_data.get("latest_status") == "BLOCKED":
                return "blocked"
        except Exception:
            pass

    # Dead PID and stream older than 2 minutes -> interrupted
    pid_file = (turn_folder / "pid") if (turn_folder / "pid").exists() else ((rf / "pid") if (rf / "pid").exists() else None)
    if pid_file:
        try:
            pid = int(pid_file.read_text(encoding="utf-8", errors="replace").strip())
            if not is_pid_alive(pid):
                stream_file = turn_folder / "stream.ndjson"
                st_mtime = stream_file.stat().st_mtime if stream_file.exists() else turn_folder.stat().st_mtime
                if (now - st_mtime) > 120.0:
                    return "interrupted"
        except Exception:
            pass

    state_file = rf / "state.json"
    if not state_file.exists() and rf != turn_folder:
        state_file = turn_folder / "state.json"
    if state_file.exists():
        try:
            st_data = json.loads(state_file.read_text(encoding="utf-8", errors="replace"))
            if st_data.get("state") == "waiting":
                return "waiting"
        except Exception:
            pass

    # Check stream.ndjson mtime
    stream_file = turn_folder / "stream.ndjson"
    if stream_file.exists():
        try:
            mtime = stream_file.stat().st_mtime
        except Exception:
            mtime = now
    else:
        brief_file = turn_folder / "brief.md"
        if not brief_file.exists():
            brief_file = turn_folder / "brief.txt"
        if brief_file.exists():
            try:
                mtime = brief_file.stat().st_mtime
            except Exception:
                mtime = now
        else:
            try:
                mtime = turn_folder.stat().st_mtime
            except Exception:
                mtime = now

    elapsed = now - mtime
    return "running" if elapsed <= stall_threshold_seconds else "stalled"


def derive_run_status(
    run_folder: Path,
    stall_threshold_seconds: float = 600.0,
    now: Optional[float] = None,
) -> str:
    """Derive status for a worker run from its folder."""
    if not run_folder.is_dir():
        return "UNKNOWN"

    run_json = run_folder / "run.json"
    rj_data = {}
    if run_json.exists():
        try:
            rj_data = json.loads(run_json.read_text(encoding="utf-8", errors="replace"))
            if rj_data.get("latest_status") == "INTERRUPTED":
                return "interrupted"
            if rj_data.get("latest_status") == "NEEDS_APPROVAL":
                return "blocked"
            if rj_data.get("latest_status") == "BLOCKED":
                return "blocked"
        except Exception:
            pass

    res_status = None
    turns_dir = run_folder / "turns"
    if turns_dir.exists() and turns_dir.is_dir():
        turn_subdirs = []
        for p in turns_dir.iterdir():
            if p.is_dir() and p.name.isdigit():
                turn_subdirs.append(p)
        if turn_subdirs:
            turn_subdirs.sort(key=lambda p: int(p.name))
            res_status = derive_turn_status(
                turn_subdirs[-1],
                run_folder=run_folder,
                stall_threshold_seconds=stall_threshold_seconds,
                now=now,
            )

    if res_status is None:
        res_status = derive_turn_status(
            run_folder,
            run_folder=run_folder,
            stall_threshold_seconds=stall_threshold_seconds,
            now=now,
        )

    if res_status in ("running", "waiting", "stalled"):
        try:
            from .auto_finish import check_auto_finished
            is_fin, _ = check_auto_finished(run_folder, metadata=rj_data)
            if is_fin:
                return "done"
        except Exception:
            pass
    return res_status


def derive_turn_timing(
    res_file: Path,
    res_data: dict,
    brief_file: Path,
    stream_file: Path,
    fallback_dir: Path,
    now: float,
) -> TurnTiming:
    """Derive TurnTiming(started_at, ended_at, approximate, open, duration) for a turn.

    Contract:
    - If started_at and ended_at in res_data: exact (approximate=False, open=False).
    - If result.json exists without started_at/ended_at:
        start = brief.md mtime, end = result.json mtime, approximate=True, open=False.
    - If no result.json:
        start = brief.md mtime, end = now, approximate=False, open=True.
    """
    has_res = res_file.exists()
    s_at = res_data.get("started_at") if has_res else None
    e_at = res_data.get("ended_at") if has_res else None

    def get_start_mtime() -> float:
        if brief_file.exists():
            try:
                return brief_file.stat().st_mtime
            except Exception:
                pass
        alt_brief = brief_file.parent / "brief.txt"
        if alt_brief.exists():
            try:
                return alt_brief.stat().st_mtime
            except Exception:
                pass
        if stream_file.exists():
            try:
                return stream_file.stat().st_mtime
            except Exception:
                pass
        try:
            return fallback_dir.stat().st_mtime
        except Exception:
            return now

    if s_at and e_at:
        try:
            dt_s = datetime.fromisoformat(s_at)
            dt_e = datetime.fromisoformat(e_at)
            dur = max(0.0, (dt_e - dt_s).total_seconds())
            return TurnTiming(s_at, e_at, False, False, dur)
        except Exception:
            pass

    if has_res:
        b_mtime = get_start_mtime()
        try:
            r_mtime = res_file.stat().st_mtime
        except Exception:
            r_mtime = b_mtime
        if r_mtime < b_mtime:
            r_mtime = b_mtime
        s_iso = datetime.fromtimestamp(b_mtime, tz=timezone.utc).isoformat()
        e_iso = datetime.fromtimestamp(r_mtime, tz=timezone.utc).isoformat()
        dur = max(0.0, r_mtime - b_mtime)
        if dur < 0.05 and res_data:
            fallback_dur = res_data.get("duration") if res_data.get("duration") is not None else res_data.get("duration_seconds")
            if fallback_dur is not None:
                try:
                    dur = float(fallback_dur)
                except Exception:
                    pass
        return TurnTiming(s_iso, e_iso, True, False, dur)
    else:
        b_mtime = get_start_mtime()
        end_ts = b_mtime if now < b_mtime else now
        s_iso = datetime.fromtimestamp(b_mtime, tz=timezone.utc).isoformat()
        e_iso = datetime.fromtimestamp(end_ts, tz=timezone.utc).isoformat()
        dur = max(0.0, end_ts - b_mtime)
        return TurnTiming(s_iso, e_iso, False, True, dur)


def make_turn_dict(
    turn_num: int,
    turn_status: str,
    turn_created_at: str,
    timing: TurnTiming,
    brief_text: str,
    reply_text: str,
    raw_status: Any,
    duration: float,
    usage: Any,
    tool_steps: List[dict],
    raw_log: Any,
    summary: Any = None,
    reply_first_line: Optional[str] = None,
    approval_request: Optional[dict] = None,
) -> dict:
    real_duration = timing.duration
    if reply_first_line is None:
        first_lines = reply_text.strip().splitlines()
        reply_first_line = first_lines[0].strip() if first_lines else ""
    return {
        "type": "turn",
        "turn_num": turn_num,
        "status": turn_status,
        "created_at": turn_created_at,
        "started_at": timing.started_at,
        "ended_at": timing.ended_at,
        "approximate": timing.approximate,
        "open": timing.open,
        "duration": real_duration,
        "summary": summary,
        "reply_first_line": reply_first_line,
        "approval_request": approval_request,
        "brief": {
            "sender": "supervisor",
            "text": brief_text,
        },
        "reply": {
            "sender": "worker",
            "text": reply_text,
            "status": raw_status,
            "derived_status": turn_status,
            "duration": real_duration,
            "usage": usage,
            "tool_steps": tool_steps,
            "raw_log": raw_log,
            "started_at": timing.started_at,
            "ended_at": timing.ended_at,
            "summary": summary,
            "reply_first_line": reply_first_line,
            "approval_request": approval_request,
        },
    }
