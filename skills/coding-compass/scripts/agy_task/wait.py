"""Worker run wait loop, run completion checking, and wait CLI subcommand."""

import json
import os
from pathlib import Path
import sys
import time

from .quota_wait import host_is_alive
from .run_folders import check_and_mark_interrupted, get_default_runs_dir, is_reserved_runs_entry
from .status_table import print_no_output_hint, run_latest_status
from .tickets import parse_timeout


def check_run_done(run_dir: Path, min_turn: int | None = None) -> tuple[bool, str | None, Path | None]:
    """Check if a worker run is done.

    Returns (is_done, status, result_path).
    Done when a run's latest turn has result.json (using run.json turn_count to
    determine the latest turn; legacy folders use top-level result.json), or when
    the run meets the INTERRUPTED criteria.
    """
    run_json_path = run_dir / "run.json"
    if run_json_path.is_file():
        try:
            run_data = json.loads(run_json_path.read_text(encoding="utf-8"))
        except Exception:
            return False, None, None

        if (run_dir / "steer").is_dir() and any((run_dir / "steer").rglob("*.md")) and host_is_alive(run_data):
            return False, None, None

        try:
            turn_count = int(run_data.get("turn_count", 1))
        except (ValueError, TypeError):
            turn_count = 1
        if turn_count < 1:
            turn_count = 1

        tdir = run_dir / "turns"
        if tdir.is_dir():
            digits = sorted([int(d.name) for d in tdir.iterdir() if d.is_dir() and d.name.isdigit()])
            if digits and digits[-1] > turn_count:
                turn_count = digits[-1]

        if min_turn is not None and turn_count < min_turn:
            return False, None, None

        turn_result = run_dir / "turns" / f"{turn_count:03d}" / "result.json"
        if turn_result.is_file():
            try:
                res_data = json.loads(turn_result.read_text(encoding="utf-8"))
                status = res_data.get("status") or run_data.get("latest_status") or "UNKNOWN"
                return True, status, turn_result.resolve()
            except Exception:
                return False, None, None

        if not (run_dir / "turns").exists():
            top_result = run_dir / "result.json"
            if top_result.is_file():
                try:
                    res_data = json.loads(top_result.read_text(encoding="utf-8"))
                    status = res_data.get("status") or run_data.get("latest_status") or "UNKNOWN"
                    return True, status, top_result.resolve()
                except Exception:
                    return False, None, None

        if check_and_mark_interrupted(run_dir, write_result=False):
            return True, "INTERRUPTED", None

        return False, None, None
    else:
        top_result = run_dir / "result.json"
        if top_result.is_file():
            try:
                res_data = json.loads(top_result.read_text(encoding="utf-8"))
                status = res_data.get("status", "UNKNOWN")
                return True, status, top_result.resolve()
            except Exception:
                return False, None, None

        if check_and_mark_interrupted(run_dir, write_result=False):
            return True, "INTERRUPTED", None

        return False, None, None


