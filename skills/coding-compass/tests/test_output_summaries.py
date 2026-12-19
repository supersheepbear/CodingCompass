"""Tests for default summary output (<= 2048 bytes) and --verbose flag."""

import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
TESTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

try:
    from .helpers import assert_text_in, slow
except ImportError:
    from helpers import assert_text_in, slow

import browser_check
from agy_task.integrate import integrate_branch
from agy_task.output import format_cmd_failure_output, format_run_finished_output
from agy_task.wait import wait_for_runs
from agy_task.watch import watch_runs
import run_fast


class TestOutputSummaries(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp(prefix="test_output_")

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_browser_check_output_limits_and_verbose(self):
        steps = [{"step": {"click": f"#button-{i}"}, "ok": True, "error": None} for i in range(100)]
        steps.append({"step": {"click": "#final-submit-button"}, "ok": False, "error": "Not found"})
        rep = {
            "url": "http://127.0.0.1:8765/test", "ok": False,
            "console_errors": ["Uncaught ReferenceError: foo is not defined in bundle.js:123"],
            "page_errors": [], "external_requests": [],
            "facts": {"title": "Test Page", "items_count": 42}, "steps": steps, "duration_s": 2.45,
        }

        old_rep = os.environ.get("FAKE_BROWSER_REPORT")
        os.environ["FAKE_BROWSER_REPORT"] = json.dumps(rep)
        try:
            # 1. Default output
            buf_def = io.StringIO()
            with contextlib.redirect_stdout(buf_def):
                rc_def = browser_check.main(["http://127.0.0.1:8765/test", "--allow-in-tests"])
            self.assertEqual(rc_def, 1)
            out_def = buf_def.getvalue()
            self.assertLessEqual(len(out_def.encode("utf-8")), 2048, f"Default output exceeded 2048 bytes: {len(out_def)}")
            self.assertIn("report", out_def.lower())
            self.assertIn("foo is not defined", out_def)
            self.assertIn("items_count", out_def)
            self.assertIn("#final-submit-button", out_def)
            self.assertNotIn("#button-50", out_def, "Successful steps should be omitted from default summary")

            # 2. Verbose output
            buf_verb = io.StringIO()
            with contextlib.redirect_stdout(buf_verb):
                rc_verb = browser_check.main(["http://127.0.0.1:8765/test", "--allow-in-tests", "--verbose"])
            self.assertEqual(rc_verb, 1)
            out_verb = buf_verb.getvalue()
            self.assertGreater(len(out_verb.encode("utf-8")), 2048, "Verbose output should be larger than 2048 bytes")
            self.assertIn("#button-50", out_verb)
            self.assertGreater(len(out_verb), len(out_def))
        finally:
            if old_rep is None:
                os.environ.pop("FAKE_BROWSER_REPORT", None)
            else:
                os.environ["FAKE_BROWSER_REPORT"] = old_rep

    @slow
    def test_integrate_output_limits_and_verbose(self):
        repo_dir = Path(self.temp_dir) / "repo"
        repo_dir.mkdir(parents=True, exist_ok=True)
        git_env = {**os.environ, "GIT_AUTHOR_NAME": "T", "GIT_AUTHOR_EMAIL": "t@t.com", "GIT_COMMITTER_NAME": "T", "GIT_COMMITTER_EMAIL": "t@t.com"}
        def run_git(*args):
            subprocess.run(["git", *args], cwd=str(repo_dir), check=True, env=git_env)
        run_git("init", "-q", "-b", "main")
        run_git("config", "user.name", "T")
        run_git("config", "user.email", git_env["GIT_AUTHOR_EMAIL"])
        (repo_dir / "f.txt").write_text("a\n", encoding="utf-8")
        run_git("add", ".")
        run_git("commit", "-q", "-m", "1")
        run_git("checkout", "-q", "-b", "task-branch")
        (repo_dir / "t.txt").write_text("b\n", encoding="utf-8")
        run_git("add", ".")
        run_git("commit", "-q", "-m", "2")
        run_git("checkout", "-q", "main")

        script_ext = ".bat" if os.name == "nt" else ".sh"
        test_script = Path(self.temp_dir) / f"failing{script_ext}"
        content = (
            "@echo off\r\nfor /l %%i in (1,1,60) do echo Noise line %%i padding text long enough to fill output size\r\necho FAIL: test_fail assertion: 42 != 43\r\nexit /b 1\r\n"
            if os.name == "nt" else
            "#!/bin/sh\nfor i in $(seq 1 60); do echo \"Noise line $i padding text long enough to fill output size\"; done\necho \"FAIL: test_fail assertion: 42 != 43\"\nexit 1\n"
        )
        test_script.write_text(content, encoding="utf-8")
        if os.name != "nt":
            test_script.chmod(0o755)

        buf_out, buf_err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(buf_out), contextlib.redirect_stderr(buf_err):
            rc_def = integrate_branch(worktree=repo_dir, task_branch="task-branch", into="main", test_cmd=str(test_script), keep=True, verbose=False)
        self.assertEqual(rc_def, 4)
        c_def = buf_out.getvalue() + buf_err.getvalue()
        self.assertLessEqual(len(c_def.encode("utf-8")), 2048)
        self.assertIn("FAIL: test_fail assertion: 42 != 43", c_def)
        self.assertNotIn("Noise line 10 padding", c_def)

        run_git("reset", "-q", "--hard", "HEAD~1")
        buf_out_v, buf_err_v = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(buf_out_v), contextlib.redirect_stderr(buf_err_v):
            rc_verb = integrate_branch(worktree=repo_dir, task_branch="task-branch", into="main", test_cmd=str(test_script), keep=True, verbose=True)
        self.assertEqual(rc_verb, 4)
        c_verb = buf_out_v.getvalue() + buf_err_v.getvalue()
        self.assertGreater(len(c_verb.encode("utf-8")), 2048)
        self.assertIn("Noise line 10 padding", c_verb)

    def test_run_fast_output_limits_and_verbose(self):
        # History snapshots have their own tests; this synthetic suite checks output only.
        self.enterContext(mock.patch("run_fast.RealHistoryGuard", side_effect=contextlib.nullcontext))
        # Create a tiny synthetic suite with a failing test producing a large traceback
        suite_dir = Path(self.temp_dir) / "synthetic_suite"
        suite_dir.mkdir()
        (suite_dir / "test_synthetic.py").write_text(
            'import unittest\n'
            'class SyntheticTest(unittest.TestCase):\n'
            '    def test_pass(self):\n'
            '        pass\n'
            '    def test_fail_large(self):\n'
            '        padding = "\\n".join([f"Traceback frame {i:03d}: function_call_nested()" for i in range(80)])\n'
            '        self.fail(f"Synthetic failure message\\n{padding}\\nFINAL ERROR: assertion mismatch")\n',
            encoding="utf-8",
        )

        # 1. Default run_fast output
        buf_out, buf_err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(buf_out), contextlib.redirect_stderr(buf_err):
            rc_def = run_fast.run_fast_suite(["run_fast.py", "-s", str(suite_dir)])
        self.assertEqual(rc_def, 1)
        combined_def = buf_out.getvalue() + buf_err.getvalue()
        self.assertLessEqual(len(combined_def.encode("utf-8")), 2048, f"Default run_fast output > 2048 bytes: {len(combined_def)}")
        self.assertIn("FINAL ERROR: assertion mismatch", combined_def)
        self.assertNotIn("Traceback frame 005", combined_def, "Early frames should be trimmed in summary")

        # 2. Verbose run_fast output
        buf_out_v, buf_err_v = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(buf_out_v), contextlib.redirect_stderr(buf_err_v):
            rc_verb = run_fast.run_fast_suite(["run_fast.py", "-s", str(suite_dir), "--verbose"])
        self.assertEqual(rc_verb, 1)
        combined_verb = buf_out_v.getvalue() + buf_err_v.getvalue()
        self.assertGreater(len(combined_verb.encode("utf-8")), 2048, "Verbose run_fast output should be > 2048 bytes")
        self.assertIn("Traceback frame 005", combined_verb)

    def test_wait_output_limits_and_verbose(self):
        runs_dir = Path(self.temp_dir) / "runs"
        run_id = "worker-fail-wait"
        r_dir = runs_dir / run_id
        r_dir.mkdir(parents=True)

        large_err = "\n".join([f"Error log entry {i:03d}: operation failed with status code 500" for i in range(80)])
        large_err += "\nFATAL ROOT CAUSE: database connection dropped unexpectedly"

        res_data = {
            "conversation_id": f"conv-{run_id}",
            "status": "ERROR",
            "exit_code": 1,
            "error": large_err,
        }
        (r_dir / "result.json").write_text(json.dumps(res_data, indent=2), encoding="utf-8")
        (r_dir / "run.json").write_text(json.dumps({"run_id": run_id, "latest_status": "ERROR", "turn_count": 1}), encoding="utf-8")

        # 1. Default wait output
        buf_def = io.StringIO()
        with contextlib.redirect_stdout(buf_def):
            rc_def = wait_for_runs(target_ids=[run_id], runs_dir=runs_dir, watch=False, verbose=False)
        self.assertEqual(rc_def, 0)
        out_def = buf_def.getvalue()
        self.assertLessEqual(len(out_def.encode("utf-8")), 2048, f"Default wait output > 2048 bytes: {len(out_def)}")
        self.assertIn("FATAL ROOT CAUSE: database connection dropped unexpectedly", out_def)
        self.assertNotIn("Error log entry 005", out_def)

        # 2. Verbose wait output
        buf_verb = io.StringIO()
        with contextlib.redirect_stdout(buf_verb):
            rc_verb = wait_for_runs(target_ids=[run_id], runs_dir=runs_dir, watch=False, verbose=True)
        self.assertEqual(rc_verb, 0)
        out_verb = buf_verb.getvalue()
        self.assertGreater(len(out_verb.encode("utf-8")), 2048, "Verbose wait output should be > 2048 bytes")
        self.assertIn("Error log entry 005", out_verb)

    def test_watch_output_limits_and_verbose(self):
        runs_dir = Path(self.temp_dir) / "runs"
        run_id = "worker-fail-watch"
        r_dir = runs_dir / run_id
        r_dir.mkdir(parents=True)

        large_err = "\n".join([f"Stream trace {i:03d}: task executing command with unexpected output" for i in range(80)])
        large_err += "\nWATCH FAILURE: command exited with status 137"

        res_data = {
            "conversation_id": f"conv-{run_id}",
            "status": "FAILED",
            "exit_code": 1,
            "error": large_err,
        }
        (r_dir / "result.json").write_text(json.dumps(res_data, indent=2), encoding="utf-8")
        (r_dir / "run.json").write_text(json.dumps({"run_id": run_id, "latest_status": "FAILED", "turn_count": 1}), encoding="utf-8")

        # 1. Default watch output
        buf_def = io.StringIO()
        with contextlib.redirect_stdout(buf_def):
            rc_def = watch_runs(target_ids=[run_id], runs_dir=runs_dir, poll_sec=0.01, verbose=False)
        self.assertEqual(rc_def, 0)
        out_def = buf_def.getvalue()
        self.assertLessEqual(len(out_def.encode("utf-8")), 2048, f"Default watch output > 2048 bytes: {len(out_def)}")
        self.assertIn("WATCH FAILURE: command exited with status 137", out_def)
        self.assertNotIn("Stream trace 005", out_def)

        # 2. Verbose watch output
        buf_verb = io.StringIO()
        with contextlib.redirect_stdout(buf_verb):
            rc_verb = watch_runs(target_ids=[run_id], runs_dir=runs_dir, poll_sec=0.01, verbose=True)
        self.assertEqual(rc_verb, 0)
        out_verb = buf_verb.getvalue()
        self.assertGreater(len(out_verb.encode("utf-8")), 2048, "Verbose watch output should be > 2048 bytes")
        self.assertIn("Stream trace 005", out_verb)

    def test_assert_text_in_helper(self):
        # 1. Matches text correctly
        assert_text_in("hello", "a big text with hello world")

        # 2. Fails on big text and shows only nearby lines
        haystack = "\n".join([f"line_{i:04d} content of file" for i in range(500)])
        with self.assertRaises(AssertionError) as ctx:
            assert_text_in("line_0250 typo_content", haystack)

        err = str(ctx.exception)
        self.assertLessEqual(len(err.encode("utf-8")), 2048)
        self.assertIn("Closest match", err)
        self.assertIn("line_0250", err)
        self.assertNotIn("line_0010", err)

    def test_f10_error_followed_by_cleanup_lines_retains_error(self):
        cleanup_lines = [f"Teardown cleanup line {i:02d} deleting resource" for i in range(20)]
        cmd_out = "FAIL: test_something failed with critical root cause\n" + "\n".join(cleanup_lines)
        summary = format_cmd_failure_output(cmd_out)
        self.assertIn("critical root cause", summary, "Error line must be kept despite 20 cleanup lines")

        runs_dir = Path(self.temp_dir) / "f10_runs"
        r_dir = runs_dir / "worker-f10"
        r_dir.mkdir(parents=True)
        res_data = {
            "status": "ERROR",
            "error": "Account switch limit (2) reached for run worker-f10",
            "response": "\n".join(cleanup_lines),
        }
        res_file = r_dir / "result.json"
        res_file.write_text(json.dumps(res_data), encoding="utf-8")
        out = format_run_finished_output("worker-f10", "ERROR", res_file, run_dir=r_dir, verbose=False)
        self.assertIn("Account switch limit (2) reached", out, "Run summary must keep error when response has cleanup lines")

    def test_f11_long_failure_line_bounded_to_2048_bytes(self):
        long_line = "FAIL: " + ("X" * 3000)
        summary = format_cmd_failure_output(long_line)
        self.assertLessEqual(len(summary.encode("utf-8")), 2048)
        self.assertIn("cut", summary.lower())

        runs_dir = Path(self.temp_dir) / "f11_runs"
        r_dir = runs_dir / "worker-f11"
        r_dir.mkdir(parents=True)
        res_data = {"status": "ERROR", "error": long_line}
        res_file = r_dir / "result.json"
        res_file.write_text(json.dumps(res_data), encoding="utf-8")
        out = format_run_finished_output("worker-f11", "ERROR", res_file, run_dir=r_dir, verbose=False)
        self.assertLessEqual(len(out.encode("utf-8")), 2048)

    def test_a4_browser_check_summary_includes_external_requests(self):
        rep = {
            "url": "http://127.0.0.1:8765/unauthorized", "ok": False,
            "console_errors": [], "page_errors": [],
            "external_requests": ["https://evil-analytics.com/track?uid=12345"],
            "facts": {}, "steps": [{"step": {"click": "#btn"}, "ok": True, "error": None}],
            "duration_s": 0.5,
        }
        old_rep = os.environ.get("FAKE_BROWSER_REPORT")
        os.environ["FAKE_BROWSER_REPORT"] = json.dumps(rep)
        try:
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = browser_check.main(["http://127.0.0.1:8765/unauthorized", "--allow-in-tests"])
            self.assertEqual(rc, 1)
            self.assertIn("evil-analytics.com", buf.getvalue())
        finally:
            if old_rep is None:
                os.environ.pop("FAKE_BROWSER_REPORT", None)
            else:
                os.environ["FAKE_BROWSER_REPORT"] = old_rep

    def test_a5_error_plus_long_response_retains_error(self):
        r_dir = Path(self.temp_dir) / "a5_runs" / "worker-a5"
        r_dir.mkdir(parents=True)
        long_resp = "\n".join([f"Agent line {i:03d} details" for i in range(50)])
        res_file = r_dir / "result.json"
        res_file.write_text(json.dumps({"status": "ERROR", "error": "Disk quota exceeded", "response": long_resp}), encoding="utf-8")
        out = format_run_finished_output("worker-a5", "ERROR", res_file, run_dir=r_dir, verbose=False)
        self.assertIn("Disk quota exceeded", out)
        self.assertLessEqual(len(out.encode("utf-8")), 2048)

    def test_a9_wait_and_watch_reading_running_state(self):
        runs_dir = Path(self.temp_dir) / "running_runs"
        r_dir = runs_dir / "worker-running"
        r_dir.mkdir(parents=True)
        (r_dir / "run.json").write_text(json.dumps({"run_id": "worker-running", "latest_status": "RUNNING", "turn_count": 1}), encoding="utf-8")
        (r_dir / "brief.md").write_text("running brief", encoding="utf-8")

        buf_err = io.StringIO()
        with contextlib.redirect_stderr(buf_err):
            rc_wait = wait_for_runs(["worker-running"], runs_dir=runs_dir, timeout_sec=0.03, poll_interval=0.01, watch=False)
        self.assertEqual(rc_wait, 2)
        self.assertIn("worker-running", buf_err.getvalue())

        def complete():
            time.sleep(0.02)
            (r_dir / "result.json").write_text(json.dumps({"status": "SUCCESS", "response": "done"}), encoding="utf-8")
        t = threading.Thread(target=complete)
        t.start()
        buf_out = io.StringIO()
        with contextlib.redirect_stdout(buf_out):
            rc_watch = watch_runs(["worker-running"], runs_dir=runs_dir, poll_sec=0.01, verbose=False)
        t.join()
        self.assertEqual(rc_watch, 0)
        self.assertIn("[worker-running] SUCCESS", buf_out.getvalue())


if __name__ == "__main__":
    unittest.main()
