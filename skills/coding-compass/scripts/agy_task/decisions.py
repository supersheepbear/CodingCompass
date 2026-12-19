"""Supervisor decision recording and note subcommand."""

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys

from .run_folders import get_default_runs_dir


def resolve_parent_session_id(
    runs_dir: Path,
    session_id: str | None = None,
    parent_arg: str | None = None,
    run_id: str | None = None,
) -> str:
    """Resolve the session ID for decisions log.

    Priority:
    1. parent_arg (--parent)
    2. session_id if provided explicitly
    3. run_id's parent_session_id from <runs-dir>/<run_id>/run.json
    4. CLAUDE_SESSION_ID or CLAUDE_CODE_SESSION_ID environment variable
    5. fallback: "_unlinked"
    """
    if parent_arg and str(parent_arg).strip():
        return str(parent_arg).strip()
    if session_id and str(session_id).strip():
        return str(session_id).strip()
    if run_id:
        run_json = runs_dir / run_id / "run.json"
        if run_json.is_file():
            try:
                data = json.loads(run_json.read_text(encoding="utf-8"))
                sid = data.get("parent_session_id")
                if sid and str(sid).strip():
                    return str(sid).strip()
            except Exception:
                pass
    env_sid = os.environ.get("CLAUDE_SESSION_ID") or os.environ.get("CLAUDE_CODE_SESSION_ID")
    if env_sid and env_sid.strip():
        return env_sid.strip()
    return "_unlinked"


def _is_real_runs_dir(path: Path) -> bool:
    real = (Path.home() / ".agent-runs").resolve()
    return path == real or real in path.parents


def record_decision(
    runs_dir: Path | str | None,
    kind: str,
    why: str,
    run_id: str | None = None,
    tickets: list[str] | None = None,
    session_id: str | None = None,
    parent_arg: str | None = None,
    block: str | None = None,
    new_segment: bool = False,
) -> Path:
    """Append a decision record to <runs-dir>/_plans/<parent_session_id>/decisions.jsonl."""
    r_dir = (Path(runs_dir) if runs_dir else get_default_runs_dir()).expanduser().resolve()
    sid = resolve_parent_session_id(
        runs_dir=r_dir,
        session_id=session_id,
        parent_arg=parent_arg,
        run_id=run_id,
    )
    plan_dir = r_dir / "_plans" / sid
    if os.environ.get("CODING_COMPASS_TEST") and _is_real_runs_dir(r_dir):
        return plan_dir / "decisions.jsonl"  # tests never write into the user's real run history
    plan_dir.mkdir(parents=True, exist_ok=True)
    decisions_file = plan_dir / "decisions.jsonl"

    record = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "kind": kind,
        "run_id": run_id,
        "tickets": [str(t) for t in (tickets or [])],
        "why": str(why).strip(),
    }
    if block and str(block).strip():
        record["block"] = str(block).strip()
    if new_segment:
        record["new_segment"] = True

    with open(decisions_file, "a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")

    return decisions_file


def cmd_note(args):
    """Handle agy-task.py note --why '...' command."""
    why = getattr(args, "why", None)
    if not why or not str(why).strip():
        sys.stderr.write("Error: --why is required and cannot be empty\n")
        sys.exit(2)

    runs_dir = (Path(args.runs_dir) if getattr(args, "runs_dir", None) else get_default_runs_dir()).expanduser().resolve()
    tickets = [t.strip() for t in getattr(args, "ticket", []) if t and str(t).strip()]
    run_id = getattr(args, "id", None) or os.environ.get("AGY_TASK_RUN_ID")

    record_decision(
        runs_dir=runs_dir,
        kind="note",
        why=why,
        run_id=run_id,
        tickets=tickets,
        parent_arg=getattr(args, "parent", None),
        block=getattr(args, "block", None),
        new_segment=bool(getattr(args, "new_segment", False)),
    )
