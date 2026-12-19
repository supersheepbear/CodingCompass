"""Concurrent readers never observe a half-written result.json."""

import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

from agy_task.accounts import normalize_turn_success
from agy_task.fallback import _mark_fallback_error


class ResultAtomicWriteTest(unittest.TestCase):
    def _assert_concurrent_reads_complete(self, target: Path, write_once) -> None:
        stop = threading.Event()
        failures: list[BaseException] = []
        reads = [0]
        barrier = threading.Barrier(2)

        def writer() -> None:
            barrier.wait()
            try:
                for _ in range(40):
                    write_once()
            except BaseException as exc:
                failures.append(exc)
            finally:
                stop.set()

        def reader() -> None:
            barrier.wait()
            while not stop.is_set():
                try:
                    raw = target.read_text(encoding="utf-8")
                except FileNotFoundError:
                    continue
                except BaseException as exc:
                    failures.append(exc)
                    stop.set()
                    return
                try:
                    data = json.loads(raw)
                except json.JSONDecodeError as exc:
                    failures.append(AssertionError(f"partial result.json: {exc}; {raw[:60]!r}"))
                    stop.set()
                    return
                if not isinstance(data, dict) or not isinstance(data.get("blob"), str):
                    failures.append(AssertionError(f"unexpected result payload: {data!r}"))
                    stop.set()
                    return
                reads[0] += 1

        writer_thread = threading.Thread(target=writer)
        reader_thread = threading.Thread(target=reader)
        writer_thread.start()
        reader_thread.start()
        writer_thread.join(timeout=30)
        stop.set()
        reader_thread.join(timeout=30)
        self.assertFalse(writer_thread.is_alive())
        self.assertFalse(reader_thread.is_alive())
        if failures:
            raise failures[0]
        self.assertGreater(reads[0], 0)

    def test_turn_result_reader_never_sees_partial_json(self) -> None:
        blob = "x" * 1_000_000
        with tempfile.TemporaryDirectory() as tmp:
            turn_dir = Path(tmp) / "turns" / "001"
            turn_dir.mkdir(parents=True)

            def write_once() -> None:
                payload = {"status": "ERROR", "error": "stale", "blob": blob}
                normalize_turn_success(0, "", payload, turn_dir)

            self._assert_concurrent_reads_complete(turn_dir / "result.json", write_once)

    def test_top_level_result_reader_never_sees_partial_json(self) -> None:
        blob = "y" * 1_000_000
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "run"
            turn_dir = run_dir / "turns" / "001"
            turn_dir.mkdir(parents=True)

            def write_once() -> None:
                payload = {"status": "ERROR", "error": "quota", "blob": blob}
                _mark_fallback_error(run_dir, turn_dir, None, "acct", None, payload)

            self._assert_concurrent_reads_complete(run_dir / "result.json", write_once)

    def test_top_level_result_copies_archive_after_concurrent_stop(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "run"
            turn_dir = run_dir / "turns" / "001"
            turn_dir.mkdir(parents=True)
            archive = turn_dir / "result.json"
            top = run_dir / "result.json"
            injected = False
            original_replace = os.replace

            def replace(src, dst):
                nonlocal injected
                result = original_replace(src, dst)
                if Path(dst) == archive and not injected:
                    injected = True
                    stop_payload = {
                        "status": "STOPPED",
                        "exit_code": 130,
                        "error": "host 进程被中断/杀掉",
                        "response": "Stopped",
                    }
                    archive.write_text(
                        json.dumps(stop_payload, indent=2, ensure_ascii=False),
                        encoding="utf-8",
                    )
                return result

            with patch("os.replace", replace):
                payload = {"status": "SUCCESS", "exit_code": 0, "response": "done"}
                _mark_fallback_error(run_dir, turn_dir, None, "acct", None, payload)

            self.assertTrue(injected)
            top_data = json.loads(top.read_text(encoding="utf-8"))
            self.assertEqual(top_data, json.loads(archive.read_text(encoding="utf-8")))
            self.assertEqual(top_data["status"], "STOPPED")


if __name__ == "__main__":
    unittest.main()
