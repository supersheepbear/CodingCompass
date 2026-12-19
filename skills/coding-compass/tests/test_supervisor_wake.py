"""Runner-level coverage for waking an absent supervisor after a worker finishes."""

from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

TESTS_DIR = Path(__file__).resolve().parent
SCRIPTS_DIR = TESTS_DIR.parent / "scripts"
for _path in (SCRIPTS_DIR, TESTS_DIR):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from agy_task import codex_failover, detach, run_folders, runner, stop, supervisor_wake


class TestSupervisorWake(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="test_supervisor_wake_")).resolve()
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        self.runs = self.tmp / "runs"
        self.runs.mkdir()
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.record_file = self.tmp / "hapi-args.jsonl"
        self.hapi = self.tmp / "hapi"
        self.hapi.write_text(
            f"#!{sys.executable}\n"
            "import json, os, sys\n"
            "with open(os.environ['FAKE_HAPI_RECORD'], 'a', encoding='utf-8') as handle:\n"
            "    handle.write(json.dumps(sys.argv[1:], ensure_ascii=False) + '\\n')\n",
            encoding="utf-8",
        )
        self.hapi.chmod(0o755)
        self.orig_env = os.environ.copy()
        os.environ["HOME"] = str(self.home)
        os.environ["USERPROFILE"] = str(self.home)
        os.environ["CODING_COMPASS_TEST"] = "1"
        os.environ["CODING_COMPASS_HAPI_BIN"] = str(self.hapi)
        os.environ["FAKE_HAPI_RECORD"] = str(self.record_file)
        os.environ.pop("CLAUDE_CODE_SESSION_ID", None)
        os.environ.pop("AGY_TASK_RUN_ID", None)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.orig_env)

    def _make_hapi_db(self, claude_session_id: str, hapi_session_id: str) -> None:
        directory = self.home / ".hapi"
        directory.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(directory / "hapi.db")
        try:
            connection.execute(
                "CREATE TABLE IF NOT EXISTS sessions (id TEXT, metadata TEXT)"
            )
            connection.execute(
                "INSERT INTO sessions (id, metadata) VALUES (?, ?)",
                (hapi_session_id, json.dumps({"claudeSessionId": claude_session_id})),
            )
            connection.commit()
        finally:
            connection.close()

    def _register_supervisor_process(self, session_id: str, pid: int) -> None:
        directory = self.home / ".claude" / "sessions"
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "supervisor.json").write_text(
            json.dumps({"sessionId": session_id, "pid": pid}),
            encoding="utf-8",
        )

    def _hapi_calls(self) -> list[list[str]]:
        if not self.record_file.is_file():
            return []
        return [
            json.loads(line)
            for line in self.record_file.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def _wait_calls(self, count: int = 1, timeout: float = 6.0) -> list[list[str]]:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            calls = self._hapi_calls()
            if len(calls) >= count:
                return calls
            time.sleep(0.05)
        return self._hapi_calls()

    def _run_result(self, run_id: str) -> dict:
        return json.loads(
            (self.runs / run_id / "result.json").read_text(encoding="utf-8")
        )

    def _seed_run_json(self, run_id: str, **fields) -> None:
        directory = self.runs / run_id
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "run.json").write_text(
            json.dumps({"run_id": run_id, **fields}), encoding="utf-8"
        )

    def _wake(self, run_id: str) -> None:
        supervisor_wake.wake_after_run(self.runs / run_id, run_id, "SUCCESS", 1)

    def test_dead_supervisor_gets_one_wake_without_status(self):
        self._make_hapi_db("claude-sid", "hapi-sid")
        self._seed_run_json("run-wake", parent_session_id="claude-sid", turn_count=1)
        self._wake("run-wake")
        calls = self._wait_calls()
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], "ping-peer")
        self.assertEqual(calls[0][1], "hapi-sid")
        self.assertIn("--wake", calls[0])
        self.assertIn("run-wake", calls[0][2])
        self.assertIn("已结束", calls[0][2])
        self.assertIn("agy-task.py status", calls[0][2])
        self.assertIn("receipt", calls[0][2])
        for word in ("SUCCESS", "ERROR", "NEEDS_APPROVAL", "TIMEOUT"):
            self.assertNotIn(word, calls[0][2])

    def test_alive_supervisor_is_not_woken(self):
        self._make_hapi_db("claude-sid", "hapi-sid")
        self._register_supervisor_process("claude-sid", os.getpid())
        self._seed_run_json("run-alive", parent_session_id="claude-sid", turn_count=1)
        self._wake("run-alive")
        self.assertEqual(len(self._wait_calls(count=1, timeout=0.5)), 0)

    def test_wake_filters_come_from_their_condition(self):
        self._make_hapi_db("claude-sid", "hapi-sid")
        cases = [
            ("nested", {}, {"parent_run_id": "top-worker"}),
            ("roundtable", {}, {"group": "roundtable"}),
            (
                "handoff",
                {"review_handoff": {"state": "failed", "new_run_id": "next-run"}},
                {"review_handoff": {"state": "bound", "new_run_id": "next-run"}},
            ),
        ]
        for name, control, filtered in cases:
            with self.subTest(name=name):
                base = {"parent_session_id": "claude-sid", "turn_count": 1}
                control_id = f"control-{name}"
                self._seed_run_json(control_id, **{**base, **control})
                before = len(self._hapi_calls())
                self._wake(control_id)
                calls = self._wait_calls(count=before + 1)
                self.assertEqual(len(calls), before + 1)
                filtered_id = f"filtered-{name}"
                self._seed_run_json(filtered_id, **{**base, **filtered})
                before = len(self._hapi_calls())
                self._wake(filtered_id)
                self.assertEqual(
                    len(self._wait_calls(count=before + 1, timeout=1.0)), before
                )

    def _run_runner(self, run_id: str, hook=None) -> int:
        def fake_exec(**kwargs):
            kwargs["processor"].last_response_text = "done"
            if hook is not None:
                hook()
            return codex_failover.TurnOutcome(exit_code=0)

        with (
            mock.patch(
                "agy_task.runner.codex_failover.execute_turn", side_effect=fake_exec
            ),
            mock.patch(
                "agy_task.runner.StreamProcessor.finalize",
                return_value={"status": "SUCCESS", "response": "done"},
            ),
            mock.patch("agy_task.accounts.normalize_turn_success"),
            mock.patch("agy_task.backends.pi._locate_pi_cmd", return_value=["pi"]),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            return runner.run_headless_agy(
                run_id,
                "hi",
                self.tmp,
                runs_dir=self.runs,
                agent="pi",
                model="grok-relay/grok-4.7",
                tier="轻",
                guard=False,
                no_account_check=True,
                group="smoke",
            )

    def test_runner_normal_finish_wakes_once(self):
        self._make_hapi_db("claude-sid", "hapi-sid")
        os.environ["CLAUDE_CODE_SESSION_ID"] = "claude-sid"
        rc = self._run_runner("run-normal")
        calls = self._wait_calls()
        self.assertEqual(rc, 0)
        self.assertEqual(len(calls), 1)
        self.assertEqual(self._run_result("run-normal")["status"], "SUCCESS")

    def test_detached_host_startup_failure_writes_error_without_status(self):
        self._make_hapi_db("claude-sid", "hapi-sid")
        os.environ["CLAUDE_CODE_SESSION_ID"] = "claude-sid"
        run_id = "run-host-failure"
        token = detach.reserve_run(self.runs, run_id)
        self.assertIsNotNone(token)
        request = self.tmp / "host-request.json"
        request.write_text(
            json.dumps(
                {
                    "args": {
                        "id": run_id,
                        "runs_dir": str(self.runs),
                        "_spawn_token": token,
                    },
                    "ready": str(self.tmp / "host-ready.json"),
                }
            ),
            encoding="utf-8",
        )

        def fake_spawn(args):
            run_dir = self.runs / run_id
            run_dir.mkdir(exist_ok=True)
            detach.write_spawn_state(
                args, run_dir / "run.json", {"agent": "agy", "model": "m"}
            )
            args._detach_started.set()
            raise SystemExit(2)

        with mock.patch("agy_task.spawn.cmd_spawn", side_effect=fake_spawn):
            rc = detach.run_host(request)
        calls = self._wait_calls()
        self.assertEqual(rc, 2)
        self.assertEqual(len(calls), 1)
        self.assertEqual(self._run_result(run_id)["status"], "ERROR")
        run_data = json.loads(
            (self.runs / run_id / "run.json").read_text(encoding="utf-8")
        )
        self.assertEqual(run_data.get("latest_status"), "ERROR")

    def test_same_terminal_status_wakes_once(self):
        self._make_hapi_db("claude-sid", "hapi-sid")
        run_id = "run-dedupe"
        self._seed_run_json(
            run_id, parent_session_id="claude-sid", turn_count=1,
            latest_status="RUNNING",
        )
        run_json = self.runs / run_id / "run.json"
        barrier = threading.Barrier(2)

        def finish():
            barrier.wait()
            run_folders.finish_run(run_json, "ERROR", 1)

        threads = [threading.Thread(target=finish) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        calls = self._wait_calls()
        self.assertEqual(len(calls), 1)
        self.assertEqual(
            json.loads(run_json.read_text(encoding="utf-8"))["latest_status"], "ERROR"
        )

    def test_runner_finish_racing_stop_keeps_run_json_parseable(self):
        self._make_hapi_db("claude-sid", "hapi-sid")
        os.environ["CLAUDE_CODE_SESSION_ID"] = "claude-sid"
        run_id = "run-stop-race"
        run_json = self.runs / run_id / "run.json"
        failures: list[str] = []
        real_update = run_folders.update_run_json_turn_end
        started = threading.Event()
        release = threading.Event()
        at_update = threading.Event()
        allow_update = threading.Event()
        stop_reading = threading.Event()

        def reader():
            while not stop_reading.is_set():
                try:
                    json.loads(run_json.read_text(encoding="utf-8"))
                except (OSError, ValueError) as error:
                    failures.append(f"reader: {error}")
                    return

        def paused_update(*args, **kwargs):
            at_update.set()
            allow_update.wait(timeout=5)
            return real_update(*args, **kwargs)

        def hook():
            started.set()
            release.wait(timeout=5)

        def run():
            try:
                with mock.patch(
                    "agy_task.runner.update_run_json_turn_end", paused_update
                ):
                    self._run_runner(run_id, hook)
            except Exception as error:
                failures.append(str(error))

        self._seed_run_json(
            run_id,
            created_at="2026-01-01T00:00:00+00:00",
            turn_count=1,
            latest_status="RUNNING",
            filler="x" * 2_000_000,
        )
        runner_thread = threading.Thread(target=run)
        runner_thread.start()
        self.assertTrue(started.wait(timeout=5))
        reader_threads = [threading.Thread(target=reader) for _ in range(2)]
        for thread in reader_threads:
            thread.start()
        release.set()
        self.assertTrue(at_update.wait(timeout=5))
        with contextlib.redirect_stdout(io.StringIO()):
            stop.stop_worker(run_id, self.runs, reason="race")
        allow_update.set()
        runner_thread.join()
        stop_reading.set()
        for thread in reader_threads:
            thread.join()
        self.assertEqual(failures, [])
        run_data = json.loads(run_json.read_text(encoding="utf-8"))
        self.assertIn(run_data["latest_status"], {"STOPPED", "SUCCESS", "ERROR"})


if __name__ == "__main__":
    unittest.main()
