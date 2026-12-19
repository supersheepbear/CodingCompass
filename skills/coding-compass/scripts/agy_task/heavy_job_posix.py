"""Fail-closed cgroup v2 scopes, a holder watchdog, and Linux timing evidence.

The supervisor inherits the primary lease descriptor, but only the holder owns
the pipe writer. EOF (also after SIGKILL) interrupts the supervisor, which kills
the scope and restores governors before releasing the inherited lease.
"""

import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    __package__ = "agy_task"

from .heavy_job_linux_host import Governors, LinuxCounters, checked, p_cores, privileged, telemetry, scope_empty
from .host_load import wait_for_idle


def _supports_slice_inherit(version: str) -> bool:
    fields = version.split()
    return len(fields) > 1 and fields[0] == "systemd" and fields[1].isdigit() and int(fields[1]) >= 252


class HolderGone(KeyboardInterrupt):
    """The lease holder closed its lifetime pipe or was killed."""


def supervise(command, *, cwd=None, env=None, shell=False, output=None,
              timing=False, cache="warm", output_dir=None, lease=None) -> int:
    if cache not in ("warm", "cold"):
        raise ValueError("cache must be warm or cold")
    with tempfile.TemporaryDirectory(prefix="agy-heavy-") as temporary:
        root = Path(temporary)
        payload = root / "request.json"
        payload.write_text(json.dumps({"command": command, "cwd": str(cwd or Path.cwd()),
                                      "shell": shell, "timing": timing, "cache": cache,
                                      "output_dir": str(output_dir) if output_dir else None,
                                      "host_lock_held": lease is not None,
                                      "nested": bool(lease and lease.nested)}), encoding="utf-8")
        reader, writer = os.pipe()
        child = None
        try:
            descriptors = [reader]
            if lease is not None and lease.stream is not None:
                descriptors.append(lease.stream.fileno())
            child = subprocess.Popen([sys.executable, str(Path(__file__).resolve()),
                                      "supervisor", str(payload), str(reader)],
                                     env=env, pass_fds=descriptors, start_new_session=True,
                                     stdout=output, stderr=subprocess.STDOUT if output else None)
            os.close(reader)
            reader = -1
            code = child.wait()
            failure = root / "failure.json"
            if failure.exists():
                details = json.loads(failure.read_text(encoding="utf-8"))
                if details["type"] in ("KeyboardInterrupt", "HolderGone"):
                    raise KeyboardInterrupt(details["message"])
                raise OSError(details["message"])
            return code
        finally:
            os.close(writer)
            if reader >= 0:
                os.close(reader)
            if child is not None and child.poll() is None:
                # EOF requests cleanup; keep the lock until cleanup has finished.
                child.wait()


def _watch_holder(fd: int) -> None:
    while os.read(fd, 1):
        pass
    os.kill(os.getpid(), signal.SIGTERM)


def _birth(pid: int) -> str:
    return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19]


def scope_exec(payload: Path) -> int:
    """Gate user code on verified placement and a live supervisor, then exec."""
    request = json.loads(payload.read_text(encoding="utf-8"))
    if Path(request["cancelled"]).exists():
        raise OSError("holder cleanup already started")
    if _birth(request["supervisor_pid"]) != request["supervisor_birth"]:
        raise OSError("containment supervisor no longer exists")
    cgroup = Path("/proc/self/cgroup").read_text().splitlines()
    expected = request["unit"]
    if not any(row.startswith("0::/") and row.rsplit("/", 1)[-1] == expected for row in cgroup):
        raise OSError("child is not in the requested cgroup v2 scope")
    if request.get("cpus"):
        os.sched_setaffinity(0, request["cpus"])
        if os.sched_getaffinity(0) != set(request["cpus"]):
            raise OSError("P-core affinity verification failed")
    Path(request["ready"]).write_text(json.dumps({"cgroup": cgroup}), encoding="utf-8")
    os.chdir(request["cwd"])
    command = request["command"]
    if request["shell"]:
        command = ["/bin/sh", "-c", command] if isinstance(command, str) else ["/bin/sh", "-c", *command]
    elif isinstance(command, str):
        command = [command]  # same semantics as Popen(shell=False)
    measurements = {"start": telemetry()}
    started = time.monotonic()
    code = subprocess.call(command)
    measurements.update(elapsed_seconds=time.monotonic() - started,
                        end=telemetry(), exit_code=code)
    Path(request["ready"] + ".result").write_text(json.dumps(measurements), encoding="utf-8")
    return code if code >= 0 else 128 - code


