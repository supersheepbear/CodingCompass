"""Review-specific run title cases moved out of test_run_titles."""

import importlib
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

TESTS_DIR = Path(__file__).resolve().parent
SCRIPTS_DIR = TESTS_DIR.parent / "scripts"
sys.path[:0] = [str(TESTS_DIR), str(SCRIPTS_DIR)]

SpawnTitleBase = importlib.import_module("test_run_titles").SpawnTitleBase
slow = importlib.import_module("helpers").slow
format_run_title = importlib.import_module("agy_task.tickets").format_run_title


class TestSpawnReviewTitles(SpawnTitleBase):
    @slow
    def test_review_sequence_titles(self):
        self.assertEqual(format_run_title("review", "", 10, (1, 3)), "审查 #10 (1/3)")
        cases = [("1/2", "审查 #10 (1/2)"), ("2/2", "审查 #10 (2/2)"), (None, "审查 #10")]
        for review, expected in cases:
            with self.subTest(review=review):
                run_id = "review-" + (review or "plain").replace("/", "-")
                extra = ["--review", review] if review else ["--task-role", "pre_reviewer"]
                data = self.spawn_ok(run_id, "--group", "review", "--ticket", "owner/repo#10", *extra)
                self.assertEqual((data.get("title"), data.get("group"), self.tickets(run_id)), (expected, "review", [("owner/repo", 10)]))

    def test_review_refusals(self):
        missing = self.assert_blocked("review-no-ticket", "--group", "review")
        self.assertIn("--ticket", missing.stderr)
        rejected = self.assert_blocked("review-newticket", "--group", "review", "--new-ticket", "x")
        self.assertEqual(("--new-ticket" in rejected.stderr, self.gh_record.exists()), (True, False))
        no_params = self.assert_blocked("review-no-params", "--group", "review", "--ticket", "owner/repo#10")
        self.assertIn("--task-role pre_reviewer", no_params.stderr)
        for value in ("3/2", "4/3", "1/0", "x"):
            with self.subTest(review=value):
                self.assert_blocked("review-bad", "--group", "review", "--ticket", "owner/repo#10", "--review", value)

    def test_missing_params_with_ticket_exits_before_spec_lookup(self):
        with patch("agy_task.ticket_rule.lookup_spec") as lookup, \
                patch("agy_task.ticket_rule.fetch_issue_title") as fetch:
            res = self.assert_blocked(
                "review-no-params-gh", "--group", "review", "--ticket", "owner/repo#10"
            )
        self.assertEqual((lookup.call_count, fetch.call_count), (0, 0))
        self.assertIn("--task-role pre_reviewer", res.stderr)

    def test_replaces_seat_records_on_review_and_rejects_invalid_usage(self):
        self.assert_blocked("swap-non-review", "--group", "smoke", "--replaces-seat", "agy/gemini-4-neon-high")
        self.assert_blocked("swap-bad-seat", "--group", "review", "--ticket", "owner/repo#10", "--replaces-seat", "not-a-target")
        data = self.spawn_ok(
            "review-swap", "--group", "review", "--task-role", "pre_reviewer",
            "--ticket", "owner/repo#10", "--replaces-seat", "agy/gemini-4-neon-high",
        )
        self.assertEqual(data.get("replaces_seat"), "agy/gemini-4-neon-high")


if __name__ == "__main__":
    unittest.main()
