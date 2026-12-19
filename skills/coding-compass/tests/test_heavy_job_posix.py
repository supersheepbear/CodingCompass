"""Linux timing policy with fake systemd, sudo, sysfs and CPU measurements."""

import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from agy_task import heavy_job_linux_host as host
from agy_task import heavy_job_posix as posix
from agy_task.host_load import IdleResult


class LinuxHostTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def write(self, relative, value):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value)
        return path

    def cpu(self, cpu, core, mhz):
        self.write(f"sys/devices/system/cpu/cpu{cpu}/cpufreq/cpuinfo_max_freq", str(int(mhz * 1000)))
        self.write(f"sys/devices/system/cpu/cpu{cpu}/topology/core_id", str(core))

    @staticmethod
    def lscpu_13700t():
        rows = ["CPU CORE MAXMHZ"]
        rows += [f"{cpu} {cpu} 4800" for cpu in range(8)]
        rows += [f"{cpu} {cpu - 8} 4900" for cpu in range(8, 12)]
        rows += [f"{cpu} {cpu - 8} 4800" for cpu in range(12, 16)]
        rows += [f"{cpu} {cpu - 8} 3600" for cpu in range(16, 24)]
        return "\n".join(rows) + "\n"

    def test_kernel_hybrid_pmu_list_selects_all_p_cores(self):
        root = self.root / "sys/devices/system/cpu"
        self.write("sys/devices/cpu_core/cpus", "0-15\n")
        with patch.object(os, "sched_getaffinity", return_value=set(range(24)), create=True):
            self.assertEqual(host.p_cores(root), (list(range(16)), "cpu_core-sysfs"))

    def test_frequency_fallback_drops_only_the_lowest_hybrid_tier(self):
        root = self.root / "sys/devices/system/cpu"
        self.write("sys/devices/cpu_atom/cpus", "16-23\n")
        with patch.object(host, "checked", return_value=self.lscpu_13700t()), \
                patch.object(os, "sched_getaffinity", return_value=set(range(24)), create=True):
            self.assertEqual(host.p_cores(root), (list(range(16)), "frequency-groups"))
        with patch.object(host, "checked", return_value=self.lscpu_13700t()), \
                patch.object(os, "sched_getaffinity", return_value={8, 9, 20}, create=True):
            self.assertEqual(host.p_cores(root), ([8, 9], "frequency-groups"))

    def test_sysfs_frequency_fallback_uses_topology_threads(self):
        root = self.root / "sys/devices/system/cpu"
        self.write("sys/devices/cpu_atom/cpus", "16-23\n")
        for cpu in range(24):
            core = cpu if cpu < 8 else cpu - 8
            mhz = 3600 if cpu >= 16 else 4900 if 8 <= cpu < 12 else 4800
            self.cpu(cpu, core, mhz)
        with patch.object(host, "checked", side_effect=OSError("no lscpu")), \
                patch.object(os, "sched_getaffinity", return_value=set(range(24)), create=True):
            self.assertEqual(host.p_cores(root), (list(range(16)), "frequency-groups"))

    def test_non_hybrid_favoured_cores_keep_every_allowed_cpu(self):
        root = self.root / "sys/devices/system/cpu"
        table = ["CPU CORE MAXMHZ"]
        table += [f"{cpu} {cpu} 4900" for cpu in range(8)]
        table += [f"{cpu} {cpu - 8} 4800" for cpu in range(8, 16)]
        with patch.object(host, "checked", return_value="\n".join(table) + "\n"), \
                patch.object(os, "sched_getaffinity", return_value=set(range(16)), create=True):
            self.assertEqual(host.p_cores(root), (list(range(16)), "non-hybrid"))

    def test_cpulist_is_intersected_with_allowed_cpus(self):
        root = self.root / "sys/devices/system/cpu"
        self.write("sys/devices/cpu_core/cpus", "0-7,12-15\n")
        with patch.object(os, "sched_getaffinity", return_value={8, 9, 15, 20}, create=True):
            self.assertEqual(host.p_cores(root), ([15], "cpu_core-sysfs"))
        with patch.object(os, "sched_getaffinity", return_value={20}, create=True):
            with self.assertRaisesRegex(ValueError, "empty"):
                host.p_cores(root)

    def test_garbled_cpulist_falls_back_and_missing_frequencies_refuse(self):
        root = self.root / "sys/devices/system/cpu"
        self.write("sys/devices/cpu_core/cpus", "0-15,nonsense\n")
        self.write("sys/devices/cpu_atom/cpus", "16-23\n")
        with patch.object(host, "checked", return_value=self.lscpu_13700t()), \
                patch.object(os, "sched_getaffinity", return_value=set(range(24)), create=True):
            self.assertEqual(host.p_cores(root), (list(range(16)), "frequency-groups"))
        with patch.object(host, "checked", return_value="CPU CORE MAXMHZ"), \
                patch.object(os, "sched_getaffinity", return_value={0}, create=True):
            with self.assertRaisesRegex(ValueError, "unavailable"):
                host.p_cores(root / "missing")

    def test_governors_restore_each_original_value_after_partial_sudo_failure(self):
        first = self.write("policy0/scaling_governor", "powersave")
        second = self.write("policy1/scaling_governor", "schedutil")
        calls = []
        def sudo(argv, **kwargs):
            self.assertEqual(argv[:3], ["sudo", "-n", "tee"])
            child = Mock(returncode=0)
            def communicate(value, **_kwargs):
                calls.append((argv, value))
                if argv[-1] == str(second) and value == "performance\n":
                    child.returncode = 1
                    return "", "sudo denied"
                Path(argv[-1]).write_text(value)
                return "", ""
            child.communicate.side_effect = communicate
            return child
        governor = host.Governors(self.root)
        with patch.object(subprocess, "Popen", side_effect=sudo), \
                patch.object(host.os, "killpg", side_effect=ProcessLookupError, create=True):
            with self.assertRaisesRegex(OSError, "sudo denied"):
                governor.performance()
            self.assertEqual(governor.restore(), [])
        self.assertEqual(first.read_text().strip(), "powersave")
        self.assertEqual(second.read_text().strip(), "schedutil")
        self.assertEqual(len(calls), 4)

    def test_governor_restore_failure_is_reported_and_other_policies_restored(self):
        self.write("policy0/scaling_governor", "powersave")
        self.write("policy1/scaling_governor", "schedutil")
        governor = host.Governors(self.root)
        governor.previous = {p: p.read_text() for p in governor.paths}
        for path in governor.paths:
            path.write_text("performance")
        def write(path, value):
            if "policy0" in str(path):
                raise OSError("read only")
            path.write_text(value)
        with patch.object(governor, "_set", side_effect=write):
            errors = governor.restore()
        self.assertEqual(len(errors), 1)
        self.assertIn("restore failed", errors[0])
        self.assertEqual(governor.paths[1].read_text(), "schedutil")

    def test_frequency_and_package_temperature_from_fake_sysfs(self):
        self.write("devices/system/cpu/cpu0/cpufreq/scaling_cur_freq", "4800000")
        self.write("class/hwmon/hwmon0/temp1_label", "Package id 0")
        self.write("class/hwmon/hwmon0/temp1_input", "57000")
        self.assertEqual(host.telemetry(self.root), {
            "frequency_khz": {"cpu0": 4800000},
            "package_temperature_c": {"hwmon0/Package id 0": 57.0}})

    def test_background_cpu_is_measured_not_a_fixed_allowance(self):
        self.write("stat", "cpu 100 0 10 500 0 0 0 0\n")
        fields = ["0"] * 22
        fields[11], fields[12], fields[19] = "200", "100", "777"
        self.write("42/stat", "42 (tailscaled) " + " ".join(fields))
        home = self.root / "home"
        config_dir = home / ".config" / "compass"
        config_dir.mkdir(parents=True)
        (config_dir / "local.json").write_text(json.dumps({
            "schema_version": 1,
            "host": {"resident_process_names": ["tailscaled"],
                     "resident_process_prefixes": ["gnome-"]},
        }), encoding="utf-8")
        with patch.object(os, "sysconf", return_value=100, create=True), \
                patch.dict(os.environ, {"HOME": str(home)}, clear=False), \
                patch.object(Path, "resolve", return_value=Path("/usr/bin/tailscaled")):
            snapshot = host.LinuxCounters(self.root)()
        self.assertEqual(snapshot.busy_seconds, 1.1)
        self.assertEqual(snapshot.processes[0].seconds, 3)
        self.assertEqual(snapshot.processes[0].created, 777)
        self.assertTrue(snapshot.processes[0].resident)

    def test_unconfigured_resident_lists_do_not_guess_processes(self):
        self.write("stat", "cpu 100 0 10 500 0 0 0 0\n")
        fields = ["0"] * 22
        fields[11], fields[12], fields[19] = "200", "100", "777"
        self.write("42/stat", "42 (tailscaled) " + " ".join(fields))
        home = self.root / "empty-home"
        home.mkdir()
        with patch.object(os, "sysconf", return_value=100, create=True), \
                patch.dict(os.environ, {"HOME": str(home)}, clear=False):
            snapshot = host.LinuxCounters(self.root)()
        self.assertEqual(snapshot.processes, [])


class LinuxTimingTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.scope = Mock(evidence=[])
        self.scope.close.return_value = []
        self.scope.run.return_value = 0
        self.scope.evidence = [{"unit": "fake.scope", "cgroup": ["0::/fake.scope"],
                                "elapsed_seconds": .1,
                                "start": {"frequency_khz": {"cpu0": 4900000}, "package_temperature_c": {"package": 50}},
                                "end": {"frequency_khz": {"cpu0": 4900000}, "package_temperature_c": {"package": 51}}}]
        self.governor = Mock(previous={Path("policy0"): "powersave"}, restored={"policy0": "powersave"})
        self.governor.restore.return_value = []
        self.request = {"command": ["fake-command"], "output_dir": str(self.root),
                        "cache": "warm", "host_lock_held": True, "nested": False}
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.object(posix, "Governors", return_value=self.governor))
        self.stack.enter_context(patch.object(
            posix, "p_cores", return_value=host.PCoreSelection([0, 1], "frequency-groups")))
        self.stack.enter_context(patch.object(posix, "LinuxCounters"))
        self.idle = self.stack.enter_context(patch.object(posix, "wait_for_idle", return_value=IdleResult("idle", "measured", .1, .05)))
        self.telemetry = self.stack.enter_context(patch.object(posix, "telemetry", return_value={
            "frequency_khz": {"cpu0": 4900000}, "package_temperature_c": {"package": 50}}))
        self.stack.enter_context(patch.object(posix.signal, "signal"))
        self.stack.enter_context(contextlib.redirect_stdout(io.StringIO()))

    def record(self):
        return json.loads(next(self.root.glob("host-idle-*.json")).read_text())

    def run_timing(self):
        return posix.timing_run(self.request, self.root, self.scope)

    def test_all_six_rules_and_untimed_warmup(self):
        self.assertEqual(self.run_timing(), 0)
        data = self.record()
        self.assertEqual(data["status"], "acceptance")
        self.assertEqual(data["p_cores"], [0, 1])
        self.assertEqual(data["p_core_source"], "frequency-groups")
        self.assertEqual(data["cache"], "warm")
        self.assertEqual(data["warmup_exit_code"], 0)
        self.assertEqual(self.scope.run.call_count, 2)
        self.assertEqual(data["governor_restored"], {"policy0": "powersave"})
        self.governor.performance.assert_called_once()
        self.governor.restore.assert_called_once()
        self.assertEqual(self.telemetry.call_count, 1)
        self.idle.assert_called_once()

    def test_cold_sync_then_noninteractive_sudo_without_warmup(self):
        self.request["cache"] = "cold"
        events = []
        with patch.object(posix, "checked", side_effect=lambda argv: events.append(argv)), \
                patch.object(posix, "privileged", side_effect=lambda argv, **kw:
                    events.append((["sudo", "-n", *argv], kw["input"]))):
            self.run_timing()
        self.assertEqual(events, [["sync"], (["sudo", "-n", "tee", "/proc/sys/vm/drop_caches"], "3\n")])
        self.assertEqual(self.scope.run.call_count, 1)
        self.assertTrue(self.record()["caches_dropped"])

    def test_each_missing_rule_records_reference_only_reason(self):
        cases = [("lock", "host lock", lambda: self.request.update(host_lock_held=False)),
                 ("governor", "performance governor", lambda: setattr(self.governor.performance, "side_effect", OSError("sudo -n denied"))),
                 ("idle", "host contention", lambda: setattr(self.idle, "return_value", IdleResult("reference-only", "host contention"))),
                 ("telemetry", "temperature unavailable", lambda: self.scope.evidence[-1].update(end={"frequency_khz": {}, "package_temperature_c": {}})),
                 ("restore", "restore failed", lambda: setattr(self.governor.restore, "return_value", ["governor restore failed"]))]
        for name, reason, setup in cases:
            with self.subTest(name=name):
                self.request["host_lock_held"] = True
                self.governor.performance.side_effect = None
                self.governor.restore.return_value = []
                self.idle.return_value = IdleResult("idle", "measured")
                self.telemetry.return_value = {"frequency_khz": {"cpu0": 1}, "package_temperature_c": {"package": 40}}
                self.scope.evidence[-1]["end"] = self.telemetry.return_value
                for path in self.root.glob("host-idle-*.json"):
                    path.unlink()
                setup()
                self.run_timing()
                self.assertEqual(self.record()["status"], "reference-only")
                self.assertIn(reason, self.record()["reason"])

    def test_p_core_failure_and_cold_sudo_failure_are_explicit(self):
        self.request["cache"] = "cold"
        with patch.object(posix, "p_cores",
                          side_effect=ValueError("P-core set is empty in allowed affinity")), \
                patch.object(posix, "checked", return_value=""), \
                patch.object(posix, "privileged", side_effect=OSError("sudo denied")):
            self.run_timing()
        self.assertIn("P-core pinning unavailable", self.record()["reason"])
        self.assertIn("P-core set is empty", self.record()["reason"])
        self.assertEqual(self.record()["status"], "reference-only")
        self.assertIsNone(self.record()["p_core_source"])
        self.assertIn("cold cache unavailable", self.record()["reason"])

    def test_no_systemd_session_refuses_command_and_records_failure(self):
        self.scope.preflight.side_effect = OSError("no systemd user session")
        with self.assertRaisesRegex(OSError, "systemd user session"):
            self.run_timing()
        self.scope.run.assert_not_called()
        self.assertIn("no systemd user session", self.record()["reason"])
        self.assertEqual(self.record()["status"], "reference-only")

    def test_exception_interrupt_and_holder_sigkill_restore_governor(self):
        for error in (OSError("launch failed"), RuntimeError("exception"), KeyboardInterrupt(), posix.HolderGone("holder SIGKILL")):
            with self.subTest(error=type(error).__name__):
                for path in self.root.glob("host-idle-*.json"):
                    path.unlink()
                self.scope.run.side_effect = error
                with self.assertRaises(type(error)):
                    self.run_timing()
                self.assertEqual(self.record()["status"], "reference-only")
                self.assertIn(type(error).__name__, self.record()["reason"])
        self.assertEqual(self.governor.restore.call_count, 4)
        self.assertEqual(self.scope.close.call_count, 4)

    def test_nonzero_warmup_never_starts_timed_run(self):
        self.scope.run.return_value = 7
        with self.assertRaisesRegex(OSError, "warm-up failed"):
            self.run_timing()
        self.assertEqual(self.scope.run.call_count, 1)


