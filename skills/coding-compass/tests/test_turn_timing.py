import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import importlib.util
spec = importlib.util.spec_from_file_location("agy_task", SCRIPTS_DIR / "agy-task.py")
agy_task = importlib.util.module_from_spec(spec)
spec.loader.exec_module(agy_task)

try:
    from .helpers import slow
except ImportError:
    from helpers import slow


@slow
class TestTurnTiming(unittest.TestCase):
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_turn_timing_"))
        self.runs_dir = self.temp_dir / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.workspace = self.temp_dir / "workspace"
        self.workspace.mkdir(parents=True, exist_ok=True)

        # Create fake agy script supporting custom modes
        self.fake_agy = self.temp_dir / "fake_agy.py"
        self.fake_agy.write_text(
            '''import sys
import json
import os
import time

args = sys.argv[1:]
conv_id = "conv-fake-1"
for i, arg in enumerate(args):
    if arg == "--conversation" and i + 1 < len(args):
        conv_id = args[i + 1]

prompt = ""
if "-p" in args:
    p_idx = args.index("-p")
    if p_idx + 1 < len(args):
        prompt = args[p_idx + 1]

mode = os.environ.get("FAKE_AGY_MODE", "normal")

if mode == "sleep":
    time.sleep(0.05)
elif mode == "timeout":
    time.sleep(0.8)
    sys.exit(0)
elif mode == "fail":
    print(json.dumps({"event": "init", "conversation_id": conv_id}))
    sys.stderr.write("Fatal error occurred in fake agy\\n")
    sys.exit(1)

print(json.dumps({"event": "init", "conversation_id": conv_id}))
print(json.dumps({
    "event": "step_update",
    "step_update": {"conversation_id": conv_id, "step_index": 0, "state": "DONE", "step_type": "user_input"}
}))
print(json.dumps({
    "event": "result",
    "result": {
        "conversation_id": conv_id,
        "status": "SUCCESS",
        "response": f"Reply to: {prompt}",
        "duration_seconds": 0.05,
        "num_turns": 1,
        "usage": {"total_tokens": 10}
    }
}))
sys.exit(0)
''',
            encoding="utf-8",
        )

        self.orig_env = os.environ.copy()
        os.environ["AGY_BIN"] = str(self.fake_agy)
        os.environ.pop("CLAUDE_CODE_SESSION_ID", None)
        os.environ.pop("AGY_TASK_RUN_ID", None)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.orig_env)
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_spawn_and_resume_records_turn_timing(self):
        os.environ["FAKE_AGY_MODE"] = "sleep"
        brief_file = self.workspace / "brief.md"
        brief_file.write_text("Turn 1 prompt", encoding="utf-8")

        class SpawnArgs:
            agent = "agy"
            model = "gemini-3.8-flash-medium"
            id = "timing-task"
            brief = str(brief_file)
            cwd = str(self.workspace)
            parent = None
            title = "Timing Task"
            timeout = None
            json_schema = None
            runs_dir = str(self.runs_dir)
            guard = False
            events = None
            why = "timing spawn"
            group = "smoke"
            task_role = "smoke"

        with self.assertRaises(SystemExit) as cm:
            agy_task.cmd_spawn(SpawnArgs())
        self.assertEqual(cm.exception.code, 0)

        run_folder = self.runs_dir / "timing-task"
        turn1_result_file = run_folder / "turns" / "001" / "result.json"
        self.assertTrue(turn1_result_file.exists())
        turn1_result = json.loads(turn1_result_file.read_text(encoding="utf-8"))

        self.assertIn("started_at", turn1_result)
        self.assertIn("ended_at", turn1_result)
        t1_start = datetime.fromisoformat(turn1_result["started_at"])
        t1_end = datetime.fromisoformat(turn1_result["ended_at"])
        self.assertIsNotNone(t1_start.tzinfo, "started_at must have timezone info")
        self.assertIsNotNone(t1_end.tzinfo, "ended_at must have timezone info")
        self.assertLessEqual(t1_start, t1_end)

        # Check top-level result mirrors turn 1
        top_result = json.loads((run_folder / "result.json").read_text(encoding="utf-8"))
        self.assertEqual(top_result["started_at"], turn1_result["started_at"])
        self.assertEqual(top_result["ended_at"], turn1_result["ended_at"])

        # Tiny sleep to guarantee non-overlapping turn times
        time.sleep(0.02)

        # Resume turn 2
        class ResumeArgs:
            id = "timing-task"
            prompt = "Turn 2 resume prompt"
            cwd = None
            timeout = None
            runs_dir = str(self.runs_dir)
            guard = False
            events = None
            why = "timing resume"

        with self.assertRaises(SystemExit) as cm:
            agy_task.cmd_resume(ResumeArgs())
        self.assertEqual(cm.exception.code, 0)

        turn2_result_file = run_folder / "turns" / "002" / "result.json"
        self.assertTrue(turn2_result_file.exists())
        turn2_result = json.loads(turn2_result_file.read_text(encoding="utf-8"))

        self.assertIn("started_at", turn2_result)
        self.assertIn("ended_at", turn2_result)
        t2_start = datetime.fromisoformat(turn2_result["started_at"])
        t2_end = datetime.fromisoformat(turn2_result["ended_at"])
        self.assertIsNotNone(t2_start.tzinfo)
        self.assertIsNotNone(t2_end.tzinfo)
        self.assertLessEqual(t2_start, t2_end)

        # Acceptance criterion: A resume turn's started_at is after the previous turn's ended_at
        self.assertGreaterEqual(t2_start, t1_end)

        # Top-level result mirrors turn 2
        top_result_after_resume = json.loads((run_folder / "result.json").read_text(encoding="utf-8"))
        self.assertEqual(top_result_after_resume["started_at"], turn2_result["started_at"])
        self.assertEqual(top_result_after_resume["ended_at"], turn2_result["ended_at"])

    def test_spawn_failure_records_timing(self):
        os.environ["FAKE_AGY_MODE"] = "fail"
        brief_file = self.workspace / "brief.md"
        brief_file.write_text("Failing task prompt", encoding="utf-8")

        class SpawnArgs:
            agent = "agy"
            model = "gemini-3.8-flash-medium"
            id = "failing-task"
            brief = str(brief_file)
            cwd = str(self.workspace)
            parent = None
            title = "Failing Task"
            timeout = None
            json_schema = None
            runs_dir = str(self.runs_dir)
            guard = False
            events = None
            why = "timing fail spawn"
            group = "smoke"
            task_role = "smoke"

        with self.assertRaises(SystemExit) as cm:
            agy_task.cmd_spawn(SpawnArgs())
        self.assertNotEqual(cm.exception.code, 0)

        run_folder = self.runs_dir / "failing-task"
        turn1_result = json.loads((run_folder / "turns" / "001" / "result.json").read_text(encoding="utf-8"))
        self.assertIn("started_at", turn1_result)
        self.assertIn("ended_at", turn1_result)
        t1_start = datetime.fromisoformat(turn1_result["started_at"])
        t1_end = datetime.fromisoformat(turn1_result["ended_at"])
        self.assertIsNotNone(t1_start.tzinfo)
        self.assertIsNotNone(t1_end.tzinfo)
        self.assertLessEqual(t1_start, t1_end)

        top_result = json.loads((run_folder / "result.json").read_text(encoding="utf-8"))
        self.assertEqual(top_result["started_at"], turn1_result["started_at"])
        self.assertEqual(top_result["ended_at"], turn1_result["ended_at"])

    def test_spawn_timeout_records_timing(self):
        os.environ["FAKE_AGY_MODE"] = "timeout"
        brief_file = self.workspace / "brief.md"
        brief_file.write_text("Timeout task prompt", encoding="utf-8")

        class SpawnArgs:
            agent = "agy"
            model = "gemini-3.8-flash-medium"
            id = "timeout-task"
            brief = str(brief_file)
            cwd = str(self.workspace)
            parent = None
            title = "Timeout Task"
            timeout = "0.5s"
            json_schema = None
            runs_dir = str(self.runs_dir)
            guard = False
            events = None
            why = "timing timeout spawn"
            group = "smoke"
            task_role = "smoke"

        with self.assertRaises(SystemExit) as cm:
            agy_task.cmd_spawn(SpawnArgs())
        self.assertNotEqual(cm.exception.code, 0)

        run_folder = self.runs_dir / "timeout-task"
        turn1_result = json.loads((run_folder / "turns" / "001" / "result.json").read_text(encoding="utf-8"))
        self.assertEqual(turn1_result["status"], "TIMEOUT")
        self.assertIn("started_at", turn1_result)
        self.assertIn("ended_at", turn1_result)
        t1_start = datetime.fromisoformat(turn1_result["started_at"])
        t1_end = datetime.fromisoformat(turn1_result["ended_at"])
        self.assertIsNotNone(t1_start.tzinfo)
        self.assertIsNotNone(t1_end.tzinfo)
        self.assertLessEqual(t1_start, t1_end)

        top_result = json.loads((run_folder / "result.json").read_text(encoding="utf-8"))
        self.assertEqual(top_result["started_at"], turn1_result["started_at"])
        self.assertEqual(top_result["ended_at"], turn1_result["ended_at"])

    def test_stream_processor_direct_has_iso_timestamps(self):
        sp_dir = self.runs_dir / "sp-direct"
        sp_dir.mkdir(parents=True, exist_ok=True)
        processor = agy_task.StreamProcessor(
            task_id="test-sp-direct",
            run_dir=sp_dir,
            events_path=self.temp_dir / "events.jsonl",
            cwd=sp_dir,
        )
        res = processor.finalize(exit_code=0)

        self.assertIn("started_at", res)
        self.assertIn("ended_at", res)
        t_start = datetime.fromisoformat(res["started_at"])
        t_end = datetime.fromisoformat(res["ended_at"])
        self.assertIsNotNone(t_start.tzinfo)
        self.assertIsNotNone(t_end.tzinfo)
        self.assertLessEqual(t_start, t_end)


if __name__ == "__main__":
    unittest.main()

