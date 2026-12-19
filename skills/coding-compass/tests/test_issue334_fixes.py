"""Regression tests for SampleRepo#334 (receipt->gc, scoped auto-commit, main-wt warning, roles_note)."""

from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

TESTS_DIR = Path(__file__).resolve().parent
COMPASS_DIR = TESTS_DIR.parent
SCRIPTS_DIR = COMPASS_DIR / "scripts"
AGY_TASK_PY = SCRIPTS_DIR / "agy-task.py"
for _p in (SCRIPTS_DIR, TESTS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from agy_task import build_parser, cmd_spawn, codex_failover, runner, worktree_inspect
from agy_task.backends import commit as commit_mod
from agy_task.backends.commit import auto_commit, save_start_dirty
from agy_task.commands import receipt_cmd
from agy_task.repair_diff import capture_start_dirty_snapshot, is_main_worktree
from agy_task.spawn_checks import collect_spawn_checks

BRIEF_TEXT = (
    "## Goal\nVerify issue 334\n"
    "## Why\nRegression coverage\n"
    "## Current state\nBaseline: 5bff49d\n"
    "## Completion criteria\n- Done\n"
    "## Validation\nbreadth: smallest\n"
)


def _git(cwd: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", "-C", str(cwd), *args],
        check=True, capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    return res.stdout.rstrip("\r\n")


def _init_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.invalid")
    (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
    (repo / "existing.py").write_text("orig = 1\n", encoding="utf-8")
    _git(repo, "add", "app.py", "existing.py")
    _git(repo, "commit", "-m", "initial")


class TestReceiptMarksHandledForWorktreeGC(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="test_i334_rcpt_")).resolve()
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        self.repo = self.tmp / "repo"
        self.runs = self.tmp / "runs"
        self.runs.mkdir()
        _init_repo(self.repo)

    def _add_merged_wt(self, name: str, branch: str) -> Path:
        wt = self.tmp / name
        _git(self.repo, "worktree", "add", "-b", branch, str(wt), "main")
        (wt / f"{name}.txt").write_text(name + "\n", encoding="utf-8")
        _git(wt, "add", f"{name}.txt")
        _git(wt, "commit", "-m", f"add {name}")
        _git(self.repo, "merge", "--no-ff", branch, "-m", f"merge {branch}")
        return wt

    def _make_finished_run(self, run_id: str, cwd: Path, turn: int = 1, status: str = "SUCCESS") -> Path:
        run_dir = self.runs / run_id
        tdir = run_dir / "turns" / f"{turn:03d}"
        tdir.mkdir(parents=True, exist_ok=True)
        run_payload = {"run_id": run_id, "cwd": str(cwd), "latest_status": status, "turn_count": turn}
        (run_dir / "run.json").write_text(json.dumps(run_payload), encoding="utf-8")
        res_payload = {
            "status": status, "exit_code": 0,
            "receipt": {"text": "- Conclusion: completed"},
            "response": "full reply\n## Receipt\n- Conclusion: completed",
        }
        (tdir / "result.json").write_text(json.dumps(res_payload), encoding="utf-8")
        return run_dir

    def _cli(self, *args: str) -> subprocess.CompletedProcess:
        env = {**os.environ, "CODING_COMPASS_TEST": "1", "AGY_TASK_RUNS_DIR": str(self.runs)}
        return subprocess.run(
            [sys.executable, str(AGY_TASK_PY), *args],
            check=False, capture_output=True, text=True, encoding="utf-8", errors="replace", env=env, timeout=30,
        )

    def test_receipt_and_response_mark_handled_and_gc_reclaims_worktree(self):
        wt_resp = self._add_merged_wt("wt-resp", "task/resp")
        wt_rcpt = self._add_merged_wt("wt-rcpt", "task/rcpt")
        run_resp = self._make_finished_run("run-resp", wt_resp)
        run_rcpt = self._make_finished_run("run-rcpt", wt_rcpt)

        dry = self._cli("worktree", "gc", "--dry-run", "--repo", str(self.repo), "--target", "main", "--runs-dir", str(self.runs), "--json")
        self.assertEqual(dry.returncode, 0, dry.stderr)
        by_path = {str(Path(i["path"]).resolve()): i for i in json.loads(dry.stdout)["items"]}
        self.assertEqual(by_path[str(wt_resp.resolve())]["action"], "keep")
        self.assertIn("unread", by_path[str(wt_resp.resolve())]["reason"])
        self.assertEqual(by_path[str(wt_rcpt.resolve())]["action"], "keep")

        r1 = self._cli("receipt", "--id", "run-resp", "--response", "--runs-dir", str(self.runs))
        self.assertEqual(r1.returncode, 0, r1.stderr)
        stamp1 = json.loads((run_resp / "receipt_read.json").read_text(encoding="utf-8"))
        self.assertEqual((stamp1["turn"], stamp1["mode"]), (1, "response"))

        r2 = self._cli("receipt", "--id", "run-rcpt", "--runs-dir", str(self.runs))
        self.assertEqual(r2.returncode, 0, r2.stderr)
        stamp2 = json.loads((run_rcpt / "receipt_read.json").read_text(encoding="utf-8"))
        self.assertEqual((stamp2["turn"], stamp2["mode"]), (1, "receipt"))

        applied = self._cli("worktree", "gc", "--apply", "--repo", str(self.repo), "--target", "main", "--runs-dir", str(self.runs), "--json")
        self.assertEqual(applied.returncode, 0, applied.stderr)
        self.assertFalse(wt_resp.exists())
        self.assertFalse(wt_rcpt.exists())

    def test_turn2_reprotects_until_read_and_nonterminal_does_not_mark(self):
        wt = self._add_merged_wt("wt-multi", "task/multi")
        run_dir = self._make_finished_run("run-multi", wt, turn=1)
        self.assertEqual(self._cli("receipt", "--id", "run-multi", "--response", "--runs-dir", str(self.runs)).returncode, 0)

        self._make_finished_run("run-multi", wt, turn=2)
        dry = self._cli("worktree", "gc", "--dry-run", "--repo", str(self.repo), "--target", "main", "--runs-dir", str(self.runs), "--json")
        by_path = {str(Path(i["path"]).resolve()): i for i in json.loads(dry.stdout)["items"]}
        self.assertEqual(by_path[str(wt.resolve())]["action"], "keep")

        self.assertEqual(self._cli("receipt", "--id", "run-multi", "--response", "--runs-dir", str(self.runs)).returncode, 0)
        self.assertEqual(json.loads((run_dir / "receipt_read.json").read_text(encoding="utf-8"))["turn"], 2)
        self.assertEqual(self._cli("worktree", "gc", "--apply", "--repo", str(self.repo), "--target", "main", "--runs-dir", str(self.runs)).returncode, 0)
        self.assertFalse(wt.exists())

        wt_live = self._add_merged_wt("wt-live", "task/live")
        live_dir = self._make_finished_run("run-live", wt_live, turn=1, status="RUNNING")
        self.assertEqual(self._cli("receipt", "--id", "run-live", "--response", "--runs-dir", str(self.runs)).returncode, 0)
        self.assertFalse((live_dir / "receipt_read.json").exists())
        self.assertFalse(worktree_inspect._turn_covered({"turn": True}, 1))
        self.assertFalse(hasattr(receipt_cmd, "NON_TERMINAL_RESULT_STATUSES"))


class TestScopedAutoCommitAndMainWorktreeWarning(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="test_i334_git_")).resolve()
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        self.repo = self.tmp / "repo"
        self.runs = self.tmp / "runs"
        self.runs.mkdir()
        _init_repo(self.repo)

    def _make_turn(self, run_id: str) -> tuple[Path, Path]:
        run_dir = self.runs / run_id
        turn_dir = run_dir / "turns" / "001"
        turn_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "run.json").write_text(json.dumps({"group": "implementation"}), encoding="utf-8")
        return run_dir, turn_dir

    def test_problem_md_untracked_and_preexisting_dirty_excluded_on_auto_commit(self):
        (self.repo / "problem.md").write_text("user untracked problem notes\n", encoding="utf-8")
        (self.repo / "existing.py").write_text("user wip before turn\n", encoding="utf-8")
        (self.repo / "staged_before.py").write_text("staged before\n", encoding="utf-8")
        _git(self.repo, "add", "staged_before.py")

        run_dir, turn_dir = self._make_turn("r-problem")
        save_start_dirty(turn_dir, capture_start_dirty_snapshot(self.repo))

        # Worker changes clean tracked file and creates a new file.
        (self.repo / "app.py").write_text("x = 2\n", encoding="utf-8")
        (self.repo / "worker_new.py").write_text("y = 3\n", encoding="utf-8")
        payload = {"status": "SUCCESS", "response": ""}
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            auto_commit(self.repo, run_dir, turn_dir, payload, "r-problem", "worker change")

        self.assertEqual(payload["status"], "SUCCESS", payload)
        self.assertIn("auto_commit", payload)
        self.assertNotIn("auto_commit_skipped_preexisting_modified", payload)
        committed = sorted(_git(self.repo, "show", "--name-only", "--format=", "HEAD").splitlines())
        self.assertEqual(committed, ["app.py", "worker_new.py"])
        self.assertEqual(_git(self.repo, "ls-files", "problem.md"), "")
        self.assertEqual((self.repo / "problem.md").read_text(encoding="utf-8"), "user untracked problem notes\n")
        status_after = _git(self.repo, "status", "--porcelain", "-uall")
        self.assertIn("?? problem.md", status_after)
        self.assertIn(" M existing.py", status_after)
        self.assertIn("A  staged_before.py", status_after)

    def test_preexisting_dirty_tracked_file_modified_again_stays_excluded_and_warns(self):
        (self.repo / "problem.md").write_text("untracked\n", encoding="utf-8")
        (self.repo / "existing.py").write_text("user wip\n", encoding="utf-8")
        run_dir, turn_dir = self._make_turn("r-remod")
        save_start_dirty(turn_dir, capture_start_dirty_snapshot(self.repo))

        (self.repo / "existing.py").write_text("user wip\nworker edit\n", encoding="utf-8")
        (self.repo / "app.py").write_text("x = 99\n", encoding="utf-8")
        payload = {"status": "SUCCESS", "exit_code": 0, "receipt": {"text": "- Conclusion: completed"}, "response": "full body"}
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            auto_commit(self.repo, run_dir, turn_dir, payload, "r-remod", "remod")

        self.assertEqual(payload["status"], "SUCCESS", payload)
        self.assertEqual(payload.get("auto_commit_skipped_preexisting_modified"), ["existing.py"])
        ac_line = next(ln for ln in buf.getvalue().splitlines() if ln.startswith("auto-commit:"))
        for needle in ("Warning:", "existing.py", "本轮开始前已有未提交改动", "git diff"):
            self.assertIn(needle, ac_line)
        self.assertEqual(_git(self.repo, "show", "--name-only", "--format=", "HEAD").splitlines(), ["app.py"])
        self.assertEqual((self.repo / "existing.py").read_text(encoding="utf-8"), "user wip\nworker edit\n")
        self.assertIn("?? problem.md", _git(self.repo, "status", "--porcelain", "-uall"))

        # Receipt CLI (both compact and --response) must surface the same warning for the supervisor.
        (turn_dir / "result.json").write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        for extra in ((), ("--response",)):
            proc = subprocess.run(
                [sys.executable, str(AGY_TASK_PY), "receipt", "--id", "r-remod", "--runs-dir", str(self.runs), *extra],
                capture_output=True, text=True, encoding="utf-8", check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            for needle in ("Warning:", "existing.py", "本轮开始前已有未提交改动", "git diff"):
                self.assertIn(needle, proc.stdout)

        run_dir2, turn_dir2 = self._make_turn("r-remod-only")
        save_start_dirty(turn_dir2, capture_start_dirty_snapshot(self.repo))
        (self.repo / "existing.py").write_text("user wip\nworker edit 2\n", encoding="utf-8")
        payload2 = {"status": "SUCCESS", "response": ""}
        buf2 = io.StringIO()
        with contextlib.redirect_stdout(buf2):
            auto_commit(self.repo, run_dir2, turn_dir2, payload2, "r-remod-only", "remod-only")
        self.assertNotIn("auto_commit", payload2)
        self.assertEqual(payload2.get("auto_commit_skipped_preexisting_modified"), ["existing.py"])
        ac_line2 = next(ln for ln in buf2.getvalue().splitlines() if ln.startswith("auto-commit:"))
        self.assertIn("existing.py", ac_line2)
        self.assertIn("git diff", ac_line2)

    def test_save_start_dirty_clears_stale_file_on_empty_snapshot_and_dead_helper_removed(self):
        self.assertFalse(hasattr(commit_mod, "load_start_dirty"))
        run_dir, turn_dir = self._make_turn("r-stale-clear")
        marker = turn_dir / "start_dirty.json"
        save_start_dirty(turn_dir, ["app.py"])
        self.assertTrue(marker.is_file())
        save_start_dirty(turn_dir, {})
        self.assertFalse(marker.exists())
        save_start_dirty(turn_dir, ["app.py"])
        save_start_dirty(turn_dir, [])
        self.assertFalse(marker.exists())

        (self.repo / "app.py").write_text("x = 123\n", encoding="utf-8")
        payload = {"status": "SUCCESS", "response": ""}
        with contextlib.redirect_stdout(io.StringIO()):
            auto_commit(self.repo, run_dir, turn_dir, payload, "r-stale-clear", "rerun")
        self.assertIn("auto_commit", payload)
        self.assertEqual(_git(self.repo, "show", "--name-only", "--format=", "HEAD").splitlines(), ["app.py"])

    def test_runner_end_to_end_preserves_untracked_problem_md(self):
        (self.repo / "problem.md").write_text("keep untracked\n", encoding="utf-8")

        def fake_exec(**kwargs):
            (self.repo / "worker_out.py").write_text("ok = True\n", encoding="utf-8")
            kwargs["processor"].last_response_text = "done"
            return codex_failover.TurnOutcome(exit_code=0)

        with (
            mock.patch("agy_task.runner.codex_failover.execute_turn", side_effect=fake_exec),
            mock.patch("agy_task.runner.StreamProcessor.finalize", return_value={"status": "SUCCESS", "response": "done"}),
            mock.patch("agy_task.accounts.normalize_turn_success"),
            mock.patch("agy_task.backends.pi._locate_pi_cmd", return_value=["pi"]),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            rc = runner.run_headless_agy(
                "e2e-problem-md", "hi", self.repo, runs_dir=self.runs,
                agent="pi", model="grok-relay/grok-4.7", tier="轻",
                guard=False, no_account_check=True, group="implementation",
            )

        self.assertEqual(rc, 0)
        sd = json.loads((self.runs / "e2e-problem-md" / "turns" / "001" / "start_dirty.json").read_text(encoding="utf-8"))
        self.assertIn("problem.md", sd["untracked"])
        self.assertEqual(_git(self.repo, "show", "--name-only", "--format=", "HEAD").splitlines(), ["worker_out.py"])
        self.assertIn("?? problem.md", _git(self.repo, "status", "--porcelain", "-uall"))

    def test_spawn_warns_on_main_worktree_and_not_on_linked_or_nongit(self):
        sub = self.repo / "subdir"
        sub.mkdir()
        linked = self.tmp / "linked-wt"
        _git(self.repo, "worktree", "add", "-b", "feat/linked", str(linked), "main")
        nongit = self.tmp / "plain-dir"
        nongit.mkdir()

        self.assertTrue(is_main_worktree(self.repo))
        self.assertTrue(is_main_worktree(sub))
        self.assertFalse(is_main_worktree(linked))
        self.assertFalse(is_main_worktree(nongit))

        _, errs_main, warns_main = collect_spawn_checks(BRIEF_TEXT, self.repo, "opencode", "implementation", check_brief=True)
        self.assertEqual(errs_main, [])
        self.assertTrue(any("主工作树" in w for w in warns_main), warns_main)

        _, errs_sub, warns_sub = collect_spawn_checks(BRIEF_TEXT, sub, "opencode", "implementation", check_brief=True)
        self.assertEqual(errs_sub, [])
        self.assertTrue(any("主工作树" in w for w in warns_sub), warns_sub)

        _, errs_link, warns_link = collect_spawn_checks(BRIEF_TEXT, linked, "opencode", "implementation", check_brief=True)
        self.assertEqual((errs_link, warns_link), ([], []))

        brief = self.tmp / "brief.md"
        brief.write_text(BRIEF_TEXT, encoding="utf-8")
        args = build_parser().parse_args([
            "spawn", "--id", "main-wt-warn", "--brief", str(brief),
            "--cwd", str(self.repo), "--why", "test main worktree warning",
            "--runs-dir", str(self.runs), "--agent", "agy",
            "--model", "gemini-3.8-flash-medium", "--group", "smoke",
            "--task-role", "smoke",
            "--title", "主树警告", "--no-guard", "--foreground",
        ])
        err_buf = io.StringIO()
        with (
            mock.patch("agy_task.spawn.run_headless_agy", return_value=0) as worker,
            contextlib.redirect_stderr(err_buf),
            self.assertRaises(SystemExit) as cm,
        ):
            cmd_spawn(args)
        self.assertEqual(cm.exception.code, 0)
        worker.assert_called_once()
        self.assertIn("Warning:", err_buf.getvalue())
        self.assertIn("主工作树", err_buf.getvalue())

    def test_spawn_dirty_symlink_blocked_by_directory_ignore_explains_fix(self):
        (self.repo / ".gitignore").write_text("node_modules/\n", encoding="utf-8")
        _git(self.repo, "add", ".gitignore")
        _git(self.repo, "commit", "-m", "ignore node_modules")
        target = self.tmp / "installed-deps"
        target.mkdir()
        (self.repo / "node_modules").symlink_to(target, target_is_directory=True)
        _, errors, _warnings = collect_spawn_checks(
            BRIEF_TEXT, self.repo, "opencode", "implementation", check_brief=True
        )
        message = "\n".join(errors)
        self.assertIn("已有未提交改动，拒绝启动写手：node_modules", message)
        self.assertIn(
            "软链接不匹配带斜杠的忽略规则：把 .gitignore 里的 `node_modules/` "
            "改成 `node_modules`，或加进 .git/info/exclude。",
            message,
        )



if __name__ == "__main__":
    unittest.main()
