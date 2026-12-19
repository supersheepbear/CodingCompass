"""Detached hosts run only local, gated Python workers and a fake tracker."""
import contextlib
import io
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS))
from helpers import slow, spawn_cmd, wait_for_host_exit
SCRIPTS = TESTS.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))
from agy_task.cli import build_parser
from agy_task import detach
from agy_task.run_folders import is_pid_alive

WORKER = '''import json, os, sys, time
from pathlib import Path
root = Path(os.environ["DETACH_FIXTURE"])
with (root / "calls").open("a", encoding="utf-8") as f:
    f.write(json.dumps(sys.argv[1:], ensure_ascii=False) + "\\n")
print(json.dumps({"event": "init", "conversation_id": "fake-detached"}), flush=True)
sys.stderr.write("fake worker stderr\\n")
(root / "started").write_text(str(os.getpid()))
deadline = time.monotonic() + 20
while not (root / "release").exists() and time.monotonic() < deadline:
    time.sleep(.02)
failed = os.environ.get("DETACH_FAIL") == "1"
print(json.dumps({"event": "result", "result": {"status": "ERROR" if failed else "SUCCESS",
      "response": "fake done", "conversation_id": "fake-detached"}}), flush=True)
sys.exit(1 if failed else 0)
'''


class TestDetachLaunchFailure(unittest.TestCase):
    def test_host_creation_failure_returns_nonzero_without_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            args = build_parser().parse_args(["spawn", "--id", "failure", "--brief", "brief",
                "--cwd", tmp, "--why", "test", "--runs-dir", tmp, "--detach"])
            with patch.object(detach.subprocess, "Popen", side_effect=OSError("cannot launch")), contextlib.redirect_stderr(io.StringIO()) as err:
                self.assertEqual(detach.launch_detached(args), 1)
            self.assertIn("cannot launch", err.getvalue())
            self.assertFalse((Path(tmp) / "_locks" / "account.lock").exists())
            self.assertFalse((Path(tmp) / "failure" / "run.json").exists())

    def test_windows_host_has_no_window_and_independent_process_group(self):
        with patch.object(detach.sys, "platform", "win32"), patch.object(subprocess, "CREATE_NO_WINDOW", 0x08000000, create=True), patch.object(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200, create=True):
            self.assertEqual(detach.host_process_options(), {"creationflags": 0x08000200})


