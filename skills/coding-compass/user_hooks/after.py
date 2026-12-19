"""PostToolUse reminders for Claude Code sessions.

Each rule is one block in decide(), tagged with its number; delete a block to turn it off.
A1 a resumed worker ignored the new brief -> spawn a new run instead.
A2 after agy-task.py spawn that actually started -> note who was picked and why in plan-log.
A3 context above ~150k tokens (once per session) -> update open-loops.md, then hand over.
A5 a write under tests/ pushes this branch over 120 added test lines (once per session per repo) -> prune before ship.
A6 a docs/design/ write cites path:line targets that are missing or past EOF -> fix them now.
A7 guard.py starts the timer on the first tool call. Before Bash decision commands, remind after N minutes (default 60; hooks.reread_minutes and hooks.reread_idle_minutes in the local config can change it, and COMPASS_REREAD_MINUTES still wins) or on timer state errors; an expiry re-reads the short core card, and only a changed eight-file digest (or a missing SessionStart record) requires the full reread. The per-command reference pointer is throttled separately per file (once per 60 minutes for each reference), so ship still names gates.md right after a spawn reminder (disable with COMPASS_REREAD_MINUTES=0).
"""

import json
import math
import os
import re
import shutil
import stat
import sys
import time
from pathlib import Path

_HOOK_DIR = Path(__file__).resolve().parent
_SCRIPTS_DIR = _HOOK_DIR.parent / "scripts"
sys.path.append(str(_SCRIPTS_DIR))
sys.path.insert(0, str(_HOOK_DIR))
import reread  # noqa: E402
import write_checks  # noqa: E402
try:
    import compass_local
except ImportError:  # loose copy without the shared reader keeps the old defaults
    compass_local = None

SEG = r"(?:^|[;&|(\n])\s*(?:\S*python\S*\s+)?\S*agy-task\.py\s+"
IGNORED = "resumed reply does not mention the new brief's Goal"
LIMIT = 150_000
REREAD_MINUTES = 60
DISK_WARN_PCT = 70.0
SHELL_TOOLS = ("Bash", "PowerShell")
POST_TOOLS = (*SHELL_TOOLS, *write_checks.EDIT_TOOLS)
PLAN_DIR = (Path.home() / ".agent-runs" / "_plans").as_posix() + "/<slug>"


def _load_config(home: Path | None) -> tuple[dict | None, str | None]:
    if compass_local is None:
        return {}, None
    try:
        return compass_local.load_local_config(home), None
    except compass_local.LocalConfigError as exc:
        return None, str(exc)


