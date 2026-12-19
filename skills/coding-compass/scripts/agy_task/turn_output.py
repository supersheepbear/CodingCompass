"""Pump a turn's child output under total-runtime and stall limits."""

import json
import os
from pathlib import Path
import tempfile
import threading
import time

from platform_process import kill_process, process_children, timeout_watchdog

NO_OUTPUT_STALL_SEC = 300.0
ACTIVE_COMMAND_STALL_SEC = 900.0
EARLY_CAPACITY_RECONNECT_LIMIT = 2


def _limit(name: str, default: float) -> float:
    try:
        value = float(os.environ.get(name, ""))
    except ValueError:
        return default
    return value if value > 0 else default


def _error_text(line: str) -> str:
    try:
        event = json.loads(line)
    except (ValueError, TypeError):
        return ""
    if not isinstance(event, dict) or event.get("type") != "error":
        return ""
    return str(event.get("message") or event.get("error") or event.get("text") or "")


def is_capacity_reconnect(line: str) -> bool:
    text = _error_text(line).lower()
    return "reconnecting" in text and ("capacity" in text or "满载" in text)


def is_reconnect_event(line: str) -> bool:
    return "reconnecting" in _error_text(line).lower()


def kill_turn_tree(proc) -> None:
    """Kill the child and every descendant before signalling the outer process."""
    try:
        for pid in reversed(process_children(proc.pid)):
            kill_process(pid)
    except Exception:
        pass
    try:
        proc.kill()
    except Exception:
        pass


def _stream_start(stream_file) -> int:
    if not stream_file:
        return 0
    try:
        return Path(stream_file).read_text(encoding="utf-8", errors="replace").count("\n")
    except OSError:
        return 0


def _has_active_tool(stream_file, start: int = 0) -> bool:
    if not stream_file:
        return False
    path = Path(stream_file)
    if not path.is_file():
        return False
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()[start:]
        if not lines:
            return False
        with tempfile.NamedTemporaryFile(
            "w", dir=path.parent, suffix=".ndjson", delete=False, encoding="utf-8"
        ) as tail:
            tail.write("\n".join(lines) + "\n")
            tail_path = Path(tail.name)
        try:
            from run_history.stream_steps import parse_steps

            return any(step.get("state") == "ACTIVE" for step in parse_steps(tail_path))
        finally:
            tail_path.unlink(missing_ok=True)
    except Exception:
        return False


class StallTracker:
    """Count capacity reconnects and output silence for one turn."""

    def __init__(self, processor):
        self.processor = processor
        self.last_output = time.monotonic()
        self.checked_output = None
        self.active_tool = False
        self.capacity_count = 0
        self.stream_start = _stream_start(getattr(processor, "stream_file", None))
        backend_name = getattr(getattr(processor, "backend", None), "name", None)
        self.always_relax = str(backend_name).lower() == "opencode"
        self.stall_reason: str | None = None

    def record_line(self, line: str) -> str | None:
        self.last_output = time.monotonic()
        self.checked_output = None
        if is_capacity_reconnect(line):
            self.capacity_count += 1
            limit = _limit("AGY_CAPACITY_RECONNECT_LIMIT", EARLY_CAPACITY_RECONNECT_LIMIT)
            if self.capacity_count >= limit:
                self.stall_reason = f"早停：满载重连 {self.capacity_count} 次"
        elif not is_reconnect_event(line):
            self.capacity_count = 0
        return self.stall_reason

    def poll(self) -> str | None:
        if self.stall_reason:
            return self.stall_reason
        no_output = _limit("AGY_STALL_NO_OUTPUT_SEC", NO_OUTPUT_STALL_SEC)
        active_limit = _limit("AGY_STALL_ACTIVE_COMMAND_SEC", ACTIVE_COMMAND_STALL_SEC)
        idle = time.monotonic() - self.last_output
        if not self.always_relax and idle < no_output:
            return None
        if not self.always_relax and self.checked_output != self.last_output:
            self.checked_output = self.last_output
            stream_file = getattr(self.processor, "stream_file", None)
            self.active_tool = _has_active_tool(stream_file, self.stream_start)
        limit = active_limit if self.always_relax or self.active_tool else no_output
        if idle >= limit:
            self.stall_reason = f"早停：{limit:g} 秒无输出"
        return self.stall_reason


def read_turn_stderr(path: Path) -> tuple[str, bool]:
    """Read the capture and agy's timeout marker without hiding the process outcome."""
    try:
        content = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        content = ""
    return content, "[agy] print timeout after" in content


def consume_turn_output(proc, processor, timeout_sec: float | None) -> tuple[bool, str | None]:
    """Read child output until exit under a total-runtime timeout and stall checks."""
    timed_out = False
    error_msg = None
    start_time = time.time()
    processor.stall_reason = None
    tracker = StallTracker(processor)
    stop = threading.Event()

    def watch_stall() -> None:
        while not stop.wait(0.05):
            if tracker.poll():
                kill_turn_tree(proc)
                return

    watcher = threading.Thread(target=watch_stall, daemon=True)
    watcher.start()
    try:
        with timeout_watchdog(proc, timeout_sec) as expired:
            while True:
                if tracker.stall_reason:
                    kill_turn_tree(proc)
                    error_msg = tracker.stall_reason
                    break
                if timeout_sec and (time.time() - start_time > timeout_sec):
                    proc.kill()
                    timed_out = True
                    error_msg = f"Task timed out after {timeout_sec}s"
                    break
                line = proc.stdout.readline()
                if not line:
                    if proc.poll() is not None:
                        break
                    time.sleep(0.05)
                    continue
                processor.feed_line(line)
                tracker.record_line(line)
            for rem_line in proc.stdout.readlines():
                processor.feed_line(rem_line)
            proc.wait()
    finally:
        stop.set()
        watcher.join(timeout=1.0)
    if tracker.stall_reason and not timed_out:
        error_msg = tracker.stall_reason
        processor.stall_reason = tracker.stall_reason
    if expired is not None and expired.is_set() and not timed_out and not tracker.stall_reason:
        timed_out, error_msg = True, f"Task timed out after {timeout_sec}s"
    return timed_out, error_msg
