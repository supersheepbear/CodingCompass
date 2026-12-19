"""Tests for codex-pick failover recovery, resume handoff, and stdin errors."""

import json
import os
from pathlib import Path
import sys
import unittest
from unittest import mock

os.environ["CODING_COMPASS_TEST"] = "1"
os.environ.setdefault("AGY_TASK_BRIEF_CHECK", "0")

TESTS_DIR = Path(__file__).resolve().parent
SCRIPTS_DIR = TESTS_DIR.parent / "scripts"
for _path in (SCRIPTS_DIR, TESTS_DIR):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import test_codex_failover as fixture  # noqa: E402

codex_failover = fixture.codex_failover
runner = fixture.runner


class CodexFailoverRecoveryTest(unittest.TestCase):
    setUp = fixture.CodexFailoverTest.setUp
    tearDown = fixture.CodexFailoverTest.tearDown
    _accounts = fixture.CodexFailoverTest._accounts
    _env = fixture.CodexFailoverTest._env
    _execute = fixture.CodexFailoverTest._execute
    _records = fixture.CodexFailoverTest._records

    def test_recovery_launches_keep_the_complete_stdin_task(self) -> None:
        for recovery in ("setup", "no_thread", "relay_handoff"):
            with self.subTest(recovery=recovery):
                self.record.unlink(missing_ok=True)
                for archive in self.turn.glob("stdin-*.md"):
                    archive.unlink()
                self._accounts([("a@example.com", "ws-1", 10, None)])
                extra = {} if recovery == "setup" else {"FAKE_CODEX_QUOTA_FIRST": "1"}
                if recovery == "no_thread":
                    extra["FAKE_CODEX_NO_THREAD_FIRST"] = "1"
                cid = "thread-b4-handoff" if recovery == "relay_handoff" else None
                outcome, _ = self._execute(self._env(**extra), resume_cid=cid, setup_failure=recovery == "setup")
                self.assertEqual(outcome.exit_code, 0)
                records = self._records()
                self.assertEqual(len(records), 1 if recovery == "setup" else 2)
                if recovery != "setup":
                    self.assertIn("交接", bytes.fromhex(records[-1]["stdin_hex"]).decode("utf-8"))
                if cid:
                    self.assertIn(cid, records[0]["args"])
                    self.assertNotIn("resume", records[1]["args"])
                    self.assertIn("-p", records[1]["args"])
                    handoff = bytes.fromhex(records[-1]["stdin_hex"]).decode("utf-8")
                    self.assertTrue(handoff.startswith("请接手下面的任务。"))
                    self.assertIn(cid, handoff)

    def test_resume_service_setup_or_unsupported_transport_never_starts_fresh(self) -> None:
        self._accounts([("a@example.com", "ws-1", 10, None)])
        outcome, _ = self._execute(self._env(), resume_cid="thread-b4", setup_failure=True)
        self.assertEqual(outcome.exit_code, 127)
        self.assertIn("failover_resume_transport_failed", outcome.error)
        self.assertEqual(outcome.error_details["stage"], "launch")
        self.assertEqual(outcome.error_details["exception_type"], "RuntimeError")
        self.assertTrue(outcome.error_details.get("message"))
        self.assertEqual(self._records(), [])
        import codex_pick as api
        factory = api.create_service

        for failure in ("runner", "no_launch"):
            with self.subTest(failure=failure):
                def unsupported(*args, failure=failure, **kwargs):
                    service = factory(*args, **kwargs)
                    if failure == "runner":
                        service.runner = None
                    else:
                        service.run = mock.Mock(return_value=mock.Mock(exit_code=0))
                    return service

                with mock.patch.object(api, "create_service", side_effect=unsupported):
                    outcome, _ = self._execute(self._env(), resume_cid="thread-b4")
                self.assertEqual(outcome.exit_code, 127)
                self.assertIn("failover_resume_transport_failed", outcome.error)
                self.assertEqual(outcome.error_details["stage"], "launch")
                self.assertEqual(outcome.error_details["exception_type"], "ValueError")
                self.assertTrue(outcome.error_details.get("message"))
                self.assertEqual(self._records(), [])

    def test_service_stdin_errors_and_deadline_are_public_failures(self) -> None:
        self._accounts([("a@example.com", "ws-1", 10, None)])
        outcome, _ = self._execute(self._env(FAKE_CODEX_SILENT="1"), timeout_sec=1.5)
        self.assertTrue(outcome.timed_out)
        self.assertEqual(outcome.exit_code, 124)
        self.assertEqual(outcome.error, "task_timeout")
        original_open = Path.open

        def denied(path, *args, **kwargs):
            if path == self.turn / "brief.md" and args == ("rb",):
                raise OSError("B3 service stdin open denied")
            return original_open(path, *args, **kwargs)

        with mock.patch.object(Path, "open", denied):
            failed, _ = self._execute(self._env())
        self.assertNotEqual(failed.exit_code, 0)
        self.assertIn("stdin_transport_failed", failed.error)
        self.assertEqual(failed.stderr, "")
        self.assertEqual(failed.error_details["stage"], "launch")
        self.assertEqual(failed.error_details["exception_type"], "OSError")
        self.assertIn("B3 service stdin open denied", failed.error_details.get("message", ""))
        self.record.unlink(missing_ok=True)
        original_write = Path.write_bytes

        def deny_generated(path, data):
            if path.name.startswith("stdin-"):
                raise OSError("B4 generated stdin archive denied")
            return original_write(path, data)

        with mock.patch.object(Path, "write_bytes", deny_generated):
            failed, _ = self._execute(self._env(FAKE_CODEX_QUOTA_FIRST="1"), resume_cid="thread-b4")
        self.assertNotEqual(failed.exit_code, 0)
        self.assertIn("stdin_transport_failed", failed.error)
        self.assertEqual(failed.error_details["stage"], "launch")
        self.assertEqual(failed.error_details["exception_type"], "OSError")
        self.assertIn("B4 generated stdin archive denied", failed.error_details.get("message", ""))
        self.assertEqual(len(self._records()), 1)

        original_mkdir = Path.mkdir

        def deny_worker_home(path, *args, **kwargs):
            if path.parent == self.home / "failover" / "state" / "homes":
                error = PermissionError(13, "worker home denied")
                error.winerror = 5
                raise error
            return original_mkdir(path, *args, **kwargs)

        with mock.patch.dict(os.environ, self._env()), mock.patch.object(Path, "mkdir", deny_worker_home):
            code = runner.run_headless_agy(
                "home-denied", "中文任务", self.workspace,
                runs_dir=self.runs, no_account_check=True, agent="codex",
                model="gpt-6.1-sol")
        self.assertEqual(code, 0)
        result = json.loads((self.runs / "home-denied" / "result.json").read_text(encoding="utf-8"))
        self.assertIn({"stage": "launch", "exception_type": "PermissionError", "errno": 13, "winerror": 5},
                      result["recovered_errors"])


if __name__ == "__main__":
    unittest.main()
