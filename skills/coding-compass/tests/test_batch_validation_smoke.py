"""Two fake tickets through real git integration and frozen-SHA evidence."""

from helpers import slow

import json
from pathlib import Path
import unittest

from batch_validation_test_helpers import GitFakeOps, RepoCase, _git

from agy_task.batch import BatchOptions, run_batch


class TestSmokeRepo(RepoCase):
    @slow
    def test_two_fake_tickets_real_git_commands_and_evidence(self):
        _git(self.repo, "checkout", "-b", "compass/v6-b5")
        manifest = self.root / "manifest.json"
        for ticket_id, deps in (("A", []), ("B", ["A"])):
            (self.root / f"{ticket_id}.md").write_text(
                "\n".join(
                    [
                        f"# {ticket_id}",
                        "deps: " + ", ".join(deps),
                        f"files: {ticket_id}.txt",
                        "## Goal",
                        f"Do {ticket_id}",
                        "## Why",
                        "smoke",
                        "## Current state",
                        "Baseline: abcdef0",
                        "## Completion criteria",
                        "- Done",
                        "## Validation",
                        "breadth: smallest",
                        "",
                    ]
                ),
                encoding="utf-8",
            )
        manifest.write_text(
            json.dumps(
                [
                    {"id": "A", "title": "Ticket A", "brief": "A.md", "deps": [], "reviewers": 1},
                    {"id": "B", "title": "Ticket B", "brief": "B.md", "deps": ["A"], "reviewers": 1},
                ]
            ),
            encoding="utf-8",
        )
        options = BatchOptions(
            manifest=manifest,
            worktree=self.repo,
            into="compass/v6-b5",
            spec="fake/repo#1",
            state_file=self.root / "state.json",
            worktree_root=self.root / "worktrees",
            runs_dir=self.root / "runs",
            max_parallel=2,
        )
        ops = GitFakeOps(self.repo, self.root)
        code, summary = run_batch(options, ops)
        self.assertEqual(code, 0, summary)
        state = json.loads((self.root / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["result"], "SUCCESS")
        self.assertTrue((self.repo / "A.txt").is_file())
        self.assertTrue((self.repo / "B.txt").is_file())
        records = sorted((self.root / "records").glob("*.json"))
        self.assertTrue(any("release" in path.name for path in records))
        self.assertTrue(any("ticket-A" in path.name for path in records))
        self.assertTrue(any("ticket-B" in path.name for path in records))
        self.assertIn("Result: SUCCESS", summary)


if __name__ == "__main__":
    unittest.main()
