"""`agy-task.py receipt` subcommand: print a worker's receipt or full reply as UTF-8."""

from datetime import UTC, datetime
import json
from io import TextIOWrapper
import os
from pathlib import Path
import sys
from typing import Any, NoReturn
import uuid
import re

from ..backends.commit import format_skipped_preexisting_warning
from ..receipt import error_detail_lines, mask_line, stderr_tail_lines
from ..repair_metrics import format_turn_metrics_lines
from ..retro_counter import reminder_line, retro_threshold
from ..run_folders import check_run_interrupted, get_default_runs_dir
from ..resume_brief import check_resume_goal
from ..worktree_inspect import ACTIVE_RUN_STATUSES
from compass_local import LocalConfigError
import git_remotes
import platform_ops

NAME = "receipt"
READABLE_BLANK_STATUSES = {"ERROR", "BLOCKED"}
ENTRY_POINT = Path(__file__).resolve().parents[2] / "agy-task.py"


def register(subparsers):
    parser = subparsers.add_parser(NAME, help="Print a run's receipt (or full reply with --response) as UTF-8")
    parser.add_argument("--id", required=True, help="Task/worker run ID")
    parser.add_argument(
        "--response",
        action="store_true",
        default=False,
        help="Print the latest turn's full reply; exit 1 when it is missing, null or blank",
    )
    parser.add_argument("--runs-dir", default=None, help="Runs root directory")


def _body_text(value) -> str | None:
    """Return printable text, or None when it is missing, null, blank or not a string.

    Objects only count when they carry a nonempty string `text`; an object with
    null or no text is a missing body, never a JSON document to print.
    """
    if isinstance(value, dict):
        value = value.get("text")
    if not isinstance(value, str) or not value.strip():
        return None
    return value


def _unavailable_reason(data: dict, key: str) -> str:
    """Name why `key` cannot be printed: missing, null, blank, or not text."""
    if key not in data:
        return f"{key} is missing"
    value = data[key]
    if value is None:
        return f"{key} is null"
    if isinstance(value, dict):
        return f"{key} object has no usable text"
    if isinstance(value, str):
        return f"{key} is blank"
    return f"{key} is not text"


def _latest_result(run_dir: Path) -> tuple[Path | None, str, str]:
    """Find the latest turn's result.json, mirroring wait's terminal-state contract.

    Returns (path, basis, reason). Turn archives win over the top-level copy, so a
    prior turn's success is never shown while a resumed turn has no result yet.
    Folders without `turns/` are legacy and use the top-level result.
    """
    run_data: dict = {}
    run_error = None
    run_json = run_dir / "run.json"
    if run_json.is_file():
        try:
            run_data = json.loads(run_json.read_text(encoding="utf-8"))
        except Exception as exc:
            run_error = f"run.json is unreadable ({exc})"

    turns_dir = run_dir / "turns"
    if turns_dir.is_dir():
        try:
            turn_count = int(run_data.get("turn_count", 1))
        except (TypeError, ValueError):
            turn_count = 1
        if turn_count < 1:
            turn_count = 1
        digits = sorted(int(d.name) for d in turns_dir.iterdir() if d.is_dir() and d.name.isdigit())
        if digits and digits[-1] > turn_count:
            turn_count = digits[-1]
        turn_result = turns_dir / f"{turn_count:03d}" / "result.json"
        if turn_result.is_file():
            return turn_result, "turn", ""
        state = "interrupted" if check_run_interrupted(run_dir) else "pending"
        run_status = run_data.get("latest_status")
        detail = f"latest turn {turn_count:03d} result is absent ({state}"
        detail += f"; run status {run_status})" if run_status else ")"
        detail += f": {turn_result}"
        if run_error:
            detail += f"; {run_error}"
        return None, "", detail

    top_result = run_dir / "result.json"
    if top_result.is_file():
        return top_result, "legacy", ""
    detail = "no turns/ archive and no top-level result.json"
    if run_error:
        detail += f"; {run_error}"
    return None, "", detail


def _dismiss_hint(run_id: str, runs_dir: Path) -> str:
    return platform_ops.shell_quote(
        [
            sys.executable,
            str(ENTRY_POINT),
            "dismiss",
            "--id",
            run_id,
            "--why",
            "<理由>",
            "--runs-dir",
            str(runs_dir),
        ]
    )


def _response_hint(run_id: str, runs_dir: Path) -> str:
    command = platform_ops.shell_quote(
        [
            sys.executable,
            str(ENTRY_POINT),
            "receipt",
            "--id",
            run_id,
            "--response",
            "--runs-dir",
            str(runs_dir),
        ]
    )
    return f"full response: {command}"


