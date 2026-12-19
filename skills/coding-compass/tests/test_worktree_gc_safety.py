"""Safety, archiving, TOCTOU, active-run, and cleanup tests for retro 3.7 review rulings."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

TESTS_DIR = Path(__file__).resolve().parent
COMPASS_DIR = TESTS_DIR.parent
HOOKS_DIR = COMPASS_DIR / "user_hooks"
SCRIPTS_DIR = COMPASS_DIR / "scripts"
AGY_TASK_PY = SCRIPTS_DIR / "agy-task.py"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))


def _load_install():
    spec = importlib.util.spec_from_file_location("user_hook_install_r37", HOOKS_DIR / "install.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestWorktreeGCSafetyRulings(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="test_wt_gc_safe_"))
        self.repo = self.tmp / "myrepo"
        self.repo.mkdir()
        self.runs = self.tmp / "runs"
        self.runs.mkdir()
        self._git("init", "-b", "main")
        self._git("config", "user.name", "Test User")
        self._git("config", "user.email", "test@example.com")
        gitignore = (
            ".venv/\ntarget/\n__pycache__/\n.pytest_cache/\n"
            ".ruff_cache/\nnode_modules/\n.mypy_cache/\n"
            ".scratch/\n*.localenv\nrv-*.md\n"
        )
        (self.repo / ".gitignore").write_text(gitignore, encoding="utf-8")
        (self.repo / "src").mkdir()
        (self.repo / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
        self._git("add", ".gitignore", "src/app.py")
        self._git("commit", "-m", "initial")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _git(self, *args: str, cwd: Path | None = None) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["git", "-C", str(cwd or self.repo), *args],
            check=True, capture_output=True, text=True, encoding="utf-8", errors="replace",
        )

    def _run_gc(self, *args: str) -> subprocess.CompletedProcess:
        env = {**os.environ, "CODING_COMPASS_TEST": "1", "AGY_TASK_RUNS_DIR": str(self.runs)}
        return subprocess.run(
            [sys.executable, str(AGY_TASK_PY), "worktree", "gc", *args],
            check=False, capture_output=True, text=True, encoding="utf-8", errors="replace",
            env=env, timeout=30,
        )

    def _add_merged_wt(self, name: str, branch: str | None = None) -> Path:
        wt = self.tmp / name
        wt.parent.mkdir(parents=True, exist_ok=True)
        if branch is None:
            self._git("worktree", "add", "--detach", str(wt), "main")
        else:
            self._git("worktree", "add", "-b", branch, str(wt), "main")
            (wt / f"{name}.txt").write_text(name, encoding="utf-8")
            self._git("add", ".", cwd=wt)
            self._git("commit", "-m", f"commit {name}", cwd=wt)
            self._git("merge", "--no-ff", branch, "-m", f"merge {branch}")
        return wt

    def _make_run(
        self, run_id: str, cwd: Path, status: str, *, turn: int = 1,
        has_result: bool = False, receipt_read_turn: int | None = None,
        dismissed_turn: int | None = None,
    ) -> Path:
        folder = self.runs / run_id
        folder.mkdir(parents=True, exist_ok=True)
        data: dict = {
            "run_id": run_id, "cwd": str(cwd), "latest_status": status, "turn_count": turn,
        }
        if dismissed_turn is not None:
            data["dismissed"] = {"at": "2026-11-29T12:00:00+00:00", "why": "ok", "turn": dismissed_turn}
        (folder / "run.json").write_text(json.dumps(data), encoding="utf-8")
        if has_result:
            tdir = folder / "turns" / f"{turn:03d}"
            tdir.mkdir(parents=True, exist_ok=True)
            (tdir / "result.json").write_text(
                json.dumps({"status": status, "exit_code": 0, "response": "ok", "receipt": "ok"}),
                encoding="utf-8",
            )
        if receipt_read_turn is not None:
            (folder / "receipt_read.json").write_text(
                json.dumps({"turn": receipt_read_turn, "at": "2026-11-29T12:05:00+00:00", "mode": "receipt"}),
                encoding="utf-8",
            )
        return folder

    def test_ruling1_apply_never_runs_git_worktree_prune(self):
        from agy_task import worktree_gc

        removable = self._add_merged_wt("wt-clean", "task/clean")
        offline = self._add_merged_wt("wt-offline", "task/offline")
        shutil.rmtree(offline)  # Simulate offline/moved worktree registration.

        calls: list[list[str]] = []
        real_run = subprocess.run

        def spy_run(cmd, *args, **kwargs):
            calls.append(list(cmd))
            return real_run(cmd, *args, **kwargs)

        with mock.patch.object(worktree_gc.subprocess, "run", side_effect=spy_run):
            result = worktree_gc.run_worktree_gc(repo=self.repo, target="main", apply=True, runs_dir=self.runs)

        self.assertEqual(result.exit_code, 0)
        self.assertFalse(removable.exists())
        self.assertFalse(any("prune" in c for c in calls), f"prune must never run: {calls}")
        porcelain = self._git("worktree", "list", "--porcelain").stdout
        self.assertIn("wt-offline", porcelain, "offline worktree registration must remain unpruned")

    def test_ruling2_apply_rechecks_head_merge_ancestry_before_removal(self):
        from agy_task import worktree_gc

        wt = self._add_merged_wt("wt-race-detached", branch=None)
        scan_calls = 0

        def race_scanner():
            nonlocal scan_calls
            scan_calls += 1
            if scan_calls == 2:
                # Commit happens between initial evaluation and --apply removal.
                (wt / "new_work.txt").write_text("do not lose me", encoding="utf-8")
                self._git("add", "new_work.txt", cwd=wt)
                self._git("commit", "-m", "unmerged detached commit", cwd=wt)
            return []

        result = worktree_gc.run_worktree_gc(
            repo=self.repo, target="main", apply=True, runs_dir=self.runs, process_scanner=race_scanner,
        )
        self.assertEqual(result.exit_code, 0)
        self.assertTrue(wt.exists(), "detached worktree with new unmerged commit must not be deleted")
        self.assertEqual((wt / "new_work.txt").read_text(encoding="utf-8"), "do not lose me")
        item = next(i for i in result.items if Path(i.path).resolve() == wt.resolve())
        self.assertEqual(item.action, "keep")
        self.assertIn("skipped on apply", item.reason.lower())
        self.assertIn("not merged", item.reason.lower())

    def test_ruling3_keeps_worktrees_used_by_active_queued_or_unread_runs(self):
        wt_queued = self._add_merged_wt("wt-queued", "task/queued")
        wt_dispatched = self._add_merged_wt("wt-dispatched", "task/dispatched")
        wt_running = self._add_merged_wt("wt-running", "task/running")
        wt_unread = self._add_merged_wt("wt-unread", "task/unread")
        wt_read = self._add_merged_wt("wt-read", "task/read")
        wt_dismissed = self._add_merged_wt("wt-dismissed", "task/dismissed")
        wt_stopped = self._add_merged_wt("wt-stopped", "task/stopped")

        self._make_run("r-queued", wt_queued, "WAITING_QUOTA")
        self._make_run("r-disp", wt_dispatched / "src", "DISPATCHED")
        self._make_run("r-run", wt_running, "RUNNING")
        self._make_run("r-unread", wt_unread, "SUCCESS", has_result=True)
        self._make_run("r-read", wt_read, "SUCCESS", has_result=True, receipt_read_turn=1)
        self._make_run("r-dism", wt_dismissed, "ERROR", has_result=True, dismissed_turn=1)
        self._make_run("r-stop", wt_stopped, "STOPPED", has_result=True)

        res = self._run_gc("--apply", "--repo", str(self.repo), "--target", "main", "--runs-dir", str(self.runs), "--json")
        self.assertEqual(res.returncode, 0, res.stderr)
        payload = json.loads(res.stdout)
        by_path = {str(Path(i["path"]).resolve()): i for i in payload["items"]}

        for kept in (wt_queued, wt_dispatched, wt_running, wt_unread):
            self.assertTrue(kept.exists(), f"{kept.name} must be kept")
            self.assertEqual(by_path[str(kept.resolve())]["action"], "keep")
            self.assertIn("run", by_path[str(kept.resolve())]["reason"].lower())

        for gone in (wt_read, wt_dismissed, wt_stopped):
            self.assertFalse(gone.exists(), f"{gone.name} should be removed")
            self.assertEqual(by_path[str(gone.resolve())]["action"], "removed")

    def test_ruling4_archives_non_cache_ignored_files_and_deletes_build_caches(self):
        wt = self._add_merged_wt("wt-ignored", "task/ignored")
        for cache_dir in (".venv", "target", ".pytest_cache", ".ruff_cache", "node_modules", ".mypy_cache"):
            (wt / cache_dir).mkdir()
            (wt / cache_dir / "junk.bin").write_bytes(b"z" * 1024)
        (wt / "src" / "__pycache__").mkdir()
        (wt / "src" / "__pycache__" / "app.pyc").write_bytes(b"pyc")
        (wt / ".scratch" / "nested").mkdir(parents=True)
        (wt / ".scratch" / "nested" / "rulings.md").write_text("keep ruling\n", encoding="utf-8")
        (wt / "dev.localenv").write_text("TOKEN=abc\n", encoding="utf-8")
        (wt / "rv-seat1.md").write_text("review notes\n", encoding="utf-8")

        dry = self._run_gc("--dry-run", "--repo", str(self.repo), "--target", "main", "--runs-dir", str(self.runs), "--json")
        self.assertEqual(dry.returncode, 0, dry.stderr)
        dry_item = next(i for i in json.loads(dry.stdout)["items"] if Path(i["path"]).resolve() == wt.resolve())
        self.assertEqual(dry_item["action"], "remove")
        archived_list = dry_item["archive_files"]
        self.assertIn(".scratch/", archived_list)
        self.assertIn("dev.localenv", archived_list)
        self.assertIn("rv-seat1.md", archived_list)
        for cache_dir in (".venv", "target", "__pycache__", ".pytest_cache", ".ruff_cache", "node_modules", ".mypy_cache"):
            self.assertFalse(any(cache_dir in entry for entry in archived_list), f"{cache_dir} should not be archived")

        dry_text = self._run_gc("--dry-run", "--repo", str(self.repo), "--target", "main", "--runs-dir", str(self.runs))
        self.assertIn("dev.localenv", dry_text.stdout)
        self.assertIn(".scratch/", dry_text.stdout)
        archive_dir = self.runs / "_worktree-archive" / self.repo.name / wt.name
        self.assertFalse(archive_dir.exists(), "dry-run must not write archive files")

        applied = self._run_gc("--apply", "--repo", str(self.repo), "--target", "main", "--runs-dir", str(self.runs))
        self.assertEqual(applied.returncode, 0, applied.stderr)
        self.assertFalse(wt.exists())
        self.assertEqual((archive_dir / ".scratch" / "nested" / "rulings.md").read_text(encoding="utf-8"), "keep ruling\n")
        self.assertEqual((archive_dir / "dev.localenv").read_text(encoding="utf-8"), "TOKEN=abc\n")
        self.assertEqual((archive_dir / "rv-seat1.md").read_text(encoding="utf-8"), "review notes\n")
        for cache_dir in (".venv", "target", ".pytest_cache", ".ruff_cache", "node_modules", ".mypy_cache"):
            self.assertFalse((archive_dir / cache_dir).exists())
        self.assertFalse((archive_dir / "src" / "__pycache__").exists())

    def test_ruling4_archive_failure_aborts_worktree_removal(self):
        from agy_task import worktree_gc

        wt = self._add_merged_wt("wt-arch-fail", "task/arch-fail")
        (wt / "rv-important.md").write_text("must not lose\n", encoding="utf-8")

        with mock.patch.object(worktree_gc, "archive_ignored_entries", side_effect=OSError("disk full")):
            result = worktree_gc.run_worktree_gc(repo=self.repo, target="main", apply=True, runs_dir=self.runs)

        self.assertEqual(result.exit_code, 1)
        self.assertEqual(result.failed_count, 1)
        self.assertTrue(wt.exists(), "worktree must stay intact when archive fails")
        item = next(i for i in result.items if Path(i.path).resolve() == wt.resolve())
        self.assertEqual(item.action, "failed")
        self.assertIn("archive", item.reason.lower())

    def test_ruling5_dead_code_removed(self):
        self.assertFalse((HOOKS_DIR / "compass-watch-workers").exists())
        install = _load_install()
        self.assertNotIn("compass-watch-workers", install.SHELL_HOOKS)
        self.assertNotIn("watch-workers", (HOOKS_DIR / "compass-stop-guard").read_text(encoding="utf-8"))
        self.assertNotIn("_log_timing", (HOOKS_DIR / "compass-watch-all").read_text(encoding="utf-8"))

        from agy_task import worktree_inspect

        self.assertIsNone(
            worktree_inspect.match_keep_rule(
                Path("/tmp/wt-normal"), "claude/some-branch", list(worktree_inspect.DEFAULT_KEEP_PATTERNS),
            )
        )
        self.assertIsNotNone(
            worktree_inspect.match_keep_rule(
                Path("/tmp/repo/.claude/worktrees/s1"), "task/x", list(worktree_inspect.DEFAULT_KEEP_PATTERNS),
            )
        )

    def test_process_duration_uses_proc_stat_create_time(self):
        import platform_process
        from agy_task import worktree_inspect
        from agy_task.heavy_job_status import describe_processes

        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            cwd=str(self.repo), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        try:
            time.sleep(1.0)
            started = platform_process.process_create_time(proc.pid)
            self.assertLessEqual(started, time.time() - 0.9)
            fake = time.time() - 125.0
            with mock.patch.object(worktree_inspect.platform_process, "process_create_time", return_value=fake):
                snapshot = worktree_inspect.scan_live_processes()
            entry = next(e for e in snapshot if e[0] == proc.pid)
            self.assertEqual(entry[3], fake)
            self.assertIn("已运行 2m", describe_processes([proc.pid], snapshot))
        finally:
            proc.terminate()
            proc.wait(timeout=10)

    def test_process_keep_reason_lists_command_runtime_and_ended_run(self):
        from agy_task import worktree_gc

        wt = self._add_merged_wt("wt-orphan-proc", "task/orphan-proc")
        self._make_run("r-orphan", wt, "SUCCESS", has_result=True, receipt_read_turn=1)
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            cwd=str(wt), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        try:
            result = worktree_gc.run_worktree_gc(repo=self.repo, target="main", apply=True, runs_dir=self.runs)
            item = next(i for i in result.items if Path(i.path).resolve() == wt.resolve())
            self.assertEqual(item.action, "keep")
            self.assertIn(f"PID {proc.pid}", item.reason)
            self.assertIn("sleep(30)", item.reason)
            self.assertIn("已运行", item.reason)
            self.assertIn("所属运行已结束，确认后可手动停止", item.reason)
            self.assertTrue(wt.exists())
        finally:
            proc.terminate()
            proc.wait(timeout=10)

    def test_process_keep_reason_falls_back_to_pid_only(self):
        from agy_task import worktree_gc

        wt = self._add_merged_wt("wt-pid-only", "task/pid-only")
        self._make_run("r-pid-only", wt, "SUCCESS", has_result=True, receipt_read_turn=1)
        result = worktree_gc.run_worktree_gc(
            repo=self.repo, target="main", apply=True, runs_dir=self.runs,
            process_scanner=lambda: [(424242, [wt])],
        )
        item = next(i for i in result.items if Path(i.path).resolve() == wt.resolve())
        self.assertEqual(item.action, "keep")
        self.assertEqual(
            item.reason,
            "active process(es) inside directory (PID 424242；所属运行已结束，确认后可手动停止)",
        )
        self.assertTrue(wt.exists())

    def test_ruling6_touched_python_files_exist(self):
        for rel in (
            "scripts/agy_task/worktree_gc.py",
            "scripts/agy_task/worktree_inspect.py",
            "scripts/agy_task/worktree_archive.py",
            "scripts/agy_task/commands/worktree_cmd.py",
        ):
            path = COMPASS_DIR / rel
            self.assertTrue(path.is_file(), f"missing {rel}")


if __name__ == "__main__":
    unittest.main()
