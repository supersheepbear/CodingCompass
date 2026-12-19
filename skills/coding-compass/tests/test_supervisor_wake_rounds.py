"""Resume-round and interrupt wake coverage for supervisor_wake."""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import unittest
from unittest import mock
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
SCRIPTS_DIR = TESTS_DIR.parent / "scripts"
for _path in (SCRIPTS_DIR, TESTS_DIR):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import test_supervisor_wake as base
from agy_task import codex_failover, run_folders, runner, stop


class ResumeWakeTest(unittest.TestCase):
    def setUp(self):
        self.helper = base.TestSupervisorWake("test_alive_supervisor_is_not_woken")
        self.helper.setUp()
        self.addCleanup(self.helper.tearDown)

    def _seed_previous_success(self, run_id: str, **extra) -> None:
        helper = self.helper
        helper._make_hapi_db("claude-sid", "hapi-sid")
        helper._seed_run_json(
            run_id,
            parent_session_id="claude-sid",
            created_at="2026-01-01T00:00:00+00:00",
            latest_status="SUCCESS",
            turn_count=1,
            **extra,
        )
        turn_one = helper.runs / run_id / "turns" / "001"
        turn_one.mkdir(parents=True)
        (turn_one / "result.json").write_text(
            json.dumps({"status": "SUCCESS"}), encoding="utf-8"
        )
        os.environ["CLAUDE_CODE_SESSION_ID"] = "claude-sid"

    def _refuse_prestart(self, run_id: str, group: str) -> tuple[int, bytes]:
        helper = self.helper
        run_json = helper.runs / run_id / "run.json"
        before = run_json.read_bytes()

        class HeldLock:
            _held = True
            last_error = ""

            def __init__(self, *args, **kwargs):
                pass

            def wait_settle(self):
                pass

            def release(self):
                pass

            def acquire(self):
                return True

        with (
            mock.patch("agy_task.runner.AccountLock", HeldLock),
            mock.patch("agy_task.runner.is_aswap_enabled", return_value=True),
            mock.patch(
                "agy_task.account_pin.prepare_account",
                return_value=(False, "no account"),
            ),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            rc = runner.run_headless_agy(
                run_id,
                "hi",
                helper.tmp,
                runs_dir=helper.runs,
                turn_num=2,
                agent="agy",
                model="m",
                guard=False,
                no_account_check=False,
                group=group,
            )
        return rc, before

    def test_prestart_refusal_leaves_record_untouched(self):
        helper = self.helper
        cases = [
            ("resume-preflight", "smoke", 2, {}),
            ("review-prestart", "review", 1, {"review_snapshot": {"activity_id": "a"}}),
        ]
        for run_id, group, expected_rc, extra in cases:
            with self.subTest(run_id=run_id):
                self._seed_previous_success(run_id, **extra)
                run_json = helper.runs / run_id / "run.json"
                rc, before = self._refuse_prestart(run_id, group)
                self.assertEqual(rc, expected_rc)
                self.assertEqual(run_json.read_bytes(), before)
                self.assertEqual(helper._hapi_calls(), [])
                self.assertEqual(
                    list(helper.runs.glob(f"{run_id}/supervisor-wake-claim.*")), []
                )

    def _lock_timeout(self, run_id: str, turn_num: int, after_round: bool = False) -> tuple[int, str]:
        lock = mock.Mock(_held=False, last_error="等待账号锁 /tmp/account.lock；等待超时")
        lock.acquire.return_value = False
        if after_round:
            lock.acquire.side_effect = [True, False]
            (self.helper.runs / run_id / "steer").mkdir()
            (self.helper.runs / run_id / "steer" / "q1.md").write_text("next", encoding="utf-8")

        def execute(**kwargs):
            kwargs["on_started"]()
            kwargs["processor"].last_response_text = "done"
            return codex_failover.TurnOutcome(exit_code=0)

        with (
            mock.patch("agy_task.runner.AccountLock", return_value=lock),
            mock.patch("agy_task.runner.codex_failover.execute_turn", side_effect=execute),
            mock.patch(
                "agy_task.runner.StreamProcessor.finalize",
                return_value={"status": "SUCCESS", "response": "done"},
            ),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()) as stderr,
        ):
            rc = runner.run_headless_agy(
                run_id,
                "hi",
                self.helper.tmp,
                runs_dir=self.helper.runs,
                turn_num=turn_num,
                agent="agy",
                model="m",
                guard=False,
                no_account_check=True,
                group="smoke",
            )
        return rc, stderr.getvalue()

    def test_lock_timeout_refuses_resume_and_errors_first_dispatch(self):
        resume_id = "resume-lock-timeout"
        self._seed_previous_success(resume_id)
        run_dir = self.helper.runs / resume_id
        (run_dir / "result.json").write_text('{"status": "SUCCESS"}', encoding="utf-8")
        run_before = (run_dir / "run.json").read_bytes()
        result_before = (run_dir / "result.json").read_bytes()
        rc, stderr = self._lock_timeout(resume_id, 2)
        self.assertNotEqual(rc, 0)
        self.assertIn("续跑被拒", stderr)
        self.assertEqual((run_dir / "run.json").read_bytes(), run_before)
        self.assertEqual((run_dir / "result.json").read_bytes(), result_before)
        self.assertEqual(self.helper._hapi_calls(), [])
        self.assertEqual(
            list(self.helper.runs.glob(f"{resume_id}/supervisor-wake-claim.*")), []
        )
        rc, stderr = self._lock_timeout(resume_id, 2, after_round=True)
        result = json.loads((run_dir / "result.json").read_text(encoding="utf-8"))
        self.assertEqual((rc, result["status"]), (1, "ERROR"))
        self.assertIn("启动失败", stderr)
        first_id = "first-lock-timeout"
        self.helper._seed_run_json(
            first_id, parent_session_id="claude-sid",
            latest_status="RUNNING", turn_count=1,
        )
        rc, _ = self._lock_timeout(first_id, 1)
        result = json.loads(
            (self.helper.runs / first_id / "result.json").read_text(encoding="utf-8")
        )
        self.assertEqual((rc, result["status"]), (1, "ERROR"))
        self.assertEqual(len(self.helper._wait_calls()), 1)

    def test_previous_turn_finish_does_not_touch_next_turn(self):
        helper = self.helper
        run_id = "turn-race"
        helper._make_hapi_db("claude-sid", "hapi-sid")
        helper._seed_run_json(
            run_id,
            parent_session_id="claude-sid",
            latest_status="RUNNING",
            turn_count=3,
        )
        run_json = helper.runs / run_id / "run.json"
        turn_two = helper.runs / run_id / "turns" / "002"
        turn_two.mkdir(parents=True)
        (turn_two / "result.json").write_text(
            json.dumps({"status": "SUCCESS"}), encoding="utf-8"
        )
        run_folders.finish_run(run_json, "SUCCESS", 2)
        data = json.loads(run_json.read_text(encoding="utf-8"))
        self.assertEqual((data["turn_count"], data["latest_status"]), (3, "RUNNING"))
        self.assertFalse(
            (helper.runs / run_id / "supervisor-wake-claim.3-SUCCESS").exists()
        )
        self.assertEqual(helper._hapi_calls(), [])
        run_folders.finish_run(run_json, "SUCCESS", 3)
        calls = helper._wait_calls()
        self.assertEqual(len(calls), 1)
        self.assertEqual(
            json.loads(run_json.read_text(encoding="utf-8"))["latest_status"], "SUCCESS"
        )

    def test_stop_and_interrupt_each_wake_once(self):
        helper = self.helper
        for run_id, interrupted in (("stop-wake", False), ("interrupt-backfill", True)):
            with self.subTest(run_id=run_id):
                helper._make_hapi_db("claude-sid", "hapi-sid")
                helper._seed_run_json(
                    run_id,
                    parent_session_id="claude-sid",
                    latest_status="RUNNING",
                    turn_count=1,
                )
                os.environ["CLAUDE_CODE_SESSION_ID"] = "claude-sid"
                before = len(helper._hapi_calls())
                if interrupted:
                    stop.record_host_interrupted(helper.runs / run_id)
                else:
                    with contextlib.redirect_stdout(io.StringIO()):
                        self.assertTrue(
                            stop.stop_worker(run_id, helper.runs, reason="test")
                        )
                calls = helper._wait_calls(count=before + 1)
                new = calls[before:]
                run_data = json.loads(
                    (helper.runs / run_id / "run.json").read_text(encoding="utf-8")
                )
                self.assertEqual(len(new), 1)
                self.assertIn(run_id, new[0][2])
                self.assertEqual(run_data["latest_status"], "STOPPED")


if __name__ == "__main__":
    unittest.main()
