"""Independent spawn host: one preflight, account-lock owner, and per-run log."""

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import traceback
import uuid

from .run_folders import _write_json_atomic, finish_run, get_default_runs_dir, is_reserved_runs_entry
import platform_ops
import platform_process


def add_spawn_arguments(parser):
    parser.add_argument("--detach", dest="detach", action="store_true", default=True, help="Run the worker in the background (default); return after the host starts it and write output to the run log")
    parser.add_argument("--foreground", dest="detach", action="store_false", help="Run the worker in the foreground and wait for it")
    parser.add_argument("--_detach-host", default=None, help=argparse.SUPPRESS)
    parser.add_argument("--read-dir", action="append", dest="read_dirs", default=[], help="Extra read-only directory for zcode workers (repeatable; only applies to zcode, preserved on resume)")
    parser.add_argument("--allow-dir", action="append", default=[], help="Add allowed directory for this run (repeatable)")


def add_resume_arguments(parser):
    parser.add_argument("--detach", dest="detach", action="store_true", default=True, help="Run the resumed turn in the background (default)")
    parser.add_argument("--foreground", dest="detach", action="store_false", help="Run the resumed turn in the foreground")
    parser.add_argument("--_detach-host", default=None, help=argparse.SUPPRESS)


def apply_allow_dirs(args):
    """Merge --allow-dir paths into AGY_GUARD_ALLOWED_DIRS for this run."""
    allow = getattr(args, "allow_dir", None)
    if not allow:
        return
    existing = os.environ.get("AGY_GUARD_ALLOWED_DIRS", "")
    dirs = [str(Path(d).resolve()) for d in allow if d]
    combined = [d for d in existing.split(os.pathsep) if d] + dirs
    os.environ["AGY_GUARD_ALLOWED_DIRS"] = os.pathsep.join(dict.fromkeys(combined))


RESUME_START_TIMEOUT_SEC = 660.0
RESUME_PID_GRACE_SEC = 5.0


def resume_start_timeout() -> float:
    """Startup wait in seconds (account lock 600s + 60s); env may override it."""
    try:
        return float(os.environ.get("AGY_TASK_RESUME_START_TIMEOUT", RESUME_START_TIMEOUT_SEC))
    except ValueError:
        return RESUME_START_TIMEOUT_SEC


def resume_pid_grace() -> float:
    """Seconds to wait for a launch result after the worker pid appears; env may override it."""
    try:
        value = float(os.environ.get("AGY_TASK_RESUME_PID_GRACE_SEC", RESUME_PID_GRACE_SEC))
    except ValueError:
        return RESUME_PID_GRACE_SEC
    return value if value > 0 else RESUME_PID_GRACE_SEC


def _resume_result(result_file: Path) -> tuple[str, bool, str]:
    """Return status, launch-stage failure flag, and readable error for this turn."""
    try:
        data = json.loads(result_file.read_text(encoding="utf-8"))
    except (OSError, ValueError, AttributeError):
        return "", False, ""
    details = data.get("error_details") if isinstance(data.get("error_details"), dict) else {}
    error = str(data.get("error") or "")
    message = str(details.get("message") or "")
    text = f"{error}: {message}" if message and message != error else (error or message)
    launch = details.get("stage") in ("launch", "relay_allocation") or error == "launch_failed"
    return str(data.get("status") or ""), launch, text or "no result detail"


def _log_lines_since(log_path: Path, offset: int) -> list[str]:
    """Read log lines written by this launch only, never an older launch's output."""
    try:
        with log_path.open("rb") as stream:
            stream.seek(offset)
            data = stream.read()
    except OSError:
        return []
    return data.decode("utf-8", errors="replace").strip().splitlines()


def resume_brief_value(args: argparse.Namespace) -> str | None:
    """Return the raw resume brief value, file path or inline text."""
    return getattr(args, "brief", None) or getattr(args, "prompt", None)


def _looks_like_brief_path(value: str) -> bool:
    """Only a slashy .md/.markdown/.txt token that is not a file counts as a path."""
    stripped = value.strip()
    return (
        bool(stripped)
        and not any(c.isspace() for c in stripped)
        and "/" in stripped
        and stripped.lower().endswith((".md", ".markdown", ".txt"))
    )