def _blank_body(data: dict, result_file: Path, run_id: str, runs_dir: Path) -> str:
    """Describe what is still known about a failed run whose body is blank."""
    error = _body_text(data.get("error"))
    stderr_file = result_file.parent / "stderr.txt"
    tail = stderr_tail_lines(stderr_file)
    lines = []
    if data.get("quota_message"):
        lines.append(data["quota_message"])
    if error:
        lines.append(mask_line(f"error: {error}"))
    lines.extend(error_detail_lines(data, skip_stderr_tail=bool(tail)))
    if tail:
        lines.append(f"stderr: {stderr_file}")
        lines.extend(tail)
    if not lines:
        lines.append("no error detail recorded")
    lines.append(f"Evidence: {result_file}")
    lines.append("回执字段缺失，已自动标记为已读；如需记录处理理由，可执行：")
    lines.append(_dismiss_hint(run_id, runs_dir))
    lines.append("标记后等待就不会再被它唤醒。")
    return "\n".join(lines)


def _record_receipt_read(run_dir: Path, turn_num: int, mode: str) -> None:
    """Best-effort atomic stamp recording that the supervisor read this turn's receipt."""
    marker = run_dir / "receipt_read.json"
    try:
        if marker.is_file():
            existing = json.loads(marker.read_text(encoding="utf-8"))
            if isinstance(existing, dict):
                prev_turn = existing.get("turn")
                if isinstance(prev_turn, int) and not isinstance(prev_turn, bool) and prev_turn > turn_num:
                    return
    except (OSError, ValueError):
        pass
    payload = {
        "turn": int(turn_num),
        "at": datetime.now(UTC).isoformat(),
        "mode": mode,
    }
    tmp = run_dir / f".receipt_read.tmp.{os.getpid()}.{uuid.uuid4().hex}"
    try:
        tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        os.replace(tmp, marker)
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def mark_roundtable_seats_read(runs_dir: Path, *result_groups: list[dict]) -> None:
    """Mark only the seats of this roundtable read, reusing the receipt marker."""
    for results in result_groups:
        for res in results:
            ids = [res.get("worker_id")] + [
                attempt.get("worker_id") for attempt in res.get("fallback_attempts") or []
            ]
            for worker_id in ids:
                if not isinstance(worker_id, str) or not worker_id:
                    continue
                run_dir = runs_dir / worker_id
                result_file, basis, _reason = _latest_result(run_dir)
                if result_file is None:
                    continue
                turn_num = 1
                if basis == "turn" and result_file.parent.name.isdigit():
                    turn_num = int(result_file.parent.name)
                _record_receipt_read(run_dir, turn_num, "roundtable")


def _fail(message: str) -> NoReturn:
    sys.stderr.write(f"Error: {message}\n")
    sys.exit(1)


