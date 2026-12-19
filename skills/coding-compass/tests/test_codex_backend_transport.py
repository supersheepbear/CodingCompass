"""Tests for Codex backend fallback, stdin transport, and blocked receipts."""

import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest import mock

_tests_dir = Path(__file__).resolve().parent
_scripts_dir = _tests_dir.parent / "scripts"
for _p in (_scripts_dir, _tests_dir):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from agy_task import cli, runner
from helpers import codex_first_agents_config, create_fake_agy, slow
from test_codex_backend import CodexBackendSetupMixin


class CodexBackendTransportTest(CodexBackendSetupMixin, unittest.TestCase):
    @slow
    def test_codex_quota_exhausted_falls_back_to_agy(self):
        fake_agy = create_fake_agy(self.temp_dir / "fake_agy.py")
        agy_record = self.temp_dir / "agy_record.json"
        env = {
            "CODEX_BIN": f"{sys.executable} {self.fake_codex.resolve()}",
            "FAKE_CODEX_RECORD": str(self.record_file),
            "FAKE_CODEX_MODE": "quota",
            "AGY_BIN": str(fake_agy),
            "FAKE_AGY_RECORD_FILE": str(agy_record),
            "AGY_TASK_AGENTS_CONFIG": str(codex_first_agents_config(self.temp_dir)),
        }
        parser = cli.build_parser()
        args = parser.parse_args([
            "spawn", "--id", "codex-quota-run", "--brief", str(self.brief_file),
            "--cwd", str(self.workspace_dir), "--why", "test codex quota",
            "--runs-dir", str(self.runs_dir), "--agent", "codex", "--model", "model-a",
            "--group", "smoke", "--task-role", "worker", "--foreground",
        ])
        with mock.patch.dict(os.environ, env):
            with mock.patch("agy_task.runner.notify_quota_exhausted") as mock_notify:
                with self.assertRaises(SystemExit) as ctx:
                    cli.cmd_spawn(args)
                self.assertEqual(ctx.exception.code, 0)
                mock_notify.assert_not_called()
        result = json.loads((self.runs_dir / "codex-quota-run" / "result.json").read_text(encoding="utf-8"))
        self.assertEqual(result["status"], "SUCCESS")
        record = json.loads(agy_record.read_text(encoding="utf-8"))
        self.assertIn("model-c", record["args"])
        self.assertEqual(len(self.record_file.read_text(encoding="utf-8").splitlines()), 1)

    def test_codex_stdin_is_devnull(self):
        with mock.patch("subprocess.Popen") as mock_popen:
            mock_proc = mock.MagicMock()
            mock_proc.pid = 999
            mock_proc.returncode = 0
            mock_proc.stdout.readline.return_value = ""
            mock_proc.stdout.readlines.return_value = []
            mock_proc.poll.return_value = 0
            mock_popen.return_value = mock_proc

            stderr_path = self.temp_dir / "stderr.txt"
            turn_dir = self.runs_dir / "stdin_test" / "turns" / "001"
            turn_dir.mkdir(parents=True)
            proc_obj = runner.StreamProcessor(
                task_id="stdin_test", run_dir=turn_dir.parent, events_path=self.temp_dir / "events.jsonl",
                title="test", parent_id=None, cwd=self.workspace_dir, output_dir=turn_dir,
            )
            runner._execute_turn_proc(
                cmd=["echo", "test"], cwd=self.workspace_dir, env={}, processor=proc_obj,
                stderr_file=stderr_path, timeout_sec=5.0,
            )
            _, kwargs = mock_popen.call_args
            self.assertEqual(kwargs.get("stdin"), subprocess.DEVNULL)

        stdin_path = turn_dir / "brief.md"
        stdin_path.write_bytes("中文 stdin".encode())
        actual_popen = subprocess.Popen
        with mock.patch("subprocess.Popen", wraps=actual_popen) as launched:
            runner._execute_turn_proc(
                cmd=[sys.executable, "-c", "import sys; sys.stdin.buffer.read()", "-"],
                cwd=self.workspace_dir, env=os.environ.copy(), processor=proc_obj,
                stderr_file=stderr_path, timeout_sec=5.0, stdin_path=stdin_path,
            )
        self.assertNotEqual(launched.call_args.kwargs["stdin"], subprocess.DEVNULL)
        self.assertTrue(launched.call_args.kwargs["stdin"].closed)

    def test_codex_input_failures_are_public_errors(self) -> None:
        for failure in ("no_read", "write", "open"):
            with self.subTest(failure=failure):
                env = {"CODEX_BIN": f"{sys.executable} {self.fake_codex}",
                       "FAKE_CODEX_MODE": "no_read" if failure == "no_read" else "success"}
                original_write, original_open = Path.write_bytes, Path.open

                def write(path, data, failure=failure, original_write=original_write):
                    if failure == "write" and path.name == "brief.md":
                        raise OSError("B3 input write denied")
                    return original_write(path, data)

                def open_input(path, *args, failure=failure, original_open=original_open, **kwargs):
                    if failure == "open" and path.name == "brief.md" and args == ("rb",):
                        raise OSError("B3 input open denied")
                    return original_open(path, *args, **kwargs)

                with mock.patch.dict(os.environ, env), mock.patch.object(Path, "write_bytes", write), mock.patch.object(Path, "open", open_input):
                    code = runner.run_headless_agy(
                        f"input-{failure}", "中文任务", self.workspace_dir,
                        runs_dir=self.runs_dir, no_account_check=True, agent="codex", model="gpt-6.1-sol")
                self.assertEqual(code, 1)
                result = json.loads((self.runs_dir / f"input-{failure}/result.json").read_text(encoding="utf-8"))
                self.assertEqual(result["status"], "ERROR")
                self.assertIn("stdin_not_consumed" if failure == "no_read" else "launch_failed" if failure == "write" else "stdin_transport_failed", result["error"])
                if failure == "write":
                    self.assertEqual(result["error_details"]["stage"], "launch")
                    self.assertEqual(result["error_details"]["exception_type"], "OSError")
                    self.assertIn("B3 input write denied", result["error_details"].get("message", ""))
                    self.assertIsNone(result["exit_code"])

    def test_codex_deadline_and_interrupt_close_input(self) -> None:
        for interrupted in (False, True):
            with self.subTest(interrupted=interrupted):
                env = {"CODEX_BIN": f"{sys.executable} {self.fake_codex}",
                       "FAKE_CODEX_MODE": "success" if interrupted else "silent"}
                actual_popen = subprocess.Popen
                with mock.patch.dict(os.environ, env), mock.patch("subprocess.Popen", wraps=actual_popen) as launched:
                    if interrupted:
                        with mock.patch.object(runner.StreamProcessor, "feed_line", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
                            runner.run_headless_agy("interrupt", "中文任务", self.workspace_dir,
                                runs_dir=self.runs_dir, no_account_check=True, agent="codex", model="gpt-6.1-sol")
                    else:
                        code = runner.run_headless_agy("timeout", "中文任务", self.workspace_dir,
                            runs_dir=self.runs_dir, no_account_check=True, agent="codex", model="gpt-6.1-sol", timeout_sec=0.2)
                        self.assertEqual(code, 1)
                        result = json.loads((self.runs_dir / "timeout/result.json").read_text(encoding="utf-8"))
                        self.assertEqual(result["status"], "TIMEOUT")
                    inputs = [call.kwargs["stdin"] for call in launched.call_args_list
                              if call.kwargs.get("stdin") is not None and call.kwargs["stdin"] != subprocess.DEVNULL]
                    self.assertEqual(len(inputs), 1)
                    self.assertTrue(inputs[0].closed)

    @slow
    def test_codex_receipt_conclusion_blocked_yields_blocked_status(self):
        env = {
            "CODEX_BIN": f"{sys.executable} {self.fake_codex.resolve()}",
            "FAKE_CODEX_RECORD": str(self.record_file),
            "FAKE_CODEX_MODE": "receipt_blocked",
        }
        parser = cli.build_parser()
        args = parser.parse_args([
            "spawn", "--id", "codex-blocked-run", "--brief", str(self.brief_file),
            "--cwd", str(self.workspace_dir), "--why", "test blocked conclusion",
            "--runs-dir", str(self.runs_dir), "--agent", "codex", "--group", "smoke",
            "--foreground",
        ])
        with mock.patch.dict(os.environ, env):
            with self.assertRaises(SystemExit) as ctx:
                cli.cmd_spawn(args)
            self.assertEqual(ctx.exception.code, 6)

        run_dir = self.runs_dir / "codex-blocked-run"
        res = json.loads((run_dir / "result.json").read_text(encoding="utf-8"))
        self.assertEqual(res.get("status"), "BLOCKED")
        self.assertEqual(res["receipt"].get("conclusion"), "blocked")
        self.assertFalse((run_dir / "approval_request.json").exists())


class ExplicitModelGuardTest(unittest.TestCase):
    def test_backend_refuses_missing_model(self):
        from agy_task import runner
        backend = runner.get_backend("codex")
        with self.assertRaises(ValueError):
            backend.build_cmd("p", None, None, None, None, None, Path("."), Path("."), Path("."))


if __name__ == "__main__":
    unittest.main()
