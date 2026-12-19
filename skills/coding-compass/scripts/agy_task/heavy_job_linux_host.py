"""Linux timing measurements and reversible host settings (no import side effects)."""

import os
import math
from pathlib import Path
import signal
import subprocess
import time
from typing import NamedTuple

from compass_local import LocalConfigError, load_local_config

from .host_load import ProcessCPU, Snapshot


class PCoreSelection(NamedTuple):
    """Chosen logical CPUs and where the choice came from."""

    cpus: list[int]
    source: str


def checked(command: list[str]) -> str:
    result = subprocess.run(command, capture_output=True, text=True, timeout=15)
    if result.returncode:
        raise OSError(f"{command[0]} failed: {result.stderr.strip()}")
    return result.stdout


def scope_empty(unit: str) -> bool:
    """Confirm kernel population, including descendants in child cgroups."""
    result = subprocess.run(["systemctl", "--user", "show", unit,
                             "--property=LoadState,ControlGroup"],
                            capture_output=True, text=True, timeout=15)
    properties = dict(row.split("=", 1) for row in result.stdout.splitlines() if "=" in row)
    if properties.get("LoadState") == "not-found":
        return True  # systemd unloaded the empty scope
    group = properties.get("ControlGroup", "")
    if result.returncode or not group.startswith("/") or group == "/":
        raise OSError(f"cannot verify scope exit: {unit}: {result.stderr.strip()}")
    events = Path("/sys/fs/cgroup" + group) / "cgroup.events"
    try:
        population = dict(row.split() for row in events.read_text().splitlines()).get("populated")
    except FileNotFoundError:
        return True  # a removed kernel cgroup cannot contain a process
    if population not in ("0", "1"):
        raise ValueError(f"invalid cgroup population: {population}")
    return population == "0"


def privileged(command: list[str], *, input: str | None = None) -> None:
    """The sole sudo boundary: finish all writers before cancellation/cleanup.

    Never kill only sudo: its privileged child could outlive it. Drain the
    inherited pipes, reap sudo, then wait for the entire private process group.
    A stuck command retains the host lease, including after the 15s error bound.
    """
    pending = []
    previous = {}
    child = None
    try:
        for signum in (signal.SIGTERM, signal.SIGINT):
            previous[signum] = signal.signal(signum, lambda sig, _: pending.append(sig))
        child = subprocess.Popen(["sudo", "-n", *command],
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, text=True, start_new_session=True)
        try:
            _stdout, stderr = child.communicate(input, timeout=15)
        except BaseException:
            # No timeout on cleanup: pipes also cover sudo's separate pty group.
            child.communicate()
            raise
        if child.returncode:
            raise OSError(f"privileged {command[0]} failed: {stderr.strip()}")
    finally:
        try:
            if child is not None:
                try:
                    child.wait()  # also required if draining the pipes failed
                finally:
                    while True:
                        try:
                            os.killpg(child.pid, 0)
                        except ProcessLookupError:
                            break
                        except PermissionError:
                            pass  # a root-owned group still exists; keep the lease
                        time.sleep(.05)
        finally:
            for signum, handler in previous.items():
                signal.signal(signum, handler)
            if pending:
                signal.raise_signal(pending[0])


def _cpulist(text: str) -> list[int]:
    """Parse a kernel cpulist such as ``0-7,12-15``."""
    cpus = set()
    for part in text.strip().split(","):
        if not part:
            continue
        if "-" in part:
            low, high = (int(value) for value in part.split("-", 1))
            if high < low:
                raise ValueError(f"invalid cpulist range: {part}")
            cpus.update(range(low, high + 1))
        else:
            cpus.add(int(part))
    if not cpus:
        raise ValueError("empty cpulist")
    return sorted(cpus)


def _kernel_cpulist(path: Path) -> list[int]:
    """An unreadable or garbled kernel cpulist is treated as absent."""
    try:
        return _cpulist(path.read_text())
    except (OSError, ValueError):
        return []


