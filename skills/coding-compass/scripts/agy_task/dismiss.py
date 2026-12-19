"""Dismiss CLI subcommand and dismissal logic for worker runs."""

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
import uuid
from typing import Any, Dict, List, NoReturn, Optional, Union

from .decisions import record_decision
from .run_folders import get_default_runs_dir, is_reserved_runs_entry

DISMISS_USAGE = 'agy-task.py dismiss --id <ID> [--id <ID> ...] --why "<reason>"'


def report_usage_error(detail: str) -> NoReturn:
    """Report a dismiss usage error with the not-marked notice on the first line."""
    sys.stderr.write(
        f"Error: the run was NOT marked. Correct form: {DISMISS_USAGE}\n"
        f"dismiss: error: {detail}\n"
    )
    sys.exit(2)


def dismiss_run(
    runs_dir: Path | str | None,
    run_id: str,
    why: str,
    parent: Optional[str] = None,
    repo_root: Optional[Union[Path, str]] = None,
) -> Dict[str, Any]:
    """Mark a worker run as dismissed and record a note decision.

    Writes run.json:
        "dismissed": {"at": ISO-8601, "why": str, "turn": int}
    """
    if not why or not str(why).strip():
        raise ValueError("--why is required and cannot be empty")

    if run_id == "retro":
        from run_history.retro_reminder import dismiss_retro
        return dismiss_retro(runs_dir=runs_dir, repo_root=repo_root, why=why, parent=parent)

    if is_reserved_runs_entry(run_id):
        raise ValueError(f"Run '{run_id}' is a reserved runs entry, not a worker run.")

    r_dir = (Path(runs_dir) if runs_dir else get_default_runs_dir()).expanduser().resolve()
    run_dir = r_dir / run_id
    if not run_dir.is_dir():
        raise FileNotFoundError(f"Run folder not found: {run_dir}")

    run_json_path = run_dir / "run.json"
    run_data: Dict[str, Any] = {}
    if run_json_path.is_file():
        try:
            run_data = json.loads(run_json_path.read_text(encoding="utf-8"))
        except Exception:
            run_data = {}

    current_turn = run_data.get("turn_count", 1)
    turns_dir = run_dir / "turns"
    if turns_dir.is_dir():
        turn_nums = []
        for p in turns_dir.iterdir():
            if p.is_dir() and p.name.isdigit():
                try:
                    turn_nums.append(int(p.name))
                except ValueError:
                    pass
        if turn_nums:
            current_turn = max(turn_nums)

    now_iso = datetime.now(timezone.utc).isoformat()
    dismissed_obj = {
        "at": now_iso,
        "why": str(why).strip(),
        "turn": current_turn,
    }
    run_data["dismissed"] = dismissed_obj

    # Atomic write to run.json
    tmp_path = run_dir / f"run.json.tmp.{os.getpid()}.{uuid.uuid4().hex}"
    try:
        tmp_path.write_text(json.dumps(run_data, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp_path, run_json_path)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass

    record_decision(
        runs_dir=r_dir,
        kind="note",
        why=str(why).strip(),
        run_id=run_id,
        parent_arg=parent,
    )
    return dismissed_obj


def cmd_dismiss(args):
    """Handle agy-task.py dismiss --id <run> [--id ...] --why '...' command."""
    why = getattr(args, "why", None)
    if not why or not str(why).strip():
        report_usage_error("--why/--reason is required and cannot be empty")

    raw_ids = getattr(args, "id", [])
    run_ids: List[str] = []
    if isinstance(raw_ids, list):
        for item in raw_ids:
            if isinstance(item, list):
                run_ids.extend([str(x).strip() for x in item if str(x).strip()])
            elif str(item).strip():
                run_ids.append(str(item).strip())
    elif raw_ids and str(raw_ids).strip():
        run_ids.append(str(raw_ids).strip())

    if not run_ids:
        report_usage_error("At least one --id is required.")

    runs_dir = (Path(args.runs_dir) if getattr(args, "runs_dir", None) else get_default_runs_dir()).expanduser().resolve()
    parent = getattr(args, "parent", None)

    for rid in run_ids:
        try:
            d_obj = dismiss_run(runs_dir=runs_dir, run_id=rid, why=why, parent=parent)
            print(f"[{rid}] marked handled (turn {d_obj['turn']}): {why.strip()}")
        except Exception as e:
            sys.stderr.write(f"Error dismissing {rid}: {e}\n")
            sys.exit(1)
