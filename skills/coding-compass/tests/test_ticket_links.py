import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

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
class TestTicketLinks(unittest.TestCase):
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_ticket_links_"))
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
conv_id = "conv-fake-ticket-1"
for i, arg in enumerate(args):
    if arg == "--conversation" and i + 1 < len(args):
        conv_id = args[i + 1]

prompt = ""
if "-p" in args:
    p_idx = args.index("-p")
    if p_idx + 1 < len(args):
        prompt = args[p_idx + 1]

print(json.dumps({"event": "init", "conversation_id": conv_id}))
print(json.dumps({
    "event": "result",
    "result": {
        "conversation_id": conv_id,
        "status": "SUCCESS",
        "response": f"Reply to: {prompt[:20]}",
        "duration_seconds": 0.1,
        "num_turns": 1,
        "usage": {"total_tokens": 10}
    }
}))
sys.exit(0)
''',
            encoding="utf-8",
        )

        self.orig_env = os.environ.copy()
        os.environ.pop("CLAUDE_CODE_SESSION_ID", None)
        os.environ.pop("AGY_TASK_RUN_ID", None)
        os.environ["AGY_BIN"] = str(self.fake_agy)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.orig_env)
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_parse_ticket_valid(self):
        self.assertTrue(hasattr(agy_task, "parse_ticket"), "agy-task should define parse_ticket")
        res = agy_task.parse_ticket("owner/repo#1")
        self.assertEqual(res, {"repo": "owner/repo", "number": 1, "source": "explicit"})

        res2 = agy_task.parse_ticket("supersheepbear/SampleRepo#16")
        self.assertEqual(res2, {"repo": "supersheepbear/SampleRepo", "number": 16, "source": "explicit"})

        res3 = agy_task.parse_ticket("my-org/cool.app_v2#9999")
        self.assertEqual(res3, {"repo": "my-org/cool.app_v2", "number": 9999, "source": "explicit"})

    def test_parse_ticket_invalid(self):
        self.assertTrue(hasattr(agy_task, "parse_ticket"), "agy-task should define parse_ticket")
        invalid_inputs = [
            "",
            "owner",
            "owner/repo",
            "#1",
            "owner#1",
            "owner/repo#0",
            "owner/repo#-5",
            "owner/repo#abc",
            "owner/repo#1.5",
            "-owner/repo#1",
            "owner-/repo#1",
            "owner--name/repo#1",
            "owner/./#1",
            "owner/../#1",
            "owner/repo/extra#1",
            "owner//repo#1",
            "owner/repo#1#2",
        ]
        for inv in invalid_inputs:
            with self.subTest(ticket=inv):
                self.assertIsNone(agy_task.parse_ticket(inv), f"Should reject invalid ticket: {inv}")

    def test_format_ticket_labels_helper(self):
        self.assertTrue(hasattr(agy_task, "format_ticket_labels"), "agy_task must have format_ticket_labels helper")
        links = [
            {"repo": "owner/repo", "number": 1, "source": "explicit"},
            {"repo": "other/tool", "number": 42},
            {"invalid": True},
            None,
        ]
        formatted = agy_task.format_ticket_labels(links)
        self.assertEqual(formatted, ["owner/repo#1", "other/tool#42"])
        self.assertEqual(agy_task.format_ticket_labels([]), [])
        self.assertEqual(agy_task.format_ticket_labels(None), [])

    def test_shared_git_remotes_module(self):
        import git_remotes
        self.assertTrue(hasattr(git_remotes, "parse_github_remote"))
        self.assertTrue(hasattr(git_remotes, "resolve_git_github_repo"))
        url = "https://github.com/supersheepbear/SampleRepo.git"
        self.assertEqual(git_remotes.parse_github_remote(url), "supersheepbear/SampleRepo")

    def test_spawn_with_tickets_and_deduplication(self):
        brief_file = self.workspace / "brief.md"
        brief_file.write_text("Ticket task brief", encoding="utf-8")

        class DummyArgs:
            agent = "agy"
            id = "worker-ticket-1"
            brief = str(brief_file)
            cwd = str(self.workspace)
            parent = None
            title = "Worker Ticket 1"
            timeout = None
            json_schema = None
            runs_dir = str(self.runs_dir)
            guard = False
            events = str(self.temp_dir / "events.jsonl")
            ticket = [
                "owner/repo#1",
                "other-org/project#42",
                "owner/repo#1",
            ]
            why = "ticket spawn"

        with self.assertRaises(SystemExit) as cm:
            agy_task.cmd_spawn(DummyArgs())
        self.assertEqual(cm.exception.code, 0)

        run_json_path = self.runs_dir / "worker-ticket-1" / "run.json"
        self.assertTrue(run_json_path.exists())
        run_data = json.loads(run_json_path.read_text(encoding="utf-8"))

        self.assertIn("ticket_links", run_data)
        self.assertEqual(
            run_data["ticket_links"],
            [
                {"repo": "owner/repo", "number": 1, "source": "explicit"},
                {"repo": "other-org/project", "number": 42, "source": "explicit"},
            ],
        )

    def test_spawn_invalid_ticket_rejected(self):
        brief_file = self.workspace / "brief.md"
        brief_file.write_text("Ticket brief", encoding="utf-8")

        class DummyArgs:
            agent = "agy"
            id = "worker-bad-ticket"
            brief = str(brief_file)
            cwd = str(self.workspace)
            parent = None
            title = "Worker Bad Ticket"
            timeout = None
            json_schema = None
            runs_dir = str(self.runs_dir)
            guard = False
            events = None
            ticket = ["invalid_ticket_format"]
            why = "bad ticket spawn"

        with patch("sys.stderr", new=io.StringIO()) as fake_err:
            with self.assertRaises(SystemExit) as cm:
                agy_task.cmd_spawn(DummyArgs())
            self.assertEqual(cm.exception.code, 1)
            err = fake_err.getvalue()
            self.assertIn("Invalid ticket", err)
            self.assertIn("invalid_ticket_format", err)

        run_json_path = self.runs_dir / "worker-bad-ticket" / "run.json"
        self.assertFalse(run_json_path.exists())

    def test_spawn_no_ticket_records_empty_list(self):
        brief_file = self.workspace / "brief.md"
        brief_file.write_text("No ticket brief", encoding="utf-8")

        class DummyArgs:
            agent = "agy"
            id = "worker-no-ticket"
            brief = str(brief_file)
            cwd = str(self.workspace)
            parent = None
            title = "No Ticket"
            timeout = None
            json_schema = None
            runs_dir = str(self.runs_dir)
            guard = False
            events = None
            ticket = []
            group = "smoke"
            why = "no ticket spawn"

        with self.assertRaises(SystemExit) as cm:
            agy_task.cmd_spawn(DummyArgs())
        self.assertEqual(cm.exception.code, 0)

        run_json_path = self.runs_dir / "worker-no-ticket" / "run.json"
        run_data = json.loads(run_json_path.read_text(encoding="utf-8"))
        self.assertIn("ticket_links", run_data)
        self.assertEqual(run_data["ticket_links"], [])

    def test_resume_preserves_ticket_links(self):
        brief_file = self.workspace / "brief.md"
        brief_file.write_text("Turn 1 prompt", encoding="utf-8")

        class SpawnArgs:
            agent = "agy"
            id = "resumable-ticket-task"
            brief = str(brief_file)
            cwd = str(self.workspace)
            parent = None
            title = "Resumable Task"
            timeout = None
            json_schema = None
            runs_dir = str(self.runs_dir)
            guard = False
            events = None
            ticket = ["owner/repo#42"]
            why = "resumable ticket spawn"

        with self.assertRaises(SystemExit) as cm:
            agy_task.cmd_spawn(SpawnArgs())
        self.assertEqual(cm.exception.code, 0)

        run_json_path = self.runs_dir / "resumable-ticket-task" / "run.json"
        data_before = json.loads(run_json_path.read_text(encoding="utf-8"))
        self.assertEqual(
            data_before["ticket_links"],
            [{"repo": "owner/repo", "number": 42, "source": "explicit"}],
        )

        class ResumeArgs:
            id = "resumable-ticket-task"
            prompt = "Turn 2 continue"
            cwd = None
            timeout = None
            runs_dir = str(self.runs_dir)
            guard = False
            events = None
            why = "resumable ticket resume"

        with self.assertRaises(SystemExit) as cm:
            agy_task.cmd_resume(ResumeArgs())
        self.assertEqual(cm.exception.code, 0)

        data_after = json.loads(run_json_path.read_text(encoding="utf-8"))
        self.assertEqual(data_after["turn_count"], 2)
        self.assertEqual(
            data_after["ticket_links"],
            [{"repo": "owner/repo", "number": 42, "source": "explicit"}],
        )


if __name__ == "__main__":
    unittest.main()
