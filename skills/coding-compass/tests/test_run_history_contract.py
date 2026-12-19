import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path

# Add scripts dir to sys.path
SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
import sys
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import run_history

import importlib.util
spec_task = importlib.util.spec_from_file_location("agy_task", SCRIPTS_DIR / "agy-task.py")
agy_task = importlib.util.module_from_spec(spec_task)
try:
    spec_task.loader.exec_module(agy_task)
except Exception:
    agy_task = None

try:
    from .helpers import slow
except ImportError:
    from helpers import slow


@slow
class TestRunHistoryContract(unittest.TestCase):
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_rh_contract_"))
        self.runs_dir = self.temp_dir / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.claude_dir = self.temp_dir / "claude_projects"
        self.claude_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_contract_real_agy_task_run_folder_duration(self):
        # 1. Contract test with real agy-task.py execution using fake_agy
        if agy_task is None:
            self.fail("agy-task.py could not be loaded")

        orig_env = os.environ.copy()
        try:
            # Create fake agy script that prints result event with duration_seconds (which agy-task finalize maps to 'duration')
            fake_agy = self.temp_dir / "fake_agy.py"
            fake_agy.write_text(
                '''import sys, json
args = sys.argv[1:]
conv_id = "conv-contract-1"
prompt = ""
if "-p" in args:
    p_idx = args.index("-p")
    if p_idx + 1 < len(args):
        prompt = args[p_idx + 1]

print(json.dumps({"event": "init", "conversation_id": conv_id}))
print(json.dumps({"event": "step_update", "step_update": {"conversation_id": conv_id, "step_index": 0, "state": "DONE", "step_type": "user_input"}}))
print(json.dumps({
    "event": "result",
    "result": {
        "conversation_id": conv_id,
        "status": "SUCCESS",
        "response": f"Reply: {prompt}",
        "duration_seconds": 3.75,
        "num_turns": 1,
        "usage": {"total_tokens": 128}
    }
}))
sys.exit(0)
''',
                encoding="utf-8"
            )
            os.environ["AGY_BIN"] = str(fake_agy)
            os.environ["CLAUDE_CODE_SESSION_ID"] = "session-contract-1"

            workspace = self.temp_dir / "contract_workspace"
            workspace.mkdir(parents=True, exist_ok=True)
            brief_file = workspace / "brief.md"
            brief_file.write_text("Hello real agy brief", encoding="utf-8")

            class Args:
                agent = "agy"
                id = "contract-worker"
                brief = str(brief_file)
                cwd = str(workspace)
                parent = None
                title = "Contract Worker Title"
                timeout = None
                json_schema = None
                runs_dir = str(self.runs_dir)
                guard = False
                events = str(self.temp_dir / "events.jsonl")
                why = "contract worker spawn"
                group = "investigation"

            with self.assertRaises(SystemExit) as cm:
                agy_task.cmd_spawn(Args())
            self.assertEqual(cm.exception.code, 0)

            # Now build history with run_history package
            model = run_history.build_history(self.runs_dir, self.claude_dir)
            self.assertIn("contract-worker", model["runs"])
            summary = model["runs"]["contract-worker"]
            self.assertEqual(summary["turn_count"], 1)
            self.assertGreater(summary["turns"][0]["duration"], 0.0)
            self.assertNotIn("brief", summary["turns"][0])
            self.assertNotIn("reply", summary["turns"][0])
            thread = run_history.parse_worker_run(self.runs_dir / "contract-worker")

            # Assert non-zero duration, turn count, brief text and reply text
            self.assertEqual(thread["turn_count"], 1)
            t1 = thread["turns"][0]
            self.assertIn("Hello real agy brief", t1["brief"]["text"])
            self.assertIn("Reply: Hello real agy brief", t1["reply"]["text"])
            self.assertGreater(t1["reply"]["duration"], 0.0, f"Expected non-zero reply duration, got {t1['reply']['duration']}")

        finally:
            os.environ.clear()
            os.environ.update(orig_env)


if __name__ == "__main__":
    unittest.main()
