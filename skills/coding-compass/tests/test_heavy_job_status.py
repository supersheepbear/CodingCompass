"""Isolated tests for heavy-job status, live waiters, and dead/recycled lock holders."""

import json
import os
import signal
import subprocess
import sys
import time
from unittest.mock import patch

from heavy_job_test_support import HeavyJobCase, SCRIPTS

from agy_task import heavy_job, heavy_job_status
from agy_task.heavy_job import HeavyLease
from agy_task.heavy_job_status import format_status_text, inspect_lease


class HeavyJobStatusTest(HeavyJobCase):
    def test_status_reports_no_holder_seen_live_holder_and_waiters(self):
        status_cmd = [sys.executable, str(SCRIPTS / "agy-task.py"), "heavy-job", "status"]
        no_holder = subprocess.run(status_cmd, env=self.env, capture_output=True, text=True, timeout=10)
        self.assertEqual(no_holder.returncode, 0, no_holder.stderr)
        self.assertIn("未检测到持有者（查询仅供参考，能否拿到锁以排队为准）", no_holder.stdout)
        self.assertNotIn("空闲", no_holder.stdout)
        no_holder_json = subprocess.run([*status_cmd, "--format", "json"], env=self.env,
                                        capture_output=True, text=True, timeout=10)
        self.assertEqual(no_holder_json.returncode, 0, no_holder_json.stderr)
        self.assertEqual(json.loads(no_holder_json.stdout)["state"], "no_holder_seen")
        self.assertIn("排队者: 无", no_holder.stdout)

        ready = self.root / "ready"
        holder_script = (
            "from agy_task.heavy_job import HeavyLease; from pathlib import Path; import time\n"
            f"with HeavyLease('full-suite', command=['pytest', '-q'], cwd={str(self.root)!r}):\n"
            f"    Path({str(ready)!r}).touch(); time.sleep(60)\n"
        )
        holder = subprocess.Popen([sys.executable, "-c", holder_script], env=self.env,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        waiter = None
        try:
            deadline = time.monotonic() + 10
            while not ready.exists() and time.monotonic() < deadline:
                self.assertIsNone(holder.poll())
                time.sleep(0.02)
            self.assertTrue(ready.exists())
            waiter = subprocess.Popen(
                [sys.executable, str(SCRIPTS / "agy-task.py"), "heavy-job", "run",
                 "--purpose", "benchmark", "--wait-minutes", "1", "--", sys.executable, "-c", "pass"],
                env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            waiters_dir = self.path.with_suffix(".waiters")
            deadline = time.monotonic() + 10
            while not list(waiters_dir.glob("*.json")) and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(list(waiters_dir.glob("*.json")))
            busy = subprocess.run(status_cmd, env=self.env, capture_output=True, text=True, timeout=10)
            self.assertEqual(busy.returncode, 0, busy.stderr)
            for expected in ("占用中", f"PID: {holder.pid}", "full-suite", "pytest -q",
                             str(self.root), "开始时间:", "已运行时长:", f"PID={waiter.pid}", "benchmark"):
                self.assertIn(expected, busy.stdout)
        finally:
            for proc in (waiter, holder):
                if proc is not None and proc.poll() is None:
                    proc.kill()
                    proc.communicate(timeout=5)
        after = subprocess.run(status_cmd, env=self.env, capture_output=True, text=True, timeout=10)
        self.assertIn("未检测到持有者（查询仅供参考，能否拿到锁以排队为准）", after.stdout)
        self.assertNotIn("空闲", after.stdout)

    def test_status_detects_dead_and_recycled_process_holding_lock(self):
        if os.name != "nt":
            ready, orphan_pid = self.root / "dead_ready", self.root / "orphan_pid"
            holder_script = (
                "from agy_task.heavy_job import HeavyLease; from pathlib import Path; import subprocess, sys, time\n"
                f"with HeavyLease('golden', command=['slow-suite'], cwd={str(self.root)!r}) as lease:\n"
                "    orphan = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], "
                "pass_fds=[lease.stream.fileno()])\n"
                f"    Path({str(orphan_pid)!r}).write_text(str(orphan.pid))\n"
                f"    Path({str(ready)!r}).touch(); time.sleep(60)\n"
            )
            holder = subprocess.Popen([sys.executable, "-c", holder_script], env=self.env,
                                      stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            orphan = None
            try:
                deadline = time.monotonic() + 10
                while not ready.exists() and time.monotonic() < deadline:
                    self.assertIsNone(holder.poll())
                    time.sleep(0.02)
                self.assertTrue(ready.exists())
                orphan = int(orphan_pid.read_text())
                holder.kill()
                holder.wait(timeout=5)
                stale = subprocess.run([sys.executable, str(SCRIPTS / "agy-task.py"), "heavy-job", "status"],
                                       env=self.env, capture_output=True, text=True, timeout=10)
                self.assertEqual(stale.returncode, 0, stale.stderr)
                # /proc/locks may hide the inherited lock; status must never claim idle.
                self.assertNotIn("空闲", stale.stdout)
                with patch.dict(os.environ, self.env):
                    self.assertIn(inspect_lease(self.path)["state"], {"stale", "no_holder_seen"})
            finally:
                if holder.poll() is None:
                    holder.kill()
                    holder.wait(timeout=5)
                if orphan is not None:
                    try:
                        os.kill(orphan, signal.SIGKILL)
                    except OSError:
                        pass
            deadline = time.monotonic() + 5
            while inspect_lease(self.path)["held"] and time.monotonic() < deadline:
                time.sleep(0.02)

        with HeavyLease("smoke", path=self.path):
            owner_file = self.path.with_suffix(".owner.json")
            meta = json.loads(owner_file.read_text())
            meta["birth"] = "recycled-birth"
            owner_file.write_text(json.dumps(meta))
            info = inspect_lease(self.path)
            self.assertEqual(info["state"], "stale")
            self.assertFalse(info["holder"]["alive"])

    def test_waiter_record_cleared_immediately_upon_acquiring_lock(self):
        a_ready, a_release = self.root / "a_ready", self.root / "a_release"
        b_acquired, b_done = self.root / "b_acquired", self.root / "b_done"
        script_a = (
            "from agy_task.heavy_job import HeavyLease; from pathlib import Path; import time\n"
            f"with HeavyLease('full-suite', command=['pytest'], cwd={str(self.root)!r}):\n"
            f"    Path({str(a_ready)!r}).touch()\n"
            f"    while not Path({str(a_release)!r}).exists(): time.sleep(0.02)\n"
        )
        script_b = (
            "from agy_task.heavy_job import HeavyLease; from pathlib import Path; import time\n"
            f"with HeavyLease('benchmark', command=['bench'], cwd={str(self.root)!r}, timeout=10):\n"
            f"    Path({str(b_acquired)!r}).touch()\n"
            f"    while not Path({str(b_done)!r}).exists(): time.sleep(0.02)\n"
        )
        proc_a = subprocess.Popen([sys.executable, "-c", script_a], env=self.env,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        proc_b = None
        try:
            deadline = time.monotonic() + 10
            while not a_ready.exists() and time.monotonic() < deadline:
                self.assertIsNone(proc_a.poll())
                time.sleep(0.02)
            self.assertTrue(a_ready.exists())
            proc_b = subprocess.Popen([sys.executable, "-c", script_b], env=self.env,
                                      stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            waiters_dir = self.path.with_suffix(".waiters")
            deadline = time.monotonic() + 10
            while not list(waiters_dir.glob("*.json")) and time.monotonic() < deadline:
                self.assertIsNone(proc_b.poll())
                time.sleep(0.02)
            self.assertEqual(len(list(waiters_dir.glob("*.json"))), 1)
            a_release.touch()
            proc_a.wait(timeout=5)
            deadline = time.monotonic() + 10
            while not b_acquired.exists() and time.monotonic() < deadline:
                self.assertIsNone(proc_b.poll())
                time.sleep(0.02)
            self.assertTrue(b_acquired.exists())
            self.assertEqual(list(waiters_dir.glob("*.json")), [])
            status_cmd = [sys.executable, str(SCRIPTS / "agy-task.py"), "heavy-job", "status"]
            while_held = subprocess.run(status_cmd, env=self.env, capture_output=True, text=True, timeout=10)
            self.assertEqual(while_held.returncode, 0, while_held.stderr)
            self.assertIn(f"PID: {proc_b.pid}", while_held.stdout)
            self.assertIn("benchmark", while_held.stdout)
            self.assertIn("排队者: 无", while_held.stdout)
            b_done.touch()
            proc_b.wait(timeout=5)
            after = subprocess.run(status_cmd, env=self.env, capture_output=True, text=True, timeout=10)
            self.assertIn("未检测到持有者（查询仅供参考，能否拿到锁以排队为准）", after.stdout)
            self.assertNotIn("空闲", after.stdout)
            self.assertIn("排队者: 无", after.stdout)
        finally:
            a_release.touch()
            b_done.touch()
            for proc in (proc_b, proc_a):
                if proc is not None and proc.poll() is None:
                    proc.kill()
                    proc.communicate(timeout=5)

    def test_status_is_read_only_and_does_not_block_concurrent_acquire(self):
        with patch.dict(os.environ, self.env):
            with patch.object(heavy_job, "_try_lock", side_effect=AssertionError("status must not lock")):
                self.assertEqual(inspect_lease(self.path)["state"], "no_holder_seen")
            with HeavyLease("smoke", path=self.path):
                with patch.object(heavy_job, "_try_lock", side_effect=AssertionError("status must not lock")):
                    self.assertEqual(inspect_lease(self.path)["state"], "held")
                    with patch.object(heavy_job_status, "_active_flock_pids_on_linux", return_value=None):
                        self.assertEqual(inspect_lease(self.path)["state"], "held")
            with patch.object(heavy_job, "_try_lock", side_effect=AssertionError("status must not lock")):
                with patch.object(heavy_job_status, "_active_flock_pids_on_linux", return_value=None):
                    degraded = inspect_lease(self.path)
                    self.assertEqual((degraded["state"], degraded["held"]), ("unknown", None))
                    text = format_status_text(degraded)
                    self.assertIn("未知（无法确认", text)
                    self.assertNotIn("空闲", text)

        # Even if gate.lock is held during a handover, status returns immediately without locking.
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.touch()
        with self.path.with_suffix(".gate.lock").open("a+b") as gate:
            self.assertTrue(heavy_job._try_lock(gate))
            started = time.monotonic()
            with patch.dict(os.environ, self.env):
                self.assertEqual(inspect_lease(self.path)["state"], "no_holder_seen")
            self.assertLess(time.monotonic() - started, 0.2)

        # Continuous concurrent status queries never cause timeout=0 acquisitions to fail.
        s_ready, s_stop = self.root / "s_ready", self.root / "s_stop"
        status_loop = (
            "from agy_task.heavy_job_status import inspect_lease; from pathlib import Path\n"
            f"Path({str(s_ready)!r}).touch()\n"
            f"while not Path({str(s_stop)!r}).exists():\n"
            "    info = inspect_lease()\n"
            "    assert info['state'] in ('no_holder_seen', 'held', 'held-unknown'), info\n"
        )
        querier = subprocess.Popen([sys.executable, "-c", status_loop], env=self.env,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        try:
            deadline = time.monotonic() + 10
            while not s_ready.exists() and time.monotonic() < deadline:
                self.assertIsNone(querier.poll())
                time.sleep(0.01)
            self.assertTrue(s_ready.exists())
            for _ in range(50):
                with HeavyLease("smoke", path=self.path, timeout=0):
                    pass
                self.assertIsNone(querier.poll())
        finally:
            s_stop.touch()
            _, stderr = querier.communicate(timeout=5)
            self.assertEqual(querier.returncode, 0, stderr.decode(errors="replace"))

    def test_status_reports_occupied_when_child_holds_lock_with_differing_pid(self):
        if os.name != "nt":
            # Child acquires flock directly so /proc/locks PID != .owner.json live PID.
            child_ready = self.root / "child_ready"
            child_script = (
                "import fcntl, time; from pathlib import Path\n"
                f"f = open({str(self.path)!r}, 'a+b')\n"
                "fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
                f"Path({str(child_ready)!r}).touch()\n"
                "time.sleep(60)\n"
            )
            child = subprocess.Popen([sys.executable, "-c", child_script],
                                     stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            try:
                deadline = time.monotonic() + 10
                while not child_ready.exists() and time.monotonic() < deadline:
                    self.assertIsNone(child.poll())
                    time.sleep(0.02)
                self.assertTrue(child_ready.exists())
                owner_data = {
                    "pid": os.getpid(), "birth": heavy_job._birth(os.getpid()),
                    "purpose": "full-suite", "command": "pytest -q", "cwd": str(self.root),
                }
                self.path.with_suffix(".owner.json").write_text(json.dumps(owner_data), encoding="utf-8")
                res = subprocess.run([sys.executable, str(SCRIPTS / "agy-task.py"), "heavy-job", "status"],
                                     env=self.env, capture_output=True, text=True, timeout=10)
                self.assertEqual(res.returncode, 0, res.stderr)
                self.assertIn("占用中", res.stdout)
                self.assertNotIn("空闲", res.stdout)
                self.assertIn(f"PID: {os.getpid()}", res.stdout)
                self.assertIn(f"实际持锁 PID (/proc/locks): {child.pid}", res.stdout)
            finally:
                child.kill()
                child.communicate(timeout=5)

        # Degraded path with corrupt or missing metadata also reports unknown, never idle.
        self.path.write_bytes(b"")
        self.path.with_suffix(".owner.json").write_text("{bad json", encoding="utf-8")
        with patch.dict(os.environ, self.env), \
                patch.object(heavy_job_status, "_active_flock_pids_on_linux", return_value=None):
            corrupt = inspect_lease(self.path)
            self.assertEqual((corrupt["state"], corrupt["held"]), ("unknown", None))
            self.assertIn("未知（无法确认", format_status_text(corrupt))

    def test_status_never_reports_idle_when_parent_exits_and_child_inherits_lock(self):
        if os.name == "nt":
            self.skipTest("POSIX inherited flock after parent exit scenario")
        ready, child_pid_file = self.root / "inherit_ready", self.root / "inherit_child.pid"
        parent_script = (
            "import subprocess, sys, time; from pathlib import Path\n"
            "from agy_task.heavy_job import HeavyLease\n"
            "with HeavyLease('smoke', command=['pytest'], cwd=sys.argv[1]) as lease:\n"
            "    child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], "
            "pass_fds=[lease.stream.fileno()])\n"
            f"    Path({str(child_pid_file)!r}).write_text(str(child.pid))\n"
            f"    Path({str(ready)!r}).touch()\n"
            "    time.sleep(60)\n"
        )
        parent = subprocess.Popen([sys.executable, "-c", parent_script, str(self.root)],
                                  env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        child_pid = None
        try:
            deadline = time.monotonic() + 10
            while not ready.exists() and time.monotonic() < deadline:
                self.assertIsNone(parent.poll())
                time.sleep(0.02)
            self.assertTrue(ready.exists())
            child_pid = int(child_pid_file.read_text())
            parent.kill()
            parent.wait(timeout=5)
            # Reap settles /proc/locks PID filtering; real HeavyLease queueing still blocks.
            with self.assertRaises(TimeoutError):
                with HeavyLease("smoke", path=self.path, timeout=0):
                    pass
            res = subprocess.run([sys.executable, str(SCRIPTS / "agy-task.py"), "heavy-job", "status",
                                  "--format", "json"], env=self.env, capture_output=True, text=True, timeout=10)
            self.assertEqual(res.returncode, 0, res.stderr)
            payload = json.loads(res.stdout)
            self.assertNotEqual(payload["state"], "idle")
            self.assertIn(payload["state"], ("no_holder_seen", "held", "stale", "held-unknown"))
            text = format_status_text(payload)
            self.assertNotIn("空闲", text)
            self.assertNotIn("idle", text.lower())
            if payload["state"] == "no_holder_seen":
                self.assertIn("未检测到持有者（查询仅供参考，能否拿到锁以排队为准）", text)
        finally:
            if parent.poll() is None:
                parent.kill()
                parent.wait(timeout=5)
            if child_pid is not None:
                try:
                    os.kill(child_pid, signal.SIGKILL)
                except OSError:
                    pass