def _frequency_table(root: Path) -> tuple[dict[int, float], dict[int, int]]:
    """Per-CPU maximum frequency and physical core id, from lscpu or sysfs."""
    frequencies, cores = {}, {}
    try:
        for row in checked(["lscpu", "-e=CPU,CORE,MAXMHZ"]).splitlines()[1:]:
            cpu, core, mhz = row.split()
            frequencies[int(cpu)] = float(mhz.replace(",", "."))
            cores[int(cpu)] = int(core)
    except (OSError, ValueError, subprocess.SubprocessError):
        frequencies, cores = {}, {}
        for path in root.glob("cpu[0-9]*/cpufreq/cpuinfo_max_freq"):
            cpu = int(path.parent.parent.name[3:])
            try:
                frequencies[cpu] = float(path.read_text()) / 1000
            except (OSError, ValueError):
                continue
            try:
                cores[cpu] = int((path.parent.parent / "topology" / "core_id").read_text())
            except (OSError, ValueError):
                pass
    if not frequencies or any(not math.isfinite(value) or value <= 0 for value in frequencies.values()):
        raise ValueError("P-core detection unavailable")
    return frequencies, cores


def _lowest_group_is_single_threaded(group: list[int], cores: dict[int, int]) -> bool:
    """E-cores have one thread per core; P-core tiers (even favoured ones) do not."""
    if not all(cpu in cores for cpu in group):
        return False
    return all(sum(1 for core in cores.values() if core == cores[cpu]) == 1 for cpu in group)


def p_cores(root: Path = Path("/sys/devices/system/cpu"), *,
            devices: Path | None = None) -> PCoreSelection:
    """Choose P-cores: kernel hybrid PMU first, then frequency groups.

    The lowest-frequency tier is dropped only when it is genuinely a
    single-threaded hybrid E-core tier. A non-hybrid CPU that merely has
    favoured (higher Turbo) cores keeps every allowed CPU.
    """
    allowed = os.sched_getaffinity(0)
    devices = devices or root.parent.parent
    kernel = _kernel_cpulist(devices / "cpu_core" / "cpus")
    if kernel:
        chosen = sorted(set(kernel) & allowed)
        if not chosen:
            raise ValueError("P-core set is empty in allowed affinity")
        return PCoreSelection(chosen, "cpu_core-sysfs")
    frequencies, cores = _frequency_table(root)
    groups: dict[float, list[int]] = {}
    for cpu, mhz in frequencies.items():
        groups.setdefault(mhz, []).append(cpu)
    atom = (devices / "cpu_atom").is_dir()
    # Two tiers are required to have a lowest tier at all; cpu_atom corroborates
    # hybrid topology. A non-hybrid CPU with favoured Turbo cores is all-SMT.
    hybrid = (len(groups) >= 2 and _lowest_group_is_single_threaded(groups[min(groups)], cores)
              and (atom or len(groups) >= 2))
    if hybrid:
        chosen = sorted((set(frequencies) - set(groups[min(groups)])) & allowed)
        source = "frequency-groups"
    else:
        chosen = sorted(allowed)
        source = "non-hybrid"
    if not chosen:
        raise ValueError("P-core set is empty in allowed affinity")
    return PCoreSelection(chosen, source)


class Governors:
    """Save every policy before any write; verify both performance and restoration."""

    def __init__(self, root: Path = Path("/sys/devices/system/cpu/cpufreq")) -> None:
        self.paths = sorted(root.glob("policy*/scaling_governor"))
        self.previous: dict[Path, str] = {}
        self.restored: dict[str, str] = {}

    def _set(self, path: Path, value: str) -> None:
        privileged(["tee", str(path)], input=value + "\n")
        if path.read_text().strip() != value:
            raise OSError(f"governor write/verification failed: {path}")

    def performance(self) -> None:
        if not self.paths:
            raise OSError("CPU governor policies unavailable")
        self.previous = {path: path.read_text().strip() for path in self.paths}
        for path in self.paths:
            self._set(path, "performance")

    def restore(self) -> list[str]:
        failures = []
        for path, value in self.previous.items():
            self.restored.pop(str(path), None)
            try:
                self._set(path, value)
                actual = path.read_text().strip()
                if actual != value:
                    raise OSError(f"governor restore verification failed: {path}: {actual}")
                self.restored[str(path)] = actual
            except (OSError, subprocess.SubprocessError) as exc:
                failures.append(f"governor restore failed: {exc}")
        return failures