class Scope:
    def __init__(self, root: Path, request: dict) -> None:
        self.root, self.request = root, request
        self.units: list[str] = []
        self.evidence: list[dict] = []
        self.slice_inherit = False

    def preflight(self) -> None:
        if not Path("/sys/fs/cgroup/cgroup.controllers").is_file():
            raise OSError("containment unavailable: cgroup v2 required")
        try:
            checked(["systemctl", "--user", "show-environment"])
            self.slice_inherit = _supports_slice_inherit(checked(["systemd-run", "--version"]))
        except (OSError, subprocess.SubprocessError) as exc:
            raise OSError(f"containment unavailable: no systemd user session/tools: {exc}") from exc

    def run(self, cpus: list[int], output=None) -> int:
        unit = f"agy-heavy-{uuid.uuid4().hex}.scope"
        self.units.append(unit)  # register cleanup before starting the scope
        ready = self.root / f"{unit}.ready"
        cancelled = self.root / f"{unit}.cancelled"
        payload = self.root / f"{unit}.json"
        payload.write_text(json.dumps({**self.request, "cpus": cpus, "unit": unit,
                                      "ready": str(ready), "cancelled": str(cancelled),
                                      "supervisor_pid": os.getpid(),
                                      "supervisor_birth": _birth(os.getpid())}), encoding="utf-8")
        argv = ["systemd-run", "--user", "--scope", "--quiet", f"--unit={unit}",
                "--property=KillMode=control-group", sys.executable,
                str(Path(__file__).resolve()), "exec", str(payload)]
        if self.slice_inherit:
            argv.insert(3, "--slice-inherit")
        child = None
        terminated = []
        # Do not raise from Popen before its returned handle has been stored.
        # The watchdog uses SIGTERM; deliver it once launch ownership is known.
        previous = signal.signal(signal.SIGTERM, lambda *_: terminated.append(True))
        try:
            child = subprocess.Popen(argv, stdout=output, stderr=subprocess.STDOUT if output else None)
            signal.signal(signal.SIGTERM, previous)
            if terminated:
                raise HolderGone("holder exited during scope launch")
            code = child.wait()
        finally:
            # Repeated termination must not interrupt cancellation or reaping.
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            try:
                try:
                    cancelled.touch()
                finally:
                    self._finish_launch(unit, child)
            finally:
                signal.signal(signal.SIGTERM, previous)
        completed = Path(str(ready) + ".result")
        if not ready.exists() or not completed.exists():
            raise OSError("containment/affinity launch failed; user command was refused")
        self.evidence.append({"unit": unit, **json.loads(ready.read_text(encoding="utf-8")),
                              **json.loads(completed.read_text(encoding="utf-8"))})
        if code < 0:
            raise OSError(f"contained command killed by signal {-code}")
        return code

    def _finish_launch(self, unit: str, child) -> None:
        try:
            self.kill(unit)
            # systemd may still be registering the scope. Keep cancelling until
            # its launcher exits, then kill once more before outer cleanup.
            deadline = time.monotonic() + 30
            while child is not None and child.poll() is None and time.monotonic() < deadline:
                self.kill(unit)
                time.sleep(.05)
        finally:
            try:
                if child is not None:
                    timed_out = child.poll() is None
                    if timed_out:
                        child.kill()
                    child.wait()
                    if timed_out:
                        raise OSError("scope launcher cleanup timed out; cancelled gate remains closed")
            finally:
                self.kill(unit)

    def kill(self, unit: str) -> None:
        # kill affects all descendants, including double-forked processes.
        result = subprocess.run(["systemctl", "--user", "kill", "--signal=SIGKILL",
                                 "--kill-whom=all", unit], capture_output=True, text=True, timeout=15)
        if result.returncode:
            # A completed scope is automatically unloaded. Only that specific
            # state is harmless; permission/connection failures remain failures.
            state = subprocess.run(["systemctl", "--user", "show", unit,
                                    "--property=LoadState", "--value"],
                                   capture_output=True, text=True, timeout=15)
            if state.stdout.strip() != "not-found":
                raise OSError(f"cgroup kill failed: {result.stderr.strip()}")

    def close(self) -> list[str]:
        failures = []
        for unit in self.units:
            # Sending SIGKILL is not proof of exit. Never hand off the lease
            # while a descendant survives or the manager cannot confirm exit.
            while True:
                try:
                    self.kill(unit)
                    if scope_empty(unit):
                        break
                except (OSError, ValueError, subprocess.SubprocessError) as exc:
                    failure = f"containment cleanup pending; retaining host lock: {exc}"
                    if failure not in failures:
                        failures.append(failure)
                        try:
                            print(failure, file=sys.stderr, flush=True)
                        except OSError:
                            pass  # a closed output pipe must not release the lock
                time.sleep(.05)
        return failures