def run(args):
    runs_dir = (Path(args.runs_dir) if args.runs_dir else get_default_runs_dir()).expanduser().resolve()
    run_dir = runs_dir / args.id
    sys.stdout.reconfigure(encoding="utf-8")
    if isinstance(sys.stderr, TextIOWrapper):
        sys.stderr.reconfigure(encoding="utf-8")

    if not run_dir.is_dir():
        _fail(f"no result.json for run '{args.id}' in '{runs_dir}': run folder is absent: {run_dir}")

    result_file, basis, reason = _latest_result(run_dir)
    if result_file is None:
        _fail(f"no result.json for run '{args.id}' in '{runs_dir}': {reason}")

    try:
        result_text = result_file.read_text(encoding="utf-8")
    except Exception as exc:
        _fail(f"result file '{result_file}' is unreadable: {exc}")
    try:
        data = json.loads(result_text)
    except Exception as exc:
        _fail(f"result file '{result_file}' is not valid JSON: {exc}")
    if not isinstance(data, dict):
        _fail(f"result file '{result_file}' is not a JSON object")

    response = _body_text(data.get("response"))
    receipt = _body_text(data.get("receipt"))
    body = response if args.response else (receipt or response)
    result_status = str(data.get("status") or "").strip().upper()
    readable_blank = result_status in READABLE_BLANK_STATUSES
    blank_body_read = False

    if body is None:
        if readable_blank:
            blank_body_read = True
            body = _blank_body(data, result_file, args.id, runs_dir)
        elif args.response:
            if data.get("quota_message"):
                print(data["quota_message"])
            _fail(
                f"full response is unavailable for run '{args.id}': {_unavailable_reason(data, 'response')}."
                f" Evidence: {result_file}"
            )
        else:
            if data.get("quota_message"):
                print(data["quota_message"])
            _fail(
                f"receipt is unavailable for run '{args.id}': "
                f"{_unavailable_reason(data, 'receipt')}; {_unavailable_reason(data, 'response')}."
                f" Evidence: {result_file}"
            )

    print(f"[{args.id}] status: {data.get('status')}, exit_code: {data.get('exit_code')}")
    if data.get("quota_message"):
        print(data["quota_message"])
    if basis == "legacy":
        print("basis: legacy top-level result (no turn archive)")
    run_data: dict = {}
    run_file = run_dir / "run.json"
    if run_file.is_file():
        try:
            run_data = json.loads(run_file.read_text(encoding="utf-8"))
        except Exception:
            run_data = {}
        if "network" in run_data:
            print(f"network: {str(run_data['network']).lower()}")
        for sw in run_data.get("account_switches") or []:
            if isinstance(sw, dict) and sw.get("reason") == "model_unavailable":
                print(
                    f"account_switch: {sw.get('from', 'unknown')} -> {sw.get('to', 'unknown')} "
                    f"(model_unavailable, model={sw.get('model') or run_data.get('model', 'unknown')})"
                )
        for hop in run_data.get("quota_fallbacks") or []:
            if isinstance(hop, dict):
                reason = hop.get("reason") or "quota_exhausted"
                print(
                    f"fallback: {hop.get('from_agent', 'unknown')}/{hop.get('from_model', 'unknown')} "
                    f"-> {hop.get('to_agent', 'unknown')}/{hop.get('to_model', 'unknown')} ({reason})"
                )
    auto_warn = data.get("auto_commit_warning")
    skipped_dirty = data.get("auto_commit_skipped_preexisting_modified")
    if isinstance(auto_warn, str) and auto_warn.strip():
        print(auto_warn.strip())
    elif isinstance(skipped_dirty, list) and skipped_dirty:
        names = [str(item) for item in skipped_dirty if str(item).strip()]
        if names:
            print(format_skipped_preexisting_warning(names))
    if not args.response:
        for line in format_turn_metrics_lines(data):
            print(line)
    print(body)
    _board_receipt_update(run_data, data, body, runs_dir)
    missing_response = False
    if not args.response and receipt and response is None:
        if readable_blank:
            missing_response = True
            sys.stderr.write(
                f"Warning: full response is unavailable for run '{args.id}': "
                f"{_unavailable_reason(data, 'response')}; the receipt is marked read. "
                f"Evidence: {result_file}\n"
            )
        else:
            _fail(
                f"full response is unavailable for run '{args.id}': {_unavailable_reason(data, 'response')}."
                f" Evidence: {result_file}"
            )
    if not args.response and receipt:
        print(_response_hint(args.id, runs_dir))

    if not (blank_body_read or missing_response):
        try:
            repo = git_remotes.resolve_git_github_repo(Path.cwd())
            line = reminder_line(runs_dir, retro_threshold(), repo=repo)
        except LocalConfigError as exc:
            sys.stderr.write(f"Warning: 复盘提醒读取本机配置失败：{exc}\n")
        else:
            if line:
                print(line)

    if not result_status or result_status not in ACTIVE_RUN_STATUSES:
        if basis == "turn" and result_file.parent.name.isdigit():
            turn_num = int(result_file.parent.name)
        else:
            try:
                turn_num = max(1, int(run_data.get("turn_count", 1)))
            except (TypeError, ValueError):
                turn_num = 1
        _record_receipt_read(run_dir, turn_num, "response" if args.response else "receipt")

    if blank_body_read or missing_response:
        sys.exit(1)

    briefs = sorted((run_dir / "turns").glob("[0-9][0-9][0-9]/brief.md"))
    if briefs:
        warning = check_resume_goal(briefs[-1].read_text(encoding="utf-8"), response or "")
        if warning:
            sys.stdout.flush()
            sys.stderr.write(f"\nWarning: {warning}\n")
            sys.stderr.flush()

    from ..ticket_temp import find_rogue_temp_entries
    rogues = find_rogue_temp_entries(args.id, run_data, data)
    if rogues:
        paths_text = ", ".join(str(p) for p in rogues[:5])
        sys.stderr.write(
            f"Warning: 检测到系统临时目录下存在疑似本 run 另建的临时路径（未放在分配的 Temp dir 内）: {paths_text}；请检查并清理。\n"
        )



