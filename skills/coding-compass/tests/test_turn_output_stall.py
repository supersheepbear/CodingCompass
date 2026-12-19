"""Early-stop coverage for capacity reconnects and output silence."""

import contextlib
import io
import json
import os
from pathlib import Path
import random
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
from typing import Any
import unittest
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from agy_task import runner
from agy_task.backends.agy import AgyBackend
from agy_task.backends.opencode import OpenCodeBackend
from agy_task.codex_stdin import StdinRunner
from agy_task.turn_output import (
    StallTracker,
    consume_turn_output,
    is_capacity_reconnect,
)
from platform_process import pid_alive

MSG = "早停：满载重连 2 次"
AUTO_DENIED_MESSAGE = "agy 自动拒绝了需要权限的工具（无头模式），没有产出；续跑一次或换人"
AUTO_DENIED_STDERR = (
    'jetski: no output produced — a tool required the "custom" permission '
    "that headless mode cannot prompt for, so it was auto-denied.\n"
)
CAPACITY = '{"type": "error", "message": "Reconnecting ... at capacity"}'
ACTIVE = '{"event": "step_update", "step_update": {"step_index": 1, "step_type": "tool", "tool_name": "run_command", "state": "ACTIVE", "tool_info": {"parameters": {"CommandLine": "sleep 60"}}}}'
NORMAL = '{"event": "step_update", "step_update": {"state": "DONE"}}'
DONE_ACTIVE = '{"event": "step_update", "step_update": {"step_index": 1, "step_type": "tool", "tool_name": "run_command", "state": "DONE"}}'
STALL_ENV = {
    "AGY_STALL_NO_OUTPUT_SEC": "0.2",
    "AGY_STALL_ACTIVE_COMMAND_SEC": "0.5",
    "AGY_CAPACITY_RECONNECT_LIMIT": "2",
}


