import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

CLI = Path(__file__).resolve().parents[1] / "scripts" / "agy-task.py"
sys.path.insert(0, str(CLI.parent))


class _ReceiptTestMixin:
    def setUp(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.runs = Path(holder.name) / "中文回执 runs"
        self.runs.mkdir()
        run = self.runs / "r1"
        run.mkdir()
        (run / "result.json").write_text(
            json.dumps(
                {
                    "status": "SUCCESS",
                    "exit_code": 0,
                    "receipt": {"text": "- **Conclusion:** 完成"},
                    "response": "全文 reply\n## Receipt\n- **Conclusion:** 完成",
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        (run / "run.json").write_text(
            json.dumps({"turn_count": 1, "network": True}), encoding="utf-8"
        )

    def cli(self, *args, runs_dir=None):
        return subprocess.run(
            [sys.executable, str(CLI), "receipt", "--runs-dir", str(runs_dir or self.runs), *args],
            capture_output=True,
            check=False,
            env={**os.environ, "PYTHONIOENCODING": "cp1252"},
        )

    def _write_turn_run(self, run_id, turn, payload, turn_count=None):
        run = self.runs / run_id
        turn_dir = run / "turns" / f"{turn:03d}"
        turn_dir.mkdir(parents=True, exist_ok=True)
        (turn_dir / "result.json").write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8"
        )
        if turn_count is not None:
            (run / "run.json").write_text(
                json.dumps({"turn_count": turn_count}), encoding="utf-8"
            )
        return run

    def _assert_error_blank_marks_read(self, proc, run, run_id):
        self.assertEqual(proc.returncode, 1, proc.stderr.decode("utf-8"))
        out = proc.stdout.decode("utf-8")
        self.assertIn("回执字段缺失，已自动标记为已读", out)
        self.assertIn("dismiss", out)
        self.assertIn(run_id, out)
        self.assertIn("--why", out)
        self.assertIn("<理由>", out)
        self.assertIn("--runs-dir", out)
        self.assertIn(str(self.runs.resolve()), out)
        marker = run / "receipt_read.json"
        self.assertTrue(marker.is_file())
        self.assertEqual(json.loads(marker.read_text(encoding="utf-8"))["turn"], 1)
        return out

    def _resume_with_original_goal(self, new_brief):
        from agy_task import build_parser

        run = self.runs / "r1"
        (run / "run.json").write_text(
            json.dumps(
                {
                    "conversation_id": "original",
                    "cwd": str(self.runs),
                    "agent": "agy",
                    "model": "gemini-3.8-flash-high",
                    "group": "smoke",
                }
            ),
            encoding="utf-8",
        )
        first = run / "turns/001"
        first.mkdir(parents=True)
        (first / "brief.md").write_text(
            "## Goal\nFix dispatch, safely.\n## Why\nTest\n", encoding="utf-8"
        )
        brief = self.runs / "new goal.md"
        brief.write_text(new_brief, encoding="utf-8")
        argv = ["resume", "--id", "r1", "--runs-dir", str(self.runs)]
        argv.extend(["--brief", str(brief), "--why", "continue task", "--no-account-check", "--foreground"])
        return build_parser().parse_args(argv)


class ReceiptCommandTest(_ReceiptTestMixin, unittest.TestCase):
    def test_prints_receipt_as_utf8(self):
        proc = self.cli("--id", "r1")
        self.assertEqual(proc.returncode, 0)
        out = proc.stdout.decode("utf-8")
        self.assertIn("[r1] status: SUCCESS", out)
        self.assertIn("- **Conclusion:** 完成", out)
        self.assertNotIn("全文 reply", out)
        self.assertIn("basis: legacy top-level result", out)
        for token in ("agy-task.py", "receipt", "--id", "r1", "--response", "--runs-dir"):
            self.assertIn(token, out)
        self.assertIn("network: true", out)

    def test_response_flag_prints_full_reply(self):
        proc = self.cli("--id", "r1", "--response")
        self.assertEqual(proc.returncode, 0)
        self.assertIn(
            "全文 reply\n## Receipt\n- **Conclusion:** 完成",
            proc.stdout.decode("utf-8").replace("\r\n", "\n"),
        )

    def test_missing_run_exits_with_error(self):
        proc = self.cli("--id", "nope")
        self.assertEqual(proc.returncode, 1)
        err = proc.stderr.decode("utf-8")
        self.assertIn("no result.json", err)
        self.assertIn("run folder is absent", err)
        self.assertIn("nope", err)
        self.assertIn(str(self.runs.resolve()), err)

    def test_latest_turn_result_wins_over_stale_top_level(self):
        old = {"status": "SUCCESS", "exit_code": 0, "receipt": {"text": "旧回执"}, "response": "旧全文"}
        run = self._write_turn_run("r2", 1, old, turn_count=2)
        self._write_turn_run(
            "r2",
            2,
            {"status": "SUCCESS", "exit_code": 0, "receipt": {"text": "新回执"}, "response": "新全文"},
        )
        (run / "result.json").write_text(
            json.dumps(old, ensure_ascii=False), encoding="utf-8"
        )

        proc = self.cli("--id", "r2")
        out = proc.stdout.decode("utf-8")
        self.assertEqual(proc.returncode, 0)
        self.assertIn("新回执", out)
        self.assertNotIn("旧回执", out)

        full = self.cli("--id", "r2", "--response").stdout.decode("utf-8")
        self.assertIn("新全文", full)
        self.assertNotIn("旧全文", full)

    def test_pending_latest_turn_does_not_present_prior_success(self):
        old = {"status": "SUCCESS", "exit_code": 0, "receipt": {"text": "旧回执"}, "response": "旧全文"}
        run = self._write_turn_run("r3", 1, old, turn_count=2)
        (run / "run.json").write_text(
            json.dumps({"turn_count": 2, "latest_status": "RUNNING"}), encoding="utf-8"
        )
        (run / "turns/002").mkdir()
        (run / "result.json").write_text(
            json.dumps(old, ensure_ascii=False), encoding="utf-8"
        )

        proc = self.cli("--id", "r3")
        err = proc.stderr.decode("utf-8")
        self.assertEqual(proc.returncode, 1)
        self.assertNotIn("旧回执", proc.stdout.decode("utf-8"))
        self.assertNotIn("SUCCESS", proc.stdout.decode("utf-8"))
        self.assertIn("latest turn 002 result is absent", err)
        self.assertIn("pending", err)
        self.assertIn("RUNNING", err)
        self.assertIn(str((run / "turns/002/result.json").resolve()), err)

        full = self.cli("--id", "r3", "--response")
        self.assertEqual(full.returncode, 1)
        self.assertNotIn("旧全文", full.stdout.decode("utf-8"))

    def test_unavailable_response_and_corrupt_result_explain_why(self):
        run = self.runs / "r4"
        (run / "turns/001").mkdir(parents=True)
        (run / "run.json").write_text(json.dumps({"turn_count": 1}), encoding="utf-8")
        result = run / "turns/001/result.json"

        result.write_text("{not json", encoding="utf-8")
        corrupt = self.cli("--id", "r4", "--response")
        self.assertEqual(corrupt.returncode, 1)
        self.assertIn("is not valid JSON", corrupt.stderr.decode("utf-8"))
        self.assertIn(str(result.resolve()), corrupt.stderr.decode("utf-8"))

        result.write_text(
            json.dumps(
                {"status": "SUCCESS", "exit_code": 0, "receipt": {"text": "回执"}, "response": None},
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        missing = self.cli("--id", "r4", "--response")
        self.assertEqual(missing.returncode, 1)
        self.assertIn("response is null", missing.stderr.decode("utf-8"))
        self.assertIn(str(result.resolve()), missing.stderr.decode("utf-8"))
        self.assertNotIn("null", missing.stdout.decode("utf-8"))

        receipt_only = self.cli("--id", "r4")
        self.assertEqual(receipt_only.returncode, 1)
        self.assertIn("回执", receipt_only.stdout.decode("utf-8"))
        self.assertIn("full response is unavailable", receipt_only.stderr.decode("utf-8"))
        self.assertNotIn("full response: agy-task.py", receipt_only.stdout.decode("utf-8"))

        result.write_text(
            json.dumps(
                {"status": "SUCCESS", "exit_code": 0, "receipt": None, "response": "   "},
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        empty = self.cli("--id", "r4")
        self.assertEqual(empty.returncode, 1)
        err = empty.stderr.decode("utf-8")
        self.assertIn("receipt is null", err)
        self.assertIn("response is blank", err)
        self.assertNotIn("(empty)", empty.stdout.decode("utf-8"))

        for payload in ({"text": None}, {"metadata": "saved"}):
            with self.subTest(payload=payload):
                result.write_text(
                    json.dumps(
                        {"status": "SUCCESS", "exit_code": 0, "receipt": {"text": "回执"}, "response": payload},
                        ensure_ascii=False,
                    ),
                    encoding="utf-8",
                )
                bodyless = self.cli("--id", "r4", "--response")
                self.assertEqual(bodyless.returncode, 1)
                self.assertIn(
                    "response object has no usable text", bodyless.stderr.decode("utf-8")
                )
                self.assertEqual(bodyless.stdout.decode("utf-8"), "")

    def test_error_with_blank_response_prints_error_and_marks_read(self):
        run = self._write_turn_run(
            "r-error-blank",
            1,
            {
                "status": "ERROR",
                "exit_code": 1,
                "receipt": None,
                "response": "   ",
                "error": "interface 409 interrupted",
            },
            turn_count=1,
        )

        proc = self.cli("--id", "r-error-blank", "--response")
        out = self._assert_error_blank_marks_read(proc, run, "r-error-blank")
        self.assertIn("[r-error-blank] status: ERROR", out)
        self.assertIn("error: interface 409 interrupted", out)
        self.assertIn(str((run / "turns/001/result.json").resolve()), out)

        for status in ("SUCCESS", "TIMEOUT"):
            with self.subTest(status=status):
                other = self._write_turn_run(
                    f"r-{status.lower()}-blank",
                    1,
                    {"status": status, "exit_code": 1, "receipt": None, "response": None},
                    turn_count=1,
                )
                failed = self.cli("--id", f"r-{status.lower()}-blank", "--response")
                self.assertEqual(failed.returncode, 1)
                self.assertFalse((other / "receipt_read.json").exists())

    def test_balance_403_blank_response_shows_hint_and_error_summary(self):
        run_id = "balance-error-blank"
        run = self._write_turn_run(
            run_id,
            1,
            {
                "status": "ERROR",
                "exit_code": 1,
                "quota_message": "该账号配置余额不足",
                "receipt": None,
                "response": "   ",
                "error": "HTTP 403: 预扣费额度失败，用户剩余额度 ¥0.05",
            },
            turn_count=1,
        )

        proc = self.cli("--id", run_id, "--response")
        out = self._assert_error_blank_marks_read(proc, run, run_id)
        self.assertIn("该账号配置余额不足", out)
        self.assertIn("error: HTTP 403: 预扣费额度失败，用户剩余额度 ¥0.05", out)

        plain = self.cli("--id", run_id)
        self.assertEqual(plain.returncode, 1)
        self.assertIn("该账号配置余额不足", plain.stdout.decode("utf-8"))
        self.assertIn("error: HTTP 403", plain.stdout.decode("utf-8"))
        marker = run / "receipt_read.json"
        self.assertTrue(marker.is_file())
        self.assertEqual(json.loads(marker.read_text(encoding="utf-8"))["turn"], 1)

    def test_error_dismiss_hint_quotes_run_id_with_spaces(self):
        run_id = "r error blank"
        run = self._write_turn_run(
            run_id,
            1,
            {
                "status": "ERROR",
                "exit_code": 1,
                "receipt": None,
                "response": "",
                "error": "fallback failed",
            },
            turn_count=1,
        )
        proc = self.cli("--id", run_id, "--response")
        out = self._assert_error_blank_marks_read(proc, run, run_id)
        self.assertIn(f"'{run_id}'", out)

    def test_error_dismiss_hint_is_copy_pasteable_and_targets_custom_runs_dir(self):
        run_id = "r-error-copy"
        run = self._write_turn_run(
            run_id,
            1,
            {
                "status": "ERROR",
                "exit_code": 1,
                "receipt": None,
                "response": "",
                "error": "fallback failed",
            },
            turn_count=1,
        )
        other_runs = Path(tempfile.mkdtemp(dir=str(self.runs.parent), prefix="other-runs-"))
        other_run = other_runs / run_id
        (other_run / "turns/001").mkdir(parents=True)
        (other_run / "run.json").write_text(json.dumps({"turn_count": 1}), encoding="utf-8")
        (other_run / "turns/001/result.json").write_text(
            json.dumps({"status": "ERROR", "exit_code": 1, "receipt": None, "response": "", "error": "same id elsewhere"}),
            encoding="utf-8",
        )

        proc = self.cli("--id", run_id, "--response")
        out = self._assert_error_blank_marks_read(proc, run, run_id)
        hint = next(line for line in out.splitlines() if "dismiss" in line and "--runs-dir" in line)
        if sys.platform == "win32":
            shell = [
                "powershell", "-NoProfile", "-NonInteractive", "-Command",
                "[Console]::OutputEncoding = [Text.Encoding]::UTF8; " + hint,
            ]
        else:
            shell = ["sh", "-c", hint]
        executed = subprocess.run(shell, capture_output=True, check=False)
        self.assertEqual(executed.returncode, 0, executed.stderr.decode("utf-8", errors="replace"))
        self.assertIn("dismissed", json.loads((run / "run.json").read_text(encoding="utf-8")))
        self.assertNotIn("dismissed", json.loads((other_run / "run.json").read_text(encoding="utf-8")))

    def test_error_placeholder_prints_all_error_details_fields(self):
        api_secret = "sk-FAKE1234567890ABCDEFGHIJ"
        run = self._write_turn_run(
            "r-error-details",
            1,
            {
                "status": "ERROR",
                "exit_code": None,
                "receipt": None,
                "response": "",
                "error": "launch_failed",
                "error_details": {
                    "stage": "launch",
                    "message": "No such file or directory",
                    "errno": 2,
                    "api_key": api_secret,
                    "nested": {"ignored": True},
                },
            },
            turn_count=1,
        )

        proc = self.cli("--id", "r-error-details", "--response")
        out = self._assert_error_blank_marks_read(proc, run, "r-error-details")
        self.assertIn("error: launch_failed", out)
        self.assertIn("stage=launch", out)
        self.assertIn("message=No such file or directory", out)
        self.assertIn("errno=2", out)
        self.assertNotIn(api_secret, out)
        self.assertNotIn(f"api_key={api_secret}", out)
        self.assertNotIn("nested=", out)
        self.assertIn(str((run / "turns/001/result.json").resolve()), out)

    def test_error_with_only_stderr_prints_tail_path_and_dismiss_hint(self):
        run = self._write_turn_run(
            "r-error-stderr",
            1,
            {
                "status": "ERROR",
                "exit_code": 7,
                "receipt": None,
                "response": "",
                "error": None,
                "error_details": {"stage": "child_exit", "stderr_tail": "DUPLICATE-STDERR-TAIL"},
            },
            turn_count=1,
        )
        token = "abcd1234efgh5678ijkl9012"
        stderr_lines = ["SECRET-OMITTED", *[f"line-{i}" for i in range(1, 12)]]
        stderr_lines[4] = "path=/tmp/run-abc123/logs/stderr.txt"
        stderr_lines[5] = f"Authorization: Bearer {token}"
        stderr_lines[6] = f'{{"Cookie": "{token}"}}'
        stderr_lines[7] = "Authorization failed: HTTP 401 account access revoked"
        stderr_lines[8] = "Basic authentication failed for realm example"
        stderr_lines.append("reason: HTTP 409 disconnected before first reply")
        long_line = "E" * 350
        stderr_lines.append(long_line)
        stderr_file = run / "turns/001/stderr.txt"
        stderr_file.write_text("\n".join(stderr_lines), encoding="utf-8")

        proc = self.cli("--id", "r-error-stderr", "--response")
        out = self._assert_error_blank_marks_read(proc, run, "r-error-stderr")
        self.assertNotIn("SECRET-OMITTED", out)
        self.assertIn("Authorization: Bearer ", out)
        self.assertNotIn(token, out)
        self.assertIn('"Cookie":', out)
        self.assertIn("Authorization failed: HTTP 401 account access revoked", out)
        self.assertIn("Basic authentication failed for realm example", out)
        self.assertIn("path=/tmp/run-abc123/logs/stderr.txt", out)
        self.assertNotIn("DUPLICATE-STDERR-TAIL", out)
        self.assertNotIn("stderr_tail=", out)
        self.assertIn("reason: HTTP 409 disconnected before first reply", out)
        self.assertIn(long_line[:300], out)
        self.assertNotIn(long_line, out)
        self.assertIn(f"stderr: {stderr_file.resolve()}", out)
        self.assertIn(str((run / "turns/001/result.json").resolve()), out)

    def test_unreadable_stderr_is_skipped_and_still_prints_dismiss_hint(self):
        run = self._write_turn_run(
            "r-error-bad-stderr",
            1,
            {
                "status": "ERROR",
                "exit_code": 1,
                "receipt": None,
                "response": "",
                "error": "runtime_failed",
                "error_details": {"stage": "runtime"},
            },
            turn_count=1,
        )
        stderr_file = run / "turns/001/stderr.txt"
        stderr_file.mkdir()

        proc = self.cli("--id", "r-error-bad-stderr", "--response")
        out = self._assert_error_blank_marks_read(proc, run, "r-error-bad-stderr")
        self.assertIn("error: runtime_failed", out)
        self.assertIn("stage=runtime", out)
        self.assertNotIn("stderr:", out)

    def test_stderr_tail_handles_64kb_multibyte_boundary(self):
        run = self._write_turn_run(
            "r-error-multibyte",
            1,
            {
                "status": "ERROR",
                "exit_code": 1,
                "receipt": None,
                "response": "",
                "error": "child_exit",
            },
            turn_count=1,
        )
        reason = b"reason: multibyte-boundary 409\n"
        padding = b"y" * (65534 - len(reason))
        stderr_file = run / "turns/001/stderr.txt"
        stderr_file.write_bytes(b"z" * 70000 + "中".encode("utf-8") + b"\n" + reason + padding)

        proc = self.cli("--id", "r-error-multibyte", "--response")
        out = self._assert_error_blank_marks_read(proc, run, "r-error-multibyte")
        self.assertIn("reason: multibyte-boundary 409", out)

    def test_response_hint_quotes_spaced_runs_dir_and_keeps_every_character(self):
        spaced = self.runs / "中文输出 runs $b7quote"
        run = spaced / "r5"
        run.mkdir(parents=True)
        full = "REPLY-START" + "中文正文 空格" * 4000 + "-REPLY-END"
        (run / "result.json").write_text(
            json.dumps(
                {"status": "SUCCESS", "exit_code": 0, "receipt": {"text": "短回执"}, "response": full},
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        proc = self.cli("--id", "r5", runs_dir=spaced)
        out = proc.stdout.decode("utf-8")
        self.assertEqual(proc.returncode, 0)
        hint = next(line for line in out.splitlines() if line.startswith("full response:"))
        command = hint.removeprefix("full response: ")
        self.assertIn("$b7quote", command)

        if sys.platform == "win32":
            shell = [
                "powershell",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                "[Console]::OutputEncoding = [Text.Encoding]::UTF8; " + command,
            ]
        else:
            shell = ["sh", "-c", command]
        executed = subprocess.run(shell, capture_output=True, check=False)

        self.assertEqual(executed.returncode, 0, executed.stderr.decode("utf-8", errors="replace"))
        self.assertIn(full, executed.stdout.decode("utf-8", errors="replace"))

    def test_error_with_blank_receipt_marks_read_without_response_flag(self):
        run_id = "r-error-plain"
        run = self._write_turn_run(
            run_id,
            1,
            {
                "status": "ERROR",
                "exit_code": 1,
                "receipt": None,
                "response": "   ",
                "error": "interface 409 interrupted",
            },
            turn_count=1,
        )
        proc = self.cli("--id", run_id)
        out = self._assert_error_blank_marks_read(proc, run, run_id)
        self.assertIn("[r-error-plain] status: ERROR", out)
        self.assertIn("error: interface 409 interrupted", out)

    def test_blocked_with_blank_receipt_marks_read(self):
        run_id = "r-blocked-blank"
        run = self._write_turn_run(
            run_id,
            1,
            {
                "status": "BLOCKED",
                "exit_code": 1,
                "receipt": None,
                "response": "",
                "error": "requires a decision",
            },
            turn_count=1,
        )
        proc = self.cli("--id", run_id)
        out = self._assert_error_blank_marks_read(proc, run, run_id)
        self.assertIn("[r-blocked-blank] status: BLOCKED", out)
        self.assertIn("error: requires a decision", out)

    def test_error_with_receipt_but_no_response_marks_read(self):
        run_id = "r-error-receipt-only"
        run = self._write_turn_run(
            run_id,
            1,
            {
                "status": "ERROR",
                "exit_code": 1,
                "receipt": {"text": "- Conclusion: blocked"},
                "response": None,
                "error": "partial reply",
            },
            turn_count=1,
        )
        proc = self.cli("--id", run_id)
        self.assertEqual(proc.returncode, 1, proc.stderr.decode("utf-8"))
        out = proc.stdout.decode("utf-8")
        self.assertIn("- Conclusion: blocked", out)
        self.assertIn("receipt is marked read", proc.stderr.decode("utf-8"))
        marker = run / "receipt_read.json"
        self.assertTrue(marker.is_file())
        self.assertEqual(json.loads(marker.read_text(encoding="utf-8"))["turn"], 1)


if __name__ == "__main__":
    unittest.main()
