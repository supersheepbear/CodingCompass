"""Tests for turn-end process and review-worktree cleanup."""

import contextlib, io, json, os, shutil, signal, subprocess, sys, tempfile, time, unittest
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from agy_task import board_bridge
from agy_task.commands.receipt_cmd import _board_receipt_update
from agy_task.run_end_cleanup import stop_run_processes

class RunEndCleanupTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="test_run_end_cleanup_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.repo, self.runs = self.tmp / "repo", self.tmp / "runs"
        self.repo.mkdir()
        self.runs.mkdir()
        self.log: list[str] = []
        self._git("init", "-b", "main")
        (self.repo / "base.txt").write_text("base\n", encoding="utf-8")
        self._git("add", "base.txt")
        self._git("-c", "user.name=Test", "-c", "user.email=t", "commit", "-qm", "initial")
    def _git(self, *args, cwd=None):
        return subprocess.run(
            ["git", "-C", str(cwd or self.repo), *args], check=True,
            capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
    def _run(self, run_id, cwd, group="review", status="SUCCESS", temp_dir=None):
        run_dir = self.runs / run_id
        run_dir.mkdir(parents=True)
        meta = {"run_id": run_id, "cwd": str(cwd), "group": group, "latest_status": status}
        if temp_dir is not None:
            meta["temp_dir"] = str(temp_dir)
        (run_dir / "run.json").write_text(json.dumps(meta), encoding="utf-8")
        return run_dir
    def test_stop_run_processes_stops_matching_child_and_spares_sibling(self):
        first, second = self._sleeper("r1"), self._sleeper("r2")
        time.sleep(0.2)
        stopped = stop_run_processes("r1", term_timeout=2, log=self.log.append)
        self.assertEqual(stopped, [first.pid])
        first.wait(timeout=5)
        self.assertIsNotNone(first.poll())
        self.assertIsNone(second.poll())
        self.assertTrue(any(str(first.pid) in line for line in self.log))
    def _sleeper(self, run_id):
        env = {**os.environ}
        env.pop("AGY_TASK_RUN_ID", None)
        env["AGY_TASK_RUN_ID"] = run_id
        proc = subprocess.Popen(["sleep", "60"], env=env, start_new_session=True)
        self.addCleanup(self._stop_child, proc)
        return proc
    def test_nested_run_host_with_parent_id_survives_while_plain_child_is_stopped(self):
        import platform_process
        nested, plain = self._sleeper("PARENT"), self._sleeper("PARENT")
        run_dir = self._run("nested", self.repo, group="worker", status="RUNNING")
        meta = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
        meta.update(host_pid=nested.pid, host_create_time=platform_process.process_create_time(nested.pid))
        (run_dir / "run.json").write_text(json.dumps(meta), encoding="utf-8")
        time.sleep(0.2)
        stopped = stop_run_processes("PARENT", term_timeout=2, runs_dir=self.runs, log=self.log.append)
        self.assertEqual(stopped, [plain.pid])
        self.assertIsNone(nested.poll())
    def _stop_child(self, proc):
        proc.terminate()
        proc.wait()
    def test_fake_proc_root_matches_exact_env_and_skips_current_ancestors(self):
        root = self.tmp / "proc"
        root.mkdir()
        def entry(pid, value, ppid=1, state="S"):
            path = root / str(pid)
            path.mkdir()
            (path / "environ").write_bytes(b"OTHER=1\0AGY_TASK_RUN_ID=" + value.encode() + b"\0")
            (path / "stat").write_text(f"{pid} (x) {state} {ppid} 0 0\n", encoding="utf-8")

        entry(101, "r1")
        entry(202, "r2")
        entry(303, "r10")
        entry(404, "r1", ppid=101)
        entry(505, "r1")
        kills = []
        def fake_kill(pid, sig):
            kills.append((pid, sig))
            if sig == signal.SIGTERM:
                shutil.rmtree(root / str(pid))

        stop_run_processes("r1", root, current_pid=404, term_timeout=0.1, kill=fake_kill,
                           sleep=lambda _s: None, clock=time.monotonic, log=self.log.append)
        self.assertEqual(kills, [(505, signal.SIGTERM)])
        self.assertTrue(any("505" in line for line in self.log))
    def test_receipt_uses_repo_root_after_review_cwd_is_removed(self):
        home, root = self.tmp / "home", self.tmp / "board"
        config = home / ".config" / "compass" / "local.json"
        config.parent.mkdir(parents=True)
        config.write_text(json.dumps({"schema_version": 1, "board": {
            "directory": str(root), "ticket_repositories": {"#": "owner/repo"}}}), encoding="utf-8")
        (self.repo / ".coding-compass.toml").write_text("issue_workflow_enabled = true\n", encoding="utf-8")
        ticket = {"repo": "owner/repo", "number": 7}
        env = {"HOME": str(home), "XDG_CONFIG_HOME": str(home / ".config"),
               "AGY_TASK_RUNS_DIR": str(self.runs), "CODING_COMPASS_TEST": "1"}
        with mock.patch.dict(os.environ, env):
            board_bridge.update_row(
                [ticket], {"status": "进行中", "stage": "审查", "title": "工单 7",
                           "review_active_activity": "act-root", "review_activity_total": 1},
                cwd=self.repo,
            )
            _board_receipt_update(
                {"run_id": "rv-root", "group": "review", "ticket_links": [ticket],
                 "cwd": str(self.tmp / "removed-review-copy"), "repo_root": str(self.repo),
                 "review_activity_id": "act-root", "review_sequence": {"k": 1, "m": 1},
                 "review_turns": [{"turn": 1, "verdict": "PASS"}]},
                {"status": "SUCCESS", "response": "VERDICT: PASS"},
                "## Receipt\n- Conclusion: completed\n\nVERDICT: PASS",
            )
        row = json.loads((root / "data" / "rows" / "t7.json").read_text(encoding="utf-8"))
        self.assertEqual(row["review_verdicts"][0]["verdict"], "PASS")

    def test_review_run_end_keeps_shared_copy_for_success_and_error(self):
        from agy_task.runner import run_headless_agy

        wt = self.tmp / "shared-review-copy"
        wt.parent.mkdir(parents=True, exist_ok=True)
        self._git("worktree", "add", "--detach", str(wt), "main")
        for run_id, status in (("rev-success", "SUCCESS"), ("rev-error", "ERROR")):
            self._run(run_id, wt, group="review", status="RUNNING")
            result = {"status": status, "response": "done" if status == "SUCCESS" else "", "error": None if status == "SUCCESS" else "boom"}
            exit_code = 0 if status == "SUCCESS" else 1
            with (
                mock.patch.dict(os.environ, {"OPENCODE_BIN": "/bin/true", "ODKEY_BIN": ""}),
                mock.patch("agy_task.runner._execute_turn_proc", return_value=(exit_code, False, None, "")),
                mock.patch("agy_task.runner.StreamProcessor.finalize", return_value=result),
                mock.patch("agy_task.backends.opencode.auto_commit"),
            ):
                run_headless_agy(run_id, "review brief", wt, runs_dir=self.runs,
                                 agent="opencode", model="relay/deepseek-v4.1-flash-eco",
                                 guard=False, no_account_check=True, group="review", task_role="reviewer")
            self.assertTrue(wt.exists(), run_id)
        self.assertIn(str(wt), self._git("worktree", "list", "--porcelain").stdout)
    def test_hook_exception_is_only_a_warning_and_result_is_unchanged(self):
        from agy_task.runner import run_headless_agy

        stderr = io.StringIO()
        with (
            mock.patch.dict(os.environ, {"OPENCODE_BIN": "/bin/true", "ODKEY_BIN": ""}),
            mock.patch("agy_task.runner._execute_turn_proc", return_value=(0, False, None, "")),
            mock.patch("agy_task.runner.StreamProcessor.finalize",
                       return_value={"status": "SUCCESS", "response": "done"}),
            mock.patch("agy_task.run_end_cleanup.stop_run_processes", side_effect=RuntimeError("boom")),
            mock.patch("agy_task.backends.opencode.auto_commit"),
            contextlib.redirect_stderr(stderr),
        ):
            run_headless_agy("hook-error", "test", self.repo, runs_dir=self.runs,
                             agent="opencode", model="relay/deepseek-v4.1-flash-eco",
                             guard=False, no_account_check=True, task_role="worker")
        result = json.loads((self.runs / "hook-error" / "result.json").read_text(encoding="utf-8"))
        self.assertEqual(result["status"], "SUCCESS")
        self.assertIn("turn-end cleanup failed: boom", stderr.getvalue())

if __name__ == "__main__":
    unittest.main()
