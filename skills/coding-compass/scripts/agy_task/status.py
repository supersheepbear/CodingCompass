"""Status inspection CLI subcommand for worker runs and turns."""

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

from .run_folders import check_and_mark_interrupted, get_default_runs_dir, is_reserved_runs_entry
from .tickets import format_ticket_labels
from .repair_clock import collect_ticket_clocks, print_repair_reminders, ticket_key
from .repair_metrics import format_turn_metrics_lines
from .status_table import (
    _extract_last_step_and_tool,
    _print_progress_status,
    _render_group_table,
    print_no_output_hint,
    resume_new_session_note,
)
from .codex_failover import print_balance_hint


def _extract_git_stat(cwd_str: str | None, base_ref: str | None = None) -> tuple[str, str]:
    if not cwd_str or not Path(cwd_str).is_dir():
        return "-", "-"
    cwd = Path(cwd_str)
    base_sha = None
    for cand in ([base_ref] if base_ref else ["compass/v6-b2", "compass/v6-b1", "main", "master", "HEAD~1"]):
        if not cand:
            continue
        try:
            mb = subprocess.run(["git", "-C", str(cwd), "merge-base", "HEAD", cand], capture_output=True, text=True, errors="replace")
            if mb.returncode == 0 and mb.stdout.strip():
                base_sha = mb.stdout.strip()
                break
        except Exception:
            pass
    if not base_sha:
        return "0", "-"
    ahead, diffstat = "0", "-"
    try:
        cnt = subprocess.run(["git", "-C", str(cwd), "rev-list", "--count", f"{base_sha}..HEAD"], capture_output=True, text=True, errors="replace")
        if cnt.returncode == 0:
            ahead = cnt.stdout.strip()
        diff = subprocess.run(["git", "-C", str(cwd), "diff", "--shortstat", base_sha], capture_output=True, text=True, errors="replace")
        if diff.returncode == 0 and diff.stdout.strip():
            raw = diff.stdout.strip()
            ins = re.search(r'(\d+)\s+insertion', raw)
            dels = re.search(r'(\d+)\s+deletion', raw)
            diffstat = f"+{ins.group(1) if ins else 0}/-{dels.group(1) if dels else 0}"
        else:
            diffstat = "clean"
    except Exception:
        pass
    return ahead, diffstat


def _get_run_base_ref(r_dir: Path, run_data: dict) -> str | None:
    if run_data.get("base"):
        return run_data["base"]
    for bp in [r_dir / "brief.md", r_dir / "turns" / "001" / "brief.md"]:
        if bp.is_file():
            try:
                m = re.search(r'\b(?:base|from(?:\s+\S+)?)\s+([0-9a-fA-F]{7,40})\b', bp.read_text(encoding="utf-8", errors="replace"))
                if m:
                    return m.group(1)
            except Exception:
                pass
    return None


def _calculate_run_duration(r_dir: Path, run_data: dict, res_data: dict, status: str) -> tuple[float, str]:
    turns_dir = r_dir / "turns"
    if turns_dir.is_dir():
        turns = sorted([d for d in turns_dir.iterdir() if d.is_dir() and d.name.isdigit()])
        if turns:
            total_dur = 0.0
            for td in turns[:-1]:
                tr = td / "result.json"
                if tr.is_file():
                    try:
                        total_dur += json.loads(tr.read_text(encoding="utf-8")).get("duration", 0) or 0
                    except Exception:
                        pass
            last_res = turns[-1] / "result.json"
            if last_res.is_file() and status != "RUNNING":
                try:
                    total_dur += json.loads(last_res.read_text(encoding="utf-8")).get("duration", 0) or 0
                except Exception:
                    pass
            else:
                from .watch import calculate_run_elapsed_seconds
                total_dur += calculate_run_elapsed_seconds(r_dir, time.time())
            return total_dur, f"{total_dur:.1f}s"
    dur = res_data.get("duration", 0)
    if (not dur or status == "RUNNING") and r_dir.is_dir():
        from .watch import calculate_run_elapsed_seconds
        calc = calculate_run_elapsed_seconds(r_dir, time.time())
        if calc > 0:
            dur = calc
        elif run_data.get("created_at"):
            try:
                c_at = datetime.fromisoformat(run_data["created_at"])
                dur = max(0.0, (datetime.now(timezone.utc) - c_at).total_seconds())
            except Exception:
                pass
    dur_num = float(dur) if isinstance(dur, (int, float)) else 0.0
    return dur_num, f"{dur_num:.1f}s" if isinstance(dur, (int, float)) else str(dur)


