"""Render compact status group tables and no-output stall hints."""

import json
import sys
import time
from pathlib import Path

NO_OUTPUT_HINT_SEC = 300.0


def no_output_stall_minutes(run_dir: Path, now: float | None = None) -> int | None:
    """Return minutes without stream output once the turn passes the hint threshold."""
    if now is None:
        now = time.time()
    turns_dir = Path(run_dir) / "turns"
    latest = None
    if turns_dir.is_dir():
        digits = sorted([d for d in turns_dir.iterdir() if d.is_dir() and d.name.isdigit()])
        if digits:
            latest = digits[-1]
    if latest is None:
        return None
    if (latest / "result.json").is_file():
        return None
    stream = latest / "stream.ndjson"
    try:
        if stream.is_file() and stream.stat().st_size > 0:
            return None
    except OSError:
        pass
    start = None
    for name in ("brief.md", "brief.txt"):
        brief = latest / name
        if brief.is_file():
            start = brief.stat().st_mtime
            break
    if start is None:
        try:
            start = latest.stat().st_mtime
        except OSError:
            return None
    idle = max(0.0, now - start)
    if idle < NO_OUTPUT_HINT_SEC:
        return None
    return int(idle // 60)


def no_output_hint(run_id: str, run_dir: Path, status: str) -> str:
    """Return the stderr line that flags a silent running turn."""
    if status != "RUNNING":
        return ""
    mins = no_output_stall_minutes(run_dir)
    return f"[{run_id}] 疑似卡死：{mins} 分钟无输出" if mins is not None else ""


def run_latest_status(run_dir: Path) -> str:
    """Return the run.json latest_status, or UNKNOWN when unavailable."""
    try:
        data = json.loads((Path(run_dir) / "run.json").read_text(encoding="utf-8"))
        return str(data.get("latest_status") or "UNKNOWN")
    except (OSError, ValueError, TypeError):
        return "UNKNOWN"


def print_no_output_hint(run_id: str, run_dir: Path, status: str) -> bool:
    """Write the no-output hint to stderr, never stdout."""
    hint = no_output_hint(run_id, run_dir, status)
    if not hint:
        return False
    print(hint, file=sys.stderr, flush=True)
    return True


def resume_new_session_note(run_data: dict) -> str:
    """Return a status suffix when the latest turn started a new session."""
    sessions = run_data.get("resume_new_sessions")
    if not isinstance(sessions, list):
        return ""
    turn = run_data.get("turn_count")
    if any(isinstance(entry, dict) and entry.get("turn") == turn for entry in sessions):
        return ", resume: new-session"
    return ""


def _render_group_table(rows: list[dict], verbose: bool = False) -> str:
    hdr = f"{'RUN ID':<18} {'STATE':<16} {'TURN':<5} {'MINS':<6} {'LAST AGE':<10} {'LAST TOOL':<14} {'AHEAD':<6} {'DIFFSTAT'}"
    lines = [hdr]
    if verbose:
        for r in rows:
            lines.append(f"{r['id']:<18} {r['state']:<16} {str(r['turn']):<5} {r['dur'] / 60.0:.1f}m   {r['last_age']:<10} {r['last_tool']:<14} {r['ahead']:<6} {r['diffstat']}")
            if r.get("tickets"):
                lines.append(f"  tickets: {r['tickets']}, cwd: {r.get('cwd', '-')}")
        return "\n".join(lines) + "\n"

    cur_bytes = len(hdr.encode("utf-8")) + 1
    omitted = 0
    for idx, r in enumerate(rows):
        line = f"{r['id']:<18} {r['state']:<16} {str(r['turn']):<5} {r['dur'] / 60.0:.1f}m   {r['last_age']:<10} {r['last_tool']:<14} {r['ahead']:<6} {r['diffstat']}"
        l_len = len(line.encode("utf-8")) + 1
        if cur_bytes + l_len + 60 > 2048:
            omitted = len(rows) - idx
            break
        lines.append(line)
        cur_bytes += l_len
    if omitted > 0:
        lines.append(f"... ({omitted} more runs omitted; use --verbose)")
    return "\n".join(lines) + "\n"


def _print_progress_status(r_dir: Path, run_data: dict) -> None:
    """Print the latest-turn reconnect count and progress.md summary."""
    from .watch import get_latest_turn_dir
    from .watch_loop import count_capacity_reconnects

    stream = get_latest_turn_dir(r_dir) / "stream.ndjson"
    print(f"  满载重连: {count_capacity_reconnects(stream)} 次")
    temp_dir = run_data.get("temp_dir")
    if not temp_dir:
        print("  进度: 无进度")
        return
    path = Path(temp_dir) / "progress.md"
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        age_min = int(max(0.0, time.time() - path.stat().st_mtime) // 60)
        last = next((line.strip() for line in reversed(lines) if line.strip()), "")
    except OSError:
        last = ""
    print(f"  进度: {last} ({age_min} 分钟前)" if last else "  进度: 无进度")


def _extract_last_step_and_tool(r_dir: Path) -> tuple[str, str]:
    stream_path = None
    turns_dir = r_dir / "turns"
    if turns_dir.is_dir():
        turns = sorted([d for d in turns_dir.iterdir() if d.is_dir() and d.name.isdigit()])
        if turns:
            stream_path = turns[-1] / "stream.ndjson"
    if not stream_path or not stream_path.is_file():
        top = r_dir / "stream.ndjson"
        if top.is_file():
            stream_path = top

    last_age, last_tool = "-", "-"
    if stream_path and stream_path.is_file() and stream_path.stat().st_size > 0:
        idle_sec = max(0.0, time.time() - stream_path.stat().st_mtime)
        last_age = f"{int(idle_sec)}s" if idle_sec < 60 else f"{idle_sec / 60.0:.1f}m"
        try:
            for line in stream_path.read_text(encoding="utf-8", errors="replace").splitlines():
                if not line.strip():
                    continue
                try:
                    ev = json.loads(line)
                except Exception:
                    continue
                if ev.get("event") == "step_update" and ev.get("step_update", {}).get("tool_name"):
                    last_tool = ev["step_update"]["tool_name"]
                elif ev.get("type") == "item.completed":
                    itype = ev.get("item", {}).get("type")
                    if itype in ("command_execution", "CommandExecution"):
                        last_tool = "exec"
                    elif itype in ("file_change", "file_edit"):
                        last_tool = "file_edit"
                    elif itype in ("agent_message", "AgentMessage"):
                        last_tool = "message"
        except Exception:
            pass
    return last_age, last_tool