def _board_receipt_update(
    run_data: dict, result: dict, body: str, runs_dir: Path | None = None
) -> None:
    """Best-effort terminal-state board update plus a copyable next-step hint."""
    tickets = run_data.get("ticket_links") or []
    if not tickets:
        return
    try:
        from ..board_bridge import read_only_run, read_row, row_name, update_row, update_activity
        from ..receipt import extract_receipt

        repo = tickets[0].get("repo") if isinstance(tickets[0], dict) else None
        cwd = Path(run_data.get("cwd") or ".").expanduser()
        root = run_data.get("repo_root")
        if not cwd.exists() and isinstance(root, str) and root.strip():
            cwd = Path(root).expanduser()
        run_id = str(run_data.get("run_id") or "")
        verdict = ""
        turns = run_data.get("review_turns")
        if isinstance(turns, list) and turns and isinstance(turns[-1], dict):
            candidate = str(turns[-1].get("verdict") or "").upper()
            if candidate in ("PASS", "FAIL", "BLOCK"):
                verdict = candidate
        review_fields: dict[str, Any] = {}
        seat_status = str(result.get("status") or "").upper()
        if verdict or seat_status in ("STOPPED", "ERROR", "INTERRUPTED"):
            if verdict:
                review_fields["review_verdict"] = verdict
            row = read_row(tickets, repo=repo) or {}
            entries = row.get("review_verdicts")
            entries = list(entries) if isinstance(entries, list) else []
            activity = str(run_data.get("review_activity_id") or "").strip()
            sequence = run_data.get("review_sequence")
            seat = sequence.get("k") if isinstance(sequence, dict) else None
            total = sequence.get("m") if isinstance(sequence, dict) else None
            if not activity:
                first = tickets[0] if isinstance(tickets[0], dict) else {}
                activity = f"legacy:{first.get('repo')}#{first.get('number')}"
            matching = [
                entry for entry in entries
                if isinstance(entry, dict) and entry.get("activity") == activity
            ]
            prior = next(
                (entry for entry in matching if entry.get("run") == run_id),
                None,
            )
            if isinstance(seat, int):
                entries = [
                    entry for entry in entries
                    if not (
                        isinstance(entry, dict)
                        and entry.get("activity") == activity
                        and entry.get("seat") == seat
                    )
                ]
            elif prior is not None:
                seat = prior.get("seat")
                entries = [entry for entry in entries if entry is not prior]
            else:
                seats = [
                    int(entry.get("seat")) for entry in matching
                    if str(entry.get("seat") or "").isdigit()
                ]
                seat = (max(seats) if seats else 0) + 1
            if not isinstance(total, int):
                try:
                    total = int(row.get("review_activity_total"))
                except (TypeError, ValueError):
                    workers = row.get("active_workers")
                    total = max(
                        len(workers) if isinstance(workers, list) else 0,
                        len(matching) + 1,
                    )
            entries.append({
                "activity": activity, "seat": seat, "total": total,
                "verdict": verdict, "status": seat_status, "run": run_id,
            })
            review_fields["review_verdicts"] = entries
            active = str(row.get("review_active_activity") or "").strip()
            if not active or active == activity:
                review_fields["review_active_activity"] = activity
            if isinstance(total, int):
                review_fields["review_activity_total"] = total
        if read_only_run(run_data.get("group"), run_data.get("task_role")):
            update_activity(
                tickets, run_id=run_id, role="", model="", start=False,
                cwd=cwd, repo=repo, runs_dir=runs_dir,
            )
            if review_fields:
                update_row(tickets, review_fields, cwd=cwd, repo=repo, runs_dir=runs_dir)
            return
        conclusion = (extract_receipt(body) or {}).get("conclusion")
        fields = {"result": str(conclusion or result.get("status") or "")}
        fields["commit"] = str(result.get("auto_commit") or "").strip()
        fields.update(review_fields)
        update_row(tickets, fields, cwd=cwd, repo=repo, runs_dir=runs_dir)
        update_activity(
            tickets, run_id=run_id, role="", model="", start=False,
            cwd=cwd, repo=repo, runs_dir=runs_dir,
        )
        next_step = str((read_row(tickets, repo=repo) or {}).get("next_step") or "").strip()
        if next_step:
            sys.stdout.write(f"下一步：{next_step}\n")
        name = row_name(tickets, repo=repo)
        if name:
            sys.stdout.write("更新进度板：" + platform_ops.shell_quote([
                sys.executable, str(ENTRY_POINT.parent / "board.py"), "set",
                name, '{"next_step": "<新的下一步>"}',
            ]) + "\n")
    except Exception as exc:
        sys.stderr.write(f"Warning: 进度板自动动作失败：{exc}\n")