def telemetry(sys: Path = Path("/sys")) -> dict:
    """Record per-CPU kHz and labelled package temperatures, never invent values."""
    frequencies = {}
    temperatures = {}
    for path in sys.glob("devices/system/cpu/cpu[0-9]*/cpufreq/scaling_cur_freq"):
        try:
            frequencies[path.parent.parent.name] = int(path.read_text())
        except (OSError, ValueError):
            continue
    for path in sys.glob("class/hwmon/hwmon*/temp*_label"):
        try:
            label = path.read_text().strip()
            if "package" in label.lower():
                temperatures[f"{path.parent.name}/{label}"] = int(
                    path.with_name(path.name.replace("_label", "_input")).read_text()) / 1000
        except (OSError, ValueError):
            continue
    if not temperatures:
        for path in sys.glob("class/thermal/thermal_zone*/type"):
            try:
                if "pkg" in path.read_text().lower() or "package" in path.read_text().lower():
                    temperatures[path.parent.name] = int((path.parent / "temp").read_text()) / 1000
            except (OSError, ValueError):
                continue
    return {"frequency_khz": frequencies, "package_temperature_c": temperatures}


def _resident_candidates() -> tuple[set[str], set[str]]:
    """Read the local host lists; an absent section means no resident discount."""
    try:
        config = load_local_config()
    except LocalConfigError as exc:
        raise ValueError(str(exc)) from exc
    host = config.get("host")
    if host is None:
        return set(), set()
    if not isinstance(host, dict):
        raise ValueError("local config host must be an object")
    names = host.get("resident_process_names", [])
    prefixes = host.get("resident_process_prefixes", [])
    for key, value in (("resident_process_names", names),
                       ("resident_process_prefixes", prefixes)):
        if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
            raise ValueError(f"local config host.{key} must be a list of non-empty strings")
    return {v.strip().lower() for v in names}, {v.strip().lower() for v in prefixes}


class LinuxCounters:
    """Measure resident CPU rates from procfs using the existing conservative idle rule."""

    def __init__(self, root: Path = Path("/proc")) -> None:
        self.root = root
        self.hz = os.sysconf("SC_CLK_TCK")
        self.resident_names, self.resident_prefixes = _resident_candidates()

    def _busy(self) -> float:
        values = [int(v) for v in (self.root / "stat").read_text().splitlines()[0].split()[1:]]
        return sum(values[index] for index in (0, 1, 2, 5, 6, 7)) / self.hz

    def __call__(self) -> Snapshot:
        start = time.monotonic()
        before = self._busy()
        processes = []
        for path in self.root.glob("[0-9]*/stat"):
            try:
                raw = path.read_text()
                name = raw.split("(", 1)[1].rsplit(")", 1)[0].lower()
                # Names identify resident candidates; CPU discounts are measured,
                # frozen medians, never fixed allowances for these applications.
                if not (name in self.resident_names
                        or any(name.startswith(prefix) for prefix in self.resident_prefixes)):
                    continue
                read_start = time.monotonic()
                fields = path.read_text().rsplit(")", 1)[1].split()
                read_end = time.monotonic()
                # /proc/<root-daemon>/exe requires ptrace privileges on Ubuntu.
                # PID + birth tick + comm still detects reuse/identity changes;
                # stat CPU counters remain readable without sudo or psutil.
                identity = f"procfs:{name}"
                processes.append(ProcessCPU(int(path.parent.name), float(fields[19]), identity,
                                            (int(fields[11]) + int(fields[12])) / self.hz,
                                            True, read_start, read_end))
            except FileNotFoundError:
                continue
        busy = self._busy()
        return Snapshot(time.monotonic(), busy, processes, start, before)
