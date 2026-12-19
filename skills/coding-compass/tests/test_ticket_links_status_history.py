import io
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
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
class TestTicketLinksStatusHistory(unittest.TestCase):
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_ticket_links_sh_"))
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
conv_id = "conv-fake-ticket-sh-1"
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
        os.environ["AGY_BIN"] = str(self.fake_agy)
        os.environ.pop("AGY_TASK_RUN_ID", None)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.orig_env)
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_nested_run_no_inheritance_of_ticket_links(self):
        brief_file = self.workspace / "parent_brief.md"
        brief_file.write_text("Parent brief", encoding="utf-8")

        class ParentArgs:
            id = "parent-ticket-run"
            brief = str(brief_file)
            cwd = str(self.workspace)
            parent = None
            title = "Parent Run"
            timeout = None
            json_schema = None
            runs_dir = str(self.runs_dir)
            guard = False
            events = None
            ticket = ["parent/repo#10"]
            why = "parent ticket run"

        with self.assertRaises(SystemExit):
            agy_task.cmd_spawn(ParentArgs())

        child1_brief = self.workspace / "child1_brief.md"
        child1_brief.write_text("Child 1 brief", encoding="utf-8")

        class Child1Args:
            id = "child-ticket-run-1"
            brief = str(child1_brief)
            cwd = str(self.workspace)
            parent = "parent-ticket-run"
            title = "Child 1 Run"
            timeout = None
            json_schema = None
            runs_dir = str(self.runs_dir)
            guard = False
            events = None
            ticket = []
            group = "smoke"
            why = "child 1 ticket run"

        with self.assertRaises(SystemExit):
            agy_task.cmd_spawn(Child1Args())

        child1_data = json.loads((self.runs_dir / "child-ticket-run-1" / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(child1_data["ticket_links"], [])

        child2_brief = self.workspace / "child2_brief.md"
        child2_brief.write_text("Child 2 brief", encoding="utf-8")

        class Child2Args:
            id = "child-ticket-run-2"
            brief = str(child2_brief)
            cwd = str(self.workspace)
            parent = "parent-ticket-run"
            title = "Child 2 Run"
            timeout = None
            json_schema = None
            runs_dir = str(self.runs_dir)
            guard = False
            events = None
            ticket = ["child/custom#99"]
            why = "child 2 ticket run"

        with self.assertRaises(SystemExit):
            agy_task.cmd_spawn(Child2Args())

        child2_data = json.loads((self.runs_dir / "child-ticket-run-2" / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(
            child2_data["ticket_links"],
            [{"repo": "child/custom", "number": 99, "source": "explicit"}],
        )

    def test_status_shows_ticket_links(self):
        r_dir = self.runs_dir / "status-ticket-run"
        r_dir.mkdir(parents=True, exist_ok=True)
        (r_dir / "run.json").write_text(
            json.dumps({
                "run_id": "status-ticket-run",
                "title": "Status Ticket Run",
                "kind": "worker",
                "latest_status": "SUCCESS",
                "turn_count": 1,
                "conversation_id": "conv-st-1",
                "parent_session_id": None,
                "parent_run_id": None,
                "ticket_links": [
                    {"repo": "owner/repo", "number": 16, "source": "explicit"},
                    {"repo": "owner/repo", "number": 17, "source": "explicit"},
                ],
            }),
            encoding="utf-8",
        )
        (r_dir / "result.json").write_text(
            json.dumps({"exit_code": 0, "duration": 5.0, "status": "SUCCESS"}),
            encoding="utf-8",
        )

        class StatusArgs:
            id = "status-ticket-run"
            runs_dir = str(self.runs_dir)

        with patch("sys.stdout", new=io.StringIO()) as fake_out:
            agy_task.cmd_status(StatusArgs())
            out = fake_out.getvalue()
            self.assertIn("tickets: owner/repo#16, owner/repo#17", out)

        r_dir2 = self.runs_dir / "status-no-ticket-run"
        r_dir2.mkdir(parents=True, exist_ok=True)
        (r_dir2 / "run.json").write_text(
            json.dumps({
                "run_id": "status-no-ticket-run",
                "title": "Status No Ticket Run",
                "kind": "worker",
                "latest_status": "SUCCESS",
                "turn_count": 1,
                "conversation_id": "conv-st-2",
                "parent_session_id": None,
                "parent_run_id": None,
                "ticket_links": [],
            }),
            encoding="utf-8",
        )
        (r_dir2 / "result.json").write_text(
            json.dumps({"exit_code": 0, "duration": 3.0, "status": "SUCCESS"}),
            encoding="utf-8",
        )

        class StatusArgs2:
            id = "status-no-ticket-run"
            runs_dir = str(self.runs_dir)

        with patch("sys.stdout", new=io.StringIO()) as fake_out:
            agy_task.cmd_status(StatusArgs2())
            out = fake_out.getvalue()
            self.assertIn("tickets: none", out)

    def test_history_shows_ticket_links(self):
        p_dir = self.runs_dir / "p-run"
        p_dir.mkdir(parents=True, exist_ok=True)
        p_turn = p_dir / "turns" / "001"
        p_turn.mkdir(parents=True, exist_ok=True)
        (p_turn / "brief.md").write_text("Parent brief 1", encoding="utf-8")
        (p_turn / "result.json").write_text(json.dumps({"status": "SUCCESS", "response": "Parent reply"}), encoding="utf-8")
        (p_dir / "result.json").write_text(json.dumps({"status": "SUCCESS", "response": "Parent reply"}), encoding="utf-8")
        (p_dir / "run.json").write_text(
            json.dumps({
                "run_id": "p-run",
                "title": "Parent",
                "kind": "worker",
                "latest_status": "SUCCESS",
                "turn_count": 1,
                "parent_run_id": None,
                "parent_session_id": None,
                "ticket_links": [{"repo": "parent/repo", "number": 100, "source": "explicit"}],
            }),
            encoding="utf-8",
        )

        t_dir = self.runs_dir / "t-run"
        t_dir.mkdir(parents=True, exist_ok=True)
        t_turn = t_dir / "turns" / "001"
        t_turn.mkdir(parents=True, exist_ok=True)
        (t_turn / "brief.md").write_text("Target brief 1", encoding="utf-8")
        (t_turn / "result.json").write_text(json.dumps({"status": "SUCCESS", "response": "Target reply"}), encoding="utf-8")
        (t_dir / "result.json").write_text(json.dumps({"status": "SUCCESS", "response": "Target reply"}), encoding="utf-8")
        (t_dir / "run.json").write_text(
            json.dumps({
                "run_id": "t-run",
                "title": "Target",
                "kind": "nested",
                "latest_status": "SUCCESS",
                "turn_count": 1,
                "parent_run_id": "p-run",
                "parent_session_id": None,
                "ticket_links": [{"repo": "target/repo", "number": 200, "source": "explicit"}],
            }),
            encoding="utf-8",
        )

        scoped = agy_task.get_scoped_history("t-run", runs_dir=self.runs_dir)
        self.assertEqual(scoped["ticket_links"], [{"repo": "target/repo", "number": 200, "source": "explicit"}])
        self.assertEqual(scoped["parent"]["ticket_links"], [{"repo": "parent/repo", "number": 100, "source": "explicit"}])

        text_out = agy_task.format_scoped_history_text(scoped)
        self.assertIn("target/repo#200", text_out)
        self.assertIn("parent/repo#100", text_out)


if __name__ == "__main__":
    unittest.main()