def load_resume_brief(brief_val: str | None) -> str:
    """Load a resume brief file, refusing a missing path or an empty file."""
    if not brief_val:
        sys.stderr.write("Error: --brief (or --prompt) is required for resume.\n")
        sys.exit(2)
    value = str(brief_val)
    if os.path.isfile(value):
        text = Path(value).read_text(encoding="utf-8")
        if not text.strip():
            sys.stderr.write(f"Error: Brief file is empty: {Path(value).resolve()}\n")
            sys.exit(2)
        return text
    if _looks_like_brief_path(value):
        sys.stderr.write(f"Error: Brief file not found: {Path(value).resolve()}\n")
        sys.exit(2)
    return value


def validate_run_id(run_id):
    if (not run_id or run_id in (".", "..") or "/" in run_id or "\\" in run_id
            or ":" in run_id or is_reserved_runs_entry(run_id)):
        sys.stderr.write(f"Error: Invalid or reserved run id '{run_id}'\n")
        raise SystemExit(1)


def run_claim_path(runs_dir, run_id):
    key = hashlib.sha256(run_id.encode("utf-8")).hexdigest()
    return Path(runs_dir) / "_locks" / f"spawn-{key}.claim"


def reject_duplicate(run_dir):
    if (run_dir / "run.json").exists() or run_claim_path(run_dir.parent, run_dir.name).exists():
        sys.stderr.write(f"Error: Run '{run_dir.name}' already exists; use resume instead\n")
        raise SystemExit(2)


def reserve_run(runs_dir, run_id, token=None):
    claim = run_claim_path(runs_dir, run_id)
    claim.parent.mkdir(parents=True, exist_ok=True)
    token = token or uuid.uuid4().hex
    try:
        fd = os.open(str(claim), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        with os.fdopen(fd, "w", encoding="ascii") as stream:
            stream.write(token)
    except FileExistsError:
        return None
    return token


def release_run(runs_dir, run_id, token):
    claim = run_claim_path(runs_dir, run_id)
    try:
        if claim.read_text(encoding="ascii") == token:
            claim.unlink(missing_ok=True)
    except OSError:
        pass


def claim_spawn_run(run_dir):
    reject_duplicate(run_dir)
    token = reserve_run(run_dir.parent, run_dir.name)
    if token is None:
        sys.stderr.write(f"Error: Run '{run_dir.name}' already exists; use resume instead\n")
        raise SystemExit(2)
    if (run_dir / "run.json").exists():
        release_run(run_dir.parent, run_dir.name, token)
        reject_duplicate(run_dir)
    return token


def claim_spawn_if_needed(args, runs_dir):
    if not getattr(args, "_host_claim", False):
        args._spawn_token = claim_spawn_run(runs_dir / args.id)


def release_spawn_run(args, runs_dir):
    token = getattr(args, "_spawn_token", None)
    if token and not getattr(args, "_host_claim", False):
        release_run(runs_dir, args.id, token)


def dispatch_spawn(args):
    validate_run_id(args.id)
    if getattr(args, "_detach_host", None):
        sys.exit(run_host(Path(args._detach_host)))
    if getattr(args, "detach", False):
        sys.exit(launch_detached(args))


def write_spawn_state(args, run_json, data):
    started = getattr(args, "_detach_started", None)
    data.setdefault("parent_session_id", os.environ.get("CLAUDE_CODE_SESSION_ID"))
    data.setdefault(
        "parent_run_id", getattr(args, "parent", None) or os.environ.get("AGY_TASK_RUN_ID")
    )
    data["host_pid"] = os.getpid()
    data["spawn_token"] = getattr(args, "_spawn_token", None)
    try:
        data['host_create_time'] = platform_process.process_create_time(os.getpid())
    except (ImportError, OSError):
        pass
    run_json.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    if started is not None: started.set()


def host_process_options():
    return platform_ops.child_process_group_kwargs()


def launch_detached(args):
    """Wait only for startup acknowledgement; the host owns all mutable work."""
    runs_dir = (Path(args.runs_dir) if args.runs_dir else get_default_runs_dir()).expanduser().resolve()
    run_dir = runs_dir / args.id
    reject_duplicate(run_dir)
    token = reserve_run(runs_dir, args.id)
    if token is None:
        sys.stderr.write(f"Error: Run '{args.id}' already exists; use resume instead\n")
        return 2
    if (run_dir / "run.json").exists():
        release_run(runs_dir, args.id, token)
        sys.stderr.write(f"Error: Run '{args.id}' already exists; use resume instead\n")
        return 2
    run_dir.mkdir(parents=True, exist_ok=True)
    log_path = run_dir / "host.log"
    script = Path(__file__).resolve().parent.parent / "agy-task.py"
    request, ready = run_dir / "host.request.json", run_dir / "host.ready.json"
    payload = vars(args).copy()
    payload.update(detach=False, _detach_host=None, _spawn_token=token, runs_dir=str(runs_dir))
    request.write_text(json.dumps({"args": payload, "ready": str(ready)}, ensure_ascii=False), encoding="utf-8")
    cmd = [sys.executable, "-u", str(script), "spawn", "--id", args.id,
           "--brief", args.brief, "--cwd", args.cwd, "--why", args.why,
           "--_detach-host", str(request)]
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    try:
        with log_path.open("ab") as log:
            proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                    env=env, close_fds=True, **host_process_options())
    except OSError as exc:
        release_run(runs_dir, args.id, token)
        request.unlink(missing_ok=True)
        sys.stderr.write(f"Error: Failed to start background host: {exc}\n")
        return 1
    while True:
        if ready.is_file():
            print(f"[{args.id}] detached; log: {log_path}", flush=True)
            ready.unlink(missing_ok=True)
            threading.Thread(target=proc.wait, daemon=True).start()
            return 0
        rc = proc.poll()
        if rc is not None:
            if ready.is_file():
                print(f"[{args.id}] detached; log: {log_path}", flush=True)
                ready.unlink(missing_ok=True)
                return 0
            detail = log_path.read_text(encoding="utf-8", errors="replace")
            kept = discard_refused_run(
                runs_dir, args.id, token, run_dir,
                {log_path.name, request.name, ready.name},
            )
            suffix = f"; log: {log_path}" if kept else ""
            sys.stderr.write(f"Error: Background host failed (exit {rc}){suffix}\n")
            sys.stderr.write(detail)
            return rc or 1
        time.sleep(0.02)


