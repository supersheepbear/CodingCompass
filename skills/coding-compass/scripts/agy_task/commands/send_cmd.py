"""`agy-task.py send` subcommand: steer a running agy worker."""

import argparse, itertools, json, os
from pathlib import Path
import signal, sys, time

from ..decisions import record_decision
from ..model_policy import TERMINAL_STATUSES
from ..quota_wait import host_is_alive
from ..run_folders import get_default_runs_dir, is_reserved_runs_entry
from ..watch import get_latest_turn_dir

NAME = "send"
_TERMINAL = TERMINAL_STATUSES | {"SUCCESS", "BLOCKED", "NEEDS_APPROVAL"}
_SEQ = itertools.count()

def register(subparsers: argparse._SubParsersAction) -> None:
    """Register the `send` CLI subcommand."""
    p = subparsers.add_parser(NAME, help="Steer a running agy worker")
    p.add_argument("--id", required=True)
    msg = p.add_mutually_exclusive_group(required=True)
    msg.add_argument("--message")
    msg.add_argument("--text")
    p.add_argument("--why", required=True)
    p.add_argument("--mode", choices=["interrupt", "queue"], default="interrupt")
    p.add_argument("--runs-dir")

def _die(msg: str) -> None:
    sys.stderr.write(f"Error: {msg}\n")
    sys.exit(2)

def write_steer(run_dir: Path, text: str) -> Path:
    """Write steer text atomically to <run_dir>/steer/<time_ns>-<pid>-<seq>.md."""
    (d := run_dir / "steer").mkdir(exist_ok=True)
    stem = f"{time.time_ns()}-{os.getpid()}-{next(_SEQ):04d}"
    (tmp := d / f".{stem}.tmp").write_text(text.strip() + "\n", encoding="utf-8")
    os.replace(tmp, dst := d / f"{stem}.md")
    return dst

def consume_steer(run_dir: Path, next_turn_dir: Path) -> str | None:
    """Atomically claim steer/*.md into steer/claimed/, join, create next_turn_dir, then delete claimed."""
    if not (d := run_dir / "steer").is_dir() or not (files := sorted(d.glob("*.md"))):
        return None
    (claimed_dir := d / "claimed").mkdir(exist_ok=True)
    claimed: list[Path] = []
    for p in files:
        try:
            os.replace(p, dst := claimed_dir / p.name)
            claimed.append(dst)
        except FileNotFoundError:
            continue
    if text := "\n\n".join(s for p in claimed if (s := p.read_text(encoding="utf-8").strip())):
        next_turn_dir.mkdir(parents=True, exist_ok=True)
    for p in claimed:
        p.unlink(missing_ok=True)
    return text or None

def _read_run(run_dir: Path) -> dict | None:
    try:
        data = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None

def _interrupt_worker(run_dir: Path, run_data: dict) -> None:
    try:
        pid = int((get_latest_turn_dir(run_dir) / "pid").read_text(encoding="utf-8").strip())
        if pid <= 0 or pid == (host_pid := run_data.get("host_pid")):
            return
        try:
            host_pgid = os.getpgid(host_pid) if type(host_pid) is int and host_pid > 0 else None
        except OSError:
            host_pgid = None
        if host_pgid is not None and (pgid := os.getpgid(pid)) != host_pgid:
            os.killpg(pgid, signal.SIGINT)
        else:
            os.kill(pid, signal.SIGINT)
            print(f"Note: worker pgid matches host or host pgid unavailable; sent SIGINT to pid {pid} only")
    except (OSError, ValueError):
        return

def run(args: argparse.Namespace) -> None:
    """Execute the `send` subcommand."""
    if args.mode == "interrupt" and sys.platform == "win32":
        _die("interrupt mode is not supported on Windows; use --mode queue")
    try:
        text = Path(args.message).read_text(encoding="utf-8") if args.message is not None else args.text
    except (OSError, UnicodeDecodeError) as exc:
        _die(f"cannot read --message: {exc}")
    if not (why := args.why.strip()) or not text.strip():
        _die("--why and message text cannot be empty")
    runs_dir = (Path(args.runs_dir) if args.runs_dir else get_default_runs_dir()).expanduser().resolve()
    data = None if is_reserved_runs_entry(args.id) else _read_run(run_dir := runs_dir / args.id)
    if not data or (data.get("agent") or data.get("backend") or "agy") != "agy" or data.get("latest_status") in _TERMINAL or not host_is_alive(data):
        _die(f"run '{args.id}' is not an active agy run; use `agy-task.py resume`")
    steer_file = write_steer(run_dir, text)
    taken = False
    if (post := _read_run(run_dir)) and post.get("latest_status") in _TERMINAL:
        try:
            steer_file.unlink()
            _die(f"run '{args.id}' ended ({post.get('latest_status')}) before steer was picked up; use `agy-task.py resume`")
        except FileNotFoundError:
            taken = True
    record_decision(runs_dir, "send", why, run_id=args.id, session_id=data.get("parent_session_id"))
    if args.mode == "interrupt" and not taken:
        _interrupt_worker(run_dir, data)
    print(f"[{args.id}] steer queued ({args.mode})")
