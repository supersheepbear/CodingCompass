"""Malformed ticket links cannot interrupt a status query."""

from argparse import Namespace
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from agy_task.status import cmd_status


class TestStatusMalformedTickets(unittest.TestCase):
    def test_bad_ticket_keys_are_skipped_while_valid_ticket_remains_visible(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            run = root / "review"
            run.mkdir()
            links = [
                {"repo": "o/r", "number": []},
                {"repo": {}, "number": 1},
                {"repo": "o/r", "number": {"bad": 1}},
                None,
                {"repo": "o/r", "number": 93},
            ]
            (run / "run.json").write_text(json.dumps({
                "group": "review", "latest_status": "SUCCESS", "ticket_links": links,
            }), encoding="utf-8")
            (run / "result.json").write_text(json.dumps({
                "status": "SUCCESS", "duration": 1, "response": "VERDICT: FAIL",
                "started_at": "2026-10-25T10:00:00+00:00",
                "ended_at": "2026-10-25T10:01:00+00:00",
            }), encoding="utf-8")
            for group in (None, "review"):
                with self.subTest(group=group), redirect_stdout(io.StringIO()) as out, \
                        patch("agy_task.status.check_and_mark_interrupted", return_value=False):
                    cmd_status(Namespace(runs_dir=str(root), id=["review"],
                                         group=group, verbose=True))
                text = out.getvalue()
                self.assertIn("修复时钟:", text)
                self.assertIn("SUCCESS", text)
                self.assertIn("o/r#93", text)
                self.assertNotIn("o/r#[]", text)


if __name__ == "__main__":
    unittest.main()
