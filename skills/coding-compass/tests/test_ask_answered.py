"""ask/answered park a ticket and restore the saved stage."""

import json
import os
from pathlib import Path
import shutil
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
import sys

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from agy_task.commands.ask_cmd import run as ask_run
from agy_task.commands.answered_cmd import run as answered_run
from agy_task import board_bridge

TICKET = {"repo": "owner/repo", "number": 9}
FAKE_GH = """import json, sys
from pathlib import Path
with Path(%(log)r).open("a", encoding="utf-8") as stream:
    stream.write(json.dumps(sys.argv[1:]) + "\\n")
args = sys.argv[1:]
if args[:2] == ["issue", "edit"]:
    print(json.dumps({"ok": True}))
elif args[:2] == ["issue", "view"]:
    print(json.dumps({"state": "OPEN", "closedAt": None}))
"""


class AskAnsweredTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="test_ask_answered_"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.home = self.tmp / "home"
        self.root = self.tmp / "board"
        self.cwd = self.tmp / "project"
        self.cwd.mkdir(parents=True)
        (self.cwd / ".coding-compass.toml").write_text(
            "issue_workflow_enabled = true\n", encoding="utf-8"
        )
        config = self.home / ".config" / "compass" / "local.json"
        config.parent.mkdir(parents=True)
        config.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "board": {
                        "directory": str(self.root),
                        "ticket_repositories": {"#": "owner/repo"},
                    },
                }
            ),
            encoding="utf-8",
        )
        self.log = self.tmp / "gh.log"
        self.log.write_text("", encoding="utf-8")
        self.gh = self.tmp / "gh.py"
        self.gh.write_text(FAKE_GH % {"log": str(self.log)}, encoding="utf-8")
        self.patch = patch.dict(
            os.environ,
            {
                "HOME": str(self.home),
                "USERPROFILE": str(self.home),
                "XDG_CONFIG_HOME": str(self.home / ".config"),
                "AGY_TASK_GH_BIN": str(self.gh),
                "AGY_TASK_RUNS_DIR": str(self.tmp / "runs"),
                "CODING_COMPASS_TEST": "1",
            },
        )
        self.patch.start()
        self.addCleanup(self.patch.stop)
        board_bridge.update_row(
            [TICKET],
            {"status": "进行中", "stage": "写代码第2轮", "next_step": "原先的下一步"},
            cwd=self.cwd,
        )

    def row(self):
        return json.loads(
            (self.root / "data" / "rows" / "t9.json").read_text(encoding="utf-8")
        )

    def calls(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def test_disabled_workflow_makes_ask_and_answered_noops(self):
        (self.cwd / ".coding-compass.toml").write_text(
            "issue_workflow_enabled = false\n", encoding="utf-8"
        )
        before = self.row()
        calls_before = len(self.calls())
        with patch("notify.send_phone_notification", return_value=True) as phone:
            ask_run(SimpleNamespace(
                ticket="owner/repo#9", question="问题", recommend="建议", cwd=str(self.cwd)
            ))
            answered_run(SimpleNamespace(
                ticket="owner/repo#9", stage=None, cwd=str(self.cwd)
            ))
        self.assertEqual(self.row(), before)
        self.assertEqual(len(self.calls()), calls_before)
        self.assertFalse(phone.called)

    def test_ask_then_answered_restores_stage_and_labels(self):
        with patch("notify.send_phone_notification", return_value=True) as phone:
            ask_run(
                SimpleNamespace(
                    ticket="owner/repo#9",
                    question="这里要不要保留旧字段？",
                    recommend="建议先保留一版",
                    cwd=str(self.cwd),
                )
            )
        row = self.row()
        self.assertEqual(row["status"], "等你拍板")
        self.assertEqual(row["blocker"], "这里要不要保留旧字段？")
        self.assertEqual(row["next_step"], "建议先保留一版")
        self.assertEqual(row["ask_prev_stage"], "写代码第2轮")
        self.assertEqual(row["ask_prev_next_step"], "原先的下一步")
        self.assertTrue(phone.called)
        labels = [c for c in self.calls() if c[:2] == ["issue", "edit"]]
        self.assertTrue(any("--add-label" in call and "等你拍板" in call for call in labels))
        self.assertTrue(any("--remove-label" in call and "进行中" in call for call in labels))

        answered_run(
            SimpleNamespace(
                ticket="owner/repo#9",
                stage=None,
                cwd=str(self.cwd),
            )
        )
        row = self.row()
        self.assertEqual(row["status"], "进行中")
        self.assertEqual(row["stage"], "写代码第2轮")
        self.assertEqual(row["blocker"], "")
        self.assertEqual(row["next_step"], "原先的下一步")
        self.assertEqual(row["ask_prev_stage"], "")
        labels = [c for c in self.calls() if c[:2] == ["issue", "edit"]]
        self.assertTrue(any("--remove-label" in call and "等你拍板" in call for call in labels))
        self.assertTrue(any("--add-label" in call and "进行中" in call for call in labels))


if __name__ == "__main__":
    unittest.main()
