"""Plan-file maintenance reminders shared by the guard hook."""

from pathlib import Path
import re
import time

import compass_local

PLAN_VERBS = ("spawn", "resume", "ship")
DECISION_COMMAND = re.compile(
    r"(?<![\w.-])agy-task\.py[ \t]+(spawn|resume|ship|finish|roundtable|batch|integrate|repair-team)"
    r"(?=$|[\s;&|()<>])"
)


def plan_note(cmd: str, event: dict, home: Path | None, is_bash: bool) -> str | None:
    """Return the plan maintenance reminder for a spawn/resume/ship command."""
    if not is_bash or compass_local is None:
        return None
    match = DECISION_COMMAND.search(cmd)
    session_id = str(event.get("session_id") or "")
    if not match or match.group(1) not in PLAN_VERBS or not session_id:
        return None
    plan_dir = compass_local.session_plan_dir(session_id, home=home)
    notes = []
    try:
        if len((plan_dir / "plan.md").read_text(encoding="utf-8").splitlines()) > 60:
            notes.append("压缩 plan.md")
    except (OSError, UnicodeError):
        pass
    try:
        loops_stat = (plan_dir / "open-loops.md").stat()
    except FileNotFoundError:
        notes.append("更新 open-loops.md")
    except (OSError, ValueError):
        pass
    else:
        try:
            loops_text = (plan_dir / "open-loops.md").read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            loops_text = None
        if loops_text is not None and len(loops_text.splitlines()) > 40:
            notes.append("压缩 open-loops.md")
        if time.time() - loops_stat.st_mtime > 1800:
            notes.append("更新 open-loops.md")
    return "Reminder (plan): " + "，".join(notes) if notes else None


def wait_text_for(cmd: str, event: dict, home: Path | None, waiting: bool) -> str:
    """Return the wait reminder text with the optional plan reminder."""
    note = plan_note(cmd, event, home, event.get("tool_name") == "Bash")
    return wait_text(waiting, note)


def recovery_target(cmd: str, event: dict, decision: bool, session_id: str) -> Path | None:
    """Return the target repo path for recovery injection before decision commands."""
    if not decision or not session_id:
        return None
    try:
        import roadmap_state
        return roadmap_state.command_cwd(cmd, event.get("cwd") or ".")
    except Exception:
        return None


WAIT_REMINDER = (
    "Reminder (G11): 要开始等了，等之前先看计划的下一步，有没有不依赖正在跑的任务、"
    "现在就能派的事，能并行就先派再等。"
)


def wait_text(waiting: bool, plan_note: str | None) -> str:
    """Return the G11 wait text combined with the optional plan reminder."""
    reminder = WAIT_REMINDER if waiting else ""
    if plan_note:
        return f"{reminder}\n{plan_note}" if reminder else plan_note
    return reminder
