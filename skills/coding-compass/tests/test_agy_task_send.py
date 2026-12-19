"""Tests for `agy-task.py send` runtime steering and wait/runner integration."""

import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

TESTS_DIR = Path(__file__).resolve().parent
SCRIPTS_DIR = TESTS_DIR.parent / "scripts"
for _p in (SCRIPTS_DIR, TESTS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

try:
    from .helpers import create_running_run, run_cli, spawn_cmd
except ImportError:
    from helpers import create_running_run, run_cli, spawn_cmd

import platform_process
from agy_task.commands import send_cmd
from agy_task.wait import check_run_done

AGY_TASK_PY = SCRIPTS_DIR / "agy-task.py"

_FAKE_STEER_AGY = '''import json, os, signal, sys, time
from pathlib import Path

args = sys.argv[1:]
cid = args[args.index("--conversation") + 1] if "--conversation" in args else "conv-steer-1"
prompt = args[args.index("-p") + 1] if "-p" in args else ""
state_dir = Path(os.environ["FAKE_STEER_STATE"])
log_path = state_dir / "calls.json"
calls = json.loads(log_path.read_text(encoding="utf-8")) if log_path.exists() else []
calls.append({"cid": cid, "prompt": prompt, "args": args})
log_path.write_text(json.dumps(calls, ensure_ascii=False), encoding="utf-8")

def on_sigint(signum, frame):
    print(json.dumps({"event": "result", "result": {"conversation_id": cid, "status": "ERROR", "response": "", "error": "interrupted"}}), flush=True)
    sys.stderr.write("error: interrupted\\n")
    sys.exit(1)

signal.signal(signal.SIGINT, on_sigint)
print(json.dumps({"event": "init", "conversation_id": cid}), flush=True)
if len(calls) == 1:
    (state_dir / "turn1_started").write_text("1", encoding="utf-8")
    wait_for = os.environ.get("FAKE_STEER_MODE", "queue")
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        if wait_for == "queue" and (state_dir / "release_turn1").exists():
            break
        time.sleep(0.02)
print(json.dumps({"event": "result", "result": {"conversation_id": cid, "status": "SUCCESS", "response": f"turn-{len(calls)}: {prompt}"}}), flush=True)
'''


def _wait_until(predicate, timeout: float = 5.0) -> bool:
    import time
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


class TestAgyTaskSend(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_send_"))
        self.runs_dir = self.temp_dir / "runs"
        self.workspace = self.temp_dir / "ws"
        self.state_dir = self.temp_dir / "state"
        for d in (self.runs_dir, self.workspace, self.state_dir):
            d.mkdir(parents=True, exist_ok=True)
        self.fake_agy = self.temp_dir / "fake_agy.py"
        self.fake_agy.write_text(_FAKE_STEER_AGY, encoding="utf-8")
        self.brief_file = self.workspace / "brief.md"
        self.brief_file.write_text(
            "## Goal\nTest send\n## Current state\nBaseline: 7504d6a\n"
            "## Completion criteria\n- ok\n## Validation\nbreadth: smallest\n",
            encoding="utf-8",
        )
        self.orig_env = os.environ.copy()
        os.environ["AGY_BIN"] = str(self.fake_agy)
        os.environ["FAKE_STEER_STATE"] = str(self.state_dir)
        os.environ["CODING_COMPASS_TEST"] = "1"
        os.environ.pop("AGY_TASK_RUN_ID", None)

    def tearDown(self) -> None:
        os.environ.clear()
        os.environ.update(self.orig_env)
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def _make_live_run(self, run_id: str, *, agent: str = "agy", status: str = "RUNNING") -> Path:
        tdir = create_running_run(self.runs_dir, run_id)
        rj = self.runs_dir / run_id / "run.json"
        data = json.loads(rj.read_text(encoding="utf-8"))
        data.update({"agent": agent, "backend": agent, "latest_status": status,
                     "host_pid": os.getpid(), "host_create_time": platform_process.process_create_time(os.getpid())})
        rj.write_text(json.dumps(data), encoding="utf-8")
        return tdir

    def _spawn_worker(self, run_id: str, mode: str) -> subprocess.Popen[str]:
        env = os.environ.copy()
        env["FAKE_STEER_MODE"] = mode
        cmd = spawn_cmd(
            id=run_id, brief=self.brief_file, cwd=self.workspace,
            runs_dir=self.runs_dir, why="test send", group="smoke",
            no_guard=True, no_account_check=True, no_brief_check=True, no_reply_contract=True,
        )
        return subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def test_send_queue_double_append_preserves_order_and_wait_waits_for_turn2(self) -> None:
        run_id = "send-queue-1"
        host = self._spawn_worker(run_id, "queue")
        wait_proc = None
        try:
            run_dir = self.runs_dir / run_id
            self.assertTrue(_wait_until(lambda: (self.state_dir / "turn1_started").exists()))
            self.assertTrue(_wait_until(lambda: (run_dir / "turns" / "001" / "pid").is_file()))

            wait_proc = subprocess.Popen(
                [sys.executable, str(AGY_TASK_PY), "wait", "--id", run_id,
                 "--runs-dir", str(self.runs_dir), "--poll", "0.05", "--no-watch", "--timeout", "10s"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            with mock.patch.object(send_cmd.time, "time_ns", return_value=1763150000000000000):
                r1 = run_cli(["send", "--id", run_id, "--text", "第一条补充", "--why", "add rule 1",
                              "--mode", "queue", "--runs-dir", str(self.runs_dir)])
                self.assertEqual(r1.returncode, 0, r1.stderr)
                msg2 = self.workspace / "msg2.md"
                msg2.write_text("第二条规则\n", encoding="utf-8")
                r2 = run_cli(["send", "--id", run_id, "--message", str(msg2), "--why", "add rule 2",
                              "--mode", "queue", "--runs-dir", str(self.runs_dir)])
                self.assertEqual(r2.returncode, 0, r2.stderr)
            steer_files = sorted((run_dir / "steer").glob("*.md"))
            self.assertEqual(len(steer_files), 2)

            (self.state_dir / "release_turn1").write_text("go", encoding="utf-8")
            wait_out, wait_err = wait_proc.communicate(timeout=10)
            self.assertEqual(wait_proc.returncode, 0, wait_err)
            self.assertIn("turns/002/result.json", wait_out.replace("\\", "/"))
            _, host_err = host.communicate(timeout=5)
            self.assertEqual(host.returncode, 0, host_err)

            self.assertEqual((run_dir / "turns" / "002" / "brief.md").read_text(encoding="utf-8"), "第一条补充\n\n第二条规则")
            self.assertEqual(list((run_dir / "steer").glob("*.md")), [])
            calls = json.loads((self.state_dir / "calls.json").read_text(encoding="utf-8"))
            self.assertEqual(len(calls), 2)
            self.assertIn("--conversation", calls[1]["args"])
            self.assertEqual(calls[1]["cid"], calls[0]["cid"])

            rec = subprocess.run(
                [sys.executable, str(AGY_TASK_PY), "receipt", "--id", run_id, "--response", "--runs-dir", str(self.runs_dir)],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(rec.returncode, 0, rec.stderr)
            self.assertIn("turn-2: 第一条补充", rec.stdout)
            dec_files = list((self.runs_dir / "_plans").glob("*/decisions.jsonl"))
            self.assertEqual(len(dec_files), 1)
            self.assertIn("add rule 2", dec_files[0].read_text(encoding="utf-8"))
        finally:
            if wait_proc:
                if wait_proc.poll() is None:
                    wait_proc.kill()
                wait_proc.communicate()
            if host.poll() is None:
                host.kill()
            host.communicate()

    @unittest.skipIf(sys.platform == "win32", "SIGINT process-group delivery is POSIX-only")
    def test_send_interrupt_stops_turn1_and_continues_turn2_with_same_cid(self) -> None:
        run_id = "send-int-1"
        host = self._spawn_worker(run_id, "interrupt")
        try:
            run_dir = self.runs_dir / run_id
            self.assertTrue(_wait_until(lambda: (self.state_dir / "turn1_started").exists()))
            self.assertTrue(_wait_until(lambda: (run_dir / "turns" / "001" / "pid").is_file()))

            res = run_cli(["send", "--id", run_id, "--text", "立刻改方向", "--why", "steer now",
                           "--runs-dir", str(self.runs_dir)])
            self.assertEqual(res.returncode, 0, res.stderr)
            _, host_err = host.communicate(timeout=10)
            self.assertEqual(host.returncode, 0, host_err)

            t1 = json.loads((run_dir / "turns" / "001" / "result.json").read_text(encoding="utf-8"))
            t2 = json.loads((run_dir / "turns" / "002" / "result.json").read_text(encoding="utf-8"))
            self.assertEqual((t1["status"], t1["error"]), ("ERROR", "interrupted"))
            self.assertEqual(t2["status"], "SUCCESS")
            self.assertEqual((run_dir / "turns" / "002" / "brief.md").read_text(encoding="utf-8"), "立刻改方向")
            self.assertEqual(t2["conversation_id"], t1["conversation_id"])
            self.assertEqual(list((run_dir / "steer").glob("*.md")), [])
        finally:
            if host.poll() is None:
                host.kill()
            host.communicate()

        tdir = self._make_live_run("same-pgid")
        (tdir / "pid").write_text("43210\n", encoding="utf-8")
        run_dir = self.runs_dir / "same-pgid"
        run_data = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
        host_pid = run_data["host_pid"]

        def _fake_getpgid(p: int) -> int:
            return 555 if p in (host_pid, 43210) else 111

        with (mock.patch.object(send_cmd.os, "getpgid", side_effect=_fake_getpgid, create=True),
              mock.patch.object(send_cmd.os, "killpg", create=True) as mock_killpg,
              mock.patch.object(send_cmd.os, "kill") as mock_kill):
            send_cmd._interrupt_worker(run_dir, run_data)
        mock_killpg.assert_not_called()
        mock_kill.assert_called_once_with(43210, signal.SIGINT)

        with (mock.patch.object(send_cmd.os, "getpgid", side_effect=[OSError("no host"), 777], create=True),
              mock.patch.object(send_cmd.os, "killpg", create=True) as mock_killpg,
              mock.patch.object(send_cmd.os, "kill") as mock_kill):
            send_cmd._interrupt_worker(run_dir, run_data)
        mock_killpg.assert_not_called()
        mock_kill.assert_called_once_with(43210, signal.SIGINT)

    def test_send_rejections_return_exit_2_with_resume_hint(self) -> None:
        r_missing = run_cli(["send", "--id", "no-such-run", "--text", "hi", "--why", "w", "--runs-dir", str(self.runs_dir)])
        self.assertEqual(r_missing.returncode, 2)
        self.assertIn("resume", r_missing.stderr)

        for agent in ("codex", "pi", "commandcode"):
            self._make_live_run(f"non-agy-{agent}", agent=agent)
            res = run_cli(["send", "--id", f"non-agy-{agent}", "--text", "hi", "--why", "w", "--runs-dir", str(self.runs_dir)])
            self.assertEqual(res.returncode, 2)
            self.assertIn("resume", res.stderr)

        self._make_live_run("done-run", status="SUCCESS")
        r_done = run_cli(["send", "--id", "done-run", "--text", "hi", "--why", "w", "--runs-dir", str(self.runs_dir)])
        self.assertEqual(r_done.returncode, 2)
        self.assertIn("resume", r_done.stderr)

        self._make_live_run("dead-host")
        rj = self.runs_dir / "dead-host" / "run.json"
        data = json.loads(rj.read_text(encoding="utf-8"))
        data["host_create_time"] = data["host_create_time"] + 123.0
        rj.write_text(json.dumps(data), encoding="utf-8")
        r_dead = run_cli(["send", "--id", "dead-host", "--text", "hi", "--why", "w", "--runs-dir", str(self.runs_dir)])
        self.assertEqual(r_dead.returncode, 2)
        self.assertIn("resume", r_dead.stderr)

        self._make_live_run("win-run")
        self.assertEqual(run_cli(["send", "--id", "win-run", "--text", "  ", "--why", "w", "--runs-dir", str(self.runs_dir)]).returncode, 2)
        self.assertEqual(run_cli(["send", "--id", "win-run", "--text", "hi", "--why", " ", "--runs-dir", str(self.runs_dir)]).returncode, 2)
        with (mock.patch.object(send_cmd.sys, "platform", "win32"),
              mock.patch.object(send_cmd, "host_is_alive", return_value=True)):
            r_int = run_cli(["send", "--id", "win-run", "--text", "hi", "--why", "w", "--runs-dir", str(self.runs_dir)])
            self.assertEqual(r_int.returncode, 2)
            self.assertIn("--mode queue", r_int.stderr)
            r_q = run_cli(["send", "--id", "win-run", "--text", "hi", "--why", "w", "--mode", "queue", "--runs-dir", str(self.runs_dir)])
            self.assertEqual(r_q.returncode, 0, r_q.stderr)

        orig_write = send_cmd.write_steer

        def _race(action: str, out: list[str | None] | None = None):
            def _wrapped(rdir: Path, txt: str) -> Path:
                p = orig_write(rdir, txt)
                d = json.loads((rdir / "run.json").read_text(encoding="utf-8"))
                d["latest_status"] = "SUCCESS"
                (rdir / "run.json").write_text(json.dumps(d), encoding="utf-8")
                if action == "consume" and out is not None:
                    out.append(send_cmd.consume_steer(rdir, rdir / "turns" / "002"))
                return p
            return _wrapped

        self._make_live_run("race-lost")
        with mock.patch.object(send_cmd, "write_steer", side_effect=_race("keep")):
            r_lost = run_cli(["send", "--id", "race-lost", "--text", "hi", "--why", "w", "--mode", "queue", "--runs-dir", str(self.runs_dir)])
        self.assertEqual(r_lost.returncode, 2)
        self.assertIn("resume", r_lost.stderr)
        lost_dir = self.runs_dir / "race-lost"
        self.assertEqual(list((lost_dir / "steer").glob("*.md")), [])
        self.assertIsNone(send_cmd.consume_steer(lost_dir, lost_dir / "turns" / "002"))
        self.assertFalse((lost_dir / "turns" / "002").exists())

        self._make_live_run("race-taken")
        consumed: list[str | None] = []
        with mock.patch.object(send_cmd, "write_steer", side_effect=_race("consume", consumed)):
            r_taken = run_cli(["send", "--id", "race-taken", "--text", "hi", "--why", "w", "--runs-dir", str(self.runs_dir)])
        self.assertEqual(r_taken.returncode, 0, r_taken.stderr)
        self.assertEqual(consumed, ["hi"])
        self.assertTrue((self.runs_dir / "race-taken" / "turns" / "002").is_dir())

        race_dir = self.runs_dir / "race-unlink-before-claim"
        self._make_live_run("race-unlink-before-claim")
        p_late = orig_write(race_dir, "late")
        orig_replace = send_cmd.os.replace

        def _unlink_before_claim(src: Path, dst: Path) -> None:
            if src == p_late and p_late.exists():
                p_late.unlink()
            orig_replace(src, dst)

        with mock.patch.object(send_cmd.os, "replace", side_effect=_unlink_before_claim):
            self.assertIsNone(send_cmd.consume_steer(race_dir, race_dir / "turns" / "002"))
        self.assertFalse((race_dir / "turns" / "002").exists())
        self.assertEqual(list((race_dir / "steer").rglob("*.md")), [])

    def test_check_run_done_waits_for_steer_only_while_host_alive(self) -> None:
        tdir = self._make_live_run("wait-steer")
        run_dir = self.runs_dir / "wait-steer"
        res_file = tdir / "result.json"
        res_file.write_text(json.dumps({"status": "SUCCESS"}), encoding="utf-8")
        steer_p = send_cmd.write_steer(run_dir, "next")

        orig_iterdir = Path.iterdir

        def _racing_iterdir(path_self: Path):
            if path_self == run_dir / "turns":
                (run_dir / "turns" / "002").mkdir(exist_ok=True)
                for f in (run_dir / "steer").rglob("*.md"):
                    f.unlink()
            return orig_iterdir(path_self)

        with mock.patch.object(Path, "iterdir", _racing_iterdir):
            self.assertEqual(check_run_done(run_dir), (False, None, None))
        self.assertFalse((run_dir / "turns" / "002").exists())

        claimed_dir = run_dir / "steer" / "claimed"
        claimed_dir.mkdir(exist_ok=True)
        os.replace(steer_p, claimed_dir / steer_p.name)
        self.assertEqual(check_run_done(run_dir), (False, None, None))

        rj = run_dir / "run.json"
        data = json.loads(rj.read_text(encoding="utf-8"))
        data["host_create_time"] = data["host_create_time"] + 99.0
        rj.write_text(json.dumps(data), encoding="utf-8")
        done, status, path = check_run_done(run_dir)
        self.assertTrue(done)
        self.assertEqual(status, "SUCCESS")
        self.assertEqual(path, res_file.resolve())
