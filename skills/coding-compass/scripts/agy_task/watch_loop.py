"""Loop detection and command extraction for watcher."""

from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
from typing import TYPE_CHECKING, Dict, List, Optional, Tuple

from .run_folders import is_reserved_runs_entry

if TYPE_CHECKING:
    from .watch import WatchFinding


def find_nested_runs(worker_id: str, runs_dir: Path) -> List[str]:
    """Find all nested run IDs whose parent is worker_id (recursively)."""
    if not runs_dir.is_dir():
        return []
    nested, to_check, visited = [], [worker_id], {worker_id}
    while to_check:
        curr = to_check.pop(0)
        try:
            for entry in runs_dir.iterdir():
                if not entry.is_dir() or is_reserved_runs_entry(entry.name) or entry.name in visited:
                    continue
                rj = entry / "run.json"
                if rj.is_file():
                    try:
                        d = json.loads(rj.read_text(encoding="utf-8"))
                        if (d.get("parent_run_id") or d.get("parent")) == curr:
                            nested.append(entry.name)
                            visited.add(entry.name)
                            to_check.append(entry.name)
                    except Exception:
                        pass
        except Exception:
            pass
    return nested


def _extract_stream_commands_and_errors(stream: Path, tool: Optional[str] = None) -> Tuple[List[str], List[str]]:
    from run_history.stream_steps import commands_and_errors
    return commands_and_errors(stream, tool=tool)


def check_looping(run_id: str, run_dir: Path, runs_dir: Path, repeat: int, parent_id: Optional[str] = None):
    from .watch import KIND_ZH, WatchFinding, get_latest_turn_dir
    from run_history.stream_steps import commands_and_errors
    zh = KIND_ZH["looping"]
    stream = get_latest_turn_dir(run_dir) / "stream.ndjson"
    tool = None
    rj = run_dir / "run.json"
    if rj.is_file():
        try:
            d = json.loads(rj.read_text(encoding="utf-8"))
            tool = d.get("agent") or d.get("backend")
        except Exception:
            pass
    commands, errors = commands_and_errors(stream, tool=tool)

    for items, label in [(commands, "command"), (errors, "error")]:
        tail = items[-repeat:]
        if len(tail) >= repeat and len(set(tail)) == 1:
            prev = tail[0].split(" || ")[0]
            return WatchFinding(
                run_id=run_id, kind="looping", message=f"worker {zh}: {run_id}",
                line=f"[{run_id}] looping: {label} repeated {repeat} times in a row with the same result: {prev}",
                details={"repeat": repeat, label: prev}, parent_id=parent_id,
            )

    nested = find_nested_runs(run_id, runs_dir)
    if len(nested) >= repeat:
        counts: Dict[str, int] = {}
        for nid in nested:
            bf = runs_dir / nid / "turns" / "001" / "brief.md"
            if not bf.is_file():
                bf = runs_dir / nid / "brief.md"
            if bf.is_file():
                try:
                    bt = bf.read_text(encoding="utf-8").strip()
                    if bt:
                        counts[bt] = counts.get(bt, 0) + 1
                        if counts[bt] >= repeat:
                            return WatchFinding(
                                run_id=run_id, kind="looping", message=f"worker {zh}: {run_id}",
                                line=f"[{run_id}] looping: nested run started {repeat} times with the same brief",
                                details={"repeat": repeat, "brief": bt[:80]}, parent_id=parent_id,
                            )
                except Exception:
                    pass
    return None


def count_capacity_reconnects(stream_path: Path) -> int:
    """Count top-level error lines that report a capacity reconnect."""
    try:
        lines = stream_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return 0
    count = 0
    for line in lines:
        try:
            ev = json.loads(line)
        except Exception:
            continue
        if not isinstance(ev, dict) or ev.get("type") != "error":
            continue
        text = str(ev.get("message") or ev.get("error") or ev.get("text") or "")
        lowered = text.lower()
        if "reconnecting" in lowered and ("capacity" in lowered or "满载" in text):
            count += 1
    return count


def _capacity_reported_for_turn(run_id: str, run_dir: Path) -> bool:
    """Return True when this run already logged a capacity alert for the latest turn."""
    from .watch import get_latest_turn_dir

    findings = run_dir / "watch_findings.jsonl"
    turn_dir = get_latest_turn_dir(run_dir)
    turn_brief = turn_dir / "brief.md"
    if not turn_brief.is_file():
        turn_brief = turn_dir / "brief.txt"
    try:
        turn_ref = turn_brief if turn_brief.is_file() else turn_dir
        turn_started = turn_ref.stat().st_mtime
        lines = findings.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return False
    for line in lines:
        try:
            rec = json.loads(line)
            when = datetime.fromisoformat(str(rec.get("ts"))).timestamp()
        except (ValueError, TypeError, AttributeError):
            continue
        if (
            rec.get("run_id") == run_id
            and rec.get("kind") == "capacity_reconnect"
            and when >= turn_started
        ):
            return True
    return False


def check_capacity_reconnect(
    run_id: str, run_dir: Path, parent_id: Optional[str] = None
) -> Optional[WatchFinding]:
    from .wait import check_run_done
    from .watch import CAPACITY_RECONNECT_LIMIT, KIND_ZH, WatchFinding, get_latest_turn_dir

    if check_run_done(run_dir)[0] or _capacity_reported_for_turn(run_id, run_dir):
        return None
    count = count_capacity_reconnects(get_latest_turn_dir(run_dir) / "stream.ndjson")
    if count < CAPACITY_RECONNECT_LIMIT:
        return None
    zh = KIND_ZH["capacity_reconnect"]
    return WatchFinding(
        run_id=run_id, kind="capacity_reconnect",
        message=f"worker {zh}: {run_id}",
        line=(
            f"[{run_id}] 官方满载重连 {count} 次，"
            "可考虑 resume --codex-channel relay 改走中转"
        ),
        details={"reconnects": count}, parent_id=parent_id,
    )