def wait_for_runs(
    target_ids: list[str],
    runs_dir: Path,
    any_one: bool = False,
    timeout_sec: float | None = None,
    poll_interval: float = 2.0,
    start_grace_sec: float = 60.0,
    watch: bool = False,
    stall_sec: float = 180.0,
    repeat: int = 3,
    verbose: bool = False,
) -> int:
    """Wait for one or more worker runs to reach a terminal state.

    Prints '[<id>] <status> <result path>' per finished run with the status
    actually observed. 'result: unavailable (no result.json)' means the run
    ended without a result file, as with INTERRUPTED.
    Returns:
        0: requested terminal condition observed (all runs, or the first with
           any_one=True). This is not a success signal; read the printed status.
        1: unknown ID or invalid directory (after start_grace_sec if folder not yet created)
        2: timeout reached before completion (lists still-running IDs on stderr)
        5: watch event detected (over budget, stalled, looping, or official
           capacity reconnects reaching 5)
    """
    ordered_ids = list(dict.fromkeys(target_ids))

    for rid in ordered_ids:
        if is_reserved_runs_entry(rid):
            sys.stderr.write(f"Error: Run '{rid}' is a reserved runs-dir entry, not a worker run.\n")
            return 1

    start_time = time.time()
    finished_ids: set[str] = set()
    stall_notified: set[str] = set()
    notified_kinds: set[tuple[str, str]] = set()
    initial_turns: dict[str, int] = {}
    for rid in ordered_ids:
        r_dir = runs_dir / rid
        if r_dir.is_dir():
            rj = r_dir / "run.json"
            if rj.is_file():
                try:
                    rd = json.loads(rj.read_text(encoding="utf-8"))
                    tc = int(rd.get("turn_count", 1))
                    tdir = r_dir / "turns"
                    if tdir.is_dir():
                        digits = sorted([int(d.name) for d in tdir.iterdir() if d.is_dir() and d.name.isdigit()])
                        if digits and digits[-1] > tc:
                            tc = digits[-1]
                    initial_turns[rid] = tc
                except Exception:
                    pass

    while True:
        elapsed = time.time() - start_time
        for rid in ordered_ids:
            if rid in finished_ids:
                continue
            r_dir = runs_dir / rid
            if not r_dir.is_dir():
                if elapsed >= start_grace_sec:
                    sys.stderr.write(
                        f"Error: Run '{rid}' not found in '{runs_dir}' within start grace period ({start_grace_sec:.1f}s).\n"
                    )
                    return 1
                continue

            done, status, res_path = check_run_done(r_dir, min_turn=initial_turns.get(rid))
            if done:
                finished_ids.add(rid)
                req_path_extra = ""
                req_file = r_dir / "approval_request.json"
                if req_file.is_file():
                    try:
                        req_data = json.loads(req_file.read_text(encoding="utf-8"))
                        if req_data.get("target"):
                            req_path_extra = f" target: {req_data['target']}"
                    except Exception:
                        pass
                from .output import format_run_finished_output
                print(format_run_finished_output(rid, status, res_path, req_path_extra, r_dir, verbose), flush=True)
                if any_one:
                    return 0
            else:
                if rid not in stall_notified and print_no_output_hint(rid, r_dir, run_latest_status(r_dir)):
                    stall_notified.add(rid)

        if len(finished_ids) == len(ordered_ids):
            return 0

        if watch:
            from .watch import watch_iteration
            findings, _ = watch_iteration(
                target_ids=ordered_ids,
                runs_dir=runs_dir,
                stall_sec=stall_sec,
                repeat=repeat,
                notified_kinds=notified_kinds,
                now=time.time(),
                min_turns=initial_turns,
            )
            if findings:
                for f in findings:
                    print(f.line, flush=True)
                return 5

        if timeout_sec is not None and elapsed >= timeout_sec:
            still_running = [rid for rid in ordered_ids if rid not in finished_ids]
            sys.stderr.write(f"Timeout: still running: {', '.join(still_running)}\n")
            return 2

        sleep_time = poll_interval
        if timeout_sec is not None:
            remaining = timeout_sec - elapsed
            if remaining <= 0:
                still_running = [rid for rid in ordered_ids if rid not in finished_ids]
                sys.stderr.write(f"Timeout: still running: {', '.join(still_running)}\n")
                return 2
            sleep_time = min(poll_interval, remaining)

        unstarted = [rid for rid in ordered_ids if rid not in finished_ids and not (runs_dir / rid).is_dir()]
        if unstarted:
            remaining_grace = start_grace_sec - elapsed
            if remaining_grace > 0:
                sleep_time = min(sleep_time, remaining_grace)

        time.sleep(max(sleep_time, 0.01))


def cmd_wait(args):
    target_ids = []
    if args.id:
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

    timeout_sec = None
    if args.timeout:
        try:
            timeout_sec = parse_timeout(args.timeout)
        except Exception:
            sys.stderr.write(f"Error: Invalid timeout '{args.timeout}'.\n")
            sys.exit(1)

    poll_sec = 2.0
    if getattr(args, "poll_interval", None) is not None:
        try:
            parsed_poll = parse_timeout(str(args.poll_interval))
            if parsed_poll is not None and parsed_poll > 0:
                poll_sec = parsed_poll
        except Exception:
            poll_sec = 2.0

    start_grace_sec = 60.0
    if getattr(args, "start_grace", None) is not None:
        try:
            parsed_grace = parse_timeout(str(args.start_grace))
            if parsed_grace is not None and parsed_grace >= 0:
                start_grace_sec = parsed_grace
        except Exception:
            start_grace_sec = 60.0

    watch = bool(getattr(args, "watch", False))
    stall_sec = 180.0
    if getattr(args, "stall", None) is not None:
        try:
            s = parse_timeout(str(args.stall))
            if s is not None and s > 0:
                stall_sec = s
        except Exception:
            pass
    repeat = getattr(args, "repeat", 3) or 3

    rc = wait_for_runs(
        target_ids=target_ids,
        runs_dir=runs_dir,
        any_one=args.any,
        timeout_sec=timeout_sec,
        poll_interval=poll_sec,
        start_grace_sec=start_grace_sec,
        watch=watch,
        stall_sec=stall_sec,
        repeat=repeat,
        verbose=getattr(args, "verbose", False),
    )
    sys.exit(rc)
