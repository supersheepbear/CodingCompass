"""Quota wait exit paths use fake time and process inspection."""

import json
import contextlib
import io
from argparse import Namespace
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from agy_task.quota_wait import finish_wait, sleep_with_status
from agy_task.wait import check_run_done
from agy_task.status import cmd_status


class QuotaWaitStatusTest(unittest.TestCase):
    def test_successful_sleep_keeps_waiting_until_child_start(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp)
            turn = run_dir / "turns" / "001"
            turn.mkdir(parents=True)
            brief = turn / "brief.md"
            brief.write_text("task", encoding="utf-8")
            os.utime(brief, (1, 1))
            path = run_dir / "run.json"
            path.write_text('{"turn_count": 1, "latest_status": "RUNNING"}', encoding="utf-8")
            with (patch("platform_process.process_create_time", return_value=456),
                  patch("agy_task.quota_wait.run_pid_alive", return_value=True)):
                self.assertTrue(sleep_with_status(path, 0, None, lambda seconds, cancel: True))
                self.assertFalse((turn / "pid").exists())
                self.assertEqual(check_run_done(run_dir), (False, None, None))
                self.assertEqual(json.loads(path.read_text())["latest_status"], "WAITING_QUOTA")

    def test_waiting_resume_ignores_previous_turn_result(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runs = Path(tmp)
            run_dir = runs / "resumed"
            turn = run_dir / "turns" / "002"
            turn.mkdir(parents=True)
            (run_dir / "result.json").write_text('{"status": "SUCCESS", "exit_code": 0}')
            brief = turn / "brief.md"
            brief.write_text("task", encoding="utf-8")
            os.utime(brief, (1, 1))
            (run_dir / "run.json").write_text(json.dumps({
                "turn_count": 2, "latest_status": "WAITING_QUOTA", "quota_wait_until": "2026-11-08T22:34:28+00:00",
                "host_pid": 123, "host_create_time": 456,
            }), encoding="utf-8")
            with (patch("agy_task.quota_wait.run_pid_alive", return_value=True),
                  patch("platform_process.process_create_time", return_value=456),
                  contextlib.redirect_stdout(io.StringIO()) as output):
                self.assertEqual(check_run_done(run_dir), (False, None, None))
                cmd_status(Namespace(runs_dir=str(runs), id=["resumed"]))
            self.assertIn("WAITING_QUOTA", output.getvalue())
            self.assertIn("exit_code: -", output.getvalue())

    def test_wait_exits_clear_marker_and_preserve_terminal_status(self) -> None:
        for exit_kind in ("cancel", "error", "stopped"):
            with self.subTest(exit_kind=exit_kind), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "run.json"
                path.write_text('{"latest_status": "RUNNING"}', encoding="utf-8")

                def sleeper(seconds, cancel) -> bool:
                    self.assertEqual(seconds, 30)
                    self.assertEqual(json.loads(path.read_text())["latest_status"], "WAITING_QUOTA")
                    self.assertEqual(json.loads(path.read_text())["host_pid"], os.getpid())
                    if exit_kind == "error":
                        raise RuntimeError("sleep failed")
                    if exit_kind == "stopped":
                        data = json.loads(path.read_text())
                        data["latest_status"] = "STOPPED"
                        path.write_text(json.dumps(data))
                    return False

                try:
                    if exit_kind == "error":
                        with self.assertRaisesRegex(RuntimeError, "sleep failed"):
                            sleep_with_status(path, 30, None, sleeper)
                    else:
                        self.assertFalse(sleep_with_status(path, 30, None, sleeper))
                finally:
                    finish_wait(path)
                data = json.loads(path.read_text())
                self.assertNotIn("quota_wait_until", data)
                self.assertEqual(data["latest_status"], "STOPPED" if exit_kind == "stopped" else "RUNNING")

    def test_dead_or_reused_host_does_not_keep_quota_wait_alive(self) -> None:
        for alive, created in ((False, 456), (True, 999)):
            with self.subTest(alive=alive, created=created), tempfile.TemporaryDirectory() as tmp:
                run_dir = Path(tmp)
                turn = run_dir / "turns" / "001"
                turn.mkdir(parents=True)
                brief = turn / "brief.md"
                brief.write_text("task", encoding="utf-8")
                os.utime(brief, (1, 1))
                (run_dir / "run.json").write_text(json.dumps({
                    "turn_count": 1, "latest_status": "WAITING_QUOTA",
                    "host_pid": 123, "host_create_time": 456,
                }), encoding="utf-8")
                with (patch("agy_task.quota_wait.run_pid_alive", return_value=alive),
                      patch("platform_process.process_create_time", return_value=created)):
                    self.assertEqual(check_run_done(run_dir), (True, "INTERRUPTED", None))


if __name__ == "__main__":
    unittest.main()
