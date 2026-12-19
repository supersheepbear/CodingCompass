import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import importlib.util

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

try:
    from .helpers import create_fake_agy, slow
except ImportError:
    from helpers import create_fake_agy, slow

spec = importlib.util.spec_from_file_location("agy_task", SCRIPTS_DIR / "agy-task.py")
agy_task = importlib.util.module_from_spec(spec)
spec.loader.exec_module(agy_task)


class BaseArgs:
    agent = "agy"
    why = "test link"
    parent = None
    title = None
    timeout = None
    json_schema = None
    guard = False
    events = None
    group = "smoke"


@slow
class TestRunLinks(unittest.TestCase):
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_run_links_"))
        self.runs_dir = self.temp_dir / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.workspace = self.temp_dir / "workspace"
        self.workspace.mkdir(parents=True, exist_ok=True)

        # Create fake agy script
        self.fake_agy = create_fake_agy(self.temp_dir / "fake_agy.py")

        self.orig_env = os.environ.copy()
        os.environ.pop("CLAUDE_CODE_SESSION_ID", None)
        os.environ.pop("AGY_TASK_RUN_ID", None)
        os.environ.pop("FAKE_AGY_RECORD_FILE", None)
        os.environ["AGY_BIN"] = str(self.fake_agy)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.orig_env)
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_spawn_records_parent_session_id_and_turns_structure(self):
        os.environ["CLAUDE_CODE_SESSION_ID"] = "session-test-456"

        brief_file = self.workspace / "brief.md"
        brief_file.write_text("Hello worker brief", encoding="utf-8")

        class DummyArgs(BaseArgs):
            id = "worker-1"
            brief = str(brief_file)
            cwd = str(self.workspace)
            title = "Worker 1 Title"
            runs_dir = str(self.runs_dir)
            events = str(self.temp_dir / "events.jsonl")

        # Run cmd_spawn
        with self.assertRaises(SystemExit) as cm:
            agy_task.cmd_spawn(DummyArgs())
        self.assertEqual(cm.exception.code, 0)

        run_folder = self.runs_dir / "worker-1"
        self.assertTrue(run_folder.exists())

        # 1. run.json check
        run_json_path = run_folder / "run.json"
        self.assertTrue(run_json_path.exists())
        run_data = json.loads(run_json_path.read_text(encoding="utf-8"))
        self.assertEqual(run_data["run_id"], "worker-1")
        self.assertEqual(run_data["title"], "冒烟：Worker 1")
        self.assertEqual(run_data["kind"], "worker")
        self.assertEqual(run_data["backend"], "agy")
        self.assertEqual(run_data["parent_session_id"], "session-test-456")
        self.assertIsNone(run_data["parent_run_id"])
        self.assertEqual(run_data["turn_count"], 1)
        self.assertEqual(run_data["latest_status"], "SUCCESS")
        self.assertEqual(run_data["conversation_id"], "conv-fake-1")
        self.assertEqual(run_data["cwd"], str(self.workspace.resolve()))

        # 2. turns/001 check
        turn1_dir = run_folder / "turns" / "001"
        self.assertTrue(turn1_dir.exists())
        self.assertIn("Hello worker brief", (turn1_dir / "brief.md").read_text(encoding="utf-8"))
        self.assertTrue((turn1_dir / "stream.ndjson").exists())
        self.assertTrue((turn1_dir / "stderr.txt").exists())
        self.assertTrue((turn1_dir / "result.json").exists())

        # 3. Top-level result.json check
        top_result_path = run_folder / "result.json"
        self.assertTrue(top_result_path.exists())
        top_res = json.loads(top_result_path.read_text(encoding="utf-8"))
        self.assertEqual(top_res["status"], "SUCCESS")
        self.assertEqual(top_res["conversation_id"], "conv-fake-1")

    def test_spawn_parent_run_from_cli_arg_and_nested_kind(self):
        parent_dir = self.runs_dir / "parent-run-99"
        parent_dir.mkdir(parents=True, exist_ok=True)
        (parent_dir / "run.json").write_text(json.dumps({"run_id": "parent-run-99"}), encoding="utf-8")

        brief_file = self.workspace / "brief.md"
        brief_file.write_text("Nested task brief", encoding="utf-8")

        class DummyArgs(BaseArgs):
            id = "nested-1"
            brief = str(brief_file)
            cwd = str(self.workspace)
            parent = "parent-run-99"
            runs_dir = str(self.runs_dir)

        with self.assertRaises(SystemExit) as cm:
            agy_task.cmd_spawn(DummyArgs())
        self.assertEqual(cm.exception.code, 0)

        run_json = self.runs_dir / "nested-1" / "run.json"
        self.assertTrue(run_json.exists())
        data = json.loads(run_json.read_text(encoding="utf-8"))
        self.assertEqual(data["run_id"], "nested-1")
        self.assertEqual(data["parent_run_id"], "parent-run-99")
        self.assertEqual(data["kind"], "nested")
        self.assertIsNone(data["parent_session_id"])

    def test_spawn_parent_unknown_id_refused_with_exit_2(self):
        brief_file = self.workspace / "brief.md"
        brief_file.write_text("Nested task brief", encoding="utf-8")

        class DummyArgs(BaseArgs):
            id = "nested-unknown"
            brief = str(brief_file)
            cwd = str(self.workspace)
            parent = "unknown-parent-xyz"
            runs_dir = str(self.runs_dir)

        import io
        from unittest.mock import patch
        with patch("sys.stderr", new=io.StringIO()) as fake_err:
            with self.assertRaises(SystemExit) as cm:
                agy_task.cmd_spawn(DummyArgs())
            self.assertEqual(cm.exception.code, 2)
            self.assertIn("run id", fake_err.getvalue().lower())


    def test_spawn_parent_run_from_env_var_and_nested_kind(self):
        os.environ["AGY_TASK_RUN_ID"] = "parent-env-88"
        brief_file = self.workspace / "brief.md"
        brief_file.write_text("Nested task brief from env", encoding="utf-8")

        class DummyArgs(BaseArgs):
            id = "nested-2"
            brief = str(brief_file)
            cwd = str(self.workspace)
            runs_dir = str(self.runs_dir)

        with self.assertRaises(SystemExit) as cm:
            agy_task.cmd_spawn(DummyArgs())
        self.assertEqual(cm.exception.code, 0)

        run_json = self.runs_dir / "nested-2" / "run.json"
        self.assertTrue(run_json.exists())
        data = json.loads(run_json.read_text(encoding="utf-8"))
        self.assertEqual(data["parent_run_id"], "parent-env-88")
        self.assertEqual(data["kind"], "nested")

    def test_spawn_no_links_records_none_and_worker_kind(self):
        # Ensure neither env var is present
        os.environ.pop("CLAUDE_CODE_SESSION_ID", None)
        os.environ.pop("AGY_TASK_RUN_ID", None)

        brief_file = self.workspace / "brief.md"
        brief_file.write_text("Independent brief", encoding="utf-8")

        class DummyArgs(BaseArgs):
            id = "worker-solo"
            brief = str(brief_file)
            cwd = str(self.workspace)
            runs_dir = str(self.runs_dir)

        with self.assertRaises(SystemExit) as cm:
            agy_task.cmd_spawn(DummyArgs())
        self.assertEqual(cm.exception.code, 0)

        run_json = self.runs_dir / "worker-solo" / "run.json"
        data = json.loads(run_json.read_text(encoding="utf-8"))
        self.assertIsNone(data["parent_session_id"])
        self.assertIsNone(data["parent_run_id"])
        self.assertIsNone(data["parent_transcript_hint"])
        self.assertEqual(data["kind"], "worker")

    def test_spawn_sets_agy_task_run_id_for_child_process(self):
        record_file = self.temp_dir / "child_env_record.json"
        os.environ["FAKE_AGY_RECORD_FILE"] = str(record_file)

        brief_file = self.workspace / "brief.md"
        brief_file.write_text("Check child env", encoding="utf-8")

        class DummyArgs(BaseArgs):
            id = "parent-task-7"
            brief = str(brief_file)
            cwd = str(self.workspace)
            runs_dir = str(self.runs_dir)

        with self.assertRaises(SystemExit) as cm:
            agy_task.cmd_spawn(DummyArgs())
        self.assertEqual(cm.exception.code, 0)

        self.assertTrue(record_file.exists())
        child_record = json.loads(record_file.read_text(encoding="utf-8"))
        self.assertEqual(child_record["AGY_TASK_RUN_ID"], "parent-task-7")

    def test_parent_transcript_hint_resolution(self):
        # 1. When session id is None, hint is None
        self.assertIsNone(agy_task.derive_parent_transcript_hint(None, self.workspace))

        # 2. When CLAUDE_TRANSCRIPTS_DIR is set to an existing dir
        custom_transcripts = self.temp_dir / "my_transcripts"
        custom_transcripts.mkdir(parents=True, exist_ok=True)
        os.environ["CLAUDE_TRANSCRIPTS_DIR"] = str(custom_transcripts)
        self.assertEqual(
            agy_task.derive_parent_transcript_hint("session-abc", self.workspace),
            str(custom_transcripts.resolve()),
        )
        os.environ.pop("CLAUDE_TRANSCRIPTS_DIR", None)

        # 3. When CLAUDE_CONFIG_DIR has matching project directory
        claude_dir = self.temp_dir / "claude_config"
        projects_dir = claude_dir / "projects"
        projects_dir.mkdir(parents=True, exist_ok=True)
        os.environ["CLAUDE_CONFIG_DIR"] = str(claude_dir)

        import re
        slug = re.sub(r"[^a-zA-Z0-9]", "-", str(self.workspace.resolve()))
        project_transcripts = projects_dir / slug
        project_transcripts.mkdir(parents=True, exist_ok=True)

        hint = agy_task.derive_parent_transcript_hint("session-xyz", self.workspace)
        self.assertEqual(hint, str(project_transcripts.resolve()))

    def test_resume_appends_turn_002_preserves_run_link_and_defaults_cwd(self):
        # 1. Spawn a task with parent links
        os.environ["CLAUDE_CODE_SESSION_ID"] = "session-orig-111"
        brief_file = self.workspace / "brief1.md"
        brief_file.write_text("Turn 1 prompt", encoding="utf-8")

        (self.runs_dir / "parent-run-orig").mkdir(parents=True, exist_ok=True)
        (self.runs_dir / "parent-run-orig" / "run.json").write_text(json.dumps({"run_id": "parent-run-orig"}), encoding="utf-8")
        record_file = self.temp_dir / "resume_record.json"
        os.environ["FAKE_AGY_RECORD_FILE"] = str(record_file)

        class SpawnArgs(BaseArgs):
            id = "resumable-task"
            brief = str(brief_file)
            cwd = str(self.workspace)
            parent = "parent-run-orig"
            title = "Resumable Task"
            runs_dir = str(self.runs_dir)

        with self.assertRaises(SystemExit) as cm:
            agy_task.cmd_spawn(SpawnArgs())
        self.assertEqual(cm.exception.code, 0)

        run_folder = self.runs_dir / "resumable-task"
        run_json_path = run_folder / "run.json"
        data_after_spawn = json.loads(run_json_path.read_text(encoding="utf-8"))
        self.assertEqual(data_after_spawn["turn_count"], 1)
        created_at_orig = data_after_spawn["created_at"]
        self.assertEqual(data_after_spawn["parent_session_id"], "session-orig-111")
        self.assertEqual(data_after_spawn["parent_run_id"], "parent-run-orig")

        turn1_result = (run_folder / "turns" / "001" / "result.json").read_text(encoding="utf-8")

        # 2. Change environment / CWD before resuming
        os.environ["CLAUDE_CODE_SESSION_ID"] = "different-session"
        other_cwd = self.temp_dir / "other_dir"
        other_cwd.mkdir(parents=True, exist_ok=True)
        orig_cwd = os.getcwd()

        try:
            os.chdir(str(other_cwd))

            class ResumeArgs(BaseArgs):
                id = "resumable-task"
                prompt = "Turn 2 continue prompt"
                cwd = None  # Should default to run.json's cwd!
                runs_dir = str(self.runs_dir)

            with self.assertRaises(SystemExit) as cm:
                agy_task.cmd_resume(ResumeArgs())
            self.assertEqual(cm.exception.code, 0)

        finally:
            os.chdir(orig_cwd)

        # 3. Verify turn 002 exists
        turn2_dir = run_folder / "turns" / "002"
        self.assertTrue(turn2_dir.exists())
        self.assertIn("Turn 2 continue prompt", (turn2_dir / "brief.md").read_text(encoding="utf-8"))
        self.assertTrue((turn2_dir / "stream.ndjson").exists())
        self.assertTrue((turn2_dir / "stderr.txt").exists())
        self.assertTrue((turn2_dir / "result.json").exists())

        # 4. Turn 001 is preserved untouched
        self.assertEqual(
            (run_folder / "turns" / "001" / "result.json").read_text(encoding="utf-8"),
            turn1_result,
        )

        # 5. Top-level result.json mirrors turn 002
        top_res = (run_folder / "result.json").read_text(encoding="utf-8")
        turn2_res = (turn2_dir / "result.json").read_text(encoding="utf-8")
        self.assertEqual(json.loads(top_res), json.loads(turn2_res))

        # 6. run.json check: run link and created_at kept untouched, turn_count=2
        data_after_resume = json.loads(run_json_path.read_text(encoding="utf-8"))
        self.assertEqual(data_after_resume["turn_count"], 2)
        self.assertEqual(data_after_resume["parent_session_id"], "session-orig-111")
        self.assertEqual(data_after_resume["parent_run_id"], "parent-run-orig")
        self.assertEqual(data_after_resume["created_at"], created_at_orig)
        self.assertEqual(data_after_resume["cwd"], str(self.workspace.resolve()))

        # 7. agy ran with default cwd from run.json, honoring --conversation
        child_record = json.loads(record_file.read_text(encoding="utf-8"))
        self.assertEqual(Path(child_record["cwd"]).resolve(), self.workspace.resolve())
        self.assertEqual(child_record["conv_id"], "conv-fake-1")


if __name__ == "__main__":
    unittest.main()


