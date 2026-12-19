"""`agy-task.py timeline`: read-only low-concurrency windows for one supervisor session."""

from datetime import datetime, timezone
import json
from pathlib import Path
import sys
from ..run_folders import check_run_interrupted, get_default_runs_dir, is_reserved_runs_entry

NAME = "timeline"


def register(subparsers) -> None:
    p = subparsers.add_parser(NAME, help="List long periods with only 0 or 1 running worker in a supervisor session")
    p.add_argument("--session", required=True, help="Supervisor parent_session_id")
    p.add_argument("--since", default=None, help="Only look at time at/after this ISO timestamp")
    p.add_argument("--min-minutes", type=float, default=10.0, help="Minimum low-concurrency period length (default: 10)")
    p.add_argument("--format", choices=["text", "json"], default="text", help="Output format (default: text)")
    p.add_argument("--runs-dir", default=None, help="Runs output root directory")


def _ts(value):
    if not isinstance(value, str) or not value.strip(): return None
    try: parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError: return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _turn_dirs(run_dir: Path) -> list[Path]:
    turns = run_dir / "turns"
    if not turns.is_dir(): return []
    return sorted((d for d in turns.iterdir() if d.is_dir() and d.name.isdigit()), key=lambda d: int(d.name))


def _interval(path: Path, run_id: str):
    try:
        result = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError): return None
    if not isinstance(result, dict): return None
    start, end = _ts(result.get("started_at")), _ts(result.get("ended_at"))
    return {"run_id": run_id, "start": start, "end": end} if start and end and end >= start else None


def _running(run_dir: Path, run_data: dict, turn_dir: Path | None, run_id: str, now):
    if check_run_interrupted(run_dir): return None
    start = None
    for name in ("brief.md", "brief.txt"):
        path = (turn_dir or run_dir) / name
        if path.is_file():
            start = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
            break
    start = start or _ts(run_data.get("created_at"))
    return {"run_id": run_id, "start": start, "end": now} if start and start <= now else None


def _collect(runs_dir: Path, session: str, now):
    intervals, skipped, found = [], 0, False
    if not runs_dir.is_dir():
        return intervals, skipped, found
    for run_dir in sorted(d for d in runs_dir.iterdir() if d.is_dir() and not is_reserved_runs_entry(d.name)):
        try:
            run_data = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(run_data, dict) or run_data.get("parent_session_id") != session:
            continue
        found = True
        run_id, turns = str(run_data.get("run_id") or run_dir.name), _turn_dirs(run_dir)
        if not turns:
            skipped += 1
            continue
        for turn_dir in turns:
            path = turn_dir / "result.json"
            interval = (_interval(path, run_id) if path.is_file()
                        else _running(run_dir, run_data, turn_dir, run_id, now)
                        if turn_dir == turns[-1] else None)
            intervals.append(interval) if interval else None
            skipped += 0 if interval else 1
    return intervals, skipped, found


def _segments(intervals, start, end):
    if end <= start:
        return []
    points = sorted({start, end} | {t for i in intervals for t in (max(start, i["start"]), min(end, i["end"]))})
    segments = []
    for left, right in zip(points, points[1:]):
        if right <= left:
            continue
        middle = left + (right - left) / 2
        active = tuple(sorted(i["run_id"] for i in intervals if i["start"] <= middle < i["end"]))
        if segments and segments[-1]["end"] == left and segments[-1]["active"] == active: segments[-1]["end"] = right
        else: segments.append({"start": left, "end": right, "active": active})
    return segments


def _summary(intervals, skipped, session, since, min_minutes, now):
    if intervals:
        start = max(min(i["start"] for i in intervals), since) if since else min(i["start"] for i in intervals)
        end = max(max(i["end"] for i in intervals), start)
    else:
        start = end = since or now
    clipped = [{"run_id": i["run_id"], "start": max(start, i["start"]), "end": min(end, i["end"])} for i in intervals if i["end"] > start and i["start"] < end]
    segments = _segments(clipped, start, end)
    total = max(0.0, (end - start).total_seconds())
    weighted = sum((s["end"] - s["start"]).total_seconds() * len(s["active"]) for s in segments)
    periods = []
    for segment in segments:
        count, seconds = len(segment["active"]), (segment["end"] - segment["start"]).total_seconds()
        if count <= 1 and seconds >= min_minutes * 60:
            periods.append({"concurrency": count, "start": segment["start"].isoformat(), "end": segment["end"].isoformat(),
                            "seconds": round(seconds, 3), "minutes": round(seconds / 60.0, 3), "run_ids": list(segment["active"])})
    return {"session": session, "window_start": start.isoformat(), "window_end": end.isoformat(), "total_seconds": round(total, 3),
            "total_minutes": round(total / 60.0, 3), "average_concurrency": round(weighted / total, 4) if total else 0.0,
            "min_minutes": min_minutes, "low_periods": periods, "skipped_records": skipped}


def _print_text(summary: dict) -> None:
    print(f"Session: {summary['session']}")
    print(f"Window: {summary['window_start']} .. {summary['window_end']} ({summary['total_minutes']:.1f} min)")
    print(f"Total duration: {summary['total_minutes']:.1f} min")
    print(f"Average concurrency: {summary['average_concurrency']:.2f}")
    print(f"Low-concurrency periods (>= {summary['min_minutes']:g} min):")
    if not summary["low_periods"]:
        print("  none")
    for period in summary["low_periods"]:
        suffix = f"; runs: {', '.join(period['run_ids'])}" if period["run_ids"] else ""
        print(f"  concurrency {period['concurrency']}: {period['start']} .. {period['end']} ({period['minutes']:.1f} min){suffix}")
    print(f"Skipped records: {summary['skipped_records']}")



def run(args) -> None:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    runs_dir = (Path(args.runs_dir) if args.runs_dir else get_default_runs_dir()).expanduser().resolve()
    since = _ts(args.since) if args.since else None
    if args.since and since is None:
        sys.stderr.write(f"Error: invalid --since timestamp '{args.since}'.\n")
        sys.exit(2)
    now = datetime.now(timezone.utc)
    intervals, skipped, found = _collect(runs_dir, args.session, now)
    if not found:
        sys.stderr.write(f"Error: no runs for session '{args.session}' in '{runs_dir}'.\n")
        sys.exit(1)
    summary = _summary(intervals, skipped, args.session, since, max(0.0, float(args.min_minutes)), now)
    if args.format == "json":
        print(json.dumps(summary, indent=2, ensure_ascii=False))
    else:
        _print_text(summary)
