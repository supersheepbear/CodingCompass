"""Fast synthetic CPU checks and isolated real OS-lease lifecycle checks."""

import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from heavy_job_test_support import HeavyJobCase, SCRIPTS

from agy_task.heavy_job import HeavyLease, LEASE_ENV, run_heavy
from agy_task.host_load import IdleResult, ProcessCPU, PsutilCounters, Snapshot, wait_for_idle


class IdleTest(unittest.TestCase):
    def sample(self, final_resident=4.0, final_busy=4.0, created=1.0, worker=False):
        snapshots = [
            Snapshot(0, 0, [ProcessCPU(7, 1, "desktop", 0, True)]),
            Snapshot(1, 1, [ProcessCPU(7, 1, "desktop", 1, True)]),
            Snapshot(2, 2, [ProcessCPU(7, 1, "desktop", 2, True)]),
            Snapshot(3, 3, [ProcessCPU(7, 1, "desktop", 3, True)]),
            Snapshot(4, final_busy, [ProcessCPU(7, created, "desktop", final_resident, True)]
                     + ([ProcessCPU(8, 4, "worker", 1)] if worker else [])),
        ]
        ticks = [0]
        def sleep(seconds):
            ticks[0] += seconds
        return wait_for_idle(counters=iter(snapshots).__next__, samples=3, timeout=4,
                             sleep=sleep, clock=lambda: ticks[0])

    def test_resident_steady_measured_baseline_is_subtracted(self):
        result = self.sample()
        self.assertEqual((result.status, result.raw_cores, result.adjusted_cores), ("idle", 1, 0))

    def test_resident_spike_above_baseline_is_counted(self):
        result = self.sample(final_resident=5, final_busy=5)
        self.assertEqual((result.status, result.adjusted_cores), ("reference-only", 1))

    def test_pid_reuse_does_not_inherit_resident_discount(self):
        result = self.sample(final_resident=1, created=2)
        self.assertEqual((result.status, result.adjusted_cores), ("reference-only", 1))

    def test_new_worker_is_counted_fully(self):
        result = self.sample(final_busy=5, worker=True)
        self.assertEqual((result.status, result.adjusted_cores), ("reference-only", 1))

    def test_missing_psutil_is_reference_only(self):
        with patch.dict(sys.modules, {"psutil": None}):
            result = wait_for_idle()
        self.assertEqual(result.status, "reference-only")
        self.assertIsNone(result.raw_cores)

    def test_offset_cpu_read_windows_cannot_cancel_current_worker_load(self):
        snapshots = [Snapshot(0, 0, [ProcessCPU(7, 1, "desktop", 0, True)]),
                     Snapshot(1, 1, [ProcessCPU(7, 1, "desktop", 1, True)]),
                     Snapshot(3, 3, [ProcessCPU(7, 1, "desktop", 1.4, True)]),
                     Snapshot(4, 3.6, [ProcessCPU(7, 1, "desktop", 3, True)])]
        # The t=2 process read precedes the host read at t=3. A resident
        # burst of 1.5 CPU seconds in between is already in host busy=3.
        # At t=3..4, resident=0.1 and worker=0.5. Old subtraction reports idle.
        snapshots[2].started_at = 2
        snapshots[2].busy_before = 1.4
        ticks = [0]
        source = iter(snapshots)
        def counters():
            snapshot = next(source)
            ticks[0] = snapshot.at
            return snapshot
        def sleep(seconds):
            ticks[0] += seconds
        result = wait_for_idle(counters=counters, samples=2, timeout=4,
                               sleep=sleep, clock=lambda: ticks[0])
        self.assertEqual(result.status, "reference-only")
        self.assertTrue(result.adjusted_cores is None or result.adjusted_cores >= 0.5)

    def test_unreadable_accounting_is_reference_only(self):
        def counters():
            raise ValueError("unreadable")
        result = wait_for_idle(counters=counters)
        self.assertEqual(result.status, "reference-only")
        self.assertIn("unreadable", result.reason)

    def test_only_desktop_ui_and_renderers_are_residents(self):
        desktop = "C:/Program Files/WindowsApps/Claude_1/app/claude.exe"
        def process(pid, exe, args, parents=()):
            return SimpleNamespace(pid=pid, name=lambda: "claude.exe", exe=lambda: exe,
                                   cmdline=lambda: [exe, *args], create_time=lambda: 100 + pid,
                                   cpu_times=lambda: SimpleNamespace(user=1, system=2),
                                   parents=lambda: [SimpleNamespace(name=lambda: name) for name in parents])
        procs = [process(1, desktop, []), process(2, desktop, ["--type=renderer"]),
                 process(3, desktop, ["--type=utility"]),
                 process(4, desktop, ["--type=renderer"], ["python.exe"]),
                 process(5, "C:/Claude-Data/claude-code/claude.exe", ["-p", "task"])]
        fake = SimpleNamespace(process_iter=lambda: iter(procs),
                               cpu_times=Mock(return_value=SimpleNamespace(user=5, system=10)),
                               NoSuchProcess=ProcessLookupError, AccessDenied=PermissionError)
        with patch.dict(sys.modules, {"psutil": fake}):
            snapshot = PsutilCounters()()
        self.assertEqual([p.pid for p in snapshot.processes if p.resident], [1, 2])
        self.assertEqual(snapshot.processes[0].identity, (1, 101, desktop))
        self.assertEqual(fake.cpu_times.call_count, 2)
        self.assertEqual(snapshot.busy_before, snapshot.busy_seconds)
        for proc in snapshot.processes:
            self.assertLessEqual(snapshot.started_at, proc.read_started)
            self.assertLessEqual(proc.read_started, proc.read_finished)
            self.assertLessEqual(proc.read_finished, snapshot.at)


