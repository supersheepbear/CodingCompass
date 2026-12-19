"""Tests for read-only `agy-task.py disk-check` and A7 70% system-disk reminder."""

from __future__ import annotations

from collections import namedtuple
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

COMPASS_DIR = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = COMPASS_DIR / "scripts"
AGY_TASK_PY = SCRIPTS_DIR / "agy-task.py"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from agy_task.commands.disk_check_cmd import format_disk_check, run_disk_check

_DiskUsage = namedtuple("_DiskUsage", ("total", "used", "free"))


def _load_after():
    spec = importlib.util.spec_from_file_location("user_hook_after_disk", COMPASS_DIR / "user_hooks" / "after.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestDiskCheck(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="test_disk_check_"))
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        self._git("init", "-b", "main")
        self._git("config", "user.name", "Test")
        self._git("config", "user.email", "test@example.com")
        (self.repo / "base.txt").write_bytes(b"a" * 1024)
        self._git("add", "base.txt")
        self._git("commit", "-m", "initial")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _git(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(["git", "-C", str(self.repo), *args], check=True, capture_output=True, text=True)

    def _fake_proc(self, proc_root: Path, boot: int, now: float) -> None:
        proc_root.mkdir()
        (proc_root / "stat").write_text(f"btime {boot}\n", encoding="utf-8")

        def add(pid: int, ppid: int, comm: str, state: str, age_d: float, cmd: list[str]):
            d = proc_root / str(pid)
            d.mkdir()
            (d / "comm").write_text(comm + "\n", encoding="utf-8")
            (d / "cmdline").write_bytes(b"\0".join(x.encode() for x in cmd) + b"\0")
            ticks = max(0, int(((now - age_d * 86400.0) - boot) * 100))
            (d / "stat").write_text(f"{pid} ({comm}) {state} {ppid} " + "0 " * 17 + f"{ticks}\n", encoding="utf-8")

        add(1599, 1, "systemd", "S", 30, ["/usr/lib/systemd/systemd", "--user"])
        add(2000, 1599, "bash", "S", 20, ["/bin/bash"])
        add(3001, 1599, "python3", "S", 11, ["python3", "-c", "from multiprocessing.spawn import spawn_main"])
        add(3002, 1599, "python3", "S", 16, ["python3", "-c", "from multiprocessing.resource_tracker import main"])
        add(3003, 1599, "python3", "S", 3, ["python3", "-c", "from multiprocessing.spawn import spawn_main"])
        add(3004, 2000, "python3", "S", 12, ["python3", "-c", "from multiprocessing.spawn import spawn_main"])

    def test_disk_check_five_items_and_read_only(self):
        wt = self.tmp / "wt-1"
        self._git("worktree", "add", "-b", "task/1", str(wt), "main")
        (wt / "b.bin").write_bytes(b"b" * 4096)
        now = 1_800_000_000.0
        temp_root = self.tmp / "temp"
        (temp_root / "compass" / "o-r-1").mkdir(parents=True)
        (temp_root / "compass" / "o-r-1" / "f.bin").write_bytes(b"c" * 2048)
        for name, age in (("fresh", 3600), ("stale", 9 * 86400)):
            d = temp_root / name
            d.mkdir()
            (d / "x.bin").write_bytes(b"x" * 1024)
            os.utime(d, (now - age, now - age))
        log_dir = self.tmp / "logs"
        log_dir.mkdir()
        (log_dir / "big.log").write_bytes(b"L" * 8192)
        (log_dir / "small.log").write_bytes(b"s" * 100)
        proc_root, data_dir = self.tmp / "proc", self.tmp / "data"
        data_dir.mkdir()
        self._fake_proc(proc_root, int(now - 40 * 86400), now)

        def fake_u(p):
            return _DiskUsage(1000, 400, 600) if str(p) == str(data_dir) else _DiskUsage(1000, 750, 250)

        with mock.patch("agy_task.commands.disk_check_cmd.shutil.disk_usage", side_effect=fake_u):
            data = run_disk_check(repo=self.repo, system_path=str(self.tmp), data_path=str(data_dir),
                                  temp_root=temp_root, log_dir=log_dir, min_log_bytes=4096,
                                  proc_root=proc_root, now=now, clk_tck=100.0)
        self.assertEqual([d["over_70"] for d in data["disks"]], [True, False])
        self.assertEqual(data["worktrees"]["count"], 2)
        self.assertGreaterEqual(data["temp_dir"]["compass_bytes"], 2048)
        self.assertEqual(data["temp_dir"]["old_other_count"], 1)
        self.assertEqual(len(data["large_logs"]), 1)
        self.assertEqual([p["pid"] for p in data["orphan_processes"]], [3002, 3001])
        self.assertIn("[>70%]", format_disk_check(data))
        self.assertTrue(wt.exists() and (log_dir / "big.log").exists() and (temp_root / "stale").exists())

        # Redirect temp_dir away from the host /tmp so concurrent runs and large /tmp/compass do not skew timing.
        cli_env = {k: v for k, v in os.environ.items() if k not in ("GIT_DIR", "GIT_WORK_TREE")}
        cli_env.update({
            "CODING_COMPASS_TEST": "1",
            "TMPDIR": str(temp_root),
            "TEMP": str(temp_root),
            "TMP": str(temp_root),
        })
        cli = subprocess.run([sys.executable, str(AGY_TASK_PY), "disk-check", "--repo", str(self.repo), "--json"],
                             check=False, capture_output=True, text=True, encoding="utf-8", env=cli_env, timeout=30)
        self.assertEqual(cli.returncode, 0, cli.stderr)
        self.assertEqual(json.loads(cli.stdout)["worktrees"]["count"], 2)

    def test_disk_check_skips_missing_or_unreadable_and_dedups_nested_worktrees(self):
        nested = self.repo / ".worktrees" / "nested"
        nested.parent.mkdir(parents=True)
        self._git("worktree", "add", "-b", "task/nested", str(nested), "main")
        (nested / "big.bin").write_bytes(b"N" * 16384)
        from agy_task.worktree_inspect import dir_size_bytes
        expected_size = dir_size_bytes(self.repo)

        unreadable_logs, unreadable_tmp = self.tmp / "no_read_logs", self.tmp / "no_read_tmp"
        unreadable_logs.mkdir()
        unreadable_tmp.mkdir()
        try:
            if sys.platform != "win32":
                os.chmod(unreadable_logs, 0o000)
                os.chmod(unreadable_tmp, 0o000)
            data = run_disk_check(
                repo=self.repo, system_path=str(self.tmp), data_path=str(self.tmp / "no_such_disk"),
                temp_root=unreadable_tmp, log_dir=unreadable_logs, proc_root=self.tmp / "no_proc",
            )
        finally:
            if sys.platform != "win32":
                os.chmod(unreadable_logs, 0o700)
                os.chmod(unreadable_tmp, 0o700)

        self.assertEqual(data["worktrees"]["count"], 2)
        self.assertEqual(data["worktrees"]["total_bytes"], expected_size)
        data_disk = [d for d in data["disks"] if d["label"] == "data"][0]
        self.assertTrue(data_disk.get("skipped"))
        txt = format_disk_check(data)
        self.assertIn("skipped", txt)
        if sys.platform != "win32" and os.geteuid() != 0:
            self.assertIn("large_logs_note", data)
            self.assertIn("skipped", data["temp_dir"])

    def test_disk_check_warns_on_worktree_count_and_archive_bytes(self):
        for i in range(30):
            self._git("worktree", "add", "--detach", str(self.tmp / f"wt-warn-{i}"), "main")
        temp_root = self.tmp / "temp-warn"
        (temp_root / "compass").mkdir(parents=True)
        runs = self.tmp / "runs"
        (runs / "_worktree-archive" / self.repo.name / "big").mkdir(parents=True)
        (runs / "_worktree-archive" / self.repo.name / "big" / "x.bin").write_bytes(b"x" * 1024)
        data = run_disk_check(repo=self.repo, system_path=str(self.tmp), temp_root=temp_root,
                              log_dir=self.tmp / "no-logs", proc_root=self.tmp / "no-proc", runs_dir=runs)
        self.assertEqual(data["worktrees"]["count"], 31)
        self.assertIn("WARN: worktrees 31 > 30", format_disk_check(data))
        self._git("worktree", "remove", str(self.tmp / "wt-warn-0"))
        data = run_disk_check(repo=self.repo, system_path=str(self.tmp), temp_root=temp_root,
                              log_dir=self.tmp / "no-logs", proc_root=self.tmp / "no-proc", runs_dir=runs)
        self.assertEqual(data["worktrees"]["count"], 30)
        self.assertNotIn("WARN: worktrees", format_disk_check(data))

        synthetic = {**data, "temp_dir": {**data["temp_dir"], "compass_bytes": 21 * 1024 ** 3},
                     "archive": {"root": str(runs), "bytes": 6 * 1024 ** 3}}
        txt = format_disk_check(synthetic)
        self.assertIn("WARN: temp compass", txt)
        self.assertIn("WARN: worktree archive", txt)

    def test_after_hook_disk_reminder_above_70_pct_only(self):
        after = _load_after()
        state, now = self.tmp / "state", time.time()
        state.mkdir()
        marker = state / "s-disk.reread"
        marker.touch()
        for used, expect in ((76, True), (50, False)):
            os.utime(marker, (now - 50 * 60, now - 50 * 60))
            with mock.patch.object(after.shutil, "disk_usage", return_value=_DiskUsage(100 * 1024**3, used * 1024**3, (100 - used) * 1024**3)):
                ctx = after.reread_reminder("s-disk", state, minutes=45, now=now)
            self.assertEqual("agy-task.py disk-check" in ctx, expect)


if __name__ == "__main__":
    unittest.main()