def launch_resume_detached(args):
    """Wait only for the resumed turn's worker pid; the host owns the worker run."""
    from .resume_brief import next_turn_number

    runs_dir = (Path(args.runs_dir) if args.runs_dir else get_default_runs_dir()).expanduser().resolve()
    run_dir = runs_dir / args.id
    try:
        validate_run_id(args.id)
    except SystemExit:
        return 2
    if not (run_dir / "run.json").is_file():
        sys.stderr.write(f"Error: Cannot resume: run '{args.id}' not found in {runs_dir}\n")
        return 2
    log_path = run_dir / "host.log"
    try:
        log_start = log_path.stat().st_size
    except OSError:
        log_start = 0
    script = Path(__file__).resolve().parent.parent / "agy-task.py"
    request = run_dir / "resume.request.json"
    payload = vars(args).copy()
    payload.update(detach=False, _detach_host=None, runs_dir=str(runs_dir))
    request.write_text(json.dumps({"args": payload}, ensure_ascii=False), encoding="utf-8")
    expected_turn = next_turn_number(run_dir / "turns")
    turn_dir = run_dir / "turns" / f"{expected_turn:03d}"
    pid_file, result_file = turn_dir / "pid", turn_dir / "result.json"
    cmd = [sys.executable, "-u", str(script), "resume", "--id", args.id,
           "--why", args.why, "--_detach-host", str(request)]
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    try:
        with log_path.open("ab") as log:
            proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                    env=env, close_fds=True, **host_process_options())
    except OSError as exc:
        request.unlink(missing_ok=True)
        sys.stderr.write(f"Error: Failed to start background resume: {exc}\n")
        return 1
    deadline = time.monotonic() + resume_start_timeout()
    pid_since = None
    while True:
        if pid_file.is_file():
            if pid_since is None:
                pid_since = time.monotonic()
            status, launch, detail = _resume_result(result_file)
            if status == "ERROR" and launch:
                sys.stderr.write(f"Error: Background resume failed to start the worker: {detail}; log: {log_path}\n")
                return 1
            if status or (
                not result_file.is_file()
                and time.monotonic() - pid_since >= resume_pid_grace()
            ):
                print(f"[{args.id}] turn {expected_turn} started; log: {log_path}", flush=True)
                threading.Thread(target=proc.wait, daemon=True).start()
                return 0
        elif result_file.is_file():
            _, _, detail = _resume_result(result_file)
            sys.stderr.write(f"Error: Background resume did not start the worker: {detail}; log: {log_path}\n")
            return 1
        rc = proc.poll()
        if rc is not None:
            if result_file.is_file():
                _, _, detail = _resume_result(result_file)
                sys.stderr.write(f"Error: Background resume failed (exit {rc}): {detail}; log: {log_path}\n")
            else:
                detail = _log_lines_since(log_path, log_start)
                sys.stderr.write(f"Error: Background resume failed (exit {rc}); log: {log_path}\n")
                if detail:
                    sys.stderr.write("\n".join(detail[-5:]) + "\n")
            return rc or 1
        if time.monotonic() >= deadline:
            sys.stderr.write(f"Error: Background resume still not started after {resume_start_timeout():.0f}s; check status later: {log_path}\n")
            return 1
        time.sleep(0.02)


