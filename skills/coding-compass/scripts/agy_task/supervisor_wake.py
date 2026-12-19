"""Best-effort wake-up of the supervisor session after a worker finishes."""

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import threading

from platform_ops import pid_alive

WAKE_TIMEOUT_SEC = 90
WAKE_LOG_NAME = "supervisor-wake.log"


def supervisor_process_alive(
    claude_session_id: str | None, sessions_dir: Path | None = None
) -> bool:
    """Return True when a live process is registered for this Claude session id."""
    if not claude_session_id:
        return False
    directory = (
        Path(sessions_dir)
        if sessions_dir is not None
        else Path.home() / ".claude" / "sessions"
    )
    try:
        files = sorted(directory.glob("*.json"))
    except OSError:
        return False
    for path in files:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict) or data.get("sessionId") != claude_session_id:
            continue
        try:
            pid = int(data.get("pid"))
        except (TypeError, ValueError, OverflowError):
            continue
        try:
            if pid_alive(pid):
                return True
        except Exception:
            continue
    return False


def _hapi_session_for(
    claude_session_id: str, hapi_db: Path | None = None
) -> tuple[str, str] | None:
    """Return (current HAPI session id, current Claude session id) when found."""
    db_path = (
        Path(hapi_db) if hapi_db is not None else Path.home() / ".hapi" / "hapi.db"
    )
    if not db_path.is_file():
        return None
    try:
        connection = sqlite3.connect(
            f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=2
        )
    except sqlite3.Error:
        return None
    try:
        sessions: dict[str, dict] = {}
        for session_id, metadata in connection.execute(
            "SELECT id, metadata FROM sessions"
        ):
            try:
                metadata = json.loads(metadata or "{}")
            except (TypeError, ValueError):
                continue
            if isinstance(metadata, dict):
                sessions[str(session_id)] = metadata
        found = None
        for session_id, metadata in sessions.items():
            if metadata.get("claudeSessionId") == claude_session_id:
                found = session_id
                break
        if not found:
            for session_id, metadata in sessions.items():
                history = metadata.get("claudeSessionIdHistory") or []
                if isinstance(history, list) and claude_session_id in history:
                    found = session_id
                    break
        if not found:
            return None
        try:
            redirects = connection.execute(
                "SELECT old_id, new_id FROM session_redirects"
            ).fetchall()
        except sqlite3.Error:
            redirects = []
        mapping = {str(old): str(new) for old, new in redirects}
        seen = {found}
        while found in mapping and mapping[found] not in seen:
            found = mapping[found]
            seen.add(found)
        current = sessions.get(found, {}).get("claudeSessionId") or claude_session_id
        return found, str(current)
    except sqlite3.Error:
        return None
    finally:
        connection.close()


def _write_log(run_dir: Path, text: str) -> None:
    line = f"{datetime.now(timezone.utc).isoformat()} {text}\n"
    try:
        with (Path(run_dir) / WAKE_LOG_NAME).open("a", encoding="utf-8") as handle:
            handle.write(line)
    except OSError:
        pass


def _hapi_binary() -> str | None:
    if os.environ.get("CODING_COMPASS_TEST") == "1":
        return os.environ.get("CODING_COMPASS_HAPI_BIN") or None
    return shutil.which("hapi")


_BACKGROUND_CODE = """
import datetime
import subprocess
import sys

log_path, hapi, session, message, timeout = sys.argv[1:6]
try:
    result = subprocess.run(
        [hapi, "ping-peer", session, message, "--wake", "--delivery-mode", "queue"],
        capture_output=True,
        timeout=float(timeout),
    )
except subprocess.TimeoutExpired:
    category, code = "timeout", ""
except OSError:
    category, code = "launch_failed", ""
else:
    if result.returncode == 0:
        category, code = "ok", "0"
    else:
        category, code = "hapi_error", str(result.returncode)
with open(log_path, "a", encoding="utf-8") as handle:
    handle.write(
        f"{datetime.datetime.now(datetime.timezone.utc).isoformat()} "
        f"{category} exit={code} target={session}\\n"
    )
"""


def _send_wake(hapi_session_id: str, message: str, run_dir: Path, hapi: str) -> None:
    command = [
        sys.executable,
        "-c",
        _BACKGROUND_CODE,
        str(Path(run_dir) / WAKE_LOG_NAME),
        hapi,
        hapi_session_id,
        message,
        str(WAKE_TIMEOUT_SEC),
    ]
    try:
        process = subprocess.Popen(
            command,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            start_new_session=os.name == "posix",
        )
        threading.Thread(target=process.wait, daemon=True).start()
    except OSError as error:
        _write_log(
            run_dir,
            f"hapi launch_failed ({type(error).__name__}) target={hapi_session_id}",
        )


def wake_after_run(run_dir: Path, run_id: str, status: str | None, turn: int) -> None:
    """Best-effort entry point; never raises into the runner."""
    try:
        _wake_supervisor(run_dir, run_id, status, turn)
    except Exception as error:
        try:
            _write_log(run_dir, f"wake failed: {error}")
        except Exception:
            pass


def _wake_supervisor(run_dir: Path, run_id: str, status: str | None, turn: int) -> None:
    """Wake the supervisor when it is not running, after a terminal result is written."""
    if not status:
        return
    run_dir = Path(run_dir)
    try:
        run_data = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if not isinstance(run_data, dict):
        return
    if (run_data.get("turn_count") or 1) != turn:
        return
    if run_data.get("parent_run_id") or os.environ.get("AGY_TASK_RUN_ID"):
        return
    if str(run_data.get("group") or "").strip().lower() == "roundtable":
        return
    handoff = run_data.get("review_handoff")
    if (
        isinstance(handoff, dict)
        and handoff.get("new_run_id")
        and handoff.get("state") in ("pending", "bound")
    ):
        return
    claim = run_dir / f"supervisor-wake-claim.{turn}-{status}"
    try:
        fd = os.open(claim, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        return
    except OSError as error:
        _write_log(run_dir, f"wake claim failed: {type(error).__name__}")
        return
    else:
        os.close(fd)
    supervisor_session = run_data.get("parent_session_id")
    if not supervisor_session or not str(supervisor_session).strip():
        return
    supervisor_session = str(supervisor_session).strip()
    hapi_info = _hapi_session_for(supervisor_session)
    current_session = hapi_info[1] if hapi_info else supervisor_session
    if supervisor_process_alive(current_session):
        return
    if not hapi_info:
        _write_log(run_dir, f"hapi session not found for {supervisor_session}")
        return
    hapi = _hapi_binary()
    if not hapi:
        _write_log(run_dir, f"hapi command not found for {supervisor_session}")
        return
    _send_wake(
        hapi_info[0],
        f"worker {run_id} 已结束，请先用 agy-task.py status 看状态，再看 receipt",
        run_dir,
        hapi,
    )