def _print_turn_accounts(r_dir: Path, default_account: str = "unknown") -> None:
    turns_dir = r_dir / "turns"
    turn_dirs = sorted([d for d in turns_dir.iterdir() if d.is_dir()]) if turns_dir.exists() else []
    if turn_dirs:
        for td in turn_dirs:
            t_res_file = td / "result.json"
            t_acct = "unknown"
            if t_res_file.is_file():
                try:
                    t_acct = json.loads(t_res_file.read_text(encoding="utf-8")).get("account") or "unknown"
                except Exception:
                    pass
            t_idx = int(td.name) if td.name.isdigit() else td.name
            print(f"  turn {t_idx}: account: {t_acct}")
    elif default_account != "unknown":
        print(f"  turn 1: account: {default_account}")


def cmd_status(args):
    runs_dir = (Path(args.runs_dir) if args.runs_dir else get_default_runs_dir()).expanduser().resolve()
    if getattr(args, "history", False):
        from .history import format_scoped_history_text, get_scoped_history
        raw_h_id = getattr(args, "id", None) or os.environ.get("AGY_TASK_RUN_ID")
        run_id = raw_h_id[0] if isinstance(raw_h_id, list) else raw_h_id
        if not run_id:
            sys.stderr.write("Error: No run ID specified. Provide --id <run-id> or set AGY_TASK_RUN_ID.\n")
            sys.exit(1)
        if is_reserved_runs_entry(run_id):
            sys.stderr.write(f"Error: Run '{run_id}' is a reserved runs-dir entry, not a worker run.\n")
            sys.exit(1)
        text_format = getattr(args, "format", "text") != "json"
        try:
            scoped = get_scoped_history(run_id, runs_dir=runs_dir, include_body_offsets=text_format)
        except KeyError:
            sys.stderr.write(f"Error: Run '{run_id}' not found in '{runs_dir}'.\n")
            sys.exit(1)
        except Exception as e:
            sys.stderr.write(f"Error building scoped history for '{run_id}': {e}\n")
            sys.exit(1)

        if text_format:
            print(format_scoped_history_text(scoped, max_chars=getattr(args, "max_chars", 1000)), end="")
        else:
            print(json.dumps(scoped, indent=2, ensure_ascii=False))
        return

    if not runs_dir.exists():
        print("No runs found.")
        return

    raw_ids = getattr(args, "id", None)
    if isinstance(raw_ids, str):
        requested_ids = [raw_ids]
    elif isinstance(raw_ids, list):
        requested_ids = [str(x) for item in raw_ids for x in (item if isinstance(item, list) else [item]) if x]
    else:
        requested_ids = []

    group_filter = getattr(args, "group", None)
    verbose = getattr(args, "verbose", False)

    if requested_ids:
        for rid in requested_ids:
            if is_reserved_runs_entry(rid) or not (runs_dir / rid).exists():
                err = "is a reserved runs-dir entry, not a worker run." if is_reserved_runs_entry(rid) else f"not found in '{runs_dir}'."
                sys.stderr.write(f"Error: Run '{rid}' {err}\n")
                sys.exit(1)
        target_ids = requested_ids
    else:
        target_ids = [d.name for d in runs_dir.iterdir() if d.is_dir() and not is_reserved_runs_entry(d.name)]
        if not target_ids:
            print("No runs found.")
            return

    group_rows = []
    clocks, incomplete = collect_ticket_clocks(runs_dir)
    clock_tickets = set()

    for rid in sorted(target_ids):
        r_dir = runs_dir / rid
        run_json_path = r_dir / "run.json"
        res_path = r_dir / "result.json"

        run_data = {}
        if run_json_path.exists():
            try:
                run_data = json.loads(run_json_path.read_text(encoding="utf-8"))
            except Exception:
                pass

        if group_filter and run_data.get("group") != group_filter:
            continue

        valid_links = [link for link in (run_data.get("ticket_links") or [])
                       if ticket_key(link) is not None]
        run_block = run_data.get("block")
        links = [link for link in valid_links if (ticket_key(link), run_block) not in clock_tickets]
        print_repair_reminders(runs_dir, links, clocks=clocks, incomplete=incomplete, stream=sys.stdout, block=run_block)
        clock_tickets.update((ticket_key(link), run_block) for link in links)

        res_data = {}
        if res_path.exists():
            try:
                res_data = json.loads(res_path.read_text(encoding="utf-8"))
            except Exception:
                pass

        status_override = None
        if not res_data or run_data.get("latest_status") in {"RUNNING", "WAITING_QUOTA"}:
            if check_and_mark_interrupted(r_dir):
                if run_json_path.exists():
                    try:
                        run_data = json.loads(run_json_path.read_text(encoding="utf-8"))
                    except Exception:
                        pass
                else:
                    status_override = "INTERRUPTED"

        status = status_override or run_data.get("latest_status") or res_data.get("status", "UNKNOWN")
        if status == "WAITING_QUOTA":
            print(f"[{rid}] WAITING_QUOTA: expected retry/start: {run_data.get('quota_wait_until', 'unknown')}")
        ec = "-" if status == "WAITING_QUOTA" else res_data.get("exit_code", "-")
        dur_num, dur_str = _calculate_run_duration(r_dir, run_data, res_data, status)
        turns = run_data.get("turn_count") or res_data.get("num_turns", 1)
        cid = run_data.get("conversation_id") or res_data.get("conversation_id", "-")

        if group_filter:
            last_age, last_tool = _extract_last_step_and_tool(r_dir)
            ahead, diffstat = _extract_git_stat(run_data.get("cwd"), run_data.get("base"))
            tickets = format_ticket_labels(valid_links)
            group_rows.append({
                "id": rid,
                "state": status,
                "turn": turns,
                "dur": dur_num,
                "last_age": last_age,
                "last_tool": last_tool,
                "ahead": ahead,
                "diffstat": diffstat,
                "tickets": ", ".join(tickets),
                "cwd": run_data.get("cwd"),
                "metrics_lines": format_turn_metrics_lines(res_data),
            })
            continue

        if run_data or res_data:
            links = []
            if run_data.get("parent_session_id"):
                links.append(f"session={run_data['parent_session_id']}")
            if run_data.get("parent_run_id"):
                links.append(f"parent_run={run_data['parent_run_id']}")
            link_str = ", ".join(links) if links else "none"

            tickets = format_ticket_labels(valid_links)
            ticket_str = ", ".join(tickets) if tickets else "none"
            account = res_data.get("account") or run_data.get("account", "unknown")

            target_str = ""
            req_file = r_dir / "approval_request.json"
            if req_file.is_file():
                try:
                    t = json.loads(req_file.read_text(encoding="utf-8")).get("target")
                    if t:
                        target_str = f", target: {t}"
                except Exception:
                    pass
            elif res_data.get("requested_path"):
                target_str = f", target: {res_data['requested_path']}"

            print(
                f"[{rid}] status: {status}{target_str}, exit_code: {ec}, duration: {dur_str}, "
                f"turns: {turns}, account: {account}, cid: {cid}, run_link: {link_str}, tickets: {ticket_str}{resume_new_session_note(run_data)}"
            )
            print_no_output_hint(rid, r_dir, status)
            if requested_ids:
                _print_progress_status(r_dir, run_data)
            print_balance_hint(res_data)
            for line in format_turn_metrics_lines(res_data):
                print(line)
            if requested_ids:
                _print_turn_accounts(r_dir, account)
            continue

        stream_path = r_dir / "stream.ndjson"
        has_stream = stream_path.exists() or ((r_dir / "turns").exists() and any((t / "stream.ndjson").exists() for t in (r_dir / "turns").iterdir() if t.is_dir()))
        if has_stream:
            is_int = check_and_mark_interrupted(r_dir)
            st_text = "INTERRUPTED" if is_int else "RUNNING/UNFINISHED, result.json pending"
            print(f"[{rid}] status: {st_text}")
            if requested_ids:
                _print_turn_accounts(r_dir)
        else:
            print(f"[{rid}] status: NO_DATA")

    if group_filter:
        if not group_rows:
            print(f"No runs found for group '{group_filter}'.")
        else:
            print(_render_group_table(group_rows, verbose=verbose), end="")
            for row in group_rows:
                lines = row.get("metrics_lines") or []
                for line in (lines if verbose else [ln for ln in lines if "⚠ 修复轮长测试" in ln]):
                    print(f"[{row['id']}] {line}")

    if getattr(args, "format", "text") != "json":
        from .ticket_cleanup import print_leftover_ticket_reminders
        limit = {tk for tk, _ in clock_tickets if tk is not None} if requested_ids else None
        print_leftover_ticket_reminders(runs_dir, limit_tickets=limit)
