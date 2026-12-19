import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock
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
class TestBackendDefaults(unittest.TestCase):
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_backend_defaults_"))
        self.runs_dir = self.temp_dir / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.workspace = self.temp_dir / "workspace"
        self.workspace.mkdir(parents=True, exist_ok=True)

        self.fake_agy = self.temp_dir / "fake_agy.py"
        self.fake_agy.write_text(
            '''import sys
import json
import os

args = sys.argv[1:]
conv_id = "conv-fake-backend-1"
for i, arg in enumerate(args):
    if arg == "--conversation" and i + 1 < len(args):
        conv_id = args[i + 1]

record_file = os.environ.get("FAKE_AGY_RECORD_FILE")
if record_file:
    records = []
    if os.path.exists(record_file):
        try:
            with open(record_file, "r", encoding="utf-8") as f:
                records = json.load(f)
        except Exception:
            records = []
    records.append({"argv": sys.argv[1:]})
    with open(record_file, "w", encoding="utf-8") as f:
        json.dump(records, f)

print(json.dumps({"event": "init", "conversation_id": conv_id}))
print(json.dumps({
    "event": "result",
    "result": {
        "conversation_id": conv_id,
        "status": "SUCCESS",
        "response": "ok",
        "duration_seconds": 0.1,
        "num_turns": 1,
        "usage": {"total_tokens": 10}
    }
}))
sys.exit(0)
''',
            encoding="utf-8",
        )

        self.record_file = self.temp_dir / "recorded_invocations.json"
        self.orig_env = os.environ.copy()
        os.environ["AGY_BIN"] = str(self.fake_agy)
        os.environ["FAKE_AGY_RECORD_FILE"] = str(self.record_file)
        os.environ.pop("CLAUDE_CODE_SESSION_ID", None)
        os.environ.pop("AGY_TASK_RUN_ID", None)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.orig_env)
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_spawn_and_resume_passes_configured_effort_and_model(self):
        brief_file = self.workspace / "brief.md"
        brief_file.write_text("Default backend spawn test", encoding="utf-8")

        class SpawnArgs:
            agent = "agy"
            id = "default-backend-worker"
            brief = str(brief_file)
            cwd = str(self.workspace)
            parent = None
            title = "Default Backend Worker"
            timeout = None
            json_schema = None
            runs_dir = str(self.runs_dir)
            guard = False
            events = None
            why = "default backend spawn"
            group = "smoke"

        with self.assertRaises(SystemExit) as cm:
            agy_task.cmd_spawn(SpawnArgs())
        self.assertEqual(cm.exception.code, 0)

        self.assertTrue(self.record_file.exists())
        records = json.loads(self.record_file.read_text(encoding="utf-8"))
        self.assertEqual(len(records), 1)
        spawn_argv = records[0]["argv"]

        self.assertIn("--model", spawn_argv)
        model_idx = spawn_argv.index("--model")
        self.assertEqual(spawn_argv[model_idx + 1], "gemini-4-hydrogen-high")

        self.assertIn("--effort", spawn_argv)
        effort_idx = spawn_argv.index("--effort")
        self.assertEqual(spawn_argv[effort_idx + 1], "high")

        run_json_path = self.runs_dir / "default-backend-worker" / "run.json"
        self.assertTrue(run_json_path.exists())
        run_data = json.loads(run_json_path.read_text(encoding="utf-8"))
        self.assertEqual(run_data["model"], "gemini-4-hydrogen-high")
        self.assertEqual(run_data["effort"], "high")

        class ResumeArgs:
            id = "default-backend-worker"
            brief = "Default backend resume test"
            prompt = None
            cwd = None
            timeout = None
            runs_dir = str(self.runs_dir)
            guard = False
            events = None
            why = "default backend resume"

        with self.assertRaises(SystemExit) as cm:
            agy_task.cmd_resume(ResumeArgs())
        self.assertEqual(cm.exception.code, 0)

        records = json.loads(self.record_file.read_text(encoding="utf-8"))
        self.assertEqual(len(records), 2)
        resume_argv = records[1]["argv"]

        self.assertIn("--model", resume_argv)
        model_idx = resume_argv.index("--model")
        self.assertEqual(resume_argv[model_idx + 1], "gemini-4-hydrogen-high")

        self.assertIn("--effort", resume_argv)
        effort_idx = resume_argv.index("--effort")
        self.assertEqual(resume_argv[effort_idx + 1], "high")

    def test_spawn_effort_uses_model_unless_tier_explicit(self):
        from agy_task import cli, spawn
        brief = self.workspace / "effort.md"
        brief.write_text("Model effort test", encoding="utf-8")
        for index, (extra, expected) in enumerate([
            ([], "high"), (["--tier", "标准"], "high"),
        ]):
            with self.subTest(extra=extra):
                args = cli.build_parser().parse_args([
                    "spawn", "--id", f"effort-{index}", "--brief", str(brief),
                    "--cwd", str(self.workspace), "--runs-dir", str(self.runs_dir),
                    "--why", "test effort", "--group", "smoke", "--no-account-check", *extra,
                    "--foreground",
                ])
                with mock.patch.object(spawn, "run_headless_agy", return_value=0) as run:
                    with self.assertRaises(SystemExit) as cm:
                        spawn.cmd_spawn(args)
                self.assertEqual(cm.exception.code, 0)
                self.assertEqual(run.call_args.kwargs["effort"], expected)
                data = json.loads((self.runs_dir / args.id / "run.json").read_text(encoding="utf-8"))
                self.assertEqual(data["effort"], expected)
                (self.runs_dir / args.id / "result.json").write_text('{"status":"SUCCESS"}', encoding="utf-8")

        pi_args = cli.build_parser().parse_args([
            "spawn", "--id", "effort-pi", "--brief", str(brief),
            "--cwd", str(self.workspace), "--runs-dir", str(self.runs_dir),
            "--why", "test effort", "--group", "smoke", "--no-account-check",
            "--agent", "pi", "--model", "claude-relay/claude-sonnet-5-5",
            "--task-role", "smoke", "--foreground",
        ])
        stderr = io.StringIO()
        with mock.patch.object(spawn, "run_headless_agy", return_value=0) as run, \
                contextlib.redirect_stderr(stderr):
            with self.assertRaises(SystemExit) as cm:
                spawn.cmd_spawn(pi_args)
        self.assertEqual(cm.exception.code, 0)
        self.assertNotIn("has no task role", stderr.getvalue())
        run.assert_called_once()

    def test_highest_effort_is_not_upgraded_and_retry_does_not_error(self):
        from agy_task.backends.agy import model_for_effort
        from agy_task.brief_rules import handle_tier_retry
        for model in ("gemini-4-hydrogen-high", "gemini-4-carbon-high", "claude-opus-5-5-high", "claude-sonnet-5-5-high"):
            with self.subTest(model=model):
                self.assertEqual(model_for_effort(model, "high"), model)
        self.assertEqual(model_for_effort("gemini-4-carbon-medium", "high"), "gemini-4-carbon-high")
        run_dir = self.runs_dir / "high-effort-retry"
        run_dir.mkdir()
        run_json = run_dir / "run.json"
        run_json.write_text(json.dumps({"effort": "high"}), encoding="utf-8")
        retry, _ = handle_tier_retry(
            task_id="high-effort-retry", run_dir=run_dir, runs_dir=self.runs_dir,
            turn_dir=run_dir / "turns" / "001", current_turn=1,
            run_data={"effort": "high"}, result_payload={"status": "FAILED"},
            run_json_path=run_json, conv_id="conv-high")
        self.assertTrue(retry)
        self.assertEqual(json.loads(run_json.read_text(encoding="utf-8"))["effort"], "high")


if __name__ == "__main__":
    unittest.main()