class LeaseTest(HeavyJobCase):

    def test_concurrent_contender_prints_owner_times_out_and_does_not_launch(self):
        marker = self.root / "launched"
        with HeavyLease("golden", path=self.path):
            result = subprocess.run(self.cli + ["--queue-timeout", "0.05", "--", sys.executable,
                                    "-c", f"from pathlib import Path; Path({str(marker)!r}).touch()"],
                                    env=self.env, capture_output=True, text=True, timeout=10)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('"purpose": "golden"', result.stdout)
        self.assertIn("queue timeout", result.stderr)
        self.assertFalse(marker.exists())

    def test_nested_lease_returns_command_exit_without_deadlock(self):
        script = "import sys; sys.modules['psutil']=None; from agy_task.cli import main; main(sys.argv[1:])"
        nested = [sys.executable, "-c", script, *self.cli[2:], "--queue-timeout", "0", "--",
                  sys.executable, "-c", "raise SystemExit(7)"]
        result = subprocess.run(self.cli + ["--", *nested], env=self.env,
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 7, result.stderr)
        self.assertEqual(result.stdout.count("Heavy-job acquired:"), 1)

    def test_unrelated_process_cannot_reuse_public_holder_lease_id(self):
        ready, launched = self.root / "ready", self.root / "launched"
        script = ("from agy_task.heavy_job import HeavyLease; from pathlib import Path; import time\n"
                  f"with HeavyLease('golden') as lease: Path({str(ready)!r}).write_text(lease.child_env()[{LEASE_ENV!r}]); time.sleep(60)")
        holder = subprocess.Popen([sys.executable, "-c", script], env=self.env,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        try:
            deadline = time.monotonic() + 10
            while not ready.exists() and time.monotonic() < deadline:
                self.assertIsNone(holder.poll())
                time.sleep(0.02)
            self.assertTrue(ready.exists())
            public = json.loads(self.path.with_suffix(".owner.json").read_text())["lease"]
            for credential in (public, ready.read_text()):
                with self.subTest(copied="public id" if credential == public else "sibling credential"):
                    result = subprocess.run(self.cli + ["--queue-timeout", "0", "--", sys.executable, "-c",
                                            f"from pathlib import Path; Path({str(launched)!r}).touch()"],
                                            env={**self.env, LEASE_ENV: credential}, capture_output=True, text=True, timeout=10)
                    self.assertNotEqual(result.returncode, 0, result.stdout)
                    self.assertIn("queue timeout", result.stderr)
                    self.assertFalse(launched.exists())
        finally:
            holder.kill()
            holder.communicate(timeout=5)


    def test_exception_and_interrupt_release_lease(self):
        for error in (RuntimeError("failure"), KeyboardInterrupt()):
            with self.subTest(error=type(error).__name__):
                with self.assertRaises(type(error)):
                    with HeavyLease("smoke", path=self.path):
                        raise error
                with HeavyLease("smoke", path=self.path, timeout=0):
                    pass

    def test_launch_exception_releases_lock(self):
        with patch.dict(os.environ, self.env, clear=True):
            with self.assertRaises(OSError):
                run_heavy([str(self.root / "missing.exe")], purpose="smoke")
        with HeavyLease("smoke", path=self.path, timeout=0):
            pass

    def test_stale_inherited_token_does_not_bypass_a_free_lock(self):
        with HeavyLease("smoke", path=self.path) as old:
            token = old.token
        with patch.dict(os.environ, {LEASE_ENV: token}):
            with HeavyLease("smoke", path=self.path, timeout=0) as fresh:
                self.assertFalse(fresh.nested)
                self.assertNotEqual(fresh.token, token)

    def test_old_credential_cannot_enter_during_holder_handover(self):
        ready, release, active = (self.root / name for name in ("ready", "release", "active"))
        with HeavyLease("smoke", path=self.path) as old:
            old_env = old.child_env()
        # Pause B after acquiring the OS lock, before publishing its identity.
        script = '''import os, time
from pathlib import Path
from agy_task import heavy_job as h
birth = h._birth
def paused(pid):
    Path(os.environ['READY']).touch()
    deadline = time.monotonic() + 10
    while not Path(os.environ['RELEASE']).exists():
        if time.monotonic() > deadline: raise RuntimeError('release was not signalled')
        time.sleep(.01)
    return birth(pid)
h._birth = paused
with h.HeavyLease('golden'):
    Path(os.environ['ACTIVE']).touch()
    time.sleep(60)
'''
        holder = subprocess.Popen([sys.executable, "-B", "-c", script], stdout=subprocess.DEVNULL,
                                  stderr=subprocess.PIPE, env={**self.env, "READY": str(ready),
                                  "RELEASE": str(release), "ACTIVE": str(active)})
        def wait_for(marker):
            deadline = time.monotonic() + 10
            while not marker.exists() and time.monotonic() < deadline:
                if holder.poll() is not None:
                    self.fail(holder.stderr.read().decode())
                time.sleep(.01)
            self.assertTrue(marker.exists(), f"missing {marker.name}")
        try:
            wait_for(ready)
            stale_entered = False
            with patch.dict(os.environ, {LEASE_ENV: old_env[LEASE_ENV]}):
                try:
                    with HeavyLease("benchmark", path=self.path, timeout=.05):
                        stale_entered = True
                        release.touch()
                        wait_for(active)
                except TimeoutError:
                    pass
            release.touch()
            wait_for(active)
            self.assertIsNone(holder.poll())
            self.assertFalse(stale_entered, "old credential overlapped the new holder's task")
            with patch.dict(os.environ, {LEASE_ENV: old_env[LEASE_ENV]}):
                with self.assertRaises(TimeoutError):
                    with HeavyLease("benchmark", path=self.path, timeout=0):
                        self.fail("old credential survived holder publication")
        finally:
            release.touch()
            holder.kill()
            holder.communicate(timeout=5)

    @unittest.skipUnless(os.name == "nt", "Windows timing schema; Linux timing uses fake-only POSIX tests")
    def test_timing_verdict_is_printed_and_written_before_child(self):
        verdict = IdleResult("reference-only", "synthetic contention", 2.5, 1.5)
        stdout = io.StringIO()
        with patch.dict(os.environ, self.env, clear=True), contextlib.redirect_stdout(stdout):
            with patch("agy_task.host_load.wait_for_idle", return_value=verdict):
                script = ("from pathlib import Path; "
                          f"assert list(Path({str(self.root)!r}).glob('host-idle-*.json')); "
                          "print('timing output'); raise SystemExit(3)")
                code = run_heavy([sys.executable, "-c", script], purpose="timing", output_dir=self.root)
        self.assertEqual(code, 3)
        record = next(self.root.glob("host-idle-*.json"))
        self.assertEqual(json.loads(record.read_text()), verdict.to_dict())
        self.assertIn("timing output", next(self.root.glob("heavy-job-*.log")).read_text())
        self.assertIn('"adjusted_cores": 1.5', stdout.getvalue())

    def test_default_wait_limit_is_60_minutes_and_logs_every_minute(self):
        self.assertEqual(HeavyLease("smoke", path=self.path).timeout, 3600)
        clock = [0.0]
        def fake_sleep(seconds):
            clock[0] += max(seconds, 30.0) if seconds >= 1.0 else seconds
        stdout = io.StringIO()
        with HeavyLease("golden", path=self.path, command=["pytest", "-q"], cwd=self.root):
            with patch("agy_task.heavy_job.time.monotonic", side_effect=lambda: clock[0]), \
                    patch("agy_task.heavy_job.time.sleep", side_effect=fake_sleep), \
                    contextlib.redirect_stdout(stdout):
                with self.assertRaises(TimeoutError) as ctx:
                    with HeavyLease("benchmark", path=self.path, timeout=130):
                        pass
        lines = [line for line in stdout.getvalue().splitlines() if line.startswith("正在等：持有者 ")]
        self.assertEqual(len(lines), 3, lines)
        self.assertTrue(all("golden" in line and "pytest -q" in line and "已运行 " in line for line in lines))
        self.assertIn("130s", str(ctx.exception))
        self.assertEqual(list(self.path.with_suffix(".waiters").glob("*.json")), [])


if __name__ == "__main__":
    unittest.main()
