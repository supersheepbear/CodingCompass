"""Linux CLI timing wiring and byte-for-byte Windows parser compatibility."""

import argparse
import contextlib
import io
from pathlib import Path
import unittest
from unittest.mock import patch

import platform_ops
from agy_task.commands import heavy_job_cmd as command
from agy_task.heavy_job import DEFAULT_QUEUE_TIMEOUT, DEFAULT_WAIT_MINUTES, PURPOSES


class HeavyJobCmdTest(unittest.TestCase):
    def parser(self, *, windows, legacy=False):
        parser = argparse.ArgumentParser(prog="agy-task.py")
        subparsers = parser.add_subparsers()
        if legacy:
            heavy = subparsers.add_parser("heavy-job", help="Run one heavy command under the host-wide lease")
            actions = heavy.add_subparsers(dest="heavy_action", required=True)
            run = actions.add_parser("run")
            run.add_argument("--purpose", required=True, choices=PURPOSES)
            wait = run.add_mutually_exclusive_group()
            wait.add_argument("--wait-minutes", type=float, default=None,
                              help=f"Queue wait limit in minutes (default: {DEFAULT_WAIT_MINUTES})")
            wait.add_argument("--queue-timeout", type=float, default=None,
                              help=f"Queue deadline in seconds (legacy alias; default: {DEFAULT_QUEUE_TIMEOUT})")
            run.add_argument("--output-dir", type=Path, help="Write host-idle evidence beside command output")
            run.add_argument("--allow-in-repair", action="store_true", default=False,
                             help="Allow running during repair phase and record an explicit override")
            run.add_argument("--runs-dir", type=Path, default=None, help="Runs root directory for ticket phase lookup")
            run.add_argument("--ticket", default=None, help="Optional owner/repo#N ticket override")
            run.add_argument("command", nargs=argparse.REMAINDER)
            status = actions.add_parser("status", help="Show current host lease holder and queued waiters")
            status.add_argument("--format", choices=("text", "json"), default="text",
                                help="Output format (default: text)")
        else:
            with patch.object(platform_ops, "IS_WINDOWS", windows):
                command.register(subparsers)
        return parser

    def invoke(self, *, windows, arguments, backend):
        parser = self.parser(windows=windows)
        args = parser.parse_args(["heavy-job", "run", *arguments])
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.object(platform_ops, "IS_WINDOWS", windows), \
                patch.object(command, "run_heavy", side_effect=backend) as run, \
                contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            with self.assertRaises(SystemExit) as exit:
                command.run(args)
        return exit.exception.code, stdout.getvalue(), stderr.getvalue(), run

    def test_linux_default_warm_and_explicit_cache_reach_timing_backend(self):
        for option, expected in (([], "warm"), (["--cache", "warm"], "warm"), (["--cache", "cold"], "cold")):
            with self.subTest(cache=expected, option=option):
                code, stdout, stderr, run = self.invoke(windows=False, backend=lambda *a, **k: 0,
                    arguments=["--purpose", "timing", *option, "--queue-timeout", "0",
                               "--output-dir", "evidence", "--", "python3", "-c", "pass"])
                self.assertEqual((code, stdout, stderr), (0, "", ""))
                run.assert_called_once_with(["python3", "-c", "pass"], purpose="timing",
                    queue_timeout=0, output_dir=Path("evidence"), cache=expected,
                    allow_in_repair=False, runs_dir=None, ticket=None)

    def test_linux_s7_smoke_alias_is_gone(self):
        with contextlib.redirect_stderr(io.StringIO()) as stderr:
            with self.assertRaises(SystemExit) as exit:
                self.parser(windows=False).parse_args(
                    ["heavy-job", "run", "--purpose", "s7-smoke", "--", "python3", "-c", "pass"])
        self.assertEqual(exit.exception.code, 2)
        self.assertIn("invalid choice: 's7-smoke'", stderr.getvalue())

    def test_main_cli_dispatch_reaches_linux_timing_without_launching_real_work(self):
        from agy_task.cli import main
        with patch.object(platform_ops, "IS_WINDOWS", False), \
                patch.object(command, "run_heavy", return_value=0) as run:
            with self.assertRaises(SystemExit) as exit:
                main(["heavy-job", "run", "--purpose", "timing", "--cache", "cold",
                      "--", "python3", "-c", "sum(range(10**7))"])
        self.assertEqual(exit.exception.code, 0)
        run.assert_called_once_with(["python3", "-c", "sum(range(10**7))"],
                                   purpose="timing", queue_timeout=3600.0, output_dir=None, cache="cold",
                                   allow_in_repair=False, runs_dir=None, ticket=None)

    def test_windows_backend_arguments_and_silent_success_are_unchanged(self):
        code, stdout, stderr, run = self.invoke(windows=True, backend=lambda *a, **k: 7,
            arguments=["--purpose", "timing", "--", "python", "-c", "pass"])
        self.assertEqual((code, stdout, stderr), (7, "", ""))
        run.assert_called_once_with(["python", "-c", "pass"], purpose="timing",
                                    queue_timeout=3600.0, output_dir=None,
                                    allow_in_repair=False, runs_dir=None, ticket=None)
        code2, _, _, run2 = self.invoke(windows=True, backend=lambda *a, **k: 0,
            arguments=["--purpose", "smoke", "--allow-in-repair", "--ticket", "o/r#1", "--", "python", "-c", "pass"])
        self.assertEqual(code2, 0)
        run2.assert_called_once_with(["python", "-c", "pass"], purpose="smoke",
                                     queue_timeout=3600.0, output_dir=None,
                                     allow_in_repair=True, runs_dir=None, ticket="o/r#1")

    def test_wait_minutes_option_sets_timeout_and_rejects_conflict_with_queue_timeout(self):
        code, stdout, stderr, run = self.invoke(windows=False, backend=lambda *a, **k: 0,
            arguments=["--purpose", "smoke", "--wait-minutes", "15", "--", "python3", "-c", "pass"])
        self.assertEqual((code, stdout, stderr), (0, "", ""))
        run.assert_called_once_with(["python3", "-c", "pass"], purpose="smoke",
                                    queue_timeout=900.0, output_dir=None, cache="warm",
                                    allow_in_repair=False, runs_dir=None, ticket=None)
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as exit:
                self.parser(windows=False).parse_args(
                    ["heavy-job", "run", "--purpose", "smoke", "--wait-minutes", "5", "--queue-timeout", "10", "--", "x"])
        self.assertEqual(exit.exception.code, 2)

    def test_windows_help_and_parse_errors_match_original_parser_bytes(self):
        for arguments in (["heavy-job", "run", "--help"],
                          ["heavy-job", "run", "--purpose", "s7-smoke"],
                          ["heavy-job", "run", "--purpose", "timing", "--cache", "cold"]):
            results = []
            for legacy in (False, True):
                stdout, stderr = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                    with self.assertRaises(SystemExit) as exit:
                        self.parser(windows=True, legacy=legacy).parse_args(arguments)
                results.append((exit.exception.code, stdout.getvalue().encode(), stderr.getvalue().encode()))
            self.assertEqual(*results)

    def test_linux_invalid_cache_is_rejected_before_backend(self):
        with patch.object(command, "run_heavy") as run, contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as exit:
                self.parser(windows=False).parse_args(["heavy-job", "run", "--purpose", "timing", "--cache", "hot"])
        self.assertEqual(exit.exception.code, 2)
        run.assert_not_called()

    def test_command_payload_after_separator_is_not_parsed_as_cache(self):
        _, _, _, run = self.invoke(windows=False, backend=lambda *a, **k: 0,
            arguments=["--purpose", "timing", "--", "tool", "--cache", "cold"])
        self.assertEqual(run.call_args.args[0], ["tool", "--cache", "cold"])
        self.assertEqual(run.call_args.kwargs["cache"], "warm")

    def test_missing_command_and_backend_failures_keep_existing_exit_contract(self):
        for windows in (False, True):
            with self.subTest(windows=windows):
                code, stdout, stderr, run = self.invoke(windows=windows, backend=lambda *a, **k: 0,
                    arguments=["--purpose", "timing", "--"])
                self.assertEqual((code, stdout, stderr), ("heavy-job requires -- <command...>", "", ""))
                run.assert_not_called()
                for error, expected, message in ((OSError("no cgroup"), 1, "Refusal: no cgroup\n"),
                                                  (TimeoutError("queue timed out"), 124, "Refusal (timeout): queue timed out\n"),
                                                  (ValueError("invalid"), 1, "Refusal: invalid\n"),
                                                  (KeyboardInterrupt(), 130, "")):
                    with self.subTest(error=type(error).__name__):
                        def fail(*args, **kwargs):
                            raise error
                        code, stdout, stderr, _ = self.invoke(windows=windows, backend=fail,
                            arguments=["--purpose", "timing", "--", "python3", "-c", "pass"])
                        self.assertEqual((code, stdout, stderr), (expected, "", message))

    def test_status_subcommand_prints_text_and_json(self):
        fake = {"state": "no_holder_seen", "held": None, "lock_path": "/tmp/fake.lock", "holder": None, "waiters": []}
        for fmt, expected in (
            ("text", "锁状态: 未检测到持有者（查询仅供参考，能否拿到锁以排队为准）"),
            ("json", '"state": "no_holder_seen"'),
        ):
            with self.subTest(fmt=fmt):
                args = self.parser(windows=False).parse_args(["heavy-job", "status", "--format", fmt])
                stdout = io.StringIO()
                with patch.object(command, "inspect_lease", return_value=fake), contextlib.redirect_stdout(stdout):
                    with self.assertRaises(SystemExit) as exit:
                        command.run(args)
                self.assertEqual(exit.exception.code, 0)
                self.assertIn(expected, stdout.getvalue())


if __name__ == "__main__":
    unittest.main()
