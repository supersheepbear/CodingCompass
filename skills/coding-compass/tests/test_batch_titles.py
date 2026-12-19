"""Batch dispatch keeps worker and review titles tied to the same ticket."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

TESTS_DIR = Path(__file__).resolve().parent
sys.path[:0] = [str(TESTS_DIR), str(TESTS_DIR.parent / "scripts")]
from agy_task.batch import LocalOperations, Ticket
from batch_test_helpers import _options


class TestBatchTitleEntry(unittest.TestCase):
    def test_worker_and_review_argv(self):
        with tempfile.TemporaryDirectory(prefix="test_titles_batch_") as tmp:
            root = Path(tmp)
            (root / "A.md").write_text("## Goal\nx\n", encoding="utf-8")
            ticket = Ticket("A", "Ticket A", root / "A.md", (), 2, ())
            ops = LocalOperations(_options(root, root / "manifest.json"), [ticket], "bid",
                                  root / "state.json", root / "worktrees", root / "runs")
            ops.worker_agent = ops.review_agent = "codex"; ops.worker_model = ops.review_model = "gpt-6.1-sol"
            ok = subprocess.CompletedProcess([], 0, "", "")
            with patch.object(ops, "_run", return_value=ok) as run:
                ops.spawn_worker(ticket, root / "worktrees" / "A", "task/batch-bid-A", "abc123")
                worker_argv = run.call_args.args[0]
            self.assertNotIn("--title", worker_argv)
            self.assertEqual([worker_argv[worker_argv.index(flag) + 1] for flag in ("--group", "--ticket")],
                             ["batch", ops.options.spec])
            self.assertNotIn("--new-ticket", worker_argv)
            worker_run = root / "runs" / "worker-A"; worker_run.mkdir(parents=True, exist_ok=True)
            (worker_run / "run.json").write_text(
                json.dumps({"ticket_links": [{"repo": "fake/repo", "number": 10}]}), encoding="utf-8")
            ops._progress = {"A": {"worker_run": "worker-A"}}
            single = Ticket("B", "Ticket B", root / "A.md", (), 1, ()); ops._progress["B"] = {"worker_run": "worker-A"}
            for reviewed, index, expected in ((ticket, 1, "1/2"), (ticket, 2, "2/2"), (single, 1, "1/1")):
                with patch.object(ops, "_run", return_value=ok) as run:
                    ops.spawn_review(reviewed, index, 1, "base", "tip", "int"); argv = run.call_args.args[0]
                    self.assertNotIn("--title", argv)
                self.assertEqual([argv[argv.index(flag) + 1] for flag in ("--ticket", "--group", "--review")],
                                 ["fake/repo#10", "review", expected])


if __name__ == "__main__":
    unittest.main()
