import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

try:
    from .helpers import create_fake_agy, create_finished_run, create_running_run, slow
except ImportError:
    from helpers import create_fake_agy, create_finished_run, create_running_run, slow

AGY_TASK_PY = SCRIPTS_DIR / "agy-task.py"


@slow
class TestAgyTaskWait(unittest.TestCase):
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_agy_task_wait_"))
        self.runs_dir = self.temp_dir / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.workspace = self.temp_dir / "workspace"
        self.workspace.mkdir(parents=True, exist_ok=True)

        self.fake_agy = create_fake_agy(self.temp_dir / "fake_agy.py")

        self.orig_env = os.environ.copy()
        os.environ.pop("AGY_TASK_RUN_ID", None)
        os.environ["AGY_BIN"] = str(self.fake_agy)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.orig_env)
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def _create_finished_run(self, run_id: str, status: str = "SUCCESS", turn_count: int = 1) -> Path:
        return create_finished_run(self.runs_dir, run_id, status=status, turn_count=turn_count)

    def _create_running_run(self, run_id: str, turn_count: int = 1) -> Path:
        return create_running_run(self.runs_dir, run_id, turn_count=turn_count)

    def test_wait_single_finished_run(self):
        expected_result = self._create_finished_run("worker-1", status="SUCCESS")

        res = subprocess.run(
            [
                sys.executable,
                str(AGY_TASK_PY),
                "wait",
                "--id",
                "worker-1",
                "--runs-dir",
                str(self.runs_dir),
                "--poll",
                "0.05",
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(res.returncode, 0, f"Wait failed: {res.stderr}")
        expected_line = f"[worker-1] SUCCESS {expected_result.resolve()}"
        self.assertIn(expected_line, res.stdout.strip())

    def test_wait_legacy_folder(self):
        run_dir = self.runs_dir / "legacy-run"
        run_dir.mkdir(parents=True, exist_ok=True)
        res_file = run_dir / "result.json"
        res_file.write_text(
            json.dumps({"status": "SUCCESS", "response": "Legacy done"}),
            encoding="utf-8",
        )

        res = subprocess.run(
            [
                sys.executable,
                str(AGY_TASK_PY),
                "wait",
                "--id",
                "legacy-run",
                "--runs-dir",
                str(self.runs_dir),
                "--poll",
                "0.05",
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(res.returncode, 0, f"Wait failed: {res.stderr}")
        expected_line = f"[legacy-run] SUCCESS {res_file.resolve()}"
        self.assertIn(expected_line, res.stdout.strip())

    def test_wait_multi_turn_waits_for_latest_turn(self):
        # Turn 2 is running (turn 1 has result.json, but turn 2 does not yet)
        curr_turn_dir = self._create_running_run("multi-turn", turn_count=2)

        def finish_later():
            time.sleep(0.15)
            res_data = {"status": "SUCCESS", "response": "Turn 2 done"}
            (curr_turn_dir / "result.json").write_text(json.dumps(res_data), encoding="utf-8")

        t = threading.Thread(target=finish_later)
        t.start()
        try:
            res = subprocess.run(
                [
                    sys.executable,
                    str(AGY_TASK_PY),
                    "wait",
                    "--id",
                    "multi-turn",
                    "--runs-dir",
                    str(self.runs_dir),
                    "--poll",
                    "0.05",
                    "--timeout",
                    "5s",
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(res.returncode, 0, f"Wait failed: {res.stderr}")
            expected_result = curr_turn_dir / "result.json"
            self.assertIn(f"[multi-turn] SUCCESS {expected_result.resolve()}", res.stdout)
        finally:
            t.join()

    def test_wait_multiple_runs_all_finish(self):
        statuses = ("SUCCESS", "ERROR", "BLOCKED", "TIMEOUT", "STOPPED")
        expected = {
            status: self._create_finished_run(f"worker-{status.lower()}", status=status)
            for status in statuses
        }

        cmd = [sys.executable, str(AGY_TASK_PY), "wait"]
        for status in statuses:
            cmd += ["--id", f"worker-{status.lower()}"]
        cmd += ["--runs-dir", str(self.runs_dir), "--poll", "0.05"]
        res = subprocess.run(cmd, capture_output=True, text=True)

        self.assertEqual(res.returncode, 0, f"Wait failed: {res.stderr}")
        for status in statuses:
            self.assertIn(f"[worker-{status.lower()}] {status} {expected[status].resolve()}", res.stdout)

    def test_wait_any_flag_returns_on_first_finish(self):
        res_fast = self._create_finished_run("worker-fast", status="ERROR")
        self._create_running_run("worker-slow", turn_count=1)

        res = subprocess.run(
            [
                sys.executable,
                str(AGY_TASK_PY),
                "wait",
                "--id",
                "worker-fast",
                "worker-slow",
                "--any",
                "--runs-dir",
                str(self.runs_dir),
                "--poll",
                "0.05",
                "--timeout",
                "2s",
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(res.returncode, 0, f"Wait with --any failed: {res.stderr}")
        self.assertIn(f"[worker-fast] ERROR {res_fast.resolve()}", res.stdout)
        self.assertNotIn("[worker-slow]", res.stdout)

    def test_wait_any_treats_read_error_and_read_success_alike(self):
        for run_id, status in (("read-success", "SUCCESS"), ("read-error", "ERROR")):
            self._create_finished_run(run_id, status=status)
            (self.runs_dir / run_id / "receipt_read.json").write_text(
                json.dumps({"turn": 1, "at": "2026-11-29T12:00:00+00:00", "mode": "response"}),
                encoding="utf-8",
            )

            res = subprocess.run(
                [sys.executable, str(AGY_TASK_PY), "wait", "--id", run_id, "--any", "--runs-dir", str(self.runs_dir),
                 "--poll", "0.05", "--timeout", "1s", "--no-watch"],
                capture_output=True,
                text=True,
            )
            self.assertEqual(res.returncode, 0, f"Wait failed for {run_id}: {res.stderr}")
            self.assertIn(f"[{run_id}] {status}", res.stdout)

    def test_wait_multi_turn_does_not_reuse_old_success(self):
        self._create_running_run("resumed-run", turn_count=2)

        res = subprocess.run(
            [sys.executable, str(AGY_TASK_PY), "wait", "--id", "resumed-run", "--runs-dir", str(self.runs_dir), "--poll", "0.05", "--timeout", "0.15s", "--no-watch"],
            capture_output=True,
            text=True,
        )

        self.assertEqual(res.returncode, 2, f"Expected timeout, got {res.returncode}")
        self.assertNotIn("SUCCESS", res.stdout)
        self.assertIn("resumed-run", res.stderr)

    def test_wait_timeout_exit_code_2_and_lists_still_running(self):
        self._create_running_run("running-1", turn_count=1)
        self._create_running_run("running-2", turn_count=1)

        res = subprocess.run(
            [
                sys.executable,
                str(AGY_TASK_PY),
                "wait",
                "--id",
                "running-1",
                "--id",
                "running-2",
                "--runs-dir",
                str(self.runs_dir),
                "--poll",
                "0.05",
                "--timeout",
                "0.15s",
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(res.returncode, 2, f"Expected exit code 2 on timeout, got {res.returncode}")
        combined = res.stderr + res.stdout
        self.assertIn("running-1", combined)
        self.assertIn("running-2", combined)

    def test_wait_unknown_id_exits_code_1(self):
        res = subprocess.run(
            [
                sys.executable,
                str(AGY_TASK_PY),
                "wait",
                "--id",
                "missing-worker",
                "--runs-dir",
                str(self.runs_dir),
                "--start-grace",
                "0.05s",
                "--poll",
                "0.02s",
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(res.returncode, 1, f"Expected exit code 1 for unknown id, got {res.returncode}")
        combined = res.stderr + res.stdout
        self.assertIn("missing-worker", combined)

    def test_wait_grace_period_delayed_folder_creation_succeeds(self):
        def create_later():
            time.sleep(0.1)
            self._create_finished_run("delayed-run", status="SUCCESS")

        t = threading.Thread(target=create_later)
        t.start()
        try:
            res = subprocess.run(
                [
                    sys.executable,
                    str(AGY_TASK_PY),
                    "wait",
                    "--id",
                    "delayed-run",
                    "--runs-dir",
                    str(self.runs_dir),
                    "--start-grace",
                    "2s",
                    "--poll",
                    "0.02s",
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(res.returncode, 0, f"Expected success within grace period, got {res.returncode}: {res.stderr}")
            self.assertIn("[delayed-run] SUCCESS", res.stdout)
        finally:
            t.join()

    def test_wait_grace_period_expires_exits_1_unknown(self):
        res = subprocess.run(
            [
                sys.executable,
                str(AGY_TASK_PY),
                "wait",
                "--id",
                "never-started-run",
                "--runs-dir",
                str(self.runs_dir),
                "--start-grace",
                "0.1s",
                "--poll",
                "0.02s",
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(res.returncode, 1, f"Expected exit code 1 after grace expiry, got {res.returncode}")
        combined = res.stderr + res.stdout
        self.assertIn("never-started-run", combined)

    def test_wait_reads_env_var_when_no_id_given(self):
        res_env = self._create_finished_run("worker-env-1", status="SUCCESS")

        env = os.environ.copy()
        env["AGY_TASK_RUN_ID"] = "worker-env-1"

        res = subprocess.run(
            [
                sys.executable,
                str(AGY_TASK_PY),
                "wait",
                "--runs-dir",
                str(self.runs_dir),
                "--poll",
                "0.05",
            ],
            capture_output=True,
            text=True,
            env=env,
        )
        self.assertEqual(res.returncode, 0, f"Wait failed: {res.stderr}")
        self.assertIn(f"[worker-env-1] SUCCESS {res_env.resolve()}", res.stdout)

    def test_wait_no_id_and_no_env_exits_code_1(self):
        env = os.environ.copy()
        env.pop("AGY_TASK_RUN_ID", None)

        res = subprocess.run(
            [
                sys.executable,
                str(AGY_TASK_PY),
                "wait",
                "--runs-dir",
                str(self.runs_dir),
            ],
            capture_output=True,
            text=True,
            env=env,
        )
        self.assertEqual(res.returncode, 1)

    def test_wait_reports_suspected_stall_without_changing_result(self):
        turn_dir = self._create_running_run("stalled-run")
        (turn_dir / "pid").write_text(f"{os.getpid()}\n", encoding="utf-8")
        old = time.time() - 6 * 60
        os.utime(turn_dir / "brief.md", (old, old))

        proc = subprocess.Popen(
            [
                sys.executable,
                str(AGY_TASK_PY),
                "wait",
                "--id",
                "stalled-run",
                "--runs-dir",
                str(self.runs_dir),
                "--poll",
                "0.05",
                "--timeout",
                "5s",
                "--no-watch",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        stdout, stderr = proc.stdout, proc.stderr
        if stdout is None or stderr is None:
            self.fail("wait process pipes were not created")
        stderr_lines: list[str] = []
        stall_seen = threading.Event()

        def read_stderr() -> None:
            for line in stderr:
                stderr_lines.append(line)
                if "[stalled-run] 疑似卡死：" in line:
                    stall_seen.set()

        reader = threading.Thread(target=read_stderr)
        reader.start()
        try:
            if not stall_seen.wait(30):
                self.fail(
                    "wait did not report the suspected stall within 30s; "
                    f"stderr so far: {''.join(stderr_lines)!r}"
                )
            (turn_dir / "result.json").write_text(
                json.dumps({"status": "SUCCESS", "response": "still completed"}), encoding="utf-8",
            )
            try:
                returncode = proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.fail("wait did not exit after the result was written")
            out = stdout.read()
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
            reader.join()
            stdout.close()
            stderr.close()
        err = "".join(stderr_lines)
        self.assertEqual(returncode, 0, f"Wait failed: {err}")
        self.assertNotIn("[stalled-run] 疑似卡死：", out)
        self.assertIn("[stalled-run] 疑似卡死：", err)
        self.assertIn("分钟无输出", err)
        self.assertIn("[stalled-run] SUCCESS", out)

    def test_wait_reports_capacity_reconnects_at_threshold_only(self):
        for count, expected_code, alerted in ((4, 2, False), (5, 5, True)):
            with self.subTest(count=count):
                run_id = f"capacity-{count}"
                turn_dir = self._create_running_run(run_id)
                lines = [
                    json.dumps({
                        "type": "error",
                        "message": f"Reconnecting... {i}/5 capacity full",
                    })
                    for i in range(count)
                ]
                (turn_dir / "stream.ndjson").write_text(
                    "\n".join(lines) + "\n", encoding="utf-8"
                )

                res = subprocess.run(
                    [
                        sys.executable,
                        str(AGY_TASK_PY),
                        "wait",
                        "--id",
                        run_id,
                        "--watch",
                        "--runs-dir",
                        str(self.runs_dir),
                        "--poll",
                        "0.05",
                        "--timeout",
                        "0.3s",
                    ],
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(res.returncode, expected_code, res.stderr)
                alert = f"[{run_id}] 官方满载重连 {count} 次"
                self.assertEqual(alert in res.stdout, alerted)

    def test_wait_finished_peer_keeps_capacity_alert_for_next_wait(self):
        turn_dir = self._create_running_run("capacity-priority")
        lines = [
            json.dumps({
                "type": "error",
                "message": f"Reconnecting... {i}/5 capacity full",
            })
            for i in range(5)
        ]
        (turn_dir / "stream.ndjson").write_text(
            "\n".join(lines) + "\n", encoding="utf-8"
        )
        self._create_finished_run("capacity-peer", status="SUCCESS")

        first = subprocess.run(
            [sys.executable, str(AGY_TASK_PY), "wait", "--id", "capacity-priority",
             "--id", "capacity-peer", "--any", "--watch",
             "--runs-dir", str(self.runs_dir), "--poll", "0.05"],
            capture_output=True, text=True,
        )
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertIn("[capacity-peer] SUCCESS", first.stdout)
        self.assertNotIn("官方满载重连", first.stdout)

        second = subprocess.run(
            [sys.executable, str(AGY_TASK_PY), "wait", "--id", "capacity-priority",
             "--watch", "--runs-dir", str(self.runs_dir), "--poll", "0.05"],
            capture_output=True, text=True,
        )
        self.assertEqual(second.returncode, 5, second.stderr)
        self.assertEqual(second.stdout.count("官方满载重连"), 1)

    def test_wait_capacity_alert_prints_once_for_parent_and_child(self):
        self._create_running_run("capacity-parent")
        child = create_running_run(
            self.runs_dir, "capacity-child", parent_run_id="capacity-parent"
        )
        lines = [
            json.dumps({
                "type": "error",
                "message": f"Reconnecting... {i}/5 capacity full",
            })
            for i in range(5)
        ]
        (child / "stream.ndjson").write_text(
            "\n".join(lines) + "\n", encoding="utf-8"
        )
        res = subprocess.run(
            [sys.executable, str(AGY_TASK_PY), "wait", "--id", "capacity-parent",
             "--id", "capacity-child", "--watch", "--runs-dir", str(self.runs_dir),
             "--poll", "0.05", "--timeout", "0.3s"],
            capture_output=True, text=True,
        )
        self.assertEqual(res.returncode, 5, res.stderr)
        self.assertEqual(res.stdout.count("官方满载重连"), 1)

    def test_wait_does_not_hint_waiting_quota(self):
        turn_dir = self._create_running_run("quota-run")
        run_json = self.runs_dir / "quota-run" / "run.json"
        data = json.loads(run_json.read_text(encoding="utf-8"))
        data["latest_status"] = "WAITING_QUOTA"
        run_json.write_text(json.dumps(data), encoding="utf-8")
        (turn_dir / "pid").write_text(f"{os.getpid()}\n", encoding="utf-8")
        old = time.time() - 6 * 60
        os.utime(turn_dir / "brief.md", (old, old))

        res = subprocess.run(
            [
                sys.executable,
                str(AGY_TASK_PY),
                "wait",
                "--id",
                "quota-run",
                "--runs-dir",
                str(self.runs_dir),
                "--poll",
                "0.05",
                "--timeout",
                "0.5s",
                "--no-watch",
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(res.returncode, 2, f"Expected timeout, got {res.returncode}: {res.stderr}")
        self.assertNotIn("疑似卡死", res.stderr)


if __name__ == "__main__":
    unittest.main()
