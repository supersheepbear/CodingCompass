"""Tests for per-ticket temp dirs, `cleanup --ticket`, ship cleanup, and reminders."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
AGY_TASK_PY = SCRIPTS_DIR / "agy-task.py"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from agy_task import build_parser, cmd_spawn
from agy_task.ship_cleanup import cleanup_after_merge
from agy_task.ticket_cleanup import run_ticket_cleanup


class TestTicketCleanup(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="test_ticket_cleanup_"))
        self.repo, self.runs, self.temp_root = self.tmp / "repo", self.tmp / "runs", self.tmp / "sys_temp"
        for d in (self.repo, self.runs, self.temp_root):
            d.mkdir()
        self._git("init", "-b", "main")
        self._git("config", "user.name", "Test")
        self._git("config", "user.email", "test@example.com")
        (self.repo / ".gitignore").write_text(".venv/\n*.localenv\n", encoding="utf-8")
        (self.repo / "base.txt").write_text("base\n", encoding="utf-8")
        self._git("add", ".gitignore", "base.txt")
        self._git("commit", "-m", "initial")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _git(self, *args: str, cwd: Path | None = None) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["git", "-C", str(cwd or self.repo), *args],
            check=True, capture_output=True, text=True, encoding="utf-8", errors="replace",
        )

    def _cli(self, *args: str) -> subprocess.CompletedProcess:
        env = {**os.environ, "CODING_COMPASS_TEST": "1", "AGY_TASK_RUNS_DIR": str(self.runs),
               "TMPDIR": str(self.temp_root), "TEMP": str(self.temp_root), "TMP": str(self.temp_root)}
        return subprocess.run([sys.executable, str(AGY_TASK_PY), *args],
                              check=False, capture_output=True, text=True, encoding="utf-8", env=env, timeout=30)

    def _add_wt(self, name: str, branch: str | None = None, *, commit: str | None = None, merge: bool = False) -> tuple[Path, str]:
        wt = self.tmp / name
        self._git("worktree", "add", *(["--detach", str(wt), "main"] if branch is None else ["-b", branch, str(wt), "main"]))
        if commit is not None:
            (wt / f"{name}.txt").write_text(commit, encoding="utf-8")
            self._git("add", ".", cwd=wt)
            self._git("commit", "-m", name, cwd=wt)
        sha = self._git("rev-parse", "HEAD", cwd=wt).stdout.strip()
        if merge and branch:
            self._git("merge", "--no-ff", branch, "-m", f"merge {branch}")
        return wt, sha

    def _make_run(self, rid: str, cwd: Path, *, ticket: tuple[str, int] = ("owner/repo", 337),
                  group: str | None = None, status: str = "SUCCESS", has_result: bool = True,
                  receipt_read: bool = True, temp_dir: Path | None = None, auto_commit: str | None = None,
                  started_at: str | None = None, ended_at: str | None = None) -> None:
        rdir = self.runs / rid
        rdir.mkdir(parents=True, exist_ok=True)
        meta = {"run_id": rid, "cwd": str(cwd), "latest_status": status, "turn_count": 1,
                "ticket_links": [{"repo": ticket[0], "number": ticket[1], "source": "explicit"}]}
        if group:
            meta["group"] = group
        if temp_dir:
            meta["temp_dir"] = str(temp_dir)
        (rdir / "run.json").write_text(json.dumps(meta), encoding="utf-8")
        if has_result:
            tdir = rdir / "turns" / "001"
            tdir.mkdir(parents=True, exist_ok=True)
            res = {"status": status, "exit_code": 0, "response": "ok\n## Receipt\n- Conclusion: completed",
                   "receipt": {"text": "- Conclusion: completed"}}
            if auto_commit:
                res["auto_commit"] = auto_commit
            if started_at:
                res["started_at"] = started_at
            if ended_at:
                res["ended_at"] = ended_at
            (tdir / "result.json").write_text(json.dumps(res), encoding="utf-8")
            (rdir / "result.json").write_text(json.dumps(res), encoding="utf-8")
        if receipt_read:
            (rdir / "receipt_read.json").write_text(json.dumps({"turn": 1, "mode": "receipt"}), encoding="utf-8")

    def test_spawn_groups_runs_under_per_ticket_temp_dir(self):
        brief = self.tmp / "brief.md"
        brief.write_text("task\n", encoding="utf-8")
        delivered: dict[str, str] = {}
        for rid, ticket in (("w-1", "Owner/Repo#337"), ("rv-1", "owner/repo#337")):
            args = build_parser().parse_args([
                "spawn", "--id", rid, "--brief", str(brief), "--cwd", str(self.tmp),
                "--runs-dir", str(self.runs), "--why", "test", "--ticket", ticket,
                "--title", "demo", "--no-brief-check", "--no-account-check",
                "--foreground",
            ])
            with (
                mock.patch("agy_task.spawn_checks.platform_ops.temp_dir", return_value=self.temp_root),
                mock.patch("agy_task.spawn.run_headless_agy", side_effect=lambda **kw: delivered.setdefault(kw["task_id"], kw["prompt"]) and 0),
                mock.patch("agy_task.concurrency.check_spawn_concurrency", return_value=(True, None)),
                mock.patch("agy_task.ticket_rule.lookup_spec", return_value=None),
                self.assertRaises(SystemExit) as cm,
            ):
                cmd_spawn(args)
            self.assertEqual(cm.exception.code, 0)
            (self.runs / rid / "result.json").write_text('{"status":"SUCCESS"}', encoding="utf-8")
        root = (self.temp_root / "compass" / "owner-repo-337").resolve()
        for rid in ("w-1", "rv-1"):
            self.assertTrue((root / rid).is_dir())
            self.assertIn(f"Temp dir: {(root / rid).as_posix()}/", delivered[rid])
            self.assertEqual(Path(json.loads((self.runs / rid / "run.json").read_text())["temp_dir"]).resolve(), root / rid)

    def test_cleanup_dry_run_apply_safety_and_partial_retry(self):
        wt_w, _ = self._add_wt("wt-w", "task/t337", commit="done", merge=True)
        (wt_w / "notes.localenv").write_text("KEEP=1\n", encoding="utf-8")
        wt_rev, _ = self._add_wt("wt-rev")
        wt_rt, _ = self._add_wt("wt-rt")
        wt_dirty, _ = self._add_wt("wt-dirty", "task/t337-d", commit="d", merge=True)
        (wt_dirty / "u.txt").write_text("dirty", encoding="utf-8")
        wt_wip, _ = self._add_wt("wt-wip", "task/t337-wip", commit="wip", merge=False)
        wt_act, _ = self._add_wt("wt-act", "task/t50", commit="a", merge=True)
        wt_other, _ = self._add_wt("wt-other", "task/t999", commit="o", merge=True)

        t337 = self.temp_root / "compass" / "owner-repo-337"
        (t337 / "w-337").mkdir(parents=True)
        (self.temp_root / "w-337").mkdir()
        t50 = self.temp_root / "compass" / "owner-repo-50" / "r-50"
        t50.mkdir(parents=True)
        t999 = self.temp_root / "compass" / "owner-repo-999" / "w-999"
        t999.mkdir(parents=True)

        self._make_run("w-337", wt_w, temp_dir=t337 / "w-337")
        self._make_run("rev-337", wt_rev, group="review")
        self._make_run("rt-337", wt_rt, group="roundtable", receipt_read=False)
        self._make_run("dirty-337", wt_dirty)
        self._make_run("wip-337", wt_wip)
        self._make_run("r-50", wt_act, ticket=("owner/repo", 50), status="RUNNING", has_result=False, receipt_read=False)
        self._make_run("w-999", wt_other, ticket=("owner/repo", 999))

        dry = self._cli("cleanup", "--ticket", "owner/repo#337", "--target", "main", "--json")
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertEqual(json.loads(dry.stdout)["mode"], "dry-run")
        self.assertTrue(wt_w.exists() and t337.exists())

        with mock.patch("agy_task.ticket_temp.shutil.rmtree", side_effect=OSError("busy")):
            part = run_ticket_cleanup(tickets=["owner/repo#337"], apply=True, target="main",
                                      runs_dir=self.runs, temp_root=self.temp_root, process_scanner=lambda: [])
        self.assertEqual(part["exit_code"], 1)
        self.assertFalse(wt_w.exists() or wt_rev.exists() or wt_rt.exists())
        self.assertTrue(t337.exists())

        rerun = self._cli("cleanup", "--ticket", "owner/repo#337", "--target", "main", "--apply")
        self.assertEqual(rerun.returncode, 0, rerun.stderr)
        self.assertFalse(t337.exists() or (self.temp_root / "w-337").exists())
        for kept in (wt_dirty, wt_wip, wt_other, t999):
            self.assertTrue(kept.exists())
        self.assertTrue((self.runs / "_worktree-archive" / self.repo.name / wt_w.name / "notes.localenv").is_file())
        self.assertNotIn("task/t337\n", self._git("branch", "--list", "task/t337").stdout)

        res50 = run_ticket_cleanup(tickets=["owner/repo#50"], apply=True, target="main",
                                   runs_dir=self.runs, temp_root=self.temp_root, process_scanner=lambda: [])
        self.assertTrue(wt_act.exists() and t50.parent.exists() and res50["exit_code"] == 0)

    def test_cleanup_skips_repo_without_target_branch_and_cleans_the_rest(self):
        wt_w, _ = self._add_wt("wt-skip-ok", "task/337-skip", commit="done", merge=True)
        other = self.tmp / "unrelated"
        other.mkdir()
        subprocess.run(["git", "init", "-b", "trunk", str(other)], check=True, capture_output=True)
        self._git("config", "user.name", "Test", cwd=other)
        self._git("config", "user.email", "local", cwd=other)
        (other / "base.txt").write_text("x\n", encoding="utf-8")
        self._git("add", "base.txt", cwd=other)
        self._git("commit", "-m", "initial", cwd=other)
        self._make_run("w-337-ok", wt_w, ticket=("owner/repo", 337))
        self._make_run("w-337-unrelated", other, ticket=("owner/repo", 337))

        cli = self._cli("cleanup", "--ticket", "owner/repo#337", "--dry-run", "--target", "main")
        self.assertEqual(cli.returncode, 0, cli.stderr)
        self.assertIn("[WT:SKIP]", cli.stdout)
        self.assertIn("因为有仓库被跳过，临时目录全部保留", cli.stdout)
        self.assertIn("repo(s) skipped; ticket not marked cleaned", cli.stdout)

        res = run_ticket_cleanup(tickets=["owner/repo#337"], apply=True, target="main",
                                 runs_dir=self.runs, temp_root=self.temp_root, process_scanner=lambda: [])
        self.assertEqual(res["exit_code"], 0)
        self.assertEqual(res["skipped_count"], 1)
        self.assertEqual(res["temp_note"], "因为有仓库被跳过，临时目录全部保留")
        self.assertFalse(wt_w.exists())
        item = next(i for r in res["worktree_results"] for i in r["items"] if i["action"] == "skip")
        self.assertEqual(item["action"], "skip")
        self.assertIn(f"target branch/ref 'main' not found in repository '{other.resolve()}'", item["reason"])
        self.assertFalse((self.runs / "_tickets" / "cleanup_state.json").exists())

    def test_all_repos_skipped_errors_and_keeps_temp_dirs(self):
        wt, _ = self._add_wt("wt-target-typo", "task/target-typo", commit="t", merge=True)
        t666 = self.temp_root / "compass" / "owner-repo-666" / "w-666"
        t666.mkdir(parents=True)
        notes = t666 / "notes.txt"
        notes.write_text("keep me\n", encoding="utf-8")
        self._make_run("w-666", wt, ticket=("owner/repo", 666), temp_dir=t666)

        res = self._cli("cleanup", "--ticket", "owner/repo#666", "--apply", "--target", "maim")
        self.assertEqual(res.returncode, 2)
        self.assertIn("target branch/ref 'maim' not found in repository", res.stderr)
        self.assertTrue(wt.exists())
        self.assertTrue(t666.is_dir())
        self.assertEqual(notes.read_text(encoding="utf-8"), "keep me\n")
        self.assertFalse((self.runs / "_tickets" / "cleanup_state.json").exists())

    def test_skipped_repo_inside_temp_dir_is_preserved_while_good_worktree_cleaned(self):
        wt_good, _ = self._add_wt("wt-777-good", "task/777-good", commit="g", merge=True)
        ticket = self.temp_root / "compass" / "owner-repo-777" / "w-777"
        bad = ticket / "investigation"
        bad.mkdir(parents=True)
        subprocess.run(["git", "init", "-b", "trunk", str(bad)], check=True, capture_output=True)
        self._git("config", "user.name", "Test", cwd=bad)
        self._git("config", "user.email", "local", cwd=bad)
        (bad / "base.txt").write_text("base\n", encoding="utf-8")
        self._git("add", "base.txt", cwd=bad)
        self._git("commit", "-m", "initial", cwd=bad)
        notes = bad / "notes.md"
        notes.write_text("uncommitted investigation\n", encoding="utf-8")
        self._make_run("w-good-777", wt_good, ticket=("owner/repo", 777), temp_dir=ticket)
        self._make_run("w-bad-777", bad, ticket=("owner/repo", 777), temp_dir=ticket)

        res = run_ticket_cleanup(tickets=["owner/repo#777"], apply=True, target="main",
                                 runs_dir=self.runs, temp_root=self.temp_root, process_scanner=lambda: [])
        self.assertEqual(res["exit_code"], 0)
        self.assertEqual(res["skipped_count"], 1)
        self.assertEqual(res["temp_items"], [])
        self.assertEqual(res["temp_note"], "因为有仓库被跳过，临时目录全部保留")
        self.assertFalse(wt_good.exists())
        self.assertTrue(bad.is_dir())
        self.assertEqual(notes.read_text(encoding="utf-8"), "uncommitted investigation\n")

    def test_temp_keep_reason_includes_process_command_and_duration(self):
        wt, _ = self._add_wt("wt-temp-proc", "task/temp-proc", commit="t", merge=True)
        t77 = self.temp_root / "compass" / "owner-repo-77" / "w-77"
        t77.mkdir(parents=True)
        (t77 / "keep.txt").write_text("x\n", encoding="utf-8")
        self._make_run("w-77", wt, ticket=("owner/repo", 77), temp_dir=t77)
        started = datetime.now(timezone.utc).timestamp() - 125
        res = run_ticket_cleanup(tickets=["owner/repo#77"], apply=True, target="main",
                                 runs_dir=self.runs, temp_root=self.temp_root,
                                 process_scanner=lambda: [(4242, [t77], "checker --watch", started)])
        self.assertEqual(res["exit_code"], 0)
        item = res["temp_items"][0]
        self.assertEqual(item["action"], "keep")
        self.assertIn("PID 4242", item["reason"])
        self.assertIn("checker --watch", item["reason"])
        self.assertIn("已运行 2m", item["reason"])
        self.assertTrue(t77.exists())

    def test_bad_keep_config_fails_and_does_not_mark_cleaned(self):
        wt, _ = self._add_wt("wt-bad-keep", "task/badkeep", commit="x", merge=True)
        self._make_run("w-badkeep", wt, ticket=("owner/repo", 555))
        bad = self.tmp / "bad-keep.json"
        bad.write_text(json.dumps({"keep": "nope"}), encoding="utf-8")

        res = self._cli("cleanup", "--ticket", "owner/repo#555", "--apply", "--target", "main",
                        "--keep-config", str(bad), "--runs-dir", str(self.runs))
        self.assertEqual(res.returncode, 2)
        self.assertIn("Error:", res.stderr)
        self.assertIn("must be a list of strings", res.stderr)
        self.assertTrue(wt.exists())
        self.assertFalse((self.runs / "_tickets" / "cleanup_state.json").exists())

    def test_ship_cleanup_cleans_all_ticket_worktrees_and_temp_dir(self):
        wt_head, _ = self._add_wt("wt-head", "task/ship-88", commit="s", merge=True)
        wt_rev, _ = self._add_wt("wt-srev")
        wt_dirty, _ = self._add_wt("wt-sd", "task/ship-88-d", commit="d", merge=True)
        (wt_dirty / "k.txt").write_text("dirty", encoding="utf-8")
        t88 = self.temp_root / "compass" / "owner-repo-88" / "w-88"
        t88.mkdir(parents=True)
        self._make_run("w-88", wt_head, ticket=("owner/repo", 88), temp_dir=t88)
        self._make_run("rev-88", wt_rev, ticket=("owner/repo", 88), group="review")
        self._make_run("d-88", wt_dirty, ticket=("owner/repo", 88))
        with mock.patch("agy_task.ticket_cleanup.platform_ops.temp_dir", return_value=self.temp_root):
            line = cleanup_after_merge(self.repo, "main", "task/ship-88", tickets=["owner/repo#88"], runs_dir=self.runs)
        self.assertFalse(wt_head.exists() or wt_rev.exists() or t88.parent.exists())
        self.assertFalse(wt_dirty.exists())
        archive = self.runs / "_worktree-archive" / self.repo.name / wt_dirty.name / "changes.tar.gz"
        self.assertTrue(archive.is_file())
        self.assertNotIn("task/ship-88-d", self._git("branch", "--list", "task/ship-88-d").stdout)
        self.assertIn("owner-repo-88", line)
        self.assertIn("archived", line)

    def test_status_and_receipt_reminders(self):
        wt_closed, _ = self._add_wt("wt-c", "task/c10", commit="c", merge=False)
        wt_merged, sha = self._add_wt("wt-m", "task/m11", commit="m", merge=True)
        wt_open, _ = self._add_wt("wt-o", "task/o12", commit="o", merge=False)
        now = datetime.now(timezone.utc)
        assigned = self.temp_root / "compass" / "owner-repo-10" / "rv-dep-neon"
        assigned.mkdir(parents=True)
        (self.temp_root / "rv-dep-neon").mkdir()
        self._make_run("rv-dep-neon", wt_closed, ticket=("owner/repo", 10), temp_dir=assigned,
                       started_at=(now - timedelta(seconds=10)).isoformat(), ended_at=(now + timedelta(seconds=10)).isoformat())
        self._make_run("r-11", wt_merged, ticket=("owner/repo", 11), auto_commit=sha)
        self._make_run("r-12", wt_open, ticket=("owner/repo", 12))
        (self.runs / "_tickets").mkdir()
        (self.runs / "_tickets" / "owner__repo.json").write_text(json.dumps({
            "repo": "owner/repo", "tickets": [{"number": 10, "state": "closed"}, {"number": 12, "state": "open"}],
        }), encoding="utf-8")

        st = self._cli("status", "--runs-dir", str(self.runs))
        self.assertEqual(st.returncode, 0, st.stderr)
        self.assertIn("cleanup --ticket owner/repo#10 --abandon", st.stdout)
        self.assertIn("cleanup --ticket owner/repo#11 --apply", st.stdout)
        self.assertNotIn("cleanup --ticket owner/repo#12", st.stdout)

        # Second consecutive status must not spam identical reminders.
        st2 = self._cli("status", "--runs-dir", str(self.runs))
        self.assertEqual(st2.returncode, 0, st2.stderr)
        self.assertNotIn("cleanup --ticket owner/repo#10", st2.stdout)
        self.assertNotIn("cleanup --ticket owner/repo#11", st2.stdout)

        rc = self._cli("receipt", "--id", "rv-dep-neon", "--runs-dir", str(self.runs))
        self.assertEqual(rc.returncode, 0, rc.stderr)
        self.assertIn("Warning:", rc.stderr)
        self.assertIn("rv-dep-neon", rc.stderr)

    def test_a1_a2_protects_desktop_unregistered_failclosed_unread_and_starting_runs(self):
        wt_claude, _ = self._add_wt("desktop-br", "claude/session", commit="c", merge=True)
        wt_dot = self.repo / ".claude" / "worktrees" / "s1"
        wt_dot.parent.mkdir(parents=True)
        self._git("worktree", "add", "-b", "task/dot", str(wt_dot), "main")
        wt_unreg, _ = self._add_wt("wt-unreg", "task/unreg", commit="u", merge=True)
        wt_ok, _ = self._add_wt("wt-ok", "task/ok", commit="k", merge=True)
        self._make_run("r-claude", wt_claude, ticket=("owner/repo", 88))
        self._make_run("r-dot", wt_dot, ticket=("owner/repo", 88))
        self._make_run("r-ok", wt_ok, ticket=("owner/repo", 88))

        with mock.patch("agy_task.ticket_cleanup.platform_ops.temp_dir", return_value=self.temp_root):
            line = cleanup_after_merge(self.repo, "main", "task/unreg", tickets=["owner/repo#88"], runs_dir=self.runs)
        self.assertTrue(wt_claude.exists() and wt_dot.exists() and wt_unreg.exists())
        self.assertIn("claude/session", self._git("branch", "--list", "claude/session").stdout)
        self.assertFalse(wt_ok.exists())
        self.assertIn("not registered in ticket runs", line)

        # A2: fail-closed when process scanner returns None, unread receipt run, starting run without cwd.
        t31 = self.temp_root / "compass" / "owner-repo-31" / "rv-31"
        t31.mkdir(parents=True)
        (t31 / "findings.md").write_text("important", encoding="utf-8")
        self._make_run("rv-31", self.repo, ticket=("owner/repo", 31), group="review", receipt_read=False, temp_dir=t31)
        res_unread = run_ticket_cleanup(tickets=["owner/repo#31"], apply=True, target="main",
                                        runs_dir=self.runs, temp_root=self.temp_root, process_scanner=lambda: [])
        self.assertTrue((t31 / "findings.md").is_file() and res_unread["temp_items"][0]["action"] == "keep")

        t32 = self.temp_root / "compass" / "owner-repo-32" / "start-32"
        t32.mkdir(parents=True)
        (self.runs / "start-32").mkdir()
        (self.runs / "start-32" / "run.json").write_text(json.dumps({
            "run_id": "start-32", "temp_dir": str(t32), "ticket_links": [{"repo": "owner/repo", "number": 32}],
        }), encoding="utf-8")
        run_ticket_cleanup(tickets=["owner/repo#32"], apply=True, target="main",
                           runs_dir=self.runs, temp_root=self.temp_root, process_scanner=lambda: [])
        self.assertTrue(t32.exists())

        t33 = self.temp_root / "compass" / "owner-repo-33" / "done-33"
        t33.mkdir(parents=True)
        self._make_run("done-33", self.repo, ticket=("owner/repo", 33), temp_dir=t33)
        res_none = run_ticket_cleanup(tickets=["owner/repo#33"], apply=True, target="main",
                                      runs_dir=self.runs, temp_root=self.temp_root, process_scanner=lambda: None)
        self.assertTrue(t33.exists() and res_none["temp_items"][0]["action"] == "keep")

    def test_a3_a4_stale_local_main_fetch_branch_delete_and_ship_from_linked_wt(self):
        remote = self.tmp / "remote.git"
        subprocess.run(["git", "init", "--bare", "-b", "main", str(remote)], check=True, capture_output=True)
        self._git("remote", "add", "origin", str(remote))
        self._git("push", "-q", "origin", "main")
        wt_m, sha_m = self._add_wt("wt-m20", "task/m20", commit="m20", merge=False)
        wt_s, sha_s = self._add_wt("wt-s21", "task/s21", commit="s21", merge=False)
        wt_other, _ = self._add_wt("wt-other", "task/other", commit="o", merge=False)
        self._git("push", "-q", "origin", "task/m20", "task/s21")

        # Simulate remote GitHub merges via a second clone while local `main` stays stale!
        clone = self.tmp / "remote-clone"
        subprocess.run(["git", "clone", "-q", str(remote), str(clone)], check=True, capture_output=True)
        for cmd in (["config", "user.name", "GH"], ["config", "user.email", "gh@example.com"],
                    ["merge", "--no-ff", "origin/task/m20", "-m", "gh merge 20"],
                    ["merge", "--no-ff", "origin/task/s21", "-m", "gh merge 21"], ["push", "-q", "origin", "main"]):
            self._git(*cmd, cwd=clone)

        self._make_run("r-20", wt_m, ticket=("owner/repo", 20), auto_commit=sha_m)
        self._make_run("r-21", wt_s, ticket=("owner/repo", 21), auto_commit=sha_s)

        # A3: status fetches origin and reminds even though local `main` is stale.
        st = self._cli("status", "--runs-dir", str(self.runs))
        self.assertIn("cleanup --ticket owner/repo#20 --apply", st.stdout)
        res20 = self._cli("cleanup", "--ticket", "owner/repo#20", "--apply", "--runs-dir", str(self.runs))
        self.assertEqual(res20.returncode, 0, res20.stderr)
        self.assertFalse(wt_m.exists())
        self.assertNotIn("task/m20", self._git("branch", "--list", "task/m20").stdout)

        # A4: run ship cleanup FROM inside linked worktree `wt_s` while local `main` is stale.
        prev_cwd = os.getcwd()
        try:
            os.chdir(wt_s)
            with mock.patch("agy_task.ticket_cleanup.platform_ops.temp_dir", return_value=self.temp_root):
                line = cleanup_after_merge(wt_s, "main", "task/s21", tickets=["owner/repo#21"],
                                           runs_dir=self.runs, head_sha=sha_s)
            self.assertEqual(Path(os.getcwd()).resolve(), self.repo.resolve())
        finally:
            os.chdir(prev_cwd)
        self.assertFalse(wt_s.exists())
        self.assertNotIn("task/s21", self._git("branch", "--list", "task/s21").stdout)
        self.assertTrue(wt_other.exists())
        self.assertIn("task/other", line)

    def test_cleanup_discovers_unregistered_tempdir_and_number_token_worktrees(self):
        t654 = self.temp_root / "compass" / "owner-repo-654"
        inside = t654 / "rv1" / "base"
        inside.parent.mkdir(parents=True)
        self._git("worktree", "add", "-b", "task/rv1-inner", str(inside), "main")
        by_name = self.tmp / "fix-654"
        self._git("worktree", "add", "-b", "task/fix-654", str(by_name), "main")
        by_dir = self.tmp / "wt-654-dir"
        self._git("worktree", "add", "--detach", str(by_dir), "main")
        locked = self.tmp / "wt-fix-654-locked"
        self._git("worktree", "add", "-b", "task/fix-654-locked", str(locked), "main")
        self._git("worktree", "lock", str(locked))
        kept_a = self.tmp / "wt-t6540"
        self._git("worktree", "add", "-b", "t6540", str(kept_a), "main")
        kept_b = self.tmp / "wt-t1654"
        self._git("worktree", "add", "-b", "t1654", str(kept_b), "main")
        wt_run, _ = self._add_wt("wt-run-654", "task/654-run", commit="r", merge=True)
        self._make_run("run-654", wt_run, ticket=("owner/repo", 654))

        res = run_ticket_cleanup(tickets=["owner/repo#654"], apply=True, target="main",
                                 runs_dir=self.runs, temp_root=self.temp_root, process_scanner=lambda: [])
        self.assertEqual(res["exit_code"], 0)
        self.assertFalse(inside.exists() or by_name.exists() or by_dir.exists() or wt_run.exists())
        self.assertTrue(kept_a.exists() and kept_b.exists() and locked.exists())

    def test_cleanup_keeps_worktree_used_by_run_linked_to_another_ticket(self):
        shared = self.tmp / "wt-fix-654-shared"
        self._git("worktree", "add", "-b", "fix-654", str(shared), "main")
        self._make_run("run-700", shared, ticket=("owner/repo", 700))
        own, _ = self._add_wt("wt-own-654", "task/own-654")
        self._make_run("run-654", own, ticket=("owner/repo", 654))

        res = run_ticket_cleanup(tickets=["owner/repo#654"], apply=True, target="main",
                                 runs_dir=self.runs, temp_root=self.temp_root, process_scanner=lambda: [])
        self.assertEqual(res["exit_code"], 0)
        self.assertTrue(shared.exists())
        self.assertFalse(own.exists())

    def _ship(self, head: str, tickets: list[str], keep: bool = False) -> str:
        with mock.patch("agy_task.ticket_cleanup.platform_ops.temp_dir", return_value=self.temp_root), \
                mock.patch("agy_task.ship_cleanup._repo_slug", return_value=None):
            return cleanup_after_merge(
                self.repo, "main", head, tickets=tickets, runs_dir=self.runs, keep_ticket_temp=keep,
            )

    def test_ship_cleanup_keep_ticket_open_keeps_other_card_worktree(self):
        card1, _ = self._add_wt("t654a", "t654a", commit="card1", merge=True)
        self._make_run("run-654a", card1, ticket=("owner/repo", 654))
        card2, _ = self._add_wt("t654b", "t654b", commit="card2 wip", merge=False)
        self._make_run("run-654b", card2, ticket=("owner/repo", 654))

        self._ship("t654a", ["owner/repo#654"], keep=True)

        self.assertFalse(card1.exists())
        self.assertTrue(card2.exists())

    def test_ship_cleanup_keeps_registered_worktree_shared_with_other_ticket(self):
        topic, _ = self._add_wt("sbs-topic", "topic", commit="topic wip", merge=False)
        self._make_run("run-654", topic, ticket=("owner/repo", 654))
        self._make_run("run-700", topic, ticket=("owner/repo", 700))

        self._ship("topic", ["owner/repo#654"])

        self.assertTrue(topic.exists())

    def test_cleanup_name_rule_ignores_other_ticket_temp_dir(self):
        own, _ = self._add_wt("t654", "t654", commit="own", merge=True)
        self._make_run("run-654", own, ticket=("owner/repo", 654))
        rv546 = self.temp_root / "compass" / "owner-repo-546" / "rv546-2"
        rv546.mkdir(parents=True)
        base = rv546 / "wt-4d654d1c"
        self._git("worktree", "add", "--detach", str(base), "main")
        review_wt, _ = self._add_wt("rv546", None)
        self._make_run("run-546", review_wt, ticket=("owner/repo", 546), status="RUNNING",
                       has_result=False, temp_dir=rv546)

        self._ship("t654", ["owner/repo#654"])

        self.assertFalse(own.exists())
        self.assertTrue(base.exists())

    def test_abandon_archives_commits_and_changes_and_stops_future_reminders(self):
        import tarfile
        wt_ab, sha_ab = self._add_wt("wt-ab", "task/ab40", commit="wip-commit", merge=False)
        (wt_ab / "base.txt").write_text("modified\n", encoding="utf-8")
        (wt_ab / "untracked.txt").write_text("new-data\n", encoding="utf-8")
        t40 = self.temp_root / "compass" / "owner-repo-40" / "w-40"
        t40.mkdir(parents=True)
        self._make_run("w-40", wt_ab, ticket=("owner/repo", 40), temp_dir=t40)
        (self.runs / "_tickets").mkdir(exist_ok=True)
        (self.runs / "_tickets" / "owner__repo.json").write_text(json.dumps({
            "repo": "owner/repo", "tickets": [{"number": 40, "state": "closed"}],
        }), encoding="utf-8")

        ab = self._cli("cleanup", "--ticket", "owner/repo#40", "--abandon", "--json", "--runs-dir", str(self.runs))
        self.assertEqual(ab.returncode, 0, ab.stderr)
        payload = json.loads(ab.stdout)
        item = payload["worktree_results"][0]["items"][0]
        self.assertEqual(item["action"], "removed")
        self.assertEqual(item["archive_branch"], "archive/task/ab40")
        self.assertEqual(self._git("rev-parse", "archive/task/ab40").stdout.strip(), sha_ab)
        self.assertNotIn("task/ab40\n", self._git("branch", "--list", "task/ab40").stdout)
        self.assertFalse(wt_ab.exists() or t40.parent.exists())
        bundle = Path(item["archive_dir"])
        self.assertTrue(bundle.is_file() and "_worktree-archive" in str(bundle))
        with tarfile.open(bundle, "r:gz") as tf:
            names = set(tf.getnames())
        self.assertTrue({"base.txt", "untracked.txt", "diff.patch"}.issubset(names))

        # Re-creating a leftover temp dir for same already-abandoned runs must not trigger reminder again.
        t40.mkdir(parents=True)
        st = self._cli("status", "--runs-dir", str(self.runs))
        self.assertNotIn("提醒:", st.stdout)


if __name__ == "__main__":
    unittest.main()
