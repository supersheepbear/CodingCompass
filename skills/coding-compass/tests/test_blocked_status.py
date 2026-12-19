"""Unit tests for BLOCKED status, exit code 6, wait printing, and attention item."""

import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

os.environ["CODING_COMPASS_TEST"] = "1"

from agy_task.stream import StreamProcessor
from agy_task.output import format_run_finished_output


class TestBlockedStatusAndAttention(unittest.TestCase):
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_blocked_"))
        self.runs_dir = self.temp_dir / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)

    def test_completed_receipt_cannot_override_process_failure(self):
        for code in (1, 5, 10, 130):
            with self.subTest(code=code):
                p = StreamProcessor("failed", self.temp_dir)
                p.result_data = {"status": "SUCCESS", "response": "## Receipt\nConclusion: completed\n"}
                res = p.finalize(code)
                self.assertEqual(res["status"], "ERROR")
                self.assertEqual(res["exit_code"], code)

    def test_full_suite_count_and_body_keywords_do_not_block_success(self):
        p = StreamProcessor("success", self.temp_dir)
        p.full_suite_runs_observed = 2
        p.result_data = {"status": "SUCCESS", "response": (
            "observed 2 full-suite runs; tested blocked, partial, timeout and approval cases.\n"
            "## Receipt\nConclusion: completed\nFull-suite runs: 2\n")}
        res = p.finalize(0)
        self.assertEqual(res["status"], "SUCCESS")
        self.assertEqual(res["exit_code"], 0)
        self.assertEqual(res["full_suite_runs_observed"], 2)

    def test_timeout_and_approval_survive_completed_or_blocked_receipts(self):
        for conclusion in ("completed", "blocked", "partial"):
            for status, timed_out, expected in (("SUCCESS", True, "TIMEOUT"),
                                               ("NEEDS_APPROVAL", False, "NEEDS_APPROVAL")):
                with self.subTest(conclusion=conclusion, status=status):
                    p = StreamProcessor("pending", self.temp_dir)
                    p.result_data = {"status": status, "response": f"## Receipt\nConclusion: {conclusion}\n"}
                    self.assertEqual(p.finalize(0, timed_out=timed_out)["status"], expected)

    def test_pending_approval_file_is_not_cleared_by_completed_receipt(self):
        req = self.temp_dir / "approval_request.json"
        for contents in ('{"reason": "approval required"}', 'invalid json'):
            with self.subTest(contents=contents):
                req.write_text(contents, encoding="utf-8")
                p = StreamProcessor("pending", self.temp_dir)
                p.result_data = {"status": "SUCCESS", "response": "## Receipt\nConclusion: completed\n"}
                res = p.finalize(0)
                self.assertEqual(res["status"], "BLOCKED")
                self.assertEqual(res["exit_code"], 6)
                self.assertTrue(req.exists())

    def test_receipt_is_taken_from_final_assistant_message(self):
        p = StreamProcessor("transcript", self.temp_dir)
        p.conversation_id = "fake-transcript"
        p.result_data = {"status": "SUCCESS", "response": "blocked example in body"}
        with mock.patch("agy_task.stream.read_last_assistant_message", return_value=
                        "## Receipt\nConclusion: completed\nobserved 2 full-suite runs"):
            self.assertEqual(p.finalize(0)["status"], "SUCCESS")

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_conclusion_blocked_or_partial_yields_blocked_status(self):
        """Receipt with Conclusion: blocked or partial sets status BLOCKED and exit_code 6."""
        run_blocked = self.temp_dir / "run-blocked"
        run_blocked.mkdir(parents=True, exist_ok=True)
        p1 = StreamProcessor(task_id="run-blocked", run_dir=run_blocked)
        p1.feed_line(json.dumps({
            "event": "result",
            "result": {
                "status": "SUCCESS",
                "response": "## Receipt\n- Conclusion: blocked (waiting on upstream)\n- External effects: none\n",
            }
        }))
        res1 = p1.finalize(exit_code=0)
        self.assertEqual(res1["status"], "BLOCKED")
        self.assertEqual(res1["exit_code"], 6)

        run_partial = self.temp_dir / "run-partial"
        run_partial.mkdir(parents=True, exist_ok=True)
        p2 = StreamProcessor(task_id="run-partial", run_dir=run_partial)
        p2.feed_line(json.dumps({
            "event": "result",
            "result": {
                "status": "SUCCESS",
                "response": "## Receipt\n- Conclusion: partial\n- External effects: none\n",
            }
        }))
        res2 = p2.finalize(exit_code=0)
        self.assertEqual(res2["status"], "BLOCKED")
        self.assertEqual(res2["exit_code"], 6)

    def test_conclusion_completed_yields_success_status(self):
        """Receipt with Conclusion: completed retains status SUCCESS."""
        run_ok = self.temp_dir / "run-ok"
        run_ok.mkdir(parents=True, exist_ok=True)
        p = StreamProcessor(task_id="run-ok", run_dir=run_ok)
        p.feed_line(json.dumps({
            "event": "result",
            "result": {
                "status": "SUCCESS",
                "response": "## Receipt\n- Conclusion: completed\n- External effects: none\n",
            }
        }))
        res = p.finalize(exit_code=0)
        self.assertEqual(res["status"], "SUCCESS")
        self.assertEqual(res["exit_code"], 0)

    def test_review_verdict_pass_format_variants_are_success_with_warning(self):
        """Summary-only, backticked Conclusion, and #625 summary lines pass with a reminder."""
        responses = (
            "## Receipt\n- 结论：PASS — ok\n- Conclusion: completed\n\nVERDICT: PASS\n",
            "## Receipt\n- 结论摘要: 测试改动\n- Criteria:\n  - checked — x\n\nVERDICT: PASS\n",
            "## Receipt\n- `Conclusion`: completed — ok\n- `Criteria`:\n  - checked — x\n\nVERDICT: PASS\n",
        )
        for index, response in enumerate(responses):
            with self.subTest(index=index):
                run_dir = self.temp_dir / f"run-format-{index}"
                run_dir.mkdir(parents=True, exist_ok=True)
                p = StreamProcessor(task_id=f"run-format-{index}", run_dir=run_dir)
                p.review_run = True
                p.require_receipt = True
                p.feed_line(json.dumps({"event": "result", "result": {
                    "status": "SUCCESS", "response": response,
                }}))
                res = p.finalize(exit_code=0)
                self.assertEqual((res["status"], res["exit_code"]), ("SUCCESS", 0))
                self.assertIn("格式不全", res["receipt"]["format_warning"])
                self.assertIn("格式提醒", res["receipt"]["text"])

    def test_review_pass_boundaries_stay_blocked(self):
        """Explicit blocked, FAIL/BLOCK verdicts, and non-review runs keep the old result."""
        cases = (
            ("blocked", True, "- Conclusion: blocked\n", "VERDICT: PASS", "BLOCKED"),
            ("blocked-backtick", True, "- `Conclusion`: blocked\n", "VERDICT: PASS", "PARTIAL"),
            ("fail", True, "- 结论摘要: x\n", "VERDICT: FAIL", "PARTIAL"),
            ("block-verdict", True, "- 结论摘要: x\n", "VERDICT: BLOCK", "PARTIAL"),
            ("non-review", False, "- 结论摘要: x\n", "VERDICT: PASS", "PARTIAL"),
        )
        for name, review, receipt, verdict, expected in cases:
            with self.subTest(name=name):
                run_dir = self.temp_dir / f"run-{name}"
                run_dir.mkdir(parents=True, exist_ok=True)
                p = StreamProcessor(task_id=f"run-{name}", run_dir=run_dir)
                p.review_run = review
                p.require_receipt = True
                p.feed_line(json.dumps({"event": "result", "result": {
                    "status": "SUCCESS",
                    "response": f"## Receipt\n{receipt}\n{verdict}\n",
                }}))
                res = p.finalize(exit_code=0)
                self.assertEqual((res["status"], res["exit_code"]), (expected, 6 if expected != "SUCCESS" else 0))

    def test_empty_or_missing_receipt_is_partial_on_first_turn_when_required(self):
        """A required receipt that is empty or lacks a Receipt/Conclusion is PARTIAL even on turn 1."""
        for response in ("", "done", "## Receipt\n- External effects: none\n"):
            with self.subTest(response=response):
                run_dir = self.temp_dir / "run-partial-receipt"
                run_dir.mkdir(parents=True, exist_ok=True)
                p = StreamProcessor(task_id="run-partial-receipt", run_dir=run_dir)
                p.require_receipt = True
                p.feed_line(json.dumps({
                    "event": "result",
                    "result": {"status": "SUCCESS", "response": response},
                }))
                res = p.finalize(exit_code=0)
                self.assertEqual(res["status"], "PARTIAL")
                self.assertEqual(res["exit_code"], 6)
                self.assertIn("Receipt Conclusion", res["error"])

        run_dir = self.temp_dir / "run-partial-completed"
        run_dir.mkdir(parents=True, exist_ok=True)
        p = StreamProcessor(task_id="run-partial-completed", run_dir=run_dir)
        p.require_receipt = True
        p.feed_line(json.dumps({
            "event": "result",
            "result": {
                "status": "SUCCESS",
                "response": "## Receipt\n- Conclusion: completed\n- External effects: none\n",
            },
        }))
        res = p.finalize(exit_code=0)
        self.assertEqual(res["status"], "SUCCESS")
        self.assertEqual(res["exit_code"], 0)

    def test_stale_error_with_missing_conclusion_stays_partial_after_normalize(self):
        """An ERROR result event with exit 0 and no Conclusion must not normalize to SUCCESS."""
        from agy_task.accounts import normalize_turn_success

        run_dir = self.temp_dir / "run-stale-partial"
        run_dir.mkdir(parents=True, exist_ok=True)
        p = StreamProcessor(task_id="run-stale-partial", run_dir=run_dir)
        p.require_receipt = True
        p.feed_line(json.dumps({
            "event": "result",
            "result": {
                "status": "ERROR",
                "response": "## Receipt\n- External effects: none\n",
            },
        }))
        res = p.finalize(exit_code=0)
        normalize_turn_success(0, "", res, run_dir)
        self.assertEqual(res["status"], "PARTIAL")
        self.assertEqual(res["exit_code"], 6)

    def test_receipt_required_is_saved_at_spawn_and_reused_across_turns(self):
        from argparse import Namespace

        from agy_task.briefs import get_reply_contract
        from agy_task.runner import _run_requires_receipt
        from agy_task.spawn_metadata import build_spawn_metadata

        kwargs = dict(
            run_group=None, run_title="receipt run", spec_data=None,
            agent_name="agy", model_name="model-a", profile=None,
        )
        required = build_spawn_metadata(
            Namespace(), f"## Goal\nWork\n\n{get_reply_contract()}", {}, **kwargs
        )
        optional = build_spawn_metadata(Namespace(), "## Goal\nWork\n", {}, **kwargs)
        self.assertTrue(required["receipt_required"])
        self.assertFalse(optional["receipt_required"])
        self.assertTrue(_run_requires_receipt({"receipt_required": True}))
        self.assertFalse(_run_requires_receipt({"receipt_required": False}))

    def test_legacy_header_run_backfills_requirement_from_first_brief(self):
        """An old --brief-header run with no receipt_required still needs a receipt."""
        from agy_task.runner import _run_requires_receipt

        run_dir = self.temp_dir / "legacy-header-run"
        (run_dir / "turns/001").mkdir(parents=True)
        (run_dir / "turns/001/brief.md").write_text(
            "HEADER: standard\n\nReply contract:\n1. First reply line ...\n",
            encoding="utf-8",
        )
        run_json = run_dir / "run.json"
        run_json.write_text(
            json.dumps({"brief_tail_options": {"reply_contract": False}}),
            encoding="utf-8",
        )
        run_data = json.loads(run_json.read_text(encoding="utf-8"))
        self.assertTrue(
            _run_requires_receipt(run_data, run_dir, run_json, "short continuation")
        )
        saved = json.loads(run_json.read_text(encoding="utf-8"))
        self.assertIs(saved["receipt_required"], True)

        p = StreamProcessor(task_id="legacy-header-run", run_dir=run_dir)
        p.require_receipt = True
        p.feed_line(json.dumps({
            "event": "result",
            "result": {"status": "SUCCESS", "response": ""},
        }))
        self.assertEqual(p.finalize(exit_code=0)["status"], "PARTIAL")

        self.assertTrue(_run_requires_receipt({}, None, None, "Reply contract:\n..."))
        self.assertFalse(_run_requires_receipt({}, None, None, "short continuation"))

    def test_format_run_finished_output_prints_exit_6_for_blocked(self):
        """wait output format prints (exit 6) when status is BLOCKED."""
        res_file = self.temp_dir / "result.json"
        res_file.write_text(json.dumps({"status": "BLOCKED"}), encoding="utf-8")
        out = format_run_finished_output(
            rid="worker-b",
            status="BLOCKED",
            res_path=res_file,
            run_dir=self.temp_dir,
        )
        self.assertIn("BLOCKED", out)
        self.assertIn("(exit 6)", out)

    def test_blocked_write_yields_status_blocked_with_reason(self):
        """Blocked write sets status BLOCKED with reason text and exit code 6."""
        run_blocked = self.temp_dir / "run-write-blocked"
        run_blocked.mkdir(parents=True, exist_ok=True)
        req_file = run_blocked / "approval_request.json"
        req_file.write_text(json.dumps({
            "type": "path_out_of_bounds",
            "target": "C:/outside/file.txt",
            "reason": "wanted to write C:/outside/file.txt, blocked",
        }), encoding="utf-8")
        p = StreamProcessor(task_id="run-write-blocked", run_dir=run_blocked)
        p.feed_line(json.dumps({
            "event": "result",
            "result": {
                "response": "I tried to write a file.",
            }
        }))
        res = p.finalize(exit_code=0)
        self.assertEqual(res["status"], "BLOCKED")
        self.assertEqual(res["exit_code"], 6)
        self.assertIn("wanted to write C:/outside/file.txt, blocked", res["reason"])


if __name__ == "__main__":
    unittest.main()
