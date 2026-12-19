import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import time
import unittest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from run_history.runs import parse_worker_run
from run_history.timing import derive_run_status


class TestResumedRunStatus(unittest.TestCase):
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_resumed_status_"))
        self.runs_dir = self.temp_dir / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def _write_resumed_run(self, run_id, turn2_result=None):
        run_folder = self.runs_dir / run_id
        run_folder.mkdir(parents=True)
        (run_folder / "run.json").write_text(json.dumps({
            "run_id": run_id,
            "title": run_id,
            "latest_status": "RUNNING",
            "turn_count": 2,
            "cwd": str(self.temp_dir),
        }), encoding="utf-8")

        t1 = run_folder / "turns" / "001"
        t1.mkdir(parents=True)
        (t1 / "result.json").write_text(json.dumps({
            "status": "BLOCKED",
            "exit_code": 1,
            "response": "old turn blocked",
        }), encoding="utf-8")

        (run_folder / "result.json").write_text(json.dumps({
            "status": "BLOCKED",
            "exit_code": 1,
            "response": "stale top level",
        }), encoding="utf-8")

        t2 = run_folder / "turns" / "002"
        t2.mkdir(parents=True)
        (t2 / "brief.md").write_text("fix the failure", encoding="utf-8")
        (t2 / "stream.ndjson").write_text(json.dumps({"event": "step"}), encoding="utf-8")
        (t2 / "pid").write_text(str(os.getpid()), encoding="utf-8")
        if turn2_result is not None:
            (t2 / "result.json").write_text(json.dumps(turn2_result), encoding="utf-8")
        return run_folder

    def test_running_resumed_turn_beats_stale_blocked_result(self):
        run_folder = self._write_resumed_run("resumed-running")
        now = time.time()
        for name in ("brief.md", "stream.ndjson"):
            os.utime(run_folder / "turns" / "002" / name, (now, now))

        self.assertEqual(derive_run_status(run_folder, now=now), "running")

        parsed = parse_worker_run(run_folder, now=now, include_steps=False)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["status"], "running")
        self.assertEqual(parsed["turns"][-1]["status"], "running")
        self.assertEqual(parsed["turn_count"], 2)

    def test_finished_resumed_turn_uses_new_result(self):
        run_folder = self._write_resumed_run(
            "resumed-finished",
            turn2_result={"status": "SUCCESS", "exit_code": 0, "response": "fixed"},
        )

        self.assertEqual(derive_run_status(run_folder), "done")

        parsed = parse_worker_run(run_folder, include_steps=False)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["status"], "done")
        self.assertEqual(parsed["turns"][-1]["status"], "done")
        self.assertEqual(parsed["turns"][-1]["reply"]["text"], "fixed")


if __name__ == "__main__":
    unittest.main()