def timing_run(request: dict, root: Path, scope: Scope) -> int:
    if request["nested"]:
        raise OSError("nested Linux timing refused: governor ownership belongs to outer timing")
    directory = Path(request["output_dir"] or Path(tempfile.gettempdir()) /
                     os.environ.get("AGY_TASK_RUN_ID", uuid.uuid4().hex))
    directory.mkdir(parents=True, exist_ok=True)
    invocation = uuid.uuid4().hex
    report = directory / f"host-idle-{invocation}.json"
    output_path = directory / f"heavy-job-{invocation}.log"
    data = {"platform": "linux", "status": "reference-only", "reasons": [],
            "cache": request["cache"], "host_lock_held": request["host_lock_held"],
            "containment": scope.evidence, "p_cores": [], "p_core_source": None,
            "elapsed_seconds": None}
    governor = Governors()

    def save() -> None:
        data["reason"] = "; ".join(data["reasons"]) or "all Linux timing rules satisfied"
        temporary = report.with_suffix(".tmp")
        temporary.write_text(json.dumps(data, indent=2), encoding="utf-8")
        os.replace(temporary, report)

    save()  # evidence also exists when setup refuses to launch
    print(f"Host idle record: {report}\nHeavy-job output: {output_path}", flush=True)
    try:
        scope.preflight()
        if not request["host_lock_held"]:
            data["reasons"].append("host lock not held")
        try:
            selection = p_cores()
            data["p_cores"], data["p_core_source"] = selection
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            data["reasons"].append(f"P-core pinning unavailable: {exc}")
        try:
            governor.performance()
        except (OSError, subprocess.SubprocessError) as exc:
            data["reasons"].append(f"performance governor unavailable: {exc}")
        data["governor_before"] = {str(p): v for p, v in governor.previous.items()}
        with output_path.open("wb") as output:
            if request["cache"] == "warm":
                data["warmup_exit_code"] = scope.run(data["p_cores"], output)
                if data["warmup_exit_code"]:
                    raise OSError(f"warm-up failed: exit {data['warmup_exit_code']}")
            idle = wait_for_idle(counters=LinuxCounters())
            data["idle"] = idle.to_dict()
            if idle.status != "idle":
                data["reasons"].append(idle.reason)
            if request["cache"] == "cold":
                try:
                    checked(["sync"])
                    privileged(["tee", "/proc/sys/vm/drop_caches"], input="3\n")
                    data["caches_dropped"] = True
                except (OSError, subprocess.SubprocessError) as exc:
                    data["reasons"].append(f"cold cache unavailable: {exc}")
            data["start"] = telemetry()
            save()
            code = scope.run(data["p_cores"], output)
            data["elapsed_seconds"] = scope.evidence[-1]["elapsed_seconds"]
            data["exit_code"] = code
            if code:
                data["reasons"].append(f"command failed: exit {code}")
            data["start"] = scope.evidence[-1]["start"]
            data["end"] = scope.evidence[-1]["end"]
            for point in ("start", "end"):
                if not all(data[point].values()):
                    data["reasons"].append(f"{point} frequency/package temperature unavailable")
            return code
    except BaseException as exc:
        data["reasons"].append(f"command interrupted or containment/launch failed: {type(exc).__name__}: {exc}")
        raise
    finally:
        # Ignore further termination only during bounded cleanup. EOF has already
        # interrupted the work, and inherited lock stays open until process exit.
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        data["reasons"].extend(scope.close())
        data["reasons"].extend(governor.restore())
        data["governor_restored"] = governor.restored
        if "end" not in data:
            data["end"] = telemetry()
        data["status"] = "reference-only" if data["reasons"] else "acceptance"
        save()
        print(f"Host idle: {json.dumps(data)}", flush=True)


def main() -> int:
    mode, path, *extra = sys.argv[1:]
    if mode == "exec":
        return scope_exec(Path(path))
    request = json.loads(Path(path).read_text(encoding="utf-8"))
    if request["nested"]:
        if request["timing"]:
            raise OSError("nested Linux timing refused: governor ownership belongs to outer timing")
        # Sessions and process groups do not change cgroup membership. Keep
        # every nested descendant in the outer scope; never ask systemd to move it.
        return subprocess.call(request["command"], cwd=request["cwd"], shell=request["shell"])
    def interrupted(_signal, _frame):
        raise HolderGone("holder exited or was interrupted")
    signal.signal(signal.SIGTERM, interrupted)
    threading.Thread(target=_watch_holder, args=(int(extra[0]),), daemon=True).start()
    scope = Scope(Path(path).parent, request)
    if request["timing"]:
        return timing_run(request, Path(path).parent, scope)
    try:
        scope.preflight()
        return scope.run([])
    finally:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        failures = scope.close()
        if failures:
            raise OSError("; ".join(failures))


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, subprocess.SubprocessError, KeyboardInterrupt) as error:
        if sys.argv[1] == "supervisor":
            (Path(sys.argv[2]).parent / "failure.json").write_text(
                json.dumps({"type": type(error).__name__, "message": str(error)}), encoding="utf-8")
        print(f"Refusal: {type(error).__name__}: {error}", file=sys.stderr, flush=True)
        raise SystemExit(130 if isinstance(error, KeyboardInterrupt) else 1)