def context_tokens(transcript: str) -> int:
    """Read the latest assistant usage from the end of the transcript.

    Args:
        transcript: Path to the session's .jsonl transcript.

    Returns:
        Prompt tokens of the latest turn, or 0 if unknown.
    """
    try:
        with open(transcript, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 400_000))
            lines = f.read().decode("utf-8", "ignore").splitlines()
    except OSError:
        return 0
    for line in reversed(lines):
        if '"usage"' not in line:
            continue
        try:
            u = json.loads(line).get("message", {}).get("usage") or {}
        except ValueError:
            continue
        return sum(int(u.get(k) or 0) for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
    return 0


def response_text(resp) -> str:
    """Flatten a PostToolUse tool_response into searchable text.

    Args:
        resp: The tool_response value (string or dict).

    Returns:
        Combined stdout/stderr, or the JSON form when neither is present.
    """
    if isinstance(resp, str):
        return resp
    if isinstance(resp, dict):
        parts = [str(resp.get(k) or "") for k in ("stdout", "stderr")]
        return "\n".join(parts) if any(parts) else json.dumps(resp, ensure_ascii=False)
    return "" if resp is None else json.dumps(resp, ensure_ascii=False)


def run_started(resp) -> bool:
    """Return True when the spawn output shows an actual run start.

    Args:
        resp: The tool_response of the spawn command.

    Returns:
        False on an "Error:" line or when no start marker is present.
    """
    if isinstance(resp, dict) and str(resp.get("backgroundTaskId") or ""):
        return True
    text = response_text(resp)
    if re.search(r"^\s*Error:", text, re.M):
        return False
    if re.search(r'"backgroundTaskId"\s*:\s*"[^"]+"', text):
        return True
    return bool(re.search(r"detached; log:|\]\s*status:|Command running in background", text))


def write_notes(event: dict, state: Path) -> list[str]:
    """Return the A5/A6 reminders for a Write, Edit or MultiEdit event.

    Args:
        event: The PostToolUse payload.
        state: Folder for per-session stamps.

    Returns:
        Reminder strings, empty when the write is not a test-growth or citation case.
    """
    if event.get("tool_name", "") not in write_checks.EDIT_TOOLS:
        return []
    data = event.get("tool_input") if isinstance(event.get("tool_input"), dict) else {}
    path = str(data.get("file_path") or "")
    cwd = str(event.get("cwd") or "")
    notes = []
    hit = write_checks.test_growth_reminder(path, cwd)
    if hit:
        digest, lines = hit
        sid = str(event.get("session_id") or "")
        stamp = state / f"{sid}.{digest}.growth"
        if not sid or not stamp.exists():
            notes.append(write_checks.growth_reminder(lines))
            if sid:
                try:
                    state.mkdir(parents=True, exist_ok=True)
                    stamp.write_text("warned", encoding="utf-8")
                except OSError:
                    pass
    note = write_checks.citation_reminder(path, data, cwd)
    if note:
        notes.append(note)
    return notes


def _env_reread_minutes() -> float | None:
    raw = os.environ.get("COMPASS_REREAD_MINUTES", "").strip()
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError:
        return None
    return value if math.isfinite(value) else None


def _positive_minutes(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        return None
    return number


def _config_reread_intervals(home: Path | None) -> tuple[float, float]:
    """Return (normal, idle) A7 minutes from local config; bad values fall back to 60."""
    default = float(REREAD_MINUTES)
    try:
        config, error = _load_config(home)
    except Exception:
        return default, default
    if error is not None or not isinstance(config, dict):
        return default, default
    hooks = config.get("hooks")
    if not isinstance(hooks, dict):
        return default, default
    normal = _positive_minutes(hooks.get("reread_minutes"))
    if normal is None:
        normal = default
    idle = _positive_minutes(hooks.get("reread_idle_minutes"))
    if idle is None or idle <= normal:
        idle = normal
    return normal, idle


def reread_interval(sid: str | None = None, home: Path | None = None) -> float:
    """Return the A7 interval: env first, local config next, default 60; scan errors use normal."""
    value = _env_reread_minutes()
    if value is not None:
        return value
    normal, idle = _config_reread_intervals(home)
    if idle <= normal or not sid:
        return normal
    try:
        from recovery import has_running_worker_or_reviewer
        if has_running_worker_or_reviewer(sid, home):
            return normal
    except Exception:
        return normal
    return idle


def _touch_marker(marker: Path, timestamp: float) -> None:
    """Update an existing marker's timestamps without following symlinks."""
    kwargs = {"follow_symlinks": False} if os.utime in os.supports_follow_symlinks else {}
    os.utime(marker, (timestamp, timestamp), **kwargs)


def _positive_int(value) -> bool:
    return type(value) is int and value > 0


def _agents_ticket_limit(root: Path):
    try:
        data = json.loads((root / "agents" / "agents.json").read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return None
    value = data.get("max_parallel_tickets") if isinstance(data, dict) else None
    return value if _positive_int(value) else None


def _parallel_ticket_limit(home: Path | None) -> int:
    try:
        local, err = _load_config(home)
    except Exception:
        return 5
    if err is not None:
        return 5
    if isinstance(local, dict) and "max_parallel_tickets" in local:
        value = local["max_parallel_tickets"]
        return value if _positive_int(value) else 5
    hook_root = Path(__file__).resolve().parent.parent
    for root in (hook_root, reread.fallback_compass_dir(home)):
        value = _agents_ticket_limit(root)
        if value is not None:
            return value
    return 5


def _load_hint() -> str:
    """Return a non-blocking 1-minute load hint when supported, else empty string."""
    if not hasattr(os, "getloadavg"):
        return ""
    try:
        load1 = os.getloadavg()[0]
        cores = os.cpu_count()
    except OSError:
        return ""
    if not math.isfinite(load1):
        return ""
    if cores:
        return f"（当前 1 分钟负载 {load1:.1f}/{cores} 核）"
    return f"（当前 1 分钟负载 {load1:.1f}）"


def _system_disk_warning() -> str:
    root = (os.environ.get("SystemDrive", "C:") + "\\") if sys.platform == "win32" else "/"
    try:
        u = shutil.disk_usage(root)
    except OSError:
        return ""
    pct = (u.used / u.total * 100.0) if u.total > 0 else 0.0
    if pct <= DISK_WARN_PCT:
        return ""
    return f"\n磁盘提醒：系统盘（{root}）已用 {pct:.1f}%（剩余 {u.free / 1024**3:.1f} GB），请跑 `agy-task.py disk-check`。"


def _parallel_line(home: Path | None) -> str:
    load = _load_hint()
    ticket_limit = _parallel_ticket_limit(home)
    return (
        f"并行巡检{load}：检查机器负载和各渠道额度，若还有余量，跑 `agy-task.py next` 看看可领工单里有没有可并行的只读设计或文件不重叠的小单（每轮最多 {ticket_limit} 个，只提醒不自动派）。"
        f"{_system_disk_warning()}"
    )


def _full_reread_text(
    limit: float,
    event: dict | None = None,
    compass_dir: Path | None = None,
    home: Path | None = None,
) -> str:
    """Return the eight-file full reread reminder used after compaction or a real change."""
    ev = event or {}
    _, base = reread.resolve_compass_base(ev, home=home, compass_dir=compass_dir)
    skill_path = (base / "SKILL.md").as_posix()
    refs_block = reread.format_refs(base, agents_path=reread.find_agents_md(ev))
    return (
        f"Reminder (A7): over {limit:g} minutes since the last compass re-read. "
        f"继续派活或裁决前，先按路径完整重读 {skill_path} 全文（不挑段落）：\n"
        f"{refs_block}\n"
        f"{_parallel_line(home)}"
    )


def _reread_text(
    limit: float,
    event: dict | None = None,
    compass_dir: Path | None = None,
    home: Path | None = None,
) -> str:
    """Return the short core-card reminder used when the eight files did not change."""
    ev = event or {}
    _, base = reread.resolve_compass_base(ev, home=home, compass_dir=compass_dir)
    agents_path = reread.find_agents_md(ev)
    agents_target = agents_path.as_posix() if agents_path is not None else "项目根目录 AGENTS.md"
    lines = [
        f"Reminder (A7): over {limit:g} minutes since the last compass re-read. "
        f"{reread.format_core_card(base)}",
        f"同时按路径重读 {agents_target} 的红线与范围规矩（只列路径，不塞全文）。",
        _parallel_line(home),
    ]
    return "\n".join(lines)


def _reminder_text(
    limit: float,
    sid: str,
    state: Path,
    event: dict | None,
    compass_dir: Path | None,
    home: Path | None,
) -> str:
    """Choose the full reread or the card from the per-file read records."""
    ev = event or {}
    _, base = reread.resolve_compass_base(ev, home=home, compass_dir=compass_dir)
    needed = reread.needed_core_files(base, state, sid)
    if not needed and reread.has_core_card(base):
        return _reread_text(limit, event=event, compass_dir=compass_dir, home=home)
    reread.ensure_reread_state(state, sid)
    text = _full_reread_text(limit, event=event, compass_dir=compass_dir, home=home)
    extra = reread.format_needed(base, needed)
    return f"{text}\n{extra}" if extra else text


def command_pointer(
    sid: str,
    state: Path,
    event: dict | None = None,
    compass_dir: Path | None = None,
    home: Path | None = None,
    command: str = "",
    minutes: float | None = None,
    now: float | None = None,
) -> str | None:
    """Name the reference for this command, throttle each file separately, and stay off the A7 clock."""
    limit = reread_interval() if minutes is None else float(minutes)
    if not sid or not math.isfinite(limit) or limit <= 0:
        return None
    files = reread.command_files(command)
    if not files:
        return None
    ev = event or {}
    _, base = reread.resolve_compass_base(ev, home=home, compass_dir=compass_dir)
    if reread.core_hashes(base) is None:
        return None  # No source rule is readable, so a single-file pointer would be a dead end.
    current = time.time() if now is None else now
    due: list[str] = []
    for name in files:
        marker = state / f"{sid}.ref-{name}"
        try:
            st = os.lstat(marker)
        except FileNotFoundError:
            st = None
        except (OSError, ValueError):
            due.append(name)
            continue
        if st is not None:
            if stat.S_ISREG(st.st_mode) and current - st.st_mtime <= limit * 60:
                continue
            due.append(name)
            try:
                _touch_marker(marker, current)
            except (OSError, ValueError):
                pass
            continue
        due.append(name)
        try:
            state.mkdir(parents=True, exist_ok=True)
            flags = (
                os.O_WRONLY
                | os.O_CREAT
                | os.O_EXCL
                | getattr(os, "O_NONBLOCK", 0)
                | getattr(os, "O_NOFOLLOW", 0)
            )
            fd = os.open(marker, flags, 0o666)
            try:
                if now is not None:
                    _touch_marker(marker, current)
            finally:
                os.close(fd)
        except (OSError, ValueError):
            pass  # The pointer is still named; only its timestamp is missing.
    if not due:
        return None
    return reread.format_command_refs(base, files=tuple(due))


def _reread_timer_reminder(
    sid: str,
    state: Path,
    minutes: float | None = None,
    now: float | None = None,
    event: dict | None = None,
    compass_dir: Path | None = None,
    home: Path | None = None,
    *,
    check_due: bool = True,
) -> str | None:
    """Start the A7 timer, and when requested remind on expiry or unusable timer state."""
    limit = _env_reread_minutes() if minutes is None else float(minutes)
    if limit is not None:
        if not sid or not math.isfinite(limit) or limit <= 0:
            return None
    elif not sid:
        return None
    marker = state / f"{sid}.reread"
    try:
        try:
            st = os.lstat(marker)
        except FileNotFoundError:
            flags = (
                os.O_WRONLY
                | os.O_CREAT
                | os.O_EXCL
                | getattr(os, "O_NONBLOCK", 0)
                | getattr(os, "O_NOFOLLOW", 0)
            )
            state.mkdir(parents=True, exist_ok=True)
            try:
                fd = os.open(marker, flags, 0o666)
            except FileExistsError:
                return None
            os.close(fd)
            if now is not None:
                _touch_marker(marker, now)
            return None

        if not check_due:
            return None
        if stat.S_ISREG(st.st_mode):
            current = time.time() if now is None else now
            if limit is None:
                normal, idle = _config_reread_intervals(home)
                if current - st.st_mtime <= normal * 60:
                    return None
                limit = reread_interval(sid, home) if idle > normal else normal
            if current - st.st_mtime <= limit * 60:
                return None
            _touch_marker(marker, current)
            return _reminder_text(limit, sid, state, event, compass_dir, home)
    except (OSError, ValueError):
        # A decision still needs the reminder when the timer cannot be read or updated.
        pass
    if not check_due:
        return None
    if limit is None:
        limit = reread_interval(sid, home)
    return _reminder_text(limit, sid, state, event, compass_dir, home)


def reread_reminder(
    sid: str,
    state: Path,
    minutes: float | None = None,
    now: float | None = None,
    event: dict | None = None,
    compass_dir: Path | None = None,
    home: Path | None = None,
    *,
    check_due: bool = True,
    recovery_cwd: str | Path | None = None,
) -> str | None:
    """Return the timer reminder plus the unread core files named for decision commands."""
    notes = []
    timer_note = _reread_timer_reminder(
        sid, state, minutes, now, event, compass_dir, home, check_due=check_due,
    )
    if timer_note:
        notes.append(timer_note)
        recovery = reread._format_session_recovery(sid, home, cwd=recovery_cwd)
        if recovery:
            notes.append(recovery)
    if check_due and isinstance(event, dict):
        missing = reread.missing_core_reads(event, state=state, home=home)
        if missing:
            notes.append(reread.missing_reminder(missing))
    return "\n".join(notes) or None


def decide(
    event: dict,
    state: Path | None = None,
    home: Path | None = None,
) -> dict | None:
    """Return the hook output for one event, or None to stay silent.

    Args:
        event: The PostToolUse payload.
        state: Folder for per-session stamps (defaults to configured hooks.state_dir).
        home: Home used to resolve the local config and default paths.

    Returns:
        The JSON object to print, or None.
    """
    name = event.get("hook_event_name", "")
    _, config_error = _load_config(home)
    state = state or reread.state_dir(home)
    sid = str(event.get("session_id") or "")
    config_note = None
    if config_error is not None:
        config_note = (
            f"Reminder: local configuration is unusable ({config_error}; check the hooks section). "
            "Optional reminders are limited until it is fixed; this is a one-time notice."
        )
        if sid:
            try:
                state.mkdir(parents=True, exist_ok=True)
                (state / f"{sid}.config-error").touch(exist_ok=False)
            except FileExistsError:
                config_note = None
            except OSError:
                pass
    notes = []
    tool = event.get("tool_name", "")
    if tool == "Read":
        reread.record_core_read(event, state=state, home=home)
    if tool in POST_TOOLS:
        notes.extend(write_notes(event, state))
        data = event.get("tool_input") if isinstance(event.get("tool_input"), dict) else {}
        cmd = str(data.get("command") or "")
        resp = event.get("tool_response")
        text = json.dumps(resp, ensure_ascii=False) if not isinstance(resp, str) else resp
        # A1 resumed worker ignored the new brief
        if tool in SHELL_TOOLS and re.search(SEG + r"(receipt|resume)\b", cmd) and IGNORED in text:
            notes.append("Reminder (A1): this worker did not read the new brief. Per compass worker-sessions, "
                         "spawn a new run; do not resume or resend to it again.")
        # A2 record the pick
        if tool in SHELL_TOOLS and re.search(SEG + r"spawn\b(?![^\n]*--help)", cmd) and run_started(resp):
            notes.append(f"Reminder (A2): add one line to {PLAN_DIR}/plan-log: which model you picked and why.")
        # A3 context getting large
        stamp = state / f"{sid}.ctx"
        if sid and not stamp.exists() and context_tokens(str(event.get("transcript_path") or "")) > LIMIT:
            try:
                state.mkdir(parents=True, exist_ok=True)
                stamp.write_text("warned", encoding="utf-8")
            except OSError:
                pass
            notes.append(f"Reminder (A3): context is above ~150k tokens. Update {PLAN_DIR}/open-loops.md "
                         "with the recovery point and hand over to a new session.")
    if config_note:
        notes.append(config_note)
    if not notes:
        return None
    return {"hookSpecificOutput": {"hookEventName": name or "PostToolUse", "additionalContext": "\n".join(notes)}}


def main() -> None:
    """Read the event from stdin and print the reminder."""
    try:
        event = json.load(sys.stdin)
        if not isinstance(event, dict):
            return
        result = decide(event)
        if result:
            print(json.dumps(result, ensure_ascii=True))
    except Exception:
        return


if __name__ == "__main__":
    main()