class TestTurnOutputStall(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="turn-stall-")
        self.addCleanup(self.tmp.cleanup)
        self.temp_dir = Path(self.tmp.name)
        self.stream_file = self.temp_dir / "stream.ndjson"
        self.processor: Any = SimpleNamespace(
            stream_file=self.stream_file,
            stall_reason=None,
            error_details=None,
            feed_line=self.feed,
        )
        patcher = mock.patch.dict(os.environ, STALL_ENV)
        patcher.start()
        self.addCleanup(patcher.stop)

    def feed(self, line):
        with self.stream_file.open("a", encoding="utf-8") as handle:
            handle.write(line)

    def run_child(self, script, processor=None, timeout_sec=5):
        proc = subprocess.Popen(
            [sys.executable, "-c", script], stdout=subprocess.PIPE, text=True
        )
        try:
            return consume_turn_output(proc, processor or self.processor, timeout_sec)
        finally:
            proc.wait()
            if proc.stdout:
                proc.stdout.close()

    def test_no_output_past_threshold_stops_the_turn(self):
        timed_out, error = self.run_child("import time; time.sleep(5)")
        self.assertEqual((timed_out, error), (False, "早停：0.2 秒无输出"))

    def test_capacity_resets_after_normal_output(self):
        normal = json.dumps({"event": "step_update", "step_update": {"state": "DONE"}})
        script = (
            f"import time\nprint({CAPACITY!r}, flush=True)\n"
            f"print({normal!r}, flush=True)\nprint({CAPACITY!r}, flush=True)"
        )
        with mock.patch.dict(os.environ, {"AGY_STALL_NO_OUTPUT_SEC": "2.0"}):
            timed_out, error = self.run_child(script)
        self.assertEqual((timed_out, error), (False, None))

    def test_stale_active_command_does_not_relax_new_attempt(self):
        self.stream_file.write_text(ACTIVE + "\n", encoding="utf-8")
        timed_out, error = self.run_child("import time; time.sleep(5)")
        self.assertEqual((timed_out, error), (False, "早停：0.2 秒无输出"))

    def test_active_command_relaxes_the_no_output_limit(self):
        script = f"import time\nprint({ACTIVE!r}, flush=True)\ntime.sleep(5)"
        timed_out, error = self.run_child(script)
        self.assertEqual((timed_out, error), (False, "早停：0.5 秒无输出"))

    def test_opencode_silence_uses_relaxed_limit(self):
        self.processor.backend = SimpleNamespace(name="opencode")
        script = "import time\ntime.sleep(0.35)\nprint('{}', flush=True)"
        with mock.patch.dict(os.environ, {"AGY_STALL_ACTIVE_COMMAND_SEC": "5.0"}):
            timed_out, error = self.run_child(script)
        self.assertEqual((timed_out, error), (False, None))

    def test_capacity_early_stop_kills_wrapper_tree(self):
        (self.temp_dir / "brief.md").write_text("prompt", encoding="utf-8")
        pids = self.temp_dir / "pids"
        child_script = f"import time; time.sleep(0.1); print({CAPACITY!r}, flush=True); print({CAPACITY!r}, flush=True); time.sleep(10)"
        wrapper = self.temp_dir / "wrapper.py"
        wrapper.write_text(
            "import os, subprocess, sys; "
            f"child = subprocess.Popen([sys.executable, '-c', {child_script!r}]); "
            "open(sys.argv[1], 'w').write(f'{os.getpid()} {child.pid}'); "
            "sys.exit(child.wait())\n",
            encoding="utf-8",
        )
        started = time.monotonic()
        with mock.patch.dict(os.environ, {"AGY_STALL_NO_OUTPUT_SEC": "5.0"}):
            result = StdinRunner(
                self.temp_dir,
                self.processor,
                self.temp_dir / "stderr.txt",
                None,
                None,
                self.temp_dir / "brief.md",
            ).run(
                [sys.executable, str(wrapper), str(pids), "-"], os.environ.copy(), timeout=5
            )
        self.assertEqual((result.error_reason, result.exit_code), (MSG, 1))
        self.assertLess(time.monotonic() - started, 2)
        time.sleep(0.1)
        wrapper_pid, child_pid = map(int, pids.read_text(encoding="utf-8").split())
        self.assertFalse(pid_alive(wrapper_pid) or pid_alive(child_pid))

    def stall_backend(self, post_turn=None):
        backend = mock.MagicMock()
        backend.name = "opencode"
        backend.build_cmd.return_value = ["fake"]
        backend.get_env.return_value = {}
        backend.setup_guard.return_value = None
        backend.is_quota_exhausted.return_value = False
        backend.is_model_unavailable.return_value = False
        backend.handles_account_preflight.return_value = False
        backend.evaluate_protocol = None
        backend.post_turn.side_effect = post_turn
        return backend

    def run_stall(self, execute, *, task_id="stall-error", stderr=None, backend=None, group=None, agent="opencode"):
        args = {
            "runs_dir": self.temp_dir / "runs",
            "agent": agent,
            "model": "relay/deepseek-v4.1-flash-eco",
            "guard": False,
            "no_account_check": True,
        }
        if group is not None:
            args["group"] = group
        redirect = contextlib.redirect_stderr(stderr) if stderr is not None else contextlib.nullcontext()
        with redirect, mock.patch(
            "agy_task.runner._execute_turn_proc", side_effect=execute
        ), mock.patch(
            "agy_task.runner.get_backend", return_value=backend or self.stall_backend()
        ):
            rc = runner.run_headless_agy(task_id, "prompt", self.temp_dir, **args)
        run_dir = self.temp_dir / "runs" / task_id
        result = json.loads((run_dir / "result.json").read_text(encoding="utf-8"))
        data = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
        return rc, result, data

    def test_stall_overrides_blocked(self):
        def execute(**kwargs):
            processor = kwargs["processor"]
            (processor.run_dir / "approval_request.json").write_text(
                json.dumps({"target": "x", "reason": "sandbox denied"}),
                encoding="utf-8",
            )
            processor.stall_reason = MSG
            return 1, False, None, ""

        rc, result, data = self.run_stall(execute)
        self.assertEqual((rc, result["status"]), (1, "ERROR"))
        self.assertNotEqual(result["exit_code"], 0)
        self.assertTrue(result["error"].startswith(MSG))
        self.assertIn("；原诊断：sandbox denied", result["error"])
        self.assertFalse({"quota_fallbacks", "seat_handoffs"} & set(data))

    def test_stall_keeps_stream_error(self):
        def execute(**kwargs):
            processor = kwargs["processor"]
            processor.result_data = {"error": "upstream_error"}
            processor.stall_reason = MSG
            return 1, False, MSG, ""

        rc, result, data = self.run_stall(execute)
        self.assertEqual((rc, result["status"]), (1, "ERROR"))
        self.assertEqual(result["error"], f"{MSG}；原诊断：upstream_error")
        self.assertFalse({"quota_fallbacks", "seat_handoffs"} & set(data))

    def test_stall_after_finished_reviewer_stays_success(self):
        def execute(**kwargs):
            kwargs["on_started"]()
            processor = kwargs["processor"]
            processor.last_response_text = "looks good\n\nVERDICT: PASS"
            processor.stall_reason = MSG
            return -9, False, MSG, ""

        log = io.StringIO()
        rc, result, data = self.run_stall(
            execute, task_id="stall-review-pass", stderr=log, group="review"
        )
        self.assertEqual((rc, result["status"], result["exit_code"]), (0, "SUCCESS", 0))
        self.assertIsNone(result["error"])
        self.assertEqual(result["response"], "looks good\n\nVERDICT: PASS")
        self.assertIn("stalled after finish", log.getvalue())

    def test_stall_after_finished_opencode_verdict_stays_success(self):
        def execute(**kwargs):
            kwargs["on_started"]()
            processor = kwargs["processor"]
            processor.feed_line(json.dumps({
                "type": "text", "sessionID": "ses_1", "part": {"text": "VERDICT: PASS"},
            }))
            processor.stall_reason = MSG
            return -9, False, MSG, ""

        backend = OpenCodeBackend()
        with mock.patch.object(OpenCodeBackend, "build_cmd", return_value=["fake"]), \
                mock.patch("agy_task.backends.opencode.auto_commit"):
            rc, result, data = self.run_stall(
                execute, task_id="stall-opencode-pass", backend=backend, group="review"
            )
        self.assertEqual((rc, result["status"], result["exit_code"]), (0, "SUCCESS", 0))
        self.assertIsNone(result["error"])

    def test_stall_after_opencode_verdict_then_error_stays_error(self):
        def execute(**kwargs):
            kwargs["on_started"]()
            processor = kwargs["processor"]
            processor.feed_line(json.dumps({
                "type": "text", "sessionID": "ses_1", "part": {"text": "VERDICT: PASS"},
            }))
            processor.feed_line(json.dumps({
                "type": "error", "sessionID": "ses_1",
                "error": {"name": "APIError", "data": {"statusCode": 500, "message": "upstream_error"}},
            }))
            processor.stall_reason = MSG
            return -9, False, MSG, ""

        backend = OpenCodeBackend()
        with mock.patch.object(OpenCodeBackend, "build_cmd", return_value=["fake"]), \
                mock.patch("agy_task.backends.opencode.auto_commit"):
            rc, result, data = self.run_stall(
                execute, task_id="stall-opencode-error", backend=backend, group="review"
            )
        self.assertEqual((rc, result["status"]), (1, "ERROR"))
        self.assertTrue(result["error"].startswith(MSG))

    def test_stall_after_error_result_data_with_verdict_stays_error(self):
        def execute(**kwargs):
            kwargs["on_started"]()
            processor = kwargs["processor"]
            processor.result_data = {"status": "ERROR", "error": "upstream_error"}
            processor.last_response_text = "VERDICT: PASS"
            processor.stall_reason = MSG
            return -9, False, MSG, ""

        rc, result, data = self.run_stall(
            execute, task_id="stall-result-error-verdict", group="review"
        )
        self.assertEqual((rc, result["status"]), (1, "ERROR"))
        self.assertEqual(result["error"], f"{MSG}；原诊断：upstream_error")

    def test_stall_after_finished_blocked_receipt_stays_blocked(self):
        def execute(**kwargs):
            kwargs["on_started"]()
            processor = kwargs["processor"]
            processor.last_response_text = (
                "## Receipt\n- Conclusion: blocked (waiting on upstream)\n\nVERDICT: BLOCK"
            )
            processor.stall_reason = MSG
            return -9, False, MSG, ""

        rc, result, data = self.run_stall(
            execute, task_id="stall-blocked", group="review"
        )
        self.assertEqual((rc, result["status"]), (6, "BLOCKED"))

    def test_stall_after_finished_auto_commit_failure_stays_error(self):
        def fail_auto_commit(cwd, run_dir, turn_dir, result_payload, task_id, title):
            result_payload["status"] = "ERROR"
            result_payload["error"] = MSG
            result_payload["auto_commit_failed"] = True

        def execute(**kwargs):
            kwargs["on_started"]()
            processor = kwargs["processor"]
            processor.last_response_text = "done\n\nVERDICT: PASS"
            processor.stall_reason = MSG
            return -9, False, MSG, ""

        backend = self.stall_backend(post_turn=fail_auto_commit)
        rc, result, data = self.run_stall(
            execute, task_id="stall-commit-fail", backend=backend, group="review"
        )
        self.assertEqual((rc, result["status"]), (1, "ERROR"))
        self.assertEqual(result["error"], MSG)
        self.assertTrue(result["auto_commit_failed"])

    def test_stall_after_agy_auto_denied_empty_reply_stays_error(self):
        def execute(**kwargs):
            kwargs["on_started"]()
            processor = kwargs["processor"]
            processor.result_data = {"status": "SUCCESS", "response": ""}
            processor.stall_reason = MSG
            return -9, False, MSG, AUTO_DENIED_STDERR

        backend = AgyBackend()
        with mock.patch.object(AgyBackend, "build_cmd", return_value=["fake"]), \
                mock.patch("agy_task.backends.agy.auto_commit"):
            rc, result, data = self.run_stall(
                execute, task_id="stall-agy-denied", backend=backend, agent="agy"
            )
        self.assertEqual((rc, result["status"]), (1, "ERROR"))
        self.assertIn(AUTO_DENIED_MESSAGE, result["error"])

    def test_stall_before_finish_stays_error(self):
        def execute(**kwargs):
            kwargs["on_started"]()
            processor = kwargs["processor"]
            processor.last_response_text = "still working"
            processor.stall_reason = MSG
            return -9, False, MSG, ""

        rc, result, data = self.run_stall(execute, task_id="stall-unfinished")
        self.assertEqual((rc, result["status"]), (1, "ERROR"))
        self.assertTrue(result["error"].startswith(MSG))

    def test_random_event_sequences(self):
        rng = random.Random(519)
        labels = ("capacity", "normal", "start", "end")
        silences = (0.05, 0.25, 0.3, 0.55, 0.6)
        for _ in range(300):
            self.stream_file.write_text("", encoding="utf-8")
            clock = [0.0]
            with mock.patch(
                "agy_task.turn_output.time.monotonic", side_effect=lambda: clock[0]
            ):
                tracker = StallTracker(self.processor)
                active, stopped, run = False, None, 0
                for label in (rng.choice(labels) for _ in range(rng.randrange(1, 8))):
                    clock[0] += rng.choice(silences)
                    limit = 0.5 if active else 0.2
                    if stopped is None and clock[0] - tracker.last_output >= limit:
                        stopped = f"早停：{limit:g} 秒无输出"
                    self.assertEqual(tracker.poll(), stopped)
                    if stopped:
                        break
                    line = {
                        "capacity": CAPACITY,
                        "normal": NORMAL,
                        "start": ACTIVE,
                        "end": DONE_ACTIVE,
                    }[label]
                    self.processor.feed_line(line + "\n")
                    tracker.record_line(line)
                    run = run + 1 if label == "capacity" else 0
                    active = (
                        True
                        if label == "start"
                        else False
                        if label == "end"
                        else active
                    )
                    if run >= 2:
                        stopped = f"早停：满载重连 {run} 次"
                        self.assertEqual(tracker.stall_reason, stopped)
                    if stopped:
                        break
                self.assertEqual(tracker.stall_reason, stopped)

    def test_continuous_output_is_not_interrupted(self):
        script = (
            "import time\nfor _ in range(60): print('{}', flush=True); time.sleep(0.05)"
        )
        with mock.patch.dict(os.environ, {"AGY_STALL_NO_OUTPUT_SEC": "2.0"}):
            timed_out, error = self.run_child(script, timeout_sec=60)
        self.assertFalse(timed_out)
        self.assertIsNone(error)
        self.assertIsNone(self.processor.stall_reason)


if __name__ == "__main__":
    unittest.main()
