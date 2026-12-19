"""Tests for `agy-task.py worktree gc` safe worktree garbage collection."""

from __future__ import annotations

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
SCRIPTS_DIR = TESTS_DIR.parent / "scripts"
AGY_TASK_PY = SCRIPTS_DIR / "agy-task.py"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))


class TestWorktreeGC(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="test_wt_gc_"))
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        self.runs = self.tmp / "runs"
        self.runs.mkdir()
        self._git("init", "-b", "main")
        self._git("config", "user.name", "Test User")
        self._git("config", "user.email", "test@example.com")
        (self.repo / ".gitignore").write_text(".venv/\ntarget/\n", encoding="utf-8")
        (self.repo / "base.txt").write_text("base\n", encoding="utf-8")
        self._git("add", ".gitignore", "base.txt")
        self._git("commit", "-m", "initial")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _git(self, *args: str, cwd: Path | None = None) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["git", "-C", str(cwd or self.repo), *args],
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )

    def _run_gc(self, *args: str) -> subprocess.CompletedProcess:
        env = {**os.environ, "CODING_COMPASS_TEST": "1", "AGY_TASK_RUNS_DIR": str(self.runs)}
        return subprocess.run(
            [sys.executable, str(AGY_TASK_PY), "worktree", "gc", *args],
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=30,
        )

    def _add_branch_wt(self, name: str, branch: str, *, commit_text: str | None = None, merge: bool = False) -> Path:
        wt = self.tmp / name
        wt.parent.mkdir(parents=True, exist_ok=True)
        self._git("worktree", "add", "-b", branch, str(wt), "main")
        if commit_text is not None:
            (wt / f"{name.replace('/', '_')}.txt").write_text(commit_text, encoding="utf-8")
            self._git("add", ".", cwd=wt)
            self._git("commit", "-m", f"commit {name}", cwd=wt)
        if merge:
            self._git("merge", "--no-ff", branch, "-m", f"merge {branch}")
        return wt

    def _add_detached_wt(self, name: str, ref: str = "main", *, extra_commit: bool = False) -> Path:
        wt = self.tmp / name
        wt.parent.mkdir(parents=True, exist_ok=True)
        self._git("worktree", "add", "--detach", str(wt), ref)
        if extra_commit:
            (wt / "detached_only.txt").write_text("unmerged detached", encoding="utf-8")
            self._git("add", "detached_only.txt", cwd=wt)
            self._git("commit", "-m", "detached unmerged", cwd=wt)
        return wt

    def test_dry_run_reports_decisions_reasons_space_and_deletes_nothing(self):
        merged = self._add_branch_wt("wt-merged", "task/merged", commit_text="done", merge=True)
        (merged / ".venv").mkdir()
        (merged / ".venv" / "blob.bin").write_bytes(b"x" * 8192)
        detached_merged = self._add_detached_wt("wt-detached-ok")
        unmerged = self._add_branch_wt("wt-unmerged", "task/unmerged", commit_text="wip", merge=False)
        detached_unmerged = self._add_detached_wt("wt-detached-wip", extra_commit=True)
        dirty_mod = self._add_branch_wt("wt-dirty-mod", "task/dirty-mod", commit_text="m", merge=True)
        (dirty_mod / "base.txt").write_text("edited\n", encoding="utf-8")
        dirty_untracked = self._add_branch_wt("wt-dirty-untracked", "task/dirty-untracked", commit_text="u", merge=True)
        (dirty_untracked / "scratch.tmp").write_text("keep me", encoding="utf-8")
        deploy = self._add_branch_wt("sample-deploy", "task/deploy", commit_text="d", merge=True)
        shadow = self._add_branch_wt("sample-shadow-rec", "task/shadow", commit_text="s", merge=True)
        claude_wt = self._add_branch_wt("repo/.claude/worktrees/sess1", "task/claude-wt", commit_text="c", merge=True)
        unregistered = self.tmp / "unregistered-dir"
        unregistered.mkdir()
        (unregistered / "keep.txt").write_text("not a worktree", encoding="utf-8")

        res = self._run_gc("--dry-run", "--repo", str(self.repo), "--target", "main", "--json")
        self.assertEqual(res.returncode, 0, res.stderr)
        payload = json.loads(res.stdout)
        self.assertEqual(payload["mode"], "dry-run")
        by_path = {str(Path(item["path"]).resolve()): item for item in payload["items"]}

        self.assertEqual(by_path[str(merged.resolve())]["action"], "remove")
        self.assertGreaterEqual(by_path[str(merged.resolve())]["bytes"], 8192)
        self.assertEqual(by_path[str(detached_merged.resolve())]["action"], "remove")

        self.assertEqual(by_path[str(unmerged.resolve())]["action"], "keep")
        self.assertIn("not merged", by_path[str(unmerged.resolve())]["reason"].lower())
        self.assertEqual(by_path[str(detached_unmerged.resolve())]["action"], "keep")
        self.assertIn("not merged", by_path[str(detached_unmerged.resolve())]["reason"].lower())

        self.assertEqual(by_path[str(dirty_mod.resolve())]["action"], "keep")
        self.assertIn("dirty", by_path[str(dirty_mod.resolve())]["reason"].lower())
        self.assertEqual(by_path[str(dirty_untracked.resolve())]["action"], "keep")
        self.assertIn("dirty", by_path[str(dirty_untracked.resolve())]["reason"].lower())

        for protected in (deploy, shadow, claude_wt):
            self.assertEqual(by_path[str(protected.resolve())]["action"], "keep")
            self.assertIn("keep", by_path[str(protected.resolve())]["reason"].lower())

        self.assertNotIn(str(unregistered.resolve()), by_path)
        self.assertGreaterEqual(payload["reclaimable_bytes"], 8192)
        # Dry-run deletes nothing.
        for path in (merged, detached_merged, unmerged, detached_unmerged, dirty_mod, dirty_untracked, deploy, shadow, claude_wt, unregistered):
            self.assertTrue(path.exists(), f"dry-run deleted {path}")

        # Human-readable dry-run output also shows verdict, reason, and reclaimable space.
        text_res = self._run_gc("--dry-run", "--repo", str(self.repo), "--target", "main")
        self.assertEqual(text_res.returncode, 0, text_res.stderr)
        self.assertIn("DRY-RUN", text_res.stdout)
        self.assertIn("wt-merged", text_res.stdout)
        self.assertIn("sample-deploy", text_res.stdout)
        self.assertIn("Reclaimable", text_res.stdout)

    def test_apply_removes_only_eligible_worktrees_and_safe_deletes_branches(self):
        merged = self._add_branch_wt("wt-merged", "task/merged", commit_text="done", merge=True)
        (merged / ".venv").mkdir()
        (merged / ".venv" / "pkg.bin").write_bytes(b"a" * 4096)
        detached_ok = self._add_detached_wt("wt-detached-ok")
        dirty = self._add_branch_wt("wt-dirty", "task/dirty", commit_text="d", merge=True)
        (dirty / "untracked.txt").write_text("hold", encoding="utf-8")
        unmerged = self._add_branch_wt("wt-unmerged", "task/unmerged", commit_text="u", merge=False)
        deploy = self._add_branch_wt("my-deploy-wt", "task/deploy", commit_text="p", merge=True)
        unregistered = self.tmp / "plain-folder"
        unregistered.mkdir()

        res = self._run_gc("--apply", "--repo", str(self.repo), "--target", "main")
        self.assertEqual(res.returncode, 0, res.stderr)

        self.assertFalse(merged.exists())
        self.assertFalse(detached_ok.exists())
        self.assertNotIn("task/merged", self._git("branch", "--list", "task/merged").stdout)

        for kept in (dirty, unmerged, deploy, unregistered):
            self.assertTrue(kept.exists(), f"{kept} should have been kept")
        self.assertIn("task/dirty", self._git("branch", "--list", "task/dirty").stdout)
        self.assertIn("task/unmerged", self._git("branch", "--list", "task/unmerged").stdout)
        self.assertIn("task/deploy", self._git("branch", "--list", "task/deploy").stdout)

    def test_live_process_inside_worktree_prevents_removal(self):
        wt = self._add_branch_wt("wt-busy", "task/busy", commit_text="busy", merge=True)
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            cwd=str(wt),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            res = self._run_gc("--apply", "--repo", str(self.repo), "--target", "main", "--json")
            self.assertEqual(res.returncode, 0, res.stderr)
            payload = json.loads(res.stdout)
            item = {str(Path(i["path"]).resolve()): i for i in payload["items"]}[str(wt.resolve())]
            self.assertEqual(item["action"], "keep")
            self.assertIn("process", item["reason"].lower())
            self.assertTrue(wt.exists())
        finally:
            proc.terminate()
            proc.wait(timeout=10)

        # Once the process exits, it becomes removable.
        res2 = self._run_gc("--apply", "--repo", str(self.repo), "--target", "main")
        self.assertEqual(res2.returncode, 0, res2.stderr)
        self.assertFalse(wt.exists())

    def test_configurable_keep_rules_cli_and_file(self):
        custom = self._add_branch_wt("canary-1", "task/canary", commit_text="c", merge=True)
        from_cfg = self._add_branch_wt("wt-staging", "task/staging", commit_text="s", merge=True)
        regular = self._add_branch_wt("wt-regular", "task/regular", commit_text="r", merge=True)
        cfg = self.tmp / "keep.json"
        cfg.write_text(json.dumps({"keep": ["staging"]}), encoding="utf-8")

        res = self._run_gc(
            "--apply",
            "--repo", str(self.repo),
            "--target", "main",
            "--keep", "canary-*",
            "--keep-config", str(cfg),
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertTrue(custom.exists())
        self.assertTrue(from_cfg.exists())
        self.assertFalse(regular.exists())

    def test_locked_worktree_kept_and_branch_d_refusal_does_not_force_delete(self):
        locked = self._add_branch_wt("wt-locked", "task/locked", commit_text="l", merge=True)
        self._git("worktree", "lock", str(locked))

        # Create a separate target branch ahead of main; merge feature into it, not main.
        self._git("branch", "integ", "main")
        integ_wt = self.tmp / "wt-integ"
        self._git("worktree", "add", str(integ_wt), "integ")
        feat = self._add_branch_wt("wt-feat", "task/feat", commit_text="f", merge=False)
        self._git("merge", "--no-ff", "task/feat", "-m", "merge into integ", cwd=integ_wt)

        res = self._run_gc("--apply", "--repo", str(self.repo), "--target", "integ", "--json")
        self.assertEqual(res.returncode, 0, res.stderr)
        payload = json.loads(res.stdout)
        by_path = {str(Path(i["path"]).resolve()): i for i in payload["items"]}

        self.assertEqual(by_path[str(locked.resolve())]["action"], "keep")
        self.assertIn("locked", by_path[str(locked.resolve())]["reason"].lower())
        self.assertTrue(locked.exists())

        # wt-feat is merged into integ -> worktree removed, but git branch -d refuses since HEAD is main (never -D).
        feat_item = by_path[str(feat.resolve())]
        self.assertEqual(feat_item["action"], "removed")
        self.assertFalse(feat.exists())
        self.assertFalse(feat_item["branch_deleted"])
        self.assertIn("kept", feat_item["branch_note"])
        self.assertIn("task/feat", self._git("branch", "--list", "task/feat").stdout)

    def test_apply_partial_failure_exits_1_and_continues_other_removals(self):
        from agy_task import worktree_gc

        wt_fail = self._add_branch_wt("wt-fail", "task/fail", commit_text="a", merge=True)
        wt_ok = self._add_branch_wt("wt-ok", "task/ok", commit_text="b", merge=True)
        real_run = subprocess.run

        def fail_one(cmd, *args, **kwargs):
            if "worktree" in cmd and "remove" in cmd and str(wt_fail.resolve()) in cmd:
                return subprocess.CompletedProcess(cmd, 1, "", "permission denied")
            return real_run(cmd, *args, **kwargs)

        with mock.patch.object(worktree_gc.subprocess, "run", side_effect=fail_one):
            result = worktree_gc.run_worktree_gc(repo=self.repo, target="main", apply=True, runs_dir=self.runs)

        self.assertEqual(result.exit_code, 1)
        self.assertEqual(result.failed_count, 1)
        self.assertEqual(result.removed_count, 1)
        self.assertTrue(wt_fail.exists())
        self.assertFalse(wt_ok.exists())

    def test_never_uses_force_branch_delete_or_force_worktree_remove(self):
        from agy_task import worktree_gc

        wt = self._add_branch_wt("wt-safe-br", "task/safe-br", commit_text="s", merge=True)
        calls: list[list[str]] = []
        real_run = subprocess.run

        def spy_run(cmd, *args, **kwargs):
            calls.append(list(cmd))
            return real_run(cmd, *args, **kwargs)

        with mock.patch.object(worktree_gc.subprocess, "run", side_effect=spy_run):
            result = worktree_gc.run_worktree_gc(repo=self.repo, target="main", apply=True, runs_dir=self.runs)

        self.assertEqual(result.exit_code, 0)
        self.assertFalse(wt.exists())
        rm_calls = [c for c in calls if "worktree" in c and "remove" in c]
        self.assertEqual(len(rm_calls), 1)
        self.assertNotIn("--force", rm_calls[0])
        self.assertNotIn("-f", rm_calls[0])
        br_calls = [c for c in calls if "branch" in c and "-d" in c]
        self.assertEqual(len(br_calls), 1)
        self.assertFalse(any("branch" in c and "-D" in c for c in calls))

    def test_expired_archives_purged_on_apply_and_reported_on_dry_run(self):
        from agy_task.worktree_gc import run_worktree_gc

        base = self.runs / "_worktree-archive" / self.repo.name
        old, fresh = base / "old-entry", base / "fresh-entry"
        old.mkdir(parents=True)
        fresh.mkdir()
        (old / "x.txt").write_text("old", encoding="utf-8")
        (fresh / "x.txt").write_text("fresh", encoding="utf-8")
        now = time.time()
        os.utime(old, (now - 31 * 86400, now - 31 * 86400))
        os.utime(fresh, (now - 29 * 86400, now - 29 * 86400))

        dry = run_worktree_gc(repo=self.repo, target="main", apply=False, runs_dir=self.runs)
        self.assertIn(str(old.resolve()), [str(Path(p).resolve()) for p in dry.expired_archives])
        self.assertNotIn(str(fresh.resolve()), [str(Path(p).resolve()) for p in dry.expired_archives])
        self.assertTrue(old.exists() and fresh.exists())

        applied = run_worktree_gc(repo=self.repo, target="main", apply=True, runs_dir=self.runs)
        self.assertIn(str(old.resolve()), [str(Path(p).resolve()) for p in applied.expired_archives])
        self.assertFalse(old.exists())
        self.assertTrue(fresh.exists())

    def test_invalid_inputs_exit_2_with_clear_errors(self):
        both = self._run_gc("--dry-run", "--apply", "--repo", str(self.repo))
        self.assertEqual(both.returncode, 2)

        bad_repo = self._run_gc("--dry-run", "--repo", str(self.tmp / "no-such-repo"))
        self.assertEqual(bad_repo.returncode, 2)
        self.assertIn("Error:", bad_repo.stderr)

        bad_target = self._run_gc("--dry-run", "--repo", str(self.repo), "--target", "no-such-branch")
        self.assertEqual(bad_target.returncode, 2)
        self.assertIn("Error:", bad_target.stderr)

        bad_cfg = self._run_gc("--dry-run", "--repo", str(self.repo), "--keep-config", str(self.tmp / "missing.json"))
        self.assertEqual(bad_cfg.returncode, 2)
        self.assertIn("Error:", bad_cfg.stderr)


if __name__ == "__main__":
    unittest.main()