@slow
class TestSpawnDetach(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="test_detach_")
        self.root = Path(self.tmp.name).resolve()
        self.ws = self.root / "中文 空格 工作目录"
        self.ws.mkdir()
        self.runs = self.root / "中文 runs"
        self.brief = self.ws / "任务 brief.md"
        self.brief.write_text("## Goal\n假进程\n## Why\nTest\n## Current state\nBaseline: 0d75618\n## Completion criteria\n- finish\n## Validation\nbreadth: smallest\n", encoding="utf-8")
        fake = self.root / "假 worker.py"
        fake.write_text(WORKER, encoding="utf-8")
        config = self.root / "agents.json"
        try:
            from .model_config_fixtures import build_model_config
        except ImportError:
            from model_config_fixtures import build_model_config
        cfg = build_model_config()
        cfg["roles"]["worker"] = "agy/model-c"
        cfg["roles"]["worker_hard"] = "agy/model-c"
        cfg["roles"]["fallback_workers"] = ["codex/model-a"]
        cfg["task_fallbacks"]["worker"] = ["codex/model-a"]
        cfg["task_fallbacks"]["worker_hard"] = ["codex/model-a"]
        cfg["agents"]["agy"]["default_model"] = "model-c"
        cfg["agents"]["agy"]["max_parallel"] = 1
        cfg["agents"]["agy"]["max_per_account"] = 1
        config.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
        self.env = os.environ.copy()
        for key in ("AGY_TASK_RUN_ID", "CLAUDE_CODE_SESSION_ID", "CLAUDE_SESSION_ID", "AGY_TASK_GH", "RUN_HISTORY_GH", "FAKE_GH"):
            self.env.pop(key, None)
        self.env.update(AGY_BIN=str(fake), AGY_TASK_AGENTS_CONFIG=str(config),
            DETACH_FIXTURE=str(self.root), CODING_COMPASS_TEST="1", AGY_TASK_BRIEF_CHECK="1",
            AGY_TASK_ACCOUNT_SETTLE="0.05", PYTHONIOENCODING="utf-8", PYTHONDONTWRITEBYTECODE="1")
        self.children = []

    def tearDown(self):
        (self.root / "release").touch()
        for proc in self.children:
            try:
                proc.communicate(timeout=8)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.communicate()
        self.assertTrue(wait_for_host_exit(self.runs))
        self.tmp.cleanup()

    def command(self, run_id="test-worker", **kwargs):
        opts = dict(brief=self.brief, cwd=self.ws, runs_dir=self.runs, why="detached test",
                    group="smoke", title="冒烟测试", no_guard=True, no_account_check=True, detach=True)
        opts.update(kwargs)
        return spawn_cmd(id=run_id, ticket_body=self.brief, **opts)

    def run_command(self, cmd):
        return subprocess.run(cmd, env=self.env, cwd=self.root, capture_output=True,
                              text=True, encoding="utf-8", timeout=12)

    def eventually(self, predicate):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            try:
                value = predicate()
                if value:
                    return value
            except (OSError, ValueError):
                pass
            time.sleep(.02)
        self.fail("Timed out waiting for fake worker/host")

    def finish(self, run_id="test-worker", status="SUCCESS"):
        (self.root / "release").touch()
        run_dir = self.runs / run_id
        result = self.eventually(lambda: json.loads((run_dir / "result.json").read_text(encoding="utf-8")))
        self.assertEqual(result["status"], status)
        self.eventually(lambda: json.loads((run_dir / "run.json").read_text(encoding="utf-8")).get("latest_status") == status)
        self.eventually(lambda: not (self.runs / "_locks" / "account.lock").exists())
        if sys.platform == "win32":
            pid = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))["host_pid"]
            self.eventually(lambda: not is_pid_alive(pid))
        return result

    def test_next_writer_can_start_after_wait_before_previous_host_exits(self):
        self.env["AGY_TASK_ACCOUNT_SETTLE"] = "3"
        first = self.run_command(self.command())
        self.assertEqual(first.returncode, 0, first.stderr)
        (self.root / "release").touch()
        run_dir = self.runs / "test-worker"
        waited = self.run_command([
            sys.executable, str(SCRIPTS / "agy-task.py"), "wait", "--id", "test-worker",
            "--runs-dir", str(self.runs), "--no-watch", "--poll", "0.02", "--timeout", "3s",
        ])
        self.assertEqual(waited.returncode, 0, waited.stderr)
        self.assertIn("[test-worker] SUCCESS", waited.stdout)
        def finished_host():
            data = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
            return data["host_pid"] if data["latest_status"] == "SUCCESS" else None

        self.assertTrue(is_pid_alive(self.eventually(finished_host)))
        self.env["AGY_TASK_ACCOUNT_SETTLE"] = "0.05"
        second = self.run_command(self.command(run_id="next-writer"))
        self.assertEqual(second.returncode, 0, second.stderr)
        self.finish("next-writer")

    def test_returns_before_blocked_worker_and_survives_parent_exit(self):
        self.env["AGY_TASK_ACCOUNT_SETTLE"] = "0.8"
        res = self.run_command(self.command())
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("[test-worker] detached", res.stdout)
        self.assertIn(str(self.runs / "test-worker" / "host.log"), res.stdout)
        self.assertFalse((self.root / "release").exists())
        self.assertFalse((self.runs / "test-worker" / "result.json").exists())
        self.eventually(lambda: (self.root / "started").exists())
        lock_data = json.loads((self.runs / "_locks" / "account.lock").read_text())
        self.assertTrue(is_pid_alive(lock_data["pid"]))
        # Parent CLI has already exited, yet its independently owned account lock is live.
        self.assertNotEqual(lock_data["pid"], os.getpid())
        status = self.run_command([sys.executable, str(SCRIPTS / "agy-task.py"), "status",
                                  "--id", "test-worker", "--runs-dir", str(self.runs)])
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertIn("RUNNING", status.stdout)
        self.finish()
        wait = self.run_command([sys.executable, str(SCRIPTS / "agy-task.py"), "wait",
            "--id", "test-worker", "--runs-dir", str(self.runs), "--no-watch", "--poll", ".02"])
        self.assertEqual(wait.returncode, 0, wait.stderr)
        self.assertIn("SUCCESS", wait.stdout)
        run_dir = self.runs / "test-worker"
        self.eventually(lambda: "status: SUCCESS" in (run_dir / "host.log").read_text(encoding="utf-8"))
        self.assertIn("fake worker stderr", (run_dir / "turns" / "001" / "stderr.txt").read_text())
        calls = [json.loads(line) for line in (self.root / "calls").read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(calls), 1)
        self.assertIn("假进程", calls[0][calls[0].index("-p") + 1])

    def test_spawn_background_by_default_and_foreground_waits(self):
        self.env["AGY_TASK_ACCOUNT_SETTLE"] = "0.8"
        default = self.run_command(self.command(detach=None))
        self.assertEqual(default.returncode, 0, default.stderr)
        self.assertIn("[test-worker] detached", default.stdout)
        self.eventually(lambda: (self.root / "started").exists())
        self.assertFalse((self.runs / "test-worker" / "result.json").exists())
        self.finish()
        (self.root / "release").touch()
        foreground = self.run_command(self.command(run_id="fg", detach=None, foreground=True))
        self.assertEqual(foreground.returncode, 0, foreground.stderr)
        self.assertIn("status: SUCCESS", foreground.stdout)
        self.assertTrue((self.runs / "fg" / "result.json").is_file())

    def test_background_spawn_runs_project_preflight_once(self):
        (self.ws / ".coding-compass.toml").write_text(
            'preflight_command = "echo x >> preflight-count"\n', encoding="utf-8"
        )
        res = self.run_command(self.command(
            detach=None, group="worker", task_role="worker",
            ticket="owner/repo#1", title="preflight once",
        ))
        self.assertEqual(res.returncode, 0, res.stderr)
        self.eventually(lambda: (self.root / "started").exists())
        self.finish()
        count = self.ws / "preflight-count"
        self.assertEqual(count.read_text(encoding="utf-8").count("x"), 1)

    def test_worker_failure_is_saved_after_parent_success(self):
        self.env["DETACH_FAIL"] = "1"
        res = self.run_command(self.command())
        self.assertEqual(res.returncode, 0, res.stderr)
        self.finish(status="ERROR")

    def test_quick_worker_startup_ack_survives_delayed_launcher(self):
        (self.root / "release").touch()
        args = build_parser().parse_args(["spawn", "--id", "test-worker", "--brief", str(self.brief),
            "--cwd", str(self.ws), "--why", "quick worker", "--runs-dir", str(self.runs),
            "--agent", "agy", "--model", "model-c", "--no-guard", "--no-account-check", "--group", "smoke",
            "--title", "快速冒烟", "--detach"])
        original_sleep = detach.time.sleep
        sleeps = 0
        def delayed_sleep(seconds):
            nonlocal sleeps
            sleeps += 1
            if sleeps == 1:
                original_sleep(0.5)
            else:
                original_sleep(seconds)
        with patch.dict(os.environ, self.env), patch.object(detach.time, "sleep", side_effect=delayed_sleep):
            with contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(detach.launch_detached(args), 0)
        self.assertIn("detached; log:", output.getvalue())
        result = self.eventually(lambda: json.loads((self.runs / "test-worker" / "result.json").read_text(encoding="utf-8")))
        self.assertEqual(result["status"], "SUCCESS")
        from agy_task.detach import run_claim_path
        self.eventually(lambda: not run_claim_path(self.runs, "test-worker").exists())

    def test_foreground_and_detached_same_id_create_one_ticket_and_worker(self):
        gh = self.root / "fake gh.py"
        gh.write_text('''import json, os, sys
from pathlib import Path
root = Path(os.environ["DETACH_FIXTURE"])
if sys.argv[1:3] == ["issue", "create"]:
    with (root / "tickets").open("a") as f: f.write("created\\n")
    print("https://github.com/fake/repo/issues/42")
elif sys.argv[1:3] == ["issue", "view"]: print(json.dumps({"title": "fake spec"}))
else: print(json.dumps({"data": {"repository": {"issues": {"nodes": [], "pageInfo": {"hasNextPage": False}}}}}))
''', encoding="utf-8")
        self.env["AGY_TASK_GH"] = str(gh)
        foreground = self.command(detach=None, foreground=True, new_ticket="fake ticket", spec="fake/repo#1")
        proc = subprocess.Popen(foreground, env=self.env, cwd=self.root,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8")
        self.children.append(proc)
        self.eventually(lambda: (self.root / "started").exists())
        duplicate = self.run_command(self.command(new_ticket="fake ticket", spec="fake/repo#1"))
        self.assertEqual(duplicate.returncode, 2, duplicate.stderr)
        self.assertIn("already exists", duplicate.stderr)
        (self.root / "release").touch()
        out, err = proc.communicate(timeout=10)
        self.assertEqual(proc.returncode, 0, err)
        self.assertIn("status: SUCCESS", out)
        self.assertEqual((self.root / "tickets").read_text().splitlines(), ["created"])
        self.assertEqual(len((self.root / "calls").read_text(encoding="utf-8").splitlines()), 1)

    def test_detached_rechecks_run_created_after_precheck_before_claim(self):
        (self.root / "release").touch()
        args = build_parser().parse_args(["spawn", "--id", "race-worker", "--brief", str(self.brief),
            "--cwd", str(self.ws), "--why", "claim race", "--runs-dir", str(self.runs),
            "--agent", "agy", "--no-guard", "--no-account-check", "--group", "smoke",
            "--title", "竞态冒烟", "--detach"])
        claim_started, allow_claim = threading.Event(), threading.Event()
        reserve = detach.reserve_run
        launch_result = {}
        def pause_claim(runs_dir, run_id, token=None):
            claim_started.set()
            self.assertTrue(allow_claim.wait(8))
            return reserve(runs_dir, run_id, token)
        def launch():
            with patch.dict(os.environ, self.env), patch.object(detach, "reserve_run", side_effect=pause_claim), \
                 contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                launch_result["code"] = detach.launch_detached(args)
        launcher = threading.Thread(target=launch)
        launcher.start()
        self.assertTrue(claim_started.wait(8))
        foreground = self.run_command(self.command(run_id="race-worker", detach=None, foreground=True))
        self.assertEqual(foreground.returncode, 0, foreground.stderr)
        self.assertIn("status: SUCCESS", foreground.stdout)
        allow_claim.set()
        launcher.join(timeout=8)
        self.assertFalse(launcher.is_alive())
        self.assertEqual(launch_result["code"], 2)
        self.assertEqual(len((self.root / "calls").read_text(encoding="utf-8").splitlines()), 1)
        from agy_task.detach import run_claim_path
        self.assertFalse(run_claim_path(self.runs, "race-worker").exists())

    def test_stop_uses_existing_pid_and_host_releases_lock(self):
        self.env["AGY_TASK_ACCOUNT_SETTLE"] = "0.6"
        res = self.run_command(self.command())
        self.assertEqual(res.returncode, 0, res.stderr)
        self.eventually(lambda: (self.root / "started").exists())
        worker_pid = int((self.root / "started").read_text())
        if sys.platform == "win32":
            # taskkill enumeration is forbidden by some Windows sandboxes. Keep
            # the real stop/kill/check/result path; adapt only that OS command.
            from agy_task.stop import stop_worker
            original_run = subprocess.run
            def terminate_fixture(cmd, **kwargs):
                if cmd[0] == "taskkill":
                    self.assertEqual(cmd, ["taskkill", "/F", "/T", "/PID", str(worker_pid)])
                    os.kill(worker_pid, signal.SIGTERM)
                    return subprocess.CompletedProcess(cmd, 0)
                return original_run(cmd, **kwargs)
            with patch.object(subprocess, "run", side_effect=terminate_fixture), contextlib.redirect_stdout(io.StringIO()):
                self.assertTrue(stop_worker("test-worker", self.runs, "fake stop"))
        else:
            stopped = self.run_command([sys.executable, str(SCRIPTS / "agy-task.py"), "stop",
                "--id", "test-worker", "--runs-dir", str(self.runs), "--why", "fake stop"])
            self.assertEqual(stopped.returncode, 0, stopped.stderr)
        self.finish(status="STOPPED")
        self.assertFalse(is_pid_alive(worker_pid))
        claim = detach.run_claim_path(self.runs, "test-worker")
        deadline = time.monotonic() + 10  # the host process releases the claim asynchronously
        while claim.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertFalse(claim.exists())
        run_dir = self.runs / "test-worker"
        self.assertEqual(json.loads((run_dir / "result.json").read_text(encoding="utf-8"))["status"], "STOPPED")
        self.assertEqual(json.loads((run_dir / "run.json").read_text(encoding="utf-8"))["latest_status"], "STOPPED")

    def test_duplicate_and_concurrency_refusals_do_not_start_worker(self):
        res = self.run_command(self.command())
        self.assertEqual(res.returncode, 0, res.stderr)
        duplicate = self.run_command(self.command())
        self.assertEqual(duplicate.returncode, 2)
        self.assertIn("already exists", duplicate.stderr)
        full = self.run_command(self.command(run_id="second"))
        self.assertEqual(full.returncode, 2, full.stderr)
        self.assertIn("maximum parallel", full.stderr)
        self.assertIn("Try --agent codex --model model-a --task-role smoke.", full.stderr)
        self.assertFalse((self.runs / "second").exists())
        self.finish()
        self.assertEqual(len((self.root / "calls").read_text(encoding="utf-8").splitlines()), 1)

    def test_preflight_refuses_invalid_inputs_without_starting_worker(self):
        bad_cwd = self.root / "not-a-directory"
        bad_cwd.write_text("file")
        invalid_brief = self.root / "invalid brief.md"
        invalid_brief.write_text("missing all required sections")
        for opts, error in [({"brief": invalid_brief}, "Goal"),
                            ({"brief": self.root / "missing"}, "Brief file not found"),
                            ({"cwd": bad_cwd}, "CWD not found"),
                            ({"model": "unknown"}, "Unknown model"),
                            ({"agent": "unknown"}, "Unknown agent"),
                            ({"json_schema": self.root / "missing"}, "JSON schema")]:
            with self.subTest(opts=opts):
                res = self.run_command(self.command(**opts))
                self.assertNotEqual(res.returncode, 0)
                self.assertIn(error, res.stderr)
                self.assertFalse((self.runs / "_locks" / "account.lock").exists())
                self.assertFalse((self.root / "calls").exists())

    def test_simultaneous_detached_writers_with_different_ids(self):
        config = Path(self.env["AGY_TASK_AGENTS_CONFIG"])
        data = json.loads(config.read_text(encoding="utf-8"))
        data["agents"]["agy"]["max_parallel"] = 2
        config.write_text(json.dumps(data), encoding="utf-8")
        run_ids = ("writer-a", "writer-b")
        for run_id in run_ids:
            self.children.append(subprocess.Popen(self.command(run_id=run_id), env=self.env, cwd=self.root,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8"))
        outputs = [proc.communicate(timeout=12) for proc in self.children]
        codes = [proc.returncode for proc in self.children]
        self.assertEqual(sorted(codes), [0, 2], outputs)
        winner, loser = run_ids[codes.index(0)], run_ids[codes.index(2)]
        self.assertIn(f"Run '{winner}'", outputs[codes.index(2)][1])
        self.assertFalse((self.runs / loser).exists())
        self.finish(winner)
        self.assertEqual(len((self.root / "calls").read_text().splitlines()), 1)

    def test_new_ticket_is_created_once_for_simultaneous_same_id(self):
        gh = self.root / "fake gh.py"
        gh.write_text('''import json, os, sys, time
from pathlib import Path
root = Path(os.environ["DETACH_FIXTURE"])
if sys.argv[1:3] == ["issue", "create"]:
    with (root / "tickets").open("a") as f: f.write("created\\n")
    time.sleep(.2)
    print("https://github.com/fake/repo/issues/42")
elif sys.argv[1:3] == ["issue", "view"]: print(json.dumps({"title": "fake spec"}))
else: print(json.dumps({"data": {"repository": {"issues": {"nodes": [], "pageInfo": {"hasNextPage": False}}}}}))
''', encoding="utf-8")
        self.env["AGY_TASK_GH"] = str(gh)
        cmd = self.command(new_ticket="中文 ticket title", spec="fake/repo#1")
        for _ in range(2):
            self.children.append(subprocess.Popen(cmd, env=self.env, cwd=self.root,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8"))
        codes = [proc.communicate(timeout=12) and proc.returncode for proc in self.children]
        self.assertEqual(sorted(codes), [0, 2])
        self.finish()
        self.assertEqual((self.root / "tickets").read_text().splitlines(), ["created"])
        self.assertEqual(len((self.root / "calls").read_text(encoding="utf-8").splitlines()), 1)
        data = json.loads((self.runs / "test-worker" / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(data["ticket_links"], [{"repo": "fake/repo", "number": 42}])


if __name__ == "__main__":
    unittest.main()
