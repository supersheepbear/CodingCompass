"""Owned UTF-8 input and deadline-aware streaming for Codex turns."""

import json
import logging
import queue
import subprocess
import threading
import time
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Protocol

from .turn_output import StallTracker, kill_turn_tree

logger = logging.getLogger(__name__)


class _Consumer(Protocol):
    error_details: dict | None
    stall_reason: str | None

    def feed_line(self, line: str) -> None: ...


def _stop(proc: subprocess.Popen[str]) -> None:
    if proc.poll() is None:
        proc.kill()
    proc.wait()


@dataclass(frozen=True)
class _Result:
    """Structural result accepted by the service's supplied-runner interface."""

    exit_code: int
    stdout: bytes = b""
    stderr: bytes = b""
    conversation_id: str | None = None
    cancelled: bool = False
    timed_out: bool = False
    error_reason: str | None = None
    input_error: str | None = None
    error_details: dict | None = None


class StdinRunner:
    """Reopen the archived task for each intended child; own every input handle.

    Service-generated continuation or handoff text replaces the initial input.
    Each changed input is archived next to brief.md before launching its child.
    """

    def __init__(
        self,
        cwd: Path,
        processor: _Consumer,
        stderr_file: Path,
        start: Callable[[], None] | None,
        pid_file: Path | None,
        brief: Path,
    ) -> None:
        self.cwd, self.processor = cwd, processor
        self.stderr_file, self.start, self.pid_file = stderr_file, start, pid_file
        self.brief = brief
        self.last: _Result | None = None
        self.attempt = 0
        self._started = False

    def run(
        self,
        command: list[str],
        env: dict[str, str],
        timeout: float | None = None,
        cancel: Callable[[], bool] | None = None,
        capture: bool = True,
    ) -> _Result:
        deadline = None if timeout is None else time.monotonic() + timeout
        self.attempt += 1
        self._started = False
        try:
            if not capture or not command:
                raise ValueError(
                    "Codex stdin transport requires a captured exec command"
                )
            content = self.brief.read_bytes()
            target = self.brief
            if command[-1] != "-":
                # The service may replace '-' with a continuation or handoff prompt.
                generated = command[-1].encode("utf-8")
                if generated != content:
                    target = self.brief.with_name(f"stdin-{self.attempt:03d}.md")
                    target.write_bytes(generated)
                content = generated
            argv = [*command[:-1], "-"]
            with target.open("rb") as source:
                self.last = self._stream(
                    argv, env, source, len(content), deadline, cancel
                )
        except Exception as error:
            from .codex_failover import exception_details

            # The service can recover raised errors before returning to Compass.
            # Publish the original details before it plans another child.
            details = exception_details(error, "runtime" if self._started else "launch")
            self.processor.error_details = details
            if not isinstance(error, OSError):
                raise
            self.last = _Result(
                127,
                input_error="stdin_transport_failed",
                error_details=details,
            )
        return self.last

    def _stream(
        self,
        argv: list[str],
        env: dict[str, str],
        source: BinaryIO,
        size: int,
        deadline: float | None,
        cancel: Callable[[], bool] | None,
    ) -> _Result:
        self.processor.stall_reason = None
        tracker = StallTracker(self.processor)
        lines: list[str] = []
        conversation = None
        timed_out = cancelled = False
        failure = None
        offset = self.stderr_file.stat().st_size if self.stderr_file.exists() else 0
        output: queue.Queue[str | None] = queue.Queue()
        with ExitStack() as stack:
            errors = stack.enter_context(
                self.stderr_file.open("a", encoding="utf-8", errors="replace")
            )
            proc = subprocess.Popen(
                argv,
                cwd=str(self.cwd),
                env=env,
                stdin=source,
                stdout=subprocess.PIPE,
                stderr=errors,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            stack.callback(_stop, proc)
            self._started = True
            if self.pid_file:
                self.pid_file.write_text(f"{proc.pid}\n", encoding="utf-8")
            if self.start:
                self.start()
            stdout = proc.stdout
            if stdout is None:
                raise RuntimeError("Codex stdout pipe was not created")

            def read_output() -> None:
                try:
                    for line in stdout:
                        output.put(line)
                finally:
                    stdout.close()
                    output.put(None)

            reader = threading.Thread(target=read_output, daemon=True)
            reader.start()
            closed = False
            while not closed or proc.poll() is None:
                if cancel is not None and cancel():
                    cancelled = True
                    proc.kill()
                    break
                if deadline is not None and time.monotonic() >= deadline:
                    timed_out = True
                    proc.kill()
                    break
                if tracker.poll():
                    kill_turn_tree(proc)
                    break
                try:
                    line = output.get(timeout=0.02)
                except queue.Empty:
                    continue
                if line is None:
                    closed = True
                else:
                    lines.append(line)
                    try:
                        self.processor.feed_line(line)
                    except Exception:
                        logger.exception("Codex stream consumer failed")
                        failure = "stream_error"
                        proc.kill()
                        break
                    else:
                        if tracker.record_line(line):
                            kill_turn_tree(proc)
                            break
            proc.wait()
            reader.join(
                timeout=0.2
                if cancelled or timed_out
                else None
                if deadline is None
                else max(0.0, deadline - time.monotonic())
            )
            while not output.empty():
                line = output.get_nowait()
                if line is not None:
                    lines.append(line)
                    if failure is None:
                        self.processor.feed_line(line)
            if not timed_out and not cancelled and source.tell() != size:
                failure = "stdin_not_consumed"
        for line in lines:
            try:
                event = json.loads(line)
                if event.get("type") == "thread.started":
                    conversation = event.get("thread_id")
            except (ValueError, AttributeError):
                continue
        with self.stderr_file.open("rb") as errors:
            errors.seek(offset)
            tail = errors.read()
        if failure:
            tail += b"\n" + failure.encode("utf-8")
        stall_reason = tracker.stall_reason
        if stall_reason:
            self.processor.stall_reason = stall_reason
        return _Result(
            1
            if stall_reason
            else 130
            if cancelled
            else 124
            if timed_out
            else 127
            if failure
            else proc.returncode,
            "".join(lines).encode("utf-8"),
            tail,
            conversation,
            cancelled,
            timed_out,
            stall_reason or (failure if failure == "stream_error" else None),
            failure if failure == "stdin_not_consumed" else None,
        )