def run_resume_host(request):
    """Run the ordinary resume once; the launcher polls the turn's pid file."""
    from .spawn import cmd_resume
    data = json.loads(Path(request).read_text(encoding="utf-8"))
    args = argparse.Namespace(**data["args"])
    args._detach_host = None
    args.detach = False
    apply_allow_dirs(args)
    try:
        cmd_resume(args)
    finally:
        Path(request).unlink(missing_ok=True)


def begin_cleanup(runs_dir, run_id, token):
    """Hold the run claim while cleaning; None when another run now owns the id."""
    try:
        if run_claim_path(runs_dir, run_id).read_text(encoding="ascii") == token:
            return token
    except (OSError, UnicodeError):
        pass
    return reserve_run(runs_dir, run_id)


def discard_refused_run(runs_dir, run_id, token, run_dir, launcher_files):
    """Remove this launcher's folder after a refusal, under the run claim.

    Returns True when the folder was kept: another run owns the id, run.json
    exists, or the folder holds a request/file this launcher did not create.
    """
    claim = begin_cleanup(runs_dir, run_id, token)
    if claim is None:
        return True
    try:
        try:
            files = list(run_dir.iterdir())
        except OSError:
            return False
        request = run_dir / "host.request.json"
        try:
            owner = json.loads(request.read_text(encoding="utf-8"))["args"]["_spawn_token"]
        except (OSError, ValueError, KeyError, TypeError):
            owner = token
        if owner != token or (run_dir / "run.json").exists() or any(
            not (item.is_file() and item.name in launcher_files) for item in files
        ):
            return True
        for item in files:
            item.unlink(missing_ok=True)
        try:
            run_dir.rmdir()
        except OSError:
            return True
        return False
    finally:
        release_run(runs_dir, run_id, claim)


def run_host(request):
    """Run the ordinary spawn once, acknowledging only after a worker has a PID."""
    from .spawn import cmd_spawn
    data = json.loads(request.read_text(encoding="utf-8"))
    args = argparse.Namespace(**data["args"])
    args._host_claim = True
    args._detach_started = threading.Event()
    apply_allow_dirs(args)
    ready = Path(data["ready"])
    run_dir = Path(args.runs_dir) / args.id
    owner_path = run_claim_path(args.runs_dir, args.id)
    try:
        owner = owner_path.read_text(encoding="ascii")
    except OSError:
        return 2
    if not args._spawn_token or owner != args._spawn_token or (run_dir / "run.json").exists():
        release_run(args.runs_dir, args.id, args._spawn_token)
        return 2
    finished = threading.Event()

    def acknowledge():
        pid_file = run_dir / "turns" / "001" / "pid"
        while True:
            if args._detach_started.is_set() and pid_file.is_file():
                ready.write_text(json.dumps({"host_pid": os.getpid()}), encoding="utf-8")
                return
            if finished.wait(0.01):
                # A short-lived worker may finish before the polling thread runs.
                if args._detach_started.is_set() and pid_file.is_file():
                    ready.write_text(json.dumps({"host_pid": os.getpid()}), encoding="utf-8")
                return

    watcher = threading.Thread(target=acknowledge, daemon=True)
    watcher.start()
    rc = 1
    try:
        cmd_spawn(args)
        rc = 0
    except SystemExit as exc:
        rc = exc.code if isinstance(exc.code, int) else 1
    except Exception:
        traceback.print_exc()
    finally:
        request.unlink(missing_ok=True)
        finished.set()
        watcher.join()
        # Preflight/guard failures may precede runner's result writer.
        run_json = run_dir / "run.json"
        result = run_dir / "result.json"
        if args._detach_started.is_set() and run_json.is_file() and not result.is_file():
            payload = {"status": "ERROR", "exit_code": rc or 1,
                       "error": "Background host ended before producing a result",
                       "ended_at": datetime.now(timezone.utc).isoformat()}
            turn_dir = run_dir / "turns" / "001"
            turn_dir.mkdir(parents=True, exist_ok=True)
            for dest in (turn_dir / "result.json", result):
                _write_json_atomic(dest, payload)
            finish_run(run_json, "ERROR", 1, force=True)
        release_run(args.runs_dir, args.id, args._spawn_token)
    return rc
