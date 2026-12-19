"""Stop guard blocks this session's finished workers whose receipts are still unread."""

from concurrent.futures import ThreadPoolExecutor
import importlib.util
import json
import os
from pathlib import Path
import random
import shutil
import subprocess
import sys
import tempfile
import unittest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
HOOKS_DIR = Path(__file__).resolve().parent.parent / "user_hooks"


def _load_install():
    spec = importlib.util.spec_from_file_location(
        "stop_guard_unread_install", HOOKS_DIR / "install.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


install = _load_install()


class TestStopGuardUnread(unittest.TestCase):
    """The Stop hook only blocks unread finished runs from this session."""

    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_stop_unread_"))
        self.home = self.temp_dir / "home"
        self.runs = self.temp_dir / "runs"
        self.runs.mkdir()
        (self.home / ".claude" / "hooks").mkdir(parents=True)
        (self.home / ".local" / "bin").mkdir(parents=True)
        for name in install.SHELL_HOOKS:
            shutil.copy2(HOOKS_DIR / name, self.home / ".local" / "bin" / name)
        self.fake_pgrep = self._fake_pgrep()

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def make_run(self, run_id, session_id, status="RUNNING", *, result_status=None,
                 dismissed_turn=None, updated_at=None, runs_dir=None, group=None):
        """Write a run.json owned by session_id, optionally with a finished turn."""
        folder = Path(runs_dir or self.runs) / run_id
        folder.mkdir(parents=True)
        data = {
            "run_id": run_id, "latest_status": status, "parent_session_id": session_id,
            "turn_count": 1,
        }
        if group is not None:
            data["group"] = group
        if dismissed_turn is not None:
            data["dismissed"] = {"turn": dismissed_turn, "why": "checked"}
        if updated_at is not None:
            data["updated_at"] = updated_at
        (folder / "run.json").write_text(json.dumps(data), encoding="utf-8")
        if result_status is not None:
            turn_dir = folder / "turns" / "001"
            turn_dir.mkdir(parents=True)
            (turn_dir / "result.json").write_text(json.dumps({
                "status": result_status, "exit_code": 0, "response": "done",
            }), encoding="utf-8")
        return folder

    def _hook_env(self, **extra):
        drop = ("AGY_TASK_RUNS_DIR", "AGY_TASK_RUN_ID", "CLAUDE_CODE_SESSION_ID")
        env = {k: v for k, v in os.environ.items() if k not in drop}
        env["HOME"] = str(self.home)
        env["COMPASS_WATCH_RUNS_DIR"] = str(self.runs)
        env["CODING_COMPASS_TEST"] = "1"
        env["PYTHONPATH"] = str(SCRIPTS_DIR)
        env["PATH"] = self.fake_pgrep["PATH"]
        env["FAKE_PGREP_LINES"] = ""
        env.update(extra)
        return env

    def stop(self, session_id, active=False, **extra):
        payload = {"session_id": session_id, "stop_hook_active": active}
        script = self.home / ".local" / "bin" / install.STOP_GUARD
        res = subprocess.run(
            ["bash", str(script)], input=json.dumps(payload), capture_output=True,
            text=True, timeout=30, env=self._hook_env(**extra),
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        return json.loads(res.stdout) if res.stdout.strip() else None

    def _fake_pgrep(self):
        bindir = self.temp_dir / "fake-bin"
        bindir.mkdir(exist_ok=True)
        script = bindir / "pgrep"
        script.write_text(
            "#!/bin/sh\n"
            "[ -z \"$FAKE_PGREP_LINES\" ] && exit 0\n"
            "printf '%s\\n' \"$FAKE_PGREP_LINES\"\n",
            encoding="utf-8",
        )
        script.chmod(0o755)
        return {"PATH": f"{bindir}:{os.environ.get('PATH', '')}"}

    def _spawn_session_waiter(self, session_id):
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            env={**os.environ, "CLAUDE_CODE_SESSION_ID": session_id},
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        return proc

    def test_foreign_real_watcher_is_invisible_to_this_session_stop(self):
        other_runs = self.temp_dir / "other-runs"
        other_runs.mkdir()
        self.make_run("other-active", "this-session", status="RUNNING", runs_dir=other_runs)
        env = self._hook_env(
            COMPASS_WATCH_RUNS_DIR=str(other_runs), COMPASS_WATCH_POLL="0.05",
            COMPASS_WATCH_TIMEOUT="60",
        )
        proc = subprocess.Popen(
            ["bash", str(HOOKS_DIR / "compass-watch-all"), "this-session"], env=env,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
        )
        self.addCleanup(proc.stdout.close)
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        self.assertIn("watching", proc.stdout.readline())
        self.make_run("mine", "this-session", status="RUNNING")
        blocked = self.stop("this-session")
        self.assertEqual(blocked["decision"], "block")
        self.assertIn("mine", blocked["reason"])

    def test_random_sequences_follow_stop_guard_contract(self):
        rng = random.Random(507)
        waiter = self._spawn_session_waiter("rand-main")
        pgrep = self.fake_pgrep
        watch_script = HOOKS_DIR / "compass-watch-all"
        cases = []
        for index in range(200):
            runs = self.temp_dir / f"random-{index}" / "runs"
            runs.mkdir(parents=True)
            active = [f"a{index}-{n}" for n in range(rng.randint(0, 2))]
            finished = [f"u{index}-{n}" for n in range(rng.randint(0, 2))]
            other = [f"o{index}-{n}" for n in range(rng.randint(0, 2))]
            for run_id in active:
                self.make_run(run_id, "rand-main", status=rng.choice([
                    "RUNNING", "WAITING_QUOTA", "DISPATCHED", "QUEUED", "PENDING", "STARTING",
                ]), runs_dir=runs)
            unread = []
            for run_id in finished:
                status = rng.choice(["BLOCKED", "SUCCESS", "PARTIAL", "ERROR"])
                handling = rng.choice(["unread", "read", "dismissed"])
                self.make_run(run_id, "rand-main", status=status, result_status=status,
                              dismissed_turn=1 if handling == "dismissed" else None,
                              runs_dir=runs)
                if handling == "read":
                    (runs / run_id / "receipt_read.json").write_text(
                        json.dumps({"turn": 1}), encoding="utf-8"
                    )
                elif handling == "unread":
                    unread.append(run_id)
            for run_id in other:
                if rng.random() < 0.5:
                    self.make_run(run_id, "other-session", status="RUNNING", runs_dir=runs)
                else:
                    self.make_run(run_id, "other-session", status="BLOCKED",
                                  result_status="BLOCKED", runs_dir=runs)

            cover = rng.choice(["none", "none", "wait", "watch", "both"])
            has_wait = cover in ("wait", "both")
            has_watch = cover in ("watch", "both")
            lines = []
            if has_wait:
                lines.append(f"{waiter.pid} python3 agy-task.py wait")
            if has_watch:
                lines.append(f"{waiter.pid} bash {watch_script} rand-main")
            active_uncovered = bool(active) and not has_wait and not has_watch
            if has_watch:
                expected = "allow"
            elif active_uncovered or unread:
                expected = "warn" if rng.random() < 0.5 else "block"
            else:
                expected = "allow"
            cases.append((index, runs, active, unread, other, expected,
                          active_uncovered, "\n".join(lines)))

        def process_unread(runs, unread):
            for run_id in unread:
                (runs / run_id / "receipt_read.json").write_text(
                    json.dumps({"turn": 1}), encoding="utf-8"
                )

        def mount_watch(runs):
            env = self._hook_env(
                COMPASS_WATCH_RUNS_DIR=str(runs), COMPASS_WATCH_POLL="0.05",
                COMPASS_WATCH_TIMEOUT="60",
            )
            proc = subprocess.Popen(
                ["bash", str(watch_script), "rand-main"], env=env,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
            )
            return proc, proc.stdout.readline()

        def stop_again(runs, active, lines):
            return self.stop(
                "rand-main", active=active, COMPASS_WATCH_RUNS_DIR=str(runs),
                PATH=pgrep["PATH"], FAKE_PGREP_LINES="\n".join(lines),
            )

        def run_case(case):
            index, runs, active, unread, other, expected, active_uncovered, lines = case
            first = stop_again(runs, expected == "warn", [lines] if lines else [])
            if expected == "allow":
                self.assertIsNone(first, f"case {index} should allow")
                return
            if expected == "warn":
                self.assertNotIn("decision", first, f"case {index}")
                self.assertIn("systemMessage", first, f"case {index}")
                return
            self.assertEqual(first["decision"], "block", f"case {index}")
            reason = first["reason"]
            if active_uncovered:
                for run_id in active:
                    self.assertIn(run_id, reason, f"active id missing in case {index}")
                self.assertIn("run_in_background", reason, f"active action missing in case {index}")
                self.assertIn("compass-watch-all", reason, f"active action missing in case {index}")
            if unread:
                for run_id in unread:
                    self.assertIn(run_id, reason, f"unread id missing in case {index}")
                self.assertIn("receipt", reason, f"unread action missing in case {index}")
                self.assertIn("dismiss", reason, f"unread action missing in case {index}")
                self.assertIn("--runs-dir", reason, f"runs-dir missing in case {index}")
                self.assertIn(str(runs), reason, f"runs path missing in case {index}")
            for run_id in other:
                self.assertNotIn(run_id, reason, f"other-session id leaked in case {index}")
            if unread and active_uncovered:
                self.assertIn("先处理未读", reason, f"case {index}")
                self.assertIn("最后再挂等待", reason, f"case {index}")
                unread_pos = reason.index("先处理未读")
                wait_pos = reason.index("最后再挂等待")
                self.assertLess(unread_pos, wait_pos, f"case {index} keeps unread before wait")

            mounted = None
            mounted_line = ""
            try:
                if active_uncovered and not unread:
                    mounted, line = mount_watch(runs)
                elif unread:
                    process_unread(runs, unread)
                    if active_uncovered:
                        mounted, line = mount_watch(runs)
                if mounted is not None and mounted.poll() is None:
                    mounted_line = f"{mounted.pid} bash {watch_script} rand-main"
                second = stop_again(runs, True, ([lines] if lines else []) + ([mounted_line] if mounted_line else []))
                self.assertIsNone(second, f"case {index} should end after following the prompt")
                if active_uncovered:
                    self.assertIsNotNone(mounted, f"case {index} mounted no waiter")
                    self.assertIsNone(mounted.poll(), f"case {index} waiter exited early")
            finally:
                if mounted is not None:
                    mounted.kill()
                    mounted.wait(timeout=5)
                    mounted.stdout.close()

        with ThreadPoolExecutor(max_workers=8) as pool:
            futures = [pool.submit(run_case, case) for case in cases]
            for future in futures:
                future.result()

    def test_unread_finished_worker_blocks_the_stop(self):
        self.make_run("done-blocked", "this-session", status="BLOCKED", result_status="BLOCKED")
        blocked = self.stop("this-session")
        self.assertEqual(blocked["decision"], "block")
        self.assertIn("done-blocked", blocked["reason"])
        self.assertIn("receipt", blocked["reason"])
        self.assertIn("dismiss", blocked["reason"])
        self.assertIn("--runs-dir", blocked["reason"])
        self.assertIn(str(self.runs), blocked["reason"])

    def test_mixed_active_and_unread_blocks_with_both_actions(self):
        self.make_run("active-run", "this-session", status="RUNNING")
        self.make_run("done-blocked", "this-session", status="BLOCKED", result_status="BLOCKED")
        blocked = self.stop("this-session")
        self.assertEqual(blocked["decision"], "block")
        self.assertIn("active-run", blocked["reason"])
        self.assertIn("done-blocked", blocked["reason"])
        self.assertIn("run_in_background", blocked["reason"])
        self.assertIn("compass-watch-all", blocked["reason"])
        self.assertIn("receipt", blocked["reason"])
        self.assertIn("dismiss", blocked["reason"])
        self.assertIn("先处理未读", blocked["reason"])
        self.assertIn("最后再挂等待", blocked["reason"])
        self.assertLess(blocked["reason"].index("先处理未读"),
                        blocked["reason"].index("最后再挂等待"))
        self.assertIn("挂等待必须是本轮最后一步", blocked["reason"])

        (self.runs / "done-blocked" / "receipt_read.json").write_text(
            json.dumps({"turn": 1}), encoding="utf-8"
        )
        warned = self.stop("this-session", active=True)
        self.assertNotIn("decision", warned)
        self.assertIn("systemMessage", warned)

    def test_read_or_dismissed_unread_worker_allows_the_stop(self):
        self.make_run("done-read", "this-session", status="SUCCESS", result_status="SUCCESS")
        (self.runs / "done-read" / "receipt_read.json").write_text(
            json.dumps({"turn": 1}), encoding="utf-8"
        )
        self.assertIsNone(self.stop("this-session"))
        self.make_run("done-dismissed", "this-session", status="BLOCKED",
                      result_status="BLOCKED", dismissed_turn=1)
        self.assertIsNone(self.stop("this-session"))

    def test_other_session_unread_worker_does_not_block(self):
        self.make_run("theirs", "other-session", status="BLOCKED", result_status="BLOCKED")
        self.assertIsNone(self.stop("this-session"))

    def test_stop_hook_active_warns_only_for_unread(self):
        self.make_run("done-blocked", "this-session", status="BLOCKED", result_status="BLOCKED")
        warned = self.stop("this-session", active=True)
        self.assertNotIn("decision", warned)
        self.assertIn("done-blocked", warned["systemMessage"])
        self.assertIn("已交卷但回执未读", warned["systemMessage"])

    def test_expired_unread_worker_does_not_block(self):
        self.make_run("done-old", "this-session", status="BLOCKED", result_status="BLOCKED",
                      updated_at="2000-01-01T00:00:00+00:00")
        self.assertIsNone(self.stop("this-session", COMPASS_WATCH_UNREAD_MAX_AGE="60"))

    def test_installed_stop_guard_blocks_unread_run(self):
        install.install(self.home)
        module = self.home / ".local" / "lib" / "compass" / "compass_unread.py"
        self.assertEqual(module.read_bytes(),
                         (SCRIPTS_DIR / "compass_unread.py").read_bytes())
        self.make_run("installed-blocked", "this-session", status="BLOCKED",
                      result_status="BLOCKED")
        blocked = self.stop("this-session")
        self.assertEqual(blocked["decision"], "block")
        self.assertIn("installed-blocked", blocked["reason"])

    def _spawn_session_process(self, session_id, *cmdline):
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)", *cmdline],
            env={**os.environ, "CLAUDE_CODE_SESSION_ID": session_id},
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        return proc

    @unittest.skipUnless(os.path.isdir("/proc") and shutil.which("pgrep"),
                         "needs real pgrep and /proc to see a live command")
    def test_live_background_wait_process_is_recognized(self):
        self.make_run("active-wait", "this-session", status="RUNNING")
        self._spawn_session_process(
            "this-session", "agy-task.py", "wait", "--id", "active-wait",
        )
        stopped = self.stop("this-session", PATH=os.environ.get("PATH", ""))
        self.assertIsNone(stopped)

    @unittest.skipUnless(os.path.isdir("/proc") and shutil.which("pgrep"),
                         "needs real pgrep and /proc to see a live command")
    def test_live_roundtable_process_is_recognized(self):
        self.make_run("active-roundtable-seat", "this-session", status="RUNNING")
        self._spawn_session_process(
            "this-session", "agy-task.py", "roundtable", "--id", "rt-live",
        )
        stopped = self.stop("this-session", PATH=os.environ.get("PATH", ""))
        self.assertIsNone(stopped)

    @unittest.skipUnless(os.path.isdir("/proc") and shutil.which("pgrep"),
                         "needs real pgrep and /proc to see a live command")
    def test_live_roundtable_covers_its_own_unread_seat(self):
        self.make_run("rt-live-r1-1-alpha", "this-session", status="SUCCESS",
                      result_status="SUCCESS", group="roundtable")
        self.make_run("rt-live-r1-2-beta", "this-session", status="RUNNING",
                      group="roundtable")
        proc = self._spawn_session_process(
            "this-session", "agy-task.py", "roundtable", "--id", "rt-live",
        )
        self.assertIsNone(self.stop("this-session", PATH=os.environ.get("PATH", "")))

        proc.kill()
        proc.wait(timeout=5)
        blocked = self.stop("this-session", PATH=os.environ.get("PATH", ""))
        self.assertEqual(blocked["decision"], "block")
        self.assertIn("rt-live-r1-1-alpha", blocked["reason"])
        self.assertIn("receipt", blocked["reason"])

    @unittest.skipUnless(os.path.isdir("/proc") and shutil.which("pgrep"),
                         "needs real pgrep and /proc to see a live command")
    def test_live_roundtable_does_not_cover_an_unrelated_unread_seat(self):
        self.make_run("rt-live-r1-1-alpha", "this-session", status="SUCCESS",
                      result_status="SUCCESS", group="roundtable")
        self.make_run("rt-live-r1-2-beta", "this-session", status="RUNNING",
                      group="roundtable")
        self.make_run("rt-other-r1-1-alpha", "this-session", status="SUCCESS",
                      result_status="SUCCESS", group="roundtable")
        proc = self._spawn_session_process(
            "this-session", "agy-task.py", "roundtable", "--id", "rt-live",
        )
        blocked = self.stop("this-session", PATH=os.environ.get("PATH", ""))
        self.assertEqual(blocked["decision"], "block")
        self.assertIn("rt-other-r1-1-alpha", blocked["reason"])
        self.assertNotIn("rt-live-r1-1-alpha", blocked["reason"])

    @unittest.skipUnless(os.path.isdir("/proc") and shutil.which("pgrep"),
                         "needs real pgrep and /proc to see a live command")
    def test_live_roundtable_without_id_covers_its_active_group(self):
        self.make_run("rt-noid-r1-1-alpha", "this-session", status="SUCCESS",
                      result_status="SUCCESS", group="roundtable")
        self.make_run("rt-noid-r1-2-beta", "this-session", status="RUNNING",
                      group="roundtable")
        self._spawn_session_process("this-session", "agy-task.py", "roundtable")
        self.assertIsNone(self.stop("this-session", PATH=os.environ.get("PATH", "")))


if __name__ == "__main__":
    unittest.main()
