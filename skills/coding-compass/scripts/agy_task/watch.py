"""Worker watcher for time budgets, stalled runs, and loops."""

from dataclasses import dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
import time
from typing import Dict, List, Optional, Set, Tuple

from .notify import notify_if_enabled
from .run_folders import get_default_runs_dir, is_reserved_runs_entry
from .tickets import parse_timeout
from .wait import check_run_done


@dataclass
class WatchFinding:
    run_id: str
    kind: str  # "over_budget" | "stalled" | "looping"
    message: str
    line: str
    details: dict
    parent_id: Optional[str] = None


KIND_ZH = {"over_budget": "超时", "stalled": "卡住", "looping": "原地打转", "capacity_reconnect": "官方满载重连"}
CAPACITY_RECONNECT_LIMIT = 5


from .watch_loop import (
    check_capacity_reconnect,
    check_looping,
    find_nested_runs,
    _extract_stream_commands_and_errors,
)


def _turn_duration(tdir: Path, now: float) -> float:
    res, brief = tdir / "result.json", tdir / "brief.md"
    if not brief.is_file():
        brief = tdir / "brief.txt"
    if res.is_file():
        try:
            d = json.loads(res.read_text(encoding="utf-8"))
            s_at, e_at = d.get("started_at"), d.get("ended_at")
            if s_at and e_at:
                return max(0.0, (datetime.fromisoformat(e_at) - datetime.fromisoformat(s_at)).total_seconds())
            dur = d.get("duration") or d.get("duration_seconds")
            if dur is not None:
                return float(dur)
            b_m = brief.stat().st_mtime if brief.is_file() else res.stat().st_mtime
            return max(0.0, res.stat().st_mtime - b_m)
        except Exception:
            pass
    ref = brief if brief.is_file() else tdir
    try:
        return max(0.0, now - ref.stat().st_mtime)
    except Exception:
        return 0.0


def calculate_run_elapsed_seconds(run_dir: Path, now: float) -> float:
    return _turn_duration(get_latest_turn_dir(run_dir), now)


def get_latest_turn_dir(run_dir: Path) -> Path:
    tdir = run_dir / "turns"
    if tdir.is_dir():
        digits = sorted([d for d in tdir.iterdir() if d.is_dir() and d.name.isdigit()])
        if digits:
            return digits[-1]
    return run_dir


