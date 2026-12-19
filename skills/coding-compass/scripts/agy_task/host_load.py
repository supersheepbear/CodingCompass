"""Freeze resident baselines; bound adjusted load conservatively across CPU reads."""

from dataclasses import asdict, dataclass
from collections.abc import Callable
import statistics
import time
import math


@dataclass(frozen=True)
class ProcessCPU:
    pid: int
    created: float
    executable: str
    seconds: float
    resident: bool = False
    read_started: float | None = None
    read_finished: float | None = None

    @property
    def identity(self) -> tuple[int, float, str]:
        return self.pid, self.created, self.executable


@dataclass
class Snapshot:
    at: float
    busy_seconds: float
    processes: list[ProcessCPU]
    started_at: float | None = None
    busy_before: float | None = None


@dataclass
class IdleResult:
    status: str
    reason: str
    raw_cores: float | None = None
    adjusted_cores: float | None = None
    baseline: dict[str, float] | None = None

    def to_dict(self) -> dict:
        return asdict(self)


class PsutilCounters:
    def __init__(self) -> None:
        import psutil
        self.psutil = psutil

    def __call__(self) -> Snapshot:
        psutil = self.psutil
        processes = []
        started_at = time.monotonic()
        busy_before = self._busy()
        # Classify only the desktop UI and renderers. Never exempt utility/agent
        # subprocesses, even when they happen to use the same executable.
        for proc in psutil.process_iter():
            try:
                name = proc.name().lower()
                if name not in ("claude.exe", "claude"):
                    continue
                executable = proc.exe()
                command = proc.cmdline()
                created = proc.create_time()
                ancestors = proc.parents()
                worker = any(p.name().lower() in (
                    "node.exe", "node", "python.exe", "python", "codex.exe", "codex",
                    "agy.exe", "agy", "claude-code.exe",
                ) for p in ancestors)
                args = " ".join(command[1:]).lower()
                location = executable.lower().replace("\\", "/")
                desktop_location = ("/anthropicclaude/" in location or "/claude.app/" in location
                                    or "/windowsapps/claude_" in location or "/opt/claude/" in location)
                desktop = (desktop_location and not worker
                           and not any(flag in command[1:] for flag in ("-p", "-c", "--print", "--resume"))
                           and not any(flag in args for flag in ("--sdk", "--agent", "--headless"))
                           and (not args or "--type=renderer" in args
                                or not any(flag in args for flag in ("--type=", " -p", " -c"))))
                if not executable or not created:
                    raise ValueError("unknown Claude process identity")
                read_started = time.monotonic()
                cpu = proc.cpu_times()
                read_finished = time.monotonic()
                processes.append(ProcessCPU(proc.pid, created, executable, cpu.user + cpu.system, desktop,
                                            read_started, read_finished))
            except psutil.NoSuchProcess:
                continue
            except psutil.AccessDenied as exc:
                raise ValueError("unreadable resident CPU accounting") from exc
        busy = self._busy()
        return Snapshot(time.monotonic(), busy, processes, started_at, busy_before)

    def _busy(self) -> float:
        cpu = self.psutil.cpu_times()
        # Windows interrupt/dpc are already included in system; Linux guest in user.
        return sum(getattr(cpu, key, 0.0) for key in ("user", "system", "nice", "irq", "softirq", "steal"))


def interval(previous: Snapshot, current: Snapshot) -> tuple[float, dict[tuple[int, float, str], float]]:
    previous_start = previous.at if previous.started_at is None else previous.started_at
    current_start = current.at if current.started_at is None else current.started_at
    before = previous.busy_seconds if previous.busy_before is None else previous.busy_before
    current_before = current.busy_seconds if current.busy_before is None else current.busy_before
    # The host numerator encloses both scans and every resident read. Normalize
    # by the gap excluding scans: an upper bound, never a falsely low load.
    elapsed = current_start - previous.at
    values = (previous_start, previous.at, current_start, current.at, before,
              previous.busy_seconds, current_before, current.busy_seconds)
    if (not all(math.isfinite(v) for v in values) or elapsed <= 0
            or not previous_start <= previous.at < current_start <= current.at
            or not before <= previous.busy_seconds <= current_before <= current.busy_seconds):
        raise ValueError("CPU read windows overlap or accounting is invalid")
    old = {p.identity: p for p in previous.processes}
    rates = {}
    for proc in current.processes:
        prior = old.get(proc.identity)
        if prior is not None:
            if not all(math.isfinite(v) for v in (proc.seconds, prior.seconds)) or proc.seconds < prior.seconds:
                raise ValueError("resident CPU counter went backwards")
            start = previous_start if prior.read_started is None else prior.read_started
            previous_end = previous.at if prior.read_finished is None else prior.read_finished
            current_begin = current_start if proc.read_started is None else proc.read_started
            end = current.at if proc.read_finished is None else proc.read_finished
            if (not all(math.isfinite(v) for v in (start, previous_end, current_begin, end))
                    or not previous_start <= start <= previous_end <= previous.at
                    or not current_start <= current_begin <= end <= current.at):
                raise ValueError("resident CPU read is outside its host window")
            # Use the longest possible resident interval. Its CPU delta is a
            # subset of the host numerator, so this discount cannot hide work.
            rates[proc.identity] = (proc.seconds - prior.seconds) / (end - start)
    return (current.busy_seconds - before) / elapsed, rates


def wait_for_idle(*, counters: Callable[[], Snapshot] | None = None, samples: int = 30,
                  timeout: float = 600, threshold: float = 0.25,
                  sleep: Callable[[float], None] = time.sleep,
                  clock: Callable[[], float] = time.monotonic) -> IdleResult:
    """Freeze N one-second medians, then wait within a single bounded deadline.

    All other CPU remains in the system-wide raw counter, including short-lived
    workers. Missing accounting never yields an idle verdict.
    """
    raw = adjusted = None
    baseline = {}
    try:
        if samples < 1 or timeout < 0:
            raise ValueError("invalid idle sampling limits")
        counters = counters if counters is not None else PsutilCounters()
        deadline = clock() + timeout
        previous = counters()
        residents = {p.identity for p in previous.processes if p.resident}
        history = {key: [] for key in residents}
        for _ in range(samples):
            if clock() + 1 > deadline:
                return IdleResult("reference-only", "baseline sampling timed out", raw, adjusted)
            sleep(1)
            current = counters()
            raw, rates = interval(previous, current)
            for key in residents:
                if key not in rates:
                    raise ValueError("resident identity changed during baseline")
                history[key].append(rates[key])
            previous = current
        baseline = {key: statistics.median(values) for key, values in history.items()}
        while clock() + 1 <= deadline:
            sleep(1)
            current = counters()
            raw, rates = interval(previous, current)
            # Never subtract more than this same resident actually consumed.
            adjusted = max(0.0, raw - sum(min(value, rates.get(key, 0.0)) for key, value in baseline.items()))
            previous = current
            if adjusted <= threshold:
                return IdleResult("idle", "adjusted CPU upper bound below threshold", raw, adjusted,
                                  {str(k): v for k, v in baseline.items()})
        return IdleResult("reference-only", "host contention: idle wait timed out", raw, adjusted,
                          {str(k): v for k, v in baseline.items()})
    except (ImportError, OSError, ValueError, RuntimeError) as exc:
        return IdleResult("reference-only", f"CPU accounting unavailable: {exc}", raw, adjusted)
