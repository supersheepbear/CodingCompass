"""Exercise quota waits through the public turn entry with fake service and child."""

import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from agy_task import codex_failover
from agy_task.wait import check_run_done


class QuotaWaitLifecycleTest(unittest.TestCase):
    def test_passthrough_without_wait_does_not_require_run_metadata(self) -> None:
        for metadata in (None, "invalid json"):
            with self.subTest(metadata=metadata), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "run.json"
                if metadata is not None:
                    path.write_text(metadata, encoding="utf-8")

                def legacy(**kwargs):
                    kwargs["on_started"]()
                    return (0, False, None, "")

                result = codex_failover.execute_turn(
                    active=False, agent="codex", cmd=["codex", "exec", "task"], cwd=Path(tmp),
                    env={}, processor=SimpleNamespace(error_details=None), stderr_file=Path(tmp) / "stderr.txt",
                    timeout_sec=5, on_started=None, pid_file=None, resume_cid=None,
                    legacy=legacy, run_json_path=path,
                )
                self.assertEqual(result.exit_code, 0)

    def test_wait_lasts_through_retries_fallback_and_exit(self) -> None:
        for exit_kind in ("started", "retry", "fallback", "sleep_error", "cancel", "interrupt", "no_child", "stopped"):
            with self.subTest(exit_kind=exit_kind), tempfile.TemporaryDirectory() as tmp:
                run_dir = Path(tmp)
                turn = run_dir / "turns" / "001"
                turn.mkdir(parents=True)
                brief = turn / "brief.md"
                brief.write_text("task", encoding="utf-8")
                os.utime(brief, (1, 1))
                path = run_dir / "run.json"
                path.write_text('{"turn_count": 1, "latest_status": "RUNNING"}', encoding="utf-8")
                pid_file = turn / "pid"
                notifications = []
                checks = []
                launches = []

                def waiting() -> None:
                    checks.append(check_run_done(run_dir))
                    self.assertFalse(pid_file.exists())
                    self.assertEqual(checks[-1], (False, None, None))
                    self.assertEqual(json.loads(path.read_text())["latest_status"], "WAITING_QUOTA")

                def running() -> None:
                    self.assertEqual(json.loads(path.read_text())["latest_status"], "RUNNING")
                    self.assertNotIn("quota_wait_until", json.loads(path.read_text()))
                    self.assertEqual(pid_file.read_text(), "123\n")

                def launched() -> None:
                    running()
                    notifications.append(True)

                class FakeRunner:
                    def __init__(self, cwd, processor, stderr_file, start, pid_file):
                        self.start = start
                        self.last = None

                    def launch(self):
                        pid_file.write_text("123\n", encoding="utf-8")
                        self.start()
                        running()
                        launches.append(True)

                def create_service(env, *, runner, sleeper, **kwargs):
                    def run(*args, **kwargs):
                        completed = sleeper(0, None)
                        self.assertEqual(completed, exit_kind != "cancel")
                        waiting()  # Quota refresh after the sleep, before any child exists.
                        if exit_kind == "fallback":
                            raise RuntimeError("quota refresh failed")
                        if exit_kind == "interrupt":
                            raise KeyboardInterrupt
                        if exit_kind in ("started", "retry"):
                            runner.launch()
                            if exit_kind == "retry":
                                pid_file.unlink()
                                self.assertTrue(sleeper(0, None))
                                waiting()
                                runner.launch()
                        if exit_kind == "stopped":
                            data = json.loads(path.read_text())
                            data["latest_status"] = "STOPPED"
                            path.write_text(json.dumps(data), encoding="utf-8")
                        return SimpleNamespace(exit_code=1, timed_out=False, conversation_id=None)

                    return SimpleNamespace(run=run)

                def legacy(**kwargs):
                    waiting()  # A service failure can still lead to a fallback child.
                    pid_file.write_text("123\n", encoding="utf-8")
                    kwargs["on_started"]()
                    running()
                    launches.append(True)
                    return (0, False, None, "")

                api = SimpleNamespace(StreamingRunner=FakeRunner, create_service=create_service,
                                      SessionState=lambda **kwargs: None)
                def sleep(seconds, cancel):
                    if exit_kind == "sleep_error":
                        raise RuntimeError("sleep failed")
                    return exit_kind != "cancel"

                with (patch.object(codex_failover, "_api", return_value=api),
                      patch.object(codex_failover, "_sleep", side_effect=sleep),
                      patch("agy_task.concurrency.RelayReservation.pick", return_value="fake-relay"),
                      patch("platform_process.process_create_time", return_value=456),
                      patch("agy_task.quota_wait.run_pid_alive", return_value=True)):
                    def execute():
                        return codex_failover.execute_turn(
                            active=True, agent="codex", cmd=["codex", "exec", "task"], cwd=run_dir,
                            env={}, processor=SimpleNamespace(error_details=None), stderr_file=turn / "stderr.txt",
                            timeout_sec=5, on_started=launched, pid_file=pid_file, resume_cid=None,
                            legacy=legacy, run_json_path=path, task_id="fake", runs_dir=run_dir,
                        )

                    if exit_kind == "interrupt":
                        with self.assertRaises(KeyboardInterrupt):
                            execute()
                    else:
                        result = execute()
                        self.assertEqual(result.exit_code, 0 if exit_kind in ("fallback", "sleep_error") else 1)
                self.assertEqual(len(checks), 2 if exit_kind in ("retry", "fallback") else 1)
                expected_launches = 2 if exit_kind == "retry" else int(exit_kind in ("started", "fallback", "sleep_error"))
                self.assertEqual(len(launches), expected_launches)
                self.assertEqual(notifications, [True] if expected_launches else [])
                data = json.loads(path.read_text())
                self.assertNotIn("quota_wait_until", data)
                self.assertEqual(data["latest_status"], "STOPPED" if exit_kind == "stopped" else "RUNNING")


if __name__ == "__main__":
    unittest.main()