def get_active_tool_info(stream_path: Path) -> Optional[dict]:
    if not stream_path.is_file():
        return None
    try:
        from run_history.stream_steps import infer_tool_from_stream, parse_steps
        if infer_tool_from_stream(stream_path) == "commandcode":
            active = [step for step in parse_steps(stream_path, "commandcode") if step["state"] == "ACTIVE"]
            return next((step for step in active if step["tool_name"] == "shell_command"), active[-1] if active else None)
        steps = {}
        with open(stream_path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                if not line.strip():
                    continue
                ev = json.loads(line)
                step = ev.get("step_update") if ev.get("event") == "step_update" else ev
                if isinstance(step, dict) and step.get("step_type") == "tool":
                    idx = step.get("step_index", id(step))
                    steps[idx] = step
        active_steps = [st for st in steps.values() if st.get("state") == "ACTIVE"]
        if not active_steps:
            return None
        for st in active_steps:
            if st.get("tool_name") == "run_command":
                return st
        return active_steps[-1]
    except Exception:
        pass
    return None


def check_over_budget(run_id: str, run_dir: Path, now: float, parent_id: Optional[str] = None) -> Optional[WatchFinding]:
    rj, budget_sec = run_dir / "run.json", 2400.0
    if rj.is_file():
        try:
            d = json.loads(rj.read_text(encoding="utf-8"))
            if d.get("budget_sec") is not None:
                budget_sec = float(d["budget_sec"])
        except Exception:
            pass
    elapsed = calculate_run_elapsed_seconds(run_dir, now)
    if elapsed > budget_sec:
        zh = KIND_ZH["over_budget"]
        return WatchFinding(
            run_id=run_id, kind="over_budget", message=f"worker {zh}: {run_id}",
            line=f"[{run_id}] over_budget: elapsed {elapsed:.0f}s > budget {budget_sec:.0f}s",
            details={"elapsed_sec": elapsed, "budget_sec": budget_sec}, parent_id=parent_id,
        )
    return None


def check_stalled(
    run_id: str, run_dir: Path, stall_sec: float, now: float,
    parent_id: Optional[str] = None, cmd_limit_sec: float = 600.0,
) -> Optional[WatchFinding]:
    rj = run_dir / "run.json"
    if rj.is_file():
        try:
            d = json.loads(rj.read_text(encoding="utf-8"))
            if d.get("latest_status") != "RUNNING":
                return None
        except Exception:
            pass
    done, _, _ = check_run_done(run_dir)
    if done:
        return None
    tdir = get_latest_turn_dir(run_dir)
    stream = tdir / "stream.ndjson"
    if stream.is_file() and stream.stat().st_size > 0:
        last_act = stream.stat().st_mtime
    else:
        bf = tdir / "brief.md"
        if not bf.is_file():
            bf = tdir / "brief.txt"
        last_act = bf.stat().st_mtime if bf.is_file() else tdir.stat().st_mtime
    idle = now - last_act

    active_tool = get_active_tool_info(stream) if stream.is_file() else None
    if active_tool:
        tool_name = active_tool.get("tool_name", "")
        if tool_name in ("run_command", "shell_command"):
            if idle >= cmd_limit_sec:
                zh = KIND_ZH["stalled"]
                return WatchFinding(
                    run_id=run_id, kind="stalled", message=f"worker {zh}: {run_id}",
                    line=f"[{run_id}] stalled: active {tool_name} for {idle:.0f}s (limit {cmd_limit_sec:.0f}s)",
                    details={"idle_sec": idle, "stall_sec": cmd_limit_sec, "active_command": True},
                    parent_id=parent_id,
                )
        return None

    if idle >= stall_sec:
        zh = KIND_ZH["stalled"]
        return WatchFinding(
            run_id=run_id, kind="stalled", message=f"worker {zh}: {run_id}",
            line=f"[{run_id}] stalled: no new stream line for {idle:.0f}s (stall threshold {stall_sec:.0f}s)",
            details={"idle_sec": idle, "stall_sec": stall_sec}, parent_id=parent_id,
        )
    return None




def record_and_notify_finding(finding: WatchFinding, runs_dir: Path, notified_kinds: Set[Tuple[str, str]]) -> None:
    key = (finding.run_id, finding.kind)
    if key not in notified_kinds:
        notified_kinds.add(key)
        notify_if_enabled(finding.message, finding.message, runs_dir=runs_dir)

    record = {
        "ts": datetime.now(timezone.utc).isoformat(), "run_id": finding.run_id,
        "kind": finding.kind, "message": finding.message, "details": finding.details,
    }
    rec_line = json.dumps(record, ensure_ascii=False) + "\n"
    targets = [runs_dir / finding.run_id]
    if finding.parent_id and (runs_dir / finding.parent_id).is_dir():
        targets.append(runs_dir / finding.parent_id)
    for folder in targets:
        try:
            folder.mkdir(parents=True, exist_ok=True)
            with open(folder / "watch_findings.jsonl", "a", encoding="utf-8") as f:
                f.write(rec_line)
        except Exception:
            pass

    if finding.kind in ("stalled", "looping"):
        hint_file = runs_dir / finding.run_id / "hint.txt"
        deliv_file = runs_dir / finding.run_id / "hint.delivered"
        if not hint_file.is_file() and not deliv_file.is_file():
            if finding.kind == "looping":
                rep = finding.details.get("repeat", 3)
                hint_msg = f"You failed {rep} times here; search the exact error, else stop and report."
            else:
                hint_msg = "Run stalled; search the exact error, else stop and report."
            try:
                hint_file.write_text(hint_msg, encoding="utf-8")
            except Exception:
                pass


def watch_iteration(
    target_ids: List[str], runs_dir: Path, stall_sec: float, repeat: int,
    notified_kinds: Set[Tuple[str, str]], now: Optional[float] = None,
    min_turns: Optional[Dict[str, int]] = None,
) -> Tuple[List[WatchFinding], List[Tuple[str, str, Optional[Path]]]]:
    if now is None:
        now = time.time()
    findings: List[WatchFinding] = []
    finished_watched: List[Tuple[str, str, Optional[Path]]] = []

    for wid in target_ids:
        wdir = runs_dir / wid
        if not wdir.is_dir():
            continue
        all_checks = [(wid, wdir, None)] + [(nid, runs_dir / nid, wid) for nid in find_nested_runs(wid, runs_dir)]
        for rid, rdir, parent in all_checks:
            for fn in (check_over_budget(rid, rdir, now, parent),
                       check_stalled(rid, rdir, stall_sec, now, parent),
                       check_looping(rid, rdir, runs_dir, repeat, parent),
                       check_capacity_reconnect(rid, rdir, parent)):
                if fn:
                    findings.append(fn)
        min_t = min_turns.get(wid) if min_turns else None
        done, status, res_path = check_run_done(wdir, min_turn=min_t)
        if done:
            finished_watched.append((wid, status or "SUCCESS", res_path))

    if findings:
        unique, seen = [], set()
        for f in findings:
            if f.kind == "capacity_reconnect":
                key = (f.run_id, f.kind)
                if key in seen:
                    continue
                seen.add(key)
            unique.append(f)
        for f in unique:
            record_and_notify_finding(f, runs_dir, notified_kinds)
        return unique, []
    return [], finished_watched


def watch_runs(
    target_ids: List[str], runs_dir: Path, poll_sec: float = 30.0, stall_sec: float = 180.0, repeat: int = 3, verbose: bool = False,
) -> int:
    notified: Set[Tuple[str, str]] = set()
    while True:
        findings, finished = watch_iteration(target_ids, runs_dir, stall_sec, repeat, notified, time.time())
        if findings:
            for f in findings:
                print(f.line, flush=True)
            return 5
        if finished:
            from .output import format_run_finished_output
            for wid, status, path in finished:
                rdir = runs_dir / wid
                print(format_run_finished_output(wid, status, path, "", rdir, verbose), flush=True)
            return 0
        time.sleep(max(0.01, poll_sec))


def cmd_watch(args) -> int:
    target_ids = []
    if getattr(args, "id", None):
        target_ids.extend(args.id)
    elif os.environ.get("AGY_TASK_RUN_ID"):
        target_ids.append(os.environ["AGY_TASK_RUN_ID"])
    else:
        sys.stderr.write("Error: No run ID specified. Provide --id <run-id> or set AGY_TASK_RUN_ID.\n")
        sys.exit(1)

    runs_dir = (Path(args.runs_dir) if args.runs_dir else get_default_runs_dir()).expanduser().resolve()
    extend_val = getattr(args, "extend", None)
    if extend_val:
        from .budget import extend_budget
        for rid in target_ids:
            r_dir = runs_dir / rid
            if r_dir.is_dir():
                extend_budget(r_dir, extend_val)

    poll_sec = 30.0
    if getattr(args, "poll", None) is not None:
        try:
            p = parse_timeout(str(args.poll))
            if p is not None and p > 0:
                poll_sec = p
        except Exception:
            pass

    stall_sec = 180.0
    if getattr(args, "stall", None) is not None:
        try:
            s = parse_timeout(str(args.stall))
            if s is not None and s > 0:
                stall_sec = s
        except Exception:
            pass

    repeat = getattr(args, "repeat", 3) or 3
    verbose = bool(getattr(args, "verbose", False))
    sys.exit(watch_runs(target_ids, runs_dir, poll_sec, stall_sec, repeat, verbose))
