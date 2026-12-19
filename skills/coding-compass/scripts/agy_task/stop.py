"""Worker process termination and stop CLI subcommand."""

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile

from .model_policy import TERMINAL_STATUSES
from .quota_wait import host_cmdline_matches
from .run_folders import (
    _write_json_atomic,
    finish_run,
    get_default_runs_dir,
    is_pid_alive,
    is_reserved_runs_entry,
)
from .watch import get_latest_turn_dir
import time

HOST_INTERRUPTED_ERROR = "host 进程被中断/杀掉"
_TERMINAL_STATUSES = TERMINAL_STATUSES | {"SUCCESS", "BLOCKED", "NEEDS_APPROVAL"}


class _SignalDefaultTermination(BaseException):
    """Unwind runner cleanup before re-delivering a SIG_DFL signal."""

    def __init__(self, signum: int) -> None:
        super().__init__(signum)
        self.signum = signum


def _write_json_if_absent(path: Path, payload: dict) -> bool:
    """Create a JSON file only if absent; never overwrite an existing result."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, indent=2, ensure_ascii=False)
        try:
            os.link(tmp_path, path)
            return True
        except FileExistsError:
            return False
        except OSError:
            try:
                with path.open("x", encoding="utf-8") as stream:
                    json.dump(payload, stream, indent=2, ensure_ascii=False)
                return True
            except FileExistsError:
                return False
    finally:
        tmp_path.unlink(missing_ok=True)


def record_host_interrupted(run_dir: Path, *, update_status: bool = True) -> None:
    """Backfill a STOPPED result when the host died before the runner wrote one."""
    run_dir = Path(run_dir)
    run_json = run_dir / "run.json"
    run_data = {}
    if run_json.is_file():
        try:
            run_data = json.loads(run_json.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            run_data = {}
    if not isinstance(run_data, dict):
        run_data = {}
    try:
        turn_count = max(int(run_data.get("turn_count", 1)), 1)
    except (TypeError, ValueError):
        turn_count = 1
    turns_dir = run_dir / "turns"
    had_turns_dir = turns_dir.is_dir()
    turn_dir = turns_dir / f"{turn_count:03d}"
    if not turn_dir.is_dir() and had_turns_dir:
        digit_dirs = sorted(d for d in turns_dir.iterdir() if d.is_dir() and d.name.isdigit())
        turn_dir = digit_dirs[-1] if digit_dirs else turn_dir
    turn_result = turn_dir / "result.json"
    top_result = run_dir / "result.json"
    if turn_result.is_file() or (not had_turns_dir and top_result.is_file()):
        return

    now_iso = datetime.now(timezone.utc).isoformat()
    payload = {
        "status": "STOPPED",
        "exit_code": 130,
        "error": HOST_INTERRUPTED_ERROR,
        "ended_at": now_iso,
        "response": HOST_INTERRUPTED_ERROR,
    }
    try:
        if not had_turns_dir and not _write_json_if_absent(top_result, payload):
            return
        if not _write_json_if_absent(turn_result, payload):
            return
        if had_turns_dir:
            _write_json_atomic(top_result, payload)
    except OSError as error:
        sys.stderr.write(f"failed to write {turn_result}: {error}\n")
        return

    if update_status and run_json.is_file():
        try:
            fresh = json.loads(run_json.read_text(encoding="utf-8"))
            if isinstance(fresh, dict) and fresh.get("latest_status") not in _TERMINAL_STATUSES:
                fresh.pop("quota_wait_until", None)
                fresh["updated_at"] = now_iso
                _write_json_atomic(run_json, fresh)
                finish_run(run_json, "STOPPED", turn_count, force=True)
        except (OSError, ValueError):
            pass


def install_host_interrupt_handler(run_dir: Path):
    """Record STOPPED on SIGTERM/SIGINT, then hand off to the previous handler."""
    previous = {}
    pending_default: list[int] = []

    def handle(signum, frame):
        try:
            record_host_interrupted(run_dir)
        except Exception:
            pass
        prev = previous.get(signum, signal.SIG_DFL)
        if prev == signal.SIG_IGN:
            return
        if prev == signal.SIG_DFL or prev is None:
            pending_default.append(signum)
            raise _SignalDefaultTermination(signum)
        if callable(prev):
            prev(signum, frame)

    for signum in (signal.SIGTERM, signal.SIGINT):
        try:
            if signal.getsignal(signum) == signal.SIG_IGN:
                continue
            old = signal.signal(signum, handle)
            if old == signal.SIG_IGN:
                signal.signal(signum, old)
            else:
                previous[signum] = old
        except (ValueError, OSError):
            pass

    def restore() -> None:
        for signum, handler in previous.items():
            try:
                signal.signal(signum, handler)
            except (ValueError, OSError):
                pass
        if pending_default:
            sig = pending_default.pop(0)
            try:
                os.kill(os.getpid(), sig)
            except OSError:
                pass

    return restore


def kill_process_tree(pid: int) -> bool:
    """Kill process and all child processes. Returns True if process is confirmed dead."""
    if pid <= 0:
        return True
    if sys.platform == "win32":
        try:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], capture_output=True)
        except Exception:
            pass
    else:
        try:
            subprocess.run(["pkill", "-9", "-P", str(pid)], capture_output=True)
        except Exception:
            pass
        try:
            import signal
            os.kill(pid, signal.SIGKILL)
        except Exception:
            pass
    for _ in range(20):
        if not is_pid_alive(pid):
            return True
        time.sleep(0.05)
    return not is_pid_alive(pid)


def stop_worker(run_id: str, runs_dir: Path, reason: str = "Stopped by supervisor") -> bool:
    """Stop a worker run cleanly: kill its process tree and record final STOPPED result."""
    if is_reserved_runs_entry(run_id):
        sys.stderr.write(f"Error: Run '{run_id}' is a reserved runs-dir entry, not a worker run.\n")
        return False
    run_dir = runs_dir / run_id
    if not run_dir.is_dir():
        sys.stderr.write(f"Error: Run '{run_id}' not found in '{runs_dir}'\n")
        return False

    tdir = get_latest_turn_dir(run_dir)
    run_json = run_dir / 'run.json'
    try:
        rd = json.loads(run_json.read_text(encoding='utf-8')) if run_json.is_file() else {}
    except (OSError, ValueError):
        rd = {}
    turn = rd.get("turn_count") or 1
    live_turn = False
    pid_file = tdir / "pid"
    if pid_file.is_file():
        try:
            pid = int(pid_file.read_text(encoding="utf-8").strip())
            if is_pid_alive(pid):
                live_turn = True
                if not kill_process_tree(pid):
                    sys.stderr.write(f"Error: Failed to terminate process {pid} for run '{run_id}'\n")
                    return False
        except ValueError:
            pass

    if not live_turn and (host_pid := rd.get('host_pid')) and is_pid_alive(host_pid):
        if sys.platform == "win32":
            try:
                import psutil
            except ImportError:
                sys.stderr.write('无法核对启动进程身份：缺少 psutil\n')
                return False
            try:
                host = psutil.Process(host_pid)
                argv = host.cmdline()
                identity = (rd.get('host_create_time') == host.create_time()
                            and host_cmdline_matches(argv, run_id))
                if not identity:
                    raise ValueError('启动进程身份不符，可能已被其他进程复用')
                # psutil checks process creation time again before terminating a PID.
                for child in host.children(recursive=True):
                    child.kill()
                host.kill()
                host.wait(timeout=5)
            except (OSError, ValueError, psutil.Error) as error:
                sys.stderr.write(f'无法安全停止运行 {run_id} 的启动进程 {host_pid}：{error}\n')
                return False
        else:
            import platform_process
            import platform_pidfd
            try:
                argv = platform_process.process_cmdline(host_pid)
                identity = (rd.get('host_create_time') == platform_process.process_create_time(host_pid)
                            and host_cmdline_matches(argv, run_id))
                if not identity:
                    raise ValueError('启动进程身份不符，可能已被其他进程复用')
                expected_ticks = platform_process.start_ticks_from_create_time(rd['host_create_time'])
                platform_pidfd.kill_tree_verified(host_pid, expected_ticks)
                for _ in range(100):
                    if not is_pid_alive(host_pid):
                        break
                    time.sleep(0.05)
                else:
                    raise ValueError('启动进程未能在超时前退出')
            except (OSError, ValueError) as error:
                sys.stderr.write(f'无法安全停止运行 {run_id} 的启动进程 {host_pid}：{error}\n')
                return False

    if rd.get("spawn_token") and rd.get("host_pid") and not is_pid_alive(rd["host_pid"]):
        from .detach import release_run
        release_run(runs_dir, run_id, rd["spawn_token"])

    now_iso = datetime.now(timezone.utc).isoformat()
    res_data = {
        "status": "STOPPED",
        "exit_code": 130,
        "error": reason,
        "ended_at": now_iso,
        "response": f"Stopped: {reason}",
    }
    try:
        from .run_summary import preserve_stopped_summary
        preserve_stopped_summary(run_dir, tdir, res_data)
    except Exception:
        pass
    try:
        _write_json_atomic(tdir / "result.json", res_data)
        _write_json_atomic(run_dir / "result.json", res_data)
    except Exception:
        pass

    rj = run_dir / "run.json"
    if rj.is_file():
        try:
            rd = json.loads(rj.read_text(encoding="utf-8"))
            rd.pop("quota_wait_until", None)
            rd["updated_at"] = now_iso
            _write_json_atomic(rj, rd)
            finish_run(rj, "STOPPED", turn, force=True)
        except Exception:
            pass

    if str(rd.get("agent") or rd.get("backend") or "").lower() == "zcode":
        try:
            from .backends.zcode import cleanup_stale_key_dirs
            cleanup_stale_key_dirs(runs_dir)
        except Exception:
            pass
    print(f"[{run_id}] STOPPED: {reason}", flush=True)
    return True


def cmd_stop(args) -> None:
    run_id = getattr(args, "id", None)
    if not run_id:
        sys.stderr.write("Error: --id is required for stop\n")
        sys.exit(1)
    runs_dir = (Path(args.runs_dir) if args.runs_dir else get_default_runs_dir()).expanduser().resolve()
    reason = getattr(args, "why", None) or "Stopped by supervisor"
    ok = stop_worker(run_id, runs_dir, reason)
    sys.exit(0 if ok else 1)
