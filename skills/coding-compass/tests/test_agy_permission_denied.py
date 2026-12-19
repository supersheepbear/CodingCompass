"""agy turns with an empty reply after an auto-denied tool report the denial reason."""

import io
import json
import os
import sys
from pathlib import Path
import unittest
from unittest import mock

TESTS_DIR = Path(__file__).resolve().parent
SCRIPTS_DIR = TESTS_DIR.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from agy_task import runner
from agy_task.backends.agy import AgyBackend
try:
    from .test_account_pin import PinFixture
except ImportError:
    from test_account_pin import PinFixture

AUTO_DENIED_MESSAGE = "agy 自动拒绝了需要权限的工具（无头模式），没有产出；续跑一次或换人"
STDERR_MARKER = (
    'jetski: no output produced — a tool required the "custom" permission '
    "that headless mode cannot prompt for, so it was auto-denied.\n"
)


class AgyAutoDeniedTurnTest(PinFixture):
    def run_turn(self, task_id, result_payload, prompt="do work\n"):
        script = self.root / f"{task_id}_agy.py"
        script.write_text(
            "import json, sys\n"
            "print(json.dumps({'event': 'init', 'conversation_id': 'cid'}))\n"
            f"print(json.dumps({{'event': 'result', 'result': {result_payload!r}}}))\n"
            f"sys.stderr.write({STDERR_MARKER!r})\n",
            encoding="utf-8",
        )
        with (
            mock.patch.dict(os.environ, {"AGY_BIN": str(script), "CODING_COMPASS_TEST": ""}),
            mock.patch.object(runner, "get_git_info", return_value=(None, None, None)),
            mock.patch.object(AgyBackend, "post_turn"),
        ):
            runner.run_headless_agy(
                task_id, prompt, self.root, runs_dir=self.runs, guard=False, model="free"
            )
        return json.loads((self.runs / task_id / "result.json").read_text(encoding="utf-8"))

    def test_auto_denied_empty_reply_reports_reason(self):
        result = self.run_turn(
            "denied-contract",
            {"conversation_id": "cid", "status": "SUCCESS", "response": ""},
            "Reply contract:\n\n## Goal\ndo work\n",
        )
        self.assertEqual(result["status"], "ERROR")
        self.assertEqual(
            result["error"],
            f"{AUTO_DENIED_MESSAGE}; partial reply: missing Receipt Conclusion",
        )
        from argparse import Namespace
        from agy_task.commands import receipt_cmd

        class Stdout(io.StringIO):
            def reconfigure(self, *args, **kwargs):
                pass

        with mock.patch("sys.stdout", new=Stdout()) as output:
            with self.assertRaises(SystemExit) as exited:
                receipt_cmd.run(Namespace(id="denied-contract", runs_dir=str(self.runs), response=False))
        self.assertEqual(exited.exception.code, 1)
        self.assertIn(AUTO_DENIED_MESSAGE, output.getvalue())

    def test_auto_denied_empty_reply_from_success_becomes_error(self):
        result = self.run_turn(
            "denied-success",
            {"conversation_id": "cid", "status": "SUCCESS", "response": ""},
        )
        self.assertEqual(result["status"], "ERROR")
        self.assertEqual(result["error"], AUTO_DENIED_MESSAGE)

    def test_auto_denied_empty_reply_keeps_existing_error(self):
        result = self.run_turn(
            "denied-existing",
            {"conversation_id": "cid", "status": "SUCCESS", "response": "", "error": "upstream_error"},
        )
        self.assertEqual(result["status"], "ERROR")
        self.assertIn(AUTO_DENIED_MESSAGE, result["error"])
        self.assertIn("upstream_error", result["error"])


if __name__ == "__main__":
    unittest.main()
