import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

try:
    from .helpers import create_fake_agy, slow
except ImportError:
    from helpers import create_fake_agy, slow

from agy_task.runner import run_headless_agy
from agy_task.stream import extract_human_summary


class TestSummaryExtraction(unittest.TestCase):
    def test_extract_human_summary_complete(self):
        text = """Here is the work done:
Fixed the database connection pool leak.

## Summary for humans
Asked: Fix the connection pool leak when requests timeout.
Why: Prevent memory exhaustion under load.
Did: Added context manager around pool checkout to always release.
Result: 10 concurrent requests no longer leak connections.
Left: Nothing left.
"""
        summary = extract_human_summary(text)
        self.assertIsNotNone(summary)
        self.assertEqual(summary["asked"], "Fix the connection pool leak when requests timeout.")
        self.assertEqual(summary["why"], "Prevent memory exhaustion under load.")
        self.assertEqual(summary["did"], "Added context manager around pool checkout to always release.")
        self.assertEqual(summary["result"], "10 concurrent requests no longer leak connections.")
        self.assertEqual(summary["left"], "Nothing left.")
        self.assertIn("Asked:", summary["text"])
        self.assertIn("Why:", summary["text"])
        self.assertIn("Left:", summary["text"])

    def test_extract_human_summary_uses_last_block(self):
        text = """Early draft:
## Summary for humans
Asked: Old asked.
Did: Old did.
Result: Old result.
Left: Old left.

Final:
## Summary for humans
Asked: New asked.
Why: New why.
Did: New did.
Result: New result.
Left: New left.
"""
        summary = extract_human_summary(text)
        self.assertIsNotNone(summary)
        self.assertEqual(summary["asked"], "New asked.")
        self.assertEqual(summary["why"], "New why.")
        self.assertEqual(summary["did"], "New did.")

    def test_extract_human_summary_absent(self):
        text = "Just a regular output without the special summary heading."
        summary = extract_human_summary(text)
        self.assertIsNone(summary)

    def test_extract_human_summary_malformed_missing_fields(self):
        text = """## Summary for humans
Asked: Investigate why tests failed.
Did: Found missing environment variable.
"""
        summary = extract_human_summary(text)
        self.assertIsNotNone(summary)
        self.assertIn("text", summary)
        self.assertEqual(summary.get("asked"), "Investigate why tests failed.")
        self.assertEqual(summary.get("did"), "Found missing environment variable.")
        self.assertNotIn("why", summary)
        self.assertNotIn("result", summary)
        self.assertNotIn("left", summary)

    def test_extract_human_summary_at_top_before_receipt(self):
        text = """Executing: task | In scope: docs | Out of scope: code | Validation: smallest | Authority: worker

## Summary for humans
Asked: Fix login.
Why: Avoid repeated failures.
Did: Updated the message.
Result: Login works.
Left: Nothing.

## Receipt
- Conclusion: completed
"""
        summary = extract_human_summary(text)
        self.assertIsNotNone(summary)
        self.assertEqual(summary["asked"], "Fix login.")
        self.assertEqual(summary["result"], "Login works.")

    def test_extract_human_summary_stops_before_body_after_blank(self):
        for body in (
            "### Findings\n普通正文带 API 和 src/app.py\n更多说明",
            "普通段落带 API 和 src/app.py\n更多说明",
        ):
            with self.subTest(body=body[:12]):
                text = (
                    "Executing: task | In scope: docs | Out of scope: code | "
                    "Validation: smallest | Authority: worker\n\n"
                    "## Summary for humans\n"
                    "Asked: Fix login.\nWhy: Avoid failures.\nDid: Updated message.\n"
                    "Result: Login works.\nLeft: Nothing.\n\n"
                    f"{body}\n\n## Receipt\n- Conclusion: completed\n"
                )
                summary = extract_human_summary(text)
                self.assertIsNotNone(summary)
                self.assertEqual(summary["left"], "Nothing.")
                self.assertNotIn("Findings", summary["text"])
                self.assertNotIn("API", summary["text"])

    @slow
    def test_wrapper_fake_agy_summary_extraction(self):
        tmp_dir = Path(tempfile.mkdtemp(prefix="test_summary_wrapper_"))
        try:
            fake_bin = tmp_dir / "bin" / "fake_agy.py"
            runs_dir = tmp_dir / "runs"
            events_path = tmp_dir / "events.jsonl"
            cwd = tmp_dir / "worktree"
            cwd.mkdir(parents=True, exist_ok=True)

            create_fake_agy(fake_bin)
            os.environ["AGY_BIN"] = str(fake_bin)

            # 1. Run with complete summary
            summary_reply = """Task finished successfully.
## Summary for humans
Asked: Add healthcheck endpoint.
Did: Created /healthz route returning 200 OK.
Result: Endpoint tested and responds.
Left: None.
"""
            os.environ["FAKE_AGY_RESPONSE"] = summary_reply
            ret = run_headless_agy(
                task_id="run-summary-ok",
                prompt="Add healthcheck",
                cwd=cwd,
                runs_dir=runs_dir,
                events_path=events_path,
                guard=False,
                no_account_check=True,
                model="gemini-4-hydrogen-high",
            )
            self.assertEqual(ret, 0)
            res_file = runs_dir / "run-summary-ok" / "turns" / "001" / "result.json"
            top_res_file = runs_dir / "run-summary-ok" / "result.json"
            res_data = json.loads(res_file.read_text(encoding="utf-8"))
            top_data = json.loads(top_res_file.read_text(encoding="utf-8"))

            self.assertIn("summary", res_data)
            self.assertIsNotNone(res_data["summary"])
            self.assertEqual(res_data["summary"]["asked"], "Add healthcheck endpoint.")
            self.assertEqual(res_data["summary"]["did"], "Created /healthz route returning 200 OK.")
            self.assertEqual(res_data["summary"]["result"], "Endpoint tested and responds.")
            self.assertEqual(res_data["summary"]["left"], "None.")
            self.assertEqual(top_data["summary"], res_data["summary"])
            self.assertIn("summary_issues", res_data)

            # 2. Run without summary
            os.environ["FAKE_AGY_RESPONSE"] = "Done without summary."
            ret = run_headless_agy(
                task_id="run-summary-none",
                prompt="No summary task",
                cwd=cwd,
                runs_dir=runs_dir,
                events_path=events_path,
                guard=False,
                no_account_check=True,
                model="gemini-4-hydrogen-high",
            )
            self.assertEqual(ret, 0)
            res_none = json.loads((runs_dir / "run-summary-none" / "result.json").read_text(encoding="utf-8"))
            self.assertIn("summary", res_none)
            self.assertIsNone(res_none["summary"])
            self.assertEqual(res_none.get("summary_issues"), ["missing_section"])

            # 3. Run with malformed summary (missing fields)
            os.environ["FAKE_AGY_RESPONSE"] = """## Summary for humans
Asked: Fix broken link
Did: Changed URL
"""
            ret = run_headless_agy(
                task_id="run-summary-malformed",
                prompt="Malformed summary task",
                cwd=cwd,
                runs_dir=runs_dir,
                events_path=events_path,
                guard=False,
                no_account_check=True,
                model="gemini-4-hydrogen-high",
            )
            self.assertEqual(ret, 0)
            res_mal = json.loads((runs_dir / "run-summary-malformed" / "result.json").read_text(encoding="utf-8"))
            self.assertIn("summary", res_mal)
            self.assertIsNotNone(res_mal["summary"])
            self.assertIn("text", res_mal["summary"])
            self.assertEqual(res_mal["summary"].get("asked"), "Fix broken link")
            self.assertEqual(res_mal["summary"].get("did"), "Changed URL")
            self.assertNotIn("result", res_mal["summary"])
            self.assertTrue(any("result" in i for i in res_mal.get("summary_issues", [])))
        finally:
            os.environ.pop("AGY_BIN", None)
            os.environ.pop("FAKE_AGY_RESPONSE", None)
            shutil.rmtree(tmp_dir, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