class LinuxContainmentTest(unittest.TestCase):
    def test_preflight_refuses_without_cgroup_v2_or_systemd_session(self):
        scope = posix.Scope(Path("unused"), {})
        with patch.object(Path, "is_file", return_value=False):
            with self.assertRaisesRegex(OSError, "cgroup v2"):
                scope.preflight()
        with patch.object(Path, "is_file", return_value=True), \
                patch.object(posix, "checked", side_effect=OSError("no bus")):
            with self.assertRaisesRegex(OSError, "no systemd user session"):
                scope.preflight()

    def test_holder_pipe_eof_interrupts_supervisor(self):
        with patch.object(os, "read", return_value=b""), patch.object(os, "kill") as kill:
            posix._watch_holder(13)
        kill.assert_called_once_with(os.getpid(), posix.signal.SIGTERM)

    def test_kill_failure_is_not_silently_ignored(self):
        scope = posix.Scope(Path("unused"), {})
        with patch.object(subprocess, "run", side_effect=[
                SimpleNamespace(returncode=1, stderr="denied"),
                SimpleNamespace(returncode=0, stdout="loaded")]):
            with self.assertRaisesRegex(OSError, "cgroup kill failed"):
                scope.kill("fake.scope")

    def test_completed_scope_is_harmless_but_session_loss_is_not(self):
        scope = posix.Scope(Path("unused"), {})
        for state in ("not-found", ""):
            with self.subTest(state=state), patch.object(subprocess, "run", side_effect=[
                    SimpleNamespace(returncode=1, stderr="not running"),
                    SimpleNamespace(returncode=1, stdout=state)]):
                if state:
                    scope.kill("fake.scope")
                else:
                    with self.assertRaises(OSError):
                        scope.kill("fake.scope")

    def test_scope_without_verified_gate_refuses_even_if_launcher_returns_zero(self):
        with tempfile.TemporaryDirectory() as temporary:
            child = Mock()
            child.wait.return_value, child.poll.return_value = 0, 0
            scope = posix.Scope(Path(temporary), {"command": ["never-run"]})
            with patch.object(posix, "_birth", return_value="123"), \
                    patch.object(subprocess, "Popen", return_value=child) as launch, \
                    patch.object(scope, "kill") as kill:
                with self.assertRaisesRegex(OSError, "refused"):
                    scope.run([0, 1])
            argv = launch.call_args.args[0]
            self.assertIn("--scope", argv)
            self.assertIn("--property=KillMode=control-group", argv)
            self.assertEqual(kill.call_count, 2)

    def test_scope_inherits_slice_only_when_systemd_supports_it(self):
        for version, supported in (("systemd 255 (255.4-1ubuntu8)\n", True),
                                   ("systemd 249 (249.11)\n", False),
                                   ("garbage output\n", False)):
            with self.subTest(version=version):
                with tempfile.TemporaryDirectory() as temporary:
                    child = Mock()
                    child.wait.return_value, child.poll.return_value = 0, 0
                    scope = posix.Scope(Path(temporary), {"command": ["never-run"]})
                    with patch.object(Path, "is_file", return_value=True), \
                            patch.object(posix, "checked", return_value=version), \
                            patch.object(posix, "_birth", return_value="123"), \
                            patch.object(subprocess, "Popen", return_value=child) as launch, \
                            patch.object(scope, "kill"):
                        scope.preflight()
                        with self.assertRaisesRegex(OSError, "refused"):
                            scope.run([0, 1])
                argv = launch.call_args.args[0]
                self.assertEqual(argv[argv.index("--scope") + 1] == "--slice-inherit", supported)


if __name__ == "__main__":
    unittest.main()
