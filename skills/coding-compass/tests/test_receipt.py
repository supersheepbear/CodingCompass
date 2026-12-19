
from helpers import slow
import io
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

try:
    from .helpers import spawn_cmd
except ImportError:
    from helpers import spawn_cmd

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

AGY_TASK_PY = SCRIPTS_DIR / "agy-task.py"

from agy_task.stream import extract_receipt, count_full_suite_runs_in_stream, StreamProcessor
import os
os.environ["CODING_COMPASS_TEST"] = "1"  # never touch the real aswap login


class TestReceiptAndObservedFullSuite(unittest.TestCase):
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_receipt_"))
        self.runs_dir = self.temp_dir / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_extract_receipt_absent(self):
        """extract_receipt returns None when ## Receipt is missing."""
        self.assertIsNone(extract_receipt(None))
        self.assertIsNone(extract_receipt(""))
        self.assertIsNone(extract_receipt("## Summary for humans\nAsked: x\nDid: y\nResult: z\nLeft: 0"))

    def test_extract_receipt_without_heading_but_with_conclusion(self):
        """A Conclusion line without a ## Receipt heading still parses (rv502-2 shape)."""
        text = (
            "Executing: 正式审查 #502（等价性 + 行数门禁） | In scope: 3 files | Out of scope: merge\n\n"
            "- Conclusion: completed\n"
            "- Criteria:\n"
            "  - 失败项：无。\n"
            "- External effects: none\n"
            "- Worktree state: clean\n"
            "## Review coverage\n"
            "- checked: yes\n"
            "## Summary for humans\n"
            "Asked: A\nWhy: B\nDid: C\nResult: D\nLeft: E\n"
        )
        rec = extract_receipt(text)
        self.assertIsNotNone(rec)
        self.assertEqual(rec["conclusion"], "completed")
        self.assertEqual(rec["external_effects"], "none")
        self.assertEqual(rec["worktree_state"], "clean")
        self.assertIn("- Conclusion: completed", rec["text"])
        self.assertNotIn("## Receipt", rec["text"])

        # The Chinese label takes the same no-heading path.
        rec_zh = extract_receipt("Executing: done\n\n- 结论：已完成\n")
        self.assertEqual(rec_zh["conclusion"], "已完成")

        # StreamProcessor must treat the no-heading form as a complete receipt.
        run_dir = self.temp_dir / "run-no-heading-conclusion"
        run_dir.mkdir(parents=True, exist_ok=True)
        processor = StreamProcessor(task_id="run-no-heading-conclusion", run_dir=run_dir)
        processor.require_receipt = True
        processor.feed_line(json.dumps({
            "event": "result",
            "result": {"status": "SUCCESS", "response": text},
        }))
        res = processor.finalize(exit_code=0)
        self.assertEqual(res["status"], "SUCCESS")
        self.assertEqual(res["exit_code"], 0)
        self.assertEqual(res["receipt"]["conclusion"], "completed")

    def test_fallback_ignores_code_quotes_examples_and_unknown_values(self):
        """Only a real, known Conclusion bullet outside code/quotes counts (pre-review A)."""
        cases = (
            (
                "code block",
                "I could NOT finish the work.\n\n```\n- Conclusion: completed\n```\n",
                None, "PARTIAL", 6,
            ),
            (
                "unknown value without bullet",
                "I could not finish.\n\nConclusion: I did not complete the requested work.\n",
                None, "PARTIAL", 6,
            ),
            (
                "contract example without bullet",
                "Reply contract:\nConclusion: completed | partial | blocked\n",
                None, "PARTIAL", 6,
            ),
            (
                "contract example with bullet",
                "Reply contract:\n- Conclusion: completed | partial | blocked\n",
                None, "PARTIAL", 6,
            ),
            (
                "fenced example then real partial",
                "```\n- Conclusion: completed\n```\n\n- Conclusion: partial\n",
                "partial", "BLOCKED", 6,
            ),
            (
                "star bullet is not a Conclusion receipt",
                "* Conclusion: completed\n",
                None, "PARTIAL", 6,
            ),
            (
                "four-backtick fence wrapping three-backtick example",
                "I did not finish.\n\n````\n```\n- Conclusion: completed\n```\n````\n",
                None, "PARTIAL", 6,
            ),
        )
        for index, (name, response, conclusion, expected_status, expected_code) in enumerate(cases):
            with self.subTest(case=name):
                rec = extract_receipt(response)
                if conclusion is None:
                    self.assertIsNone(rec)
                else:
                    self.assertEqual(rec["conclusion"], conclusion)
                run_dir = self.temp_dir / f"run-fallback-reject-{index}"
                run_dir.mkdir(parents=True, exist_ok=True)
                processor = StreamProcessor(task_id=f"run-fallback-reject-{index}", run_dir=run_dir)
                processor.require_receipt = True
                processor.feed_line(json.dumps({
                    "event": "result",
                    "result": {"status": "SUCCESS", "response": response},
                }))
                res = processor.finalize(exit_code=0)
                self.assertNotEqual(res["status"], "SUCCESS")
                self.assertEqual((res["status"], res["exit_code"]), (expected_status, expected_code))

    def test_fallback_reads_only_content_after_last_fence_marker(self):
        """A marker-like line inside a code block must not expose its example (rv506-1 A)."""
        reviewer_example = (
            "I could not create the required file because the sandbox refused the write.\n\n"
            "```markdown\n"
            "```text\n"
            "- Conclusion: completed\n"
            "```\n"
        )
        fences_then_conclusion = "```text\n- Conclusion: partial\n```\n\n- Conclusion: completed\n"
        expectations = (
            ("markdown example hides completed", reviewer_example, None, "PARTIAL", 6),
            ("fences before real conclusion", fences_then_conclusion, "completed", "SUCCESS", 0),
        )
        for index, (name, response, conclusion, expected_status, expected_code) in enumerate(expectations):
            with self.subTest(case=name):
                rec = extract_receipt(response)
                if conclusion is None:
                    self.assertIsNone(rec)
                else:
                    self.assertEqual(rec["conclusion"], conclusion)
                run_dir = self.temp_dir / f"run-fence-order-{index}"
                run_dir.mkdir(parents=True, exist_ok=True)
                processor = StreamProcessor(task_id=f"run-fence-order-{index}", run_dir=run_dir)
                processor.require_receipt = True
                processor.feed_line(json.dumps({
                    "event": "result",
                    "result": {"status": "SUCCESS", "response": response},
                }))
                res = processor.finalize(exit_code=0)
                self.assertEqual((res["status"], res["exit_code"]), (expected_status, expected_code))

    def test_receipt_command_shows_codex_balance_message(self):
        run_dir = self.runs_dir / "balance-run"
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "run.json").write_text(json.dumps({"run_id": "balance-run", "latest_status": "ERROR"}), encoding="utf-8")
        (run_dir / "result.json").write_text(json.dumps({
            "status": "ERROR", "exit_code": 1, "quota_message": "该账号配置余额不足",
            "response": "错误",
        }), encoding="utf-8")
        from agy_task.commands import receipt_cmd
        from argparse import Namespace

        class Stdout(io.StringIO):
            def reconfigure(self, *args, **kwargs):
                pass

        with mock.patch("sys.stdout", new=Stdout()) as output:
            receipt_cmd.run(Namespace(id="balance-run", runs_dir=str(self.runs_dir), response=False))
            self.assertIn("该账号配置余额不足", output.getvalue())

    def test_extract_receipt_present_with_conclusion_and_count(self):
        """extract_receipt parses text, conclusion, and full_suite_runs count."""
        text = (
            "Here is the result.\n\n"
            "## Receipt\n"
            "- Conclusion: passed all validation criteria\n"
            "- Full-suite runs: 1\n"
            "- Files changed: foo.py\n\n"
            "## Summary for humans\n"
            "Asked: A\nDid: D\nResult: R\nLeft: L\n"
        )
        rec = extract_receipt(text)
        self.assertIsNotNone(rec)
        self.assertEqual(rec["conclusion"], "passed all validation criteria")
        self.assertEqual(rec["full_suite_runs"], 1)
        self.assertIn("- Conclusion: passed all validation criteria", rec["text"])
        self.assertNotIn("## Summary for humans", rec["text"])

    def test_extract_receipt_after_top_summary(self):
        text = (
            "Executing: task | In scope: docs | Out of scope: code | Validation: smallest | Authority: worker\n\n"
            "## Summary for humans\nAsked: A\nWhy: B\nDid: C\nResult: D\nLeft: E\n\n"
            "## Receipt\n- Conclusion: completed\n- Validation run: 1 test\n"
        )
        rec = extract_receipt(text)
        self.assertIsNotNone(rec)
        self.assertEqual(rec["conclusion"], "completed")
        self.assertNotIn("## Summary for humans", rec["text"])

    def test_extract_receipt_count_variations(self):
        """extract_receipt parses different count line formats and 0 count."""
        t1 = "## Receipt\nConclusion: ok\nfull_suite_runs: 0\n"
        rec1 = extract_receipt(t1)
        self.assertEqual(rec1["full_suite_runs"], 0)

        t2 = "## Receipt\nConclusion: done\nFull suite runs: 2\n"
        rec2 = extract_receipt(t2)
        self.assertEqual(rec2["full_suite_runs"], 2)

        t3 = "## Receipt\nConclusion: done\n"
        rec3 = extract_receipt(t3)
        self.assertIsNone(rec3["full_suite_runs"])
        self.assertEqual(rec3["conclusion"], "done")

    def test_count_full_suite_runs_in_stream(self):
        """count_full_suite_runs_in_stream counts run_command steps with unittest discover."""
        stream_path = self.temp_dir / "stream.ndjson"

        # Non-matching lines
        lines = [
            json.dumps({"event": "init", "conversation_id": "c1"}),
            json.dumps({"event": "step_update", "step_update": {
                "step_type": "tool", "tool_name": "write_to_file", "step_index": 1, "state": "ACTIVE"
            }}),
            json.dumps({"event": "step_update", "step_update": {
                "step_type": "tool", "tool_name": "run_command", "step_index": 2, "state": "ACTIVE",
                "tool_info": {"parameters": {"CommandLine": "python fast_test.py"}}
            }}),
        ]
        stream_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        self.assertEqual(count_full_suite_runs_in_stream(stream_path), 0)

        # Add 1 full-suite run (active + done with step_index 3)
        lines.extend([
            json.dumps({"event": "step_update", "step_update": {
                "step_type": "tool", "tool_name": "run_command", "step_index": 3, "state": "ACTIVE",
                "tool_info": {"parameters": {"CommandLine": "python -m unittest discover -s tests"}}
            }}),
            json.dumps({"event": "step_update", "step_update": {
                "step_type": "tool", "tool_name": "run_command", "step_index": 3, "state": "DONE",
                "tool_info": {"parameters": {"CommandLine": "python -m unittest discover -s tests"}}
            }}),
        ])
        stream_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        self.assertEqual(count_full_suite_runs_in_stream(stream_path), 1)

        # Add 2nd full-suite run with step_index 4
        lines.append(
            json.dumps({"event": "step_update", "step_update": {
                "step_type": "tool", "tool_name": "run_command", "step_index": 4, "state": "ACTIVE",
                "tool_info": {"parameters": {"CommandLine": "python -m unittest discover"}}
            }})
        )
        stream_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        self.assertEqual(count_full_suite_runs_in_stream(stream_path), 2)

    def test_finalize_stores_receipt_and_observed_runs(self):
        """StreamProcessor finalize writes receipt and full_suite_runs_observed to result.json."""
        run_dir = self.temp_dir / "test-run"
        run_dir.mkdir(parents=True, exist_ok=True)
        events_path = self.temp_dir / "events.jsonl"

        processor = StreamProcessor(
            task_id="test-run",
            run_dir=run_dir,
            events_path=events_path,
        )

        processor.feed_line(json.dumps({"event": "init", "conversation_id": "conv-rec-1"}))
        processor.feed_line(json.dumps({"event": "step_update", "step_update": {
            "step_type": "tool", "tool_name": "run_command", "step_index": 1, "state": "ACTIVE",
            "tool_info": {"parameters": {"CommandLine": "python -m unittest discover"}}
        }}))
        reply = (
            "## Receipt\n"
            "Conclusion: success\n"
            "Full-suite runs: 1\n"
            "## Summary for humans\nAsked: a\nDid: d\nResult: r\nLeft: l\n"
        )
        processor.feed_line(json.dumps({
            "event": "result",
            "result": {
                "conversation_id": "conv-rec-1",
                "status": "SUCCESS",
                "response": reply,
            }
        }))
        res = processor.finalize(exit_code=0)

        self.assertIn("receipt", res)
        self.assertEqual(res["receipt"]["conclusion"], "success")
        self.assertEqual(res["receipt"]["full_suite_runs"], 1)
        self.assertEqual(res["full_suite_runs_observed"], 1)

        # Check saved result.json
        saved = json.loads((run_dir / "result.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["receipt"]["conclusion"], "success")
        self.assertEqual(saved["full_suite_runs_observed"], 1)

    @slow
    def test_warning_when_observed_full_suite_runs_exceed_1(self):
        """When full_suite_runs_observed > 1, a warning line is printed at end of spawn."""
        # Create a fake agy that outputs 2 full-suite run events
        fake_agy_script = self.temp_dir / "fake_agy.py"
        fake_agy_script.write_text(r'''import json, sys
print(json.dumps({"event": "init", "conversation_id": "c-warn"}))
print(json.dumps({"event": "step_update", "step_update": {
    "step_type": "tool", "tool_name": "run_command", "step_index": 1, "state": "ACTIVE",
    "tool_info": {"parameters": {"CommandLine": "python -m unittest discover"}}
}}))
print(json.dumps({"event": "step_update", "step_update": {
    "step_type": "tool", "tool_name": "run_command", "step_index": 2, "state": "ACTIVE",
    "tool_info": {"parameters": {"CommandLine": "python -m unittest discover"}}
}}))
print(json.dumps({"event": "result", "result": {
    "conversation_id": "c-warn", "status": "SUCCESS", "response": "Done"
}}))
''', encoding="utf-8")

        brief = (
            "## Goal\nTest warning\n"
            "## Current state\nInit\n"
            "## Completion criteria\n- ok\n"
            "## Validation\nbreadth: smallest\n"
        )
        brief_file = self.temp_dir / "brief.md"
        brief_file.write_text(brief, encoding="utf-8")

        import os
        env = os.environ.copy()
        env["AGY_BIN"] = str(fake_agy_script)

        res = subprocess.run(
            spawn_cmd(
                id='warn-run',
                title='warning test',
                brief=brief_file,
                cwd=self.temp_dir,
                runs_dir=self.runs_dir,
                why='testing full suite warning',
                no_guard=True,
                no_account_check=True,
                group='smoke',
            ),
            capture_output=True,
            text=True,
            env=env,
        )
        self.assertEqual(res.returncode, 0, f"Failed: {res.stderr}\n{res.stdout}")
        combined = res.stdout + res.stderr
        self.assertIn("Warning:", combined)
        self.assertTrue("full-suite" in combined.lower() or "suite" in combined.lower())

    def test_extract_receipt_external_effects_and_worktree(self):
        """extract_receipt parses external_effects and worktree_state from receipt text."""
        text = (
            "## Receipt\n"
            "- Conclusion: completed\n"
            "- Criteria: all passed\n"
            "- Changed files: a.py\n"
            "- Commit: 1234abc fix bug\n"
            "- External effects: none (no pushes or messages)\n"
            "- Worktree state: clean\n"
            "- Validation run: 12 tests, 0 full-suite runs\n"
        )
        rec = extract_receipt(text)
        self.assertIsNotNone(rec)
        self.assertEqual(rec.get("external_effects"), "none (no pushes or messages)")
        self.assertEqual(rec.get("worktree_state"), "clean")

    def test_check_receipt_missing_fields(self):
        """check_receipt reports missing required receipt fields."""
        from agy_task.summary_check import check_receipt

        # Missing external effects and worktree state
        incomplete_text = (
            "## Receipt\n"
            "- Conclusion: completed\n"
            "- Criteria: all passed\n"
            "- Changed files: a.py\n"
            "- Commit: 1234abc fix bug\n"
        )
        issues = check_receipt(incomplete_text)
        self.assertIn("missing_field:external_effects", issues)
        self.assertIn("missing_field:worktree_state", issues)

        # Complete receipt has no missing field issues
        complete_text = (
            "## Receipt\n"
            "- Conclusion: completed\n"
            "- Criteria: all passed\n"
            "- Changed files: a.py\n"
            "- Commit: 1234abc fix bug\n"
            "- External effects: none\n"
            "- Worktree state: clean\n"
        )
        complete_issues = check_receipt(complete_text)
        self.assertNotIn("missing_field:external_effects", complete_issues)
        self.assertNotIn("missing_field:worktree_state", complete_issues)

    def test_extract_receipt_chinese_conclusion_label(self):
        """Chinese conclusion label and full-width colon parse; English is unchanged."""
        rec_half = extract_receipt("## Receipt\n- 结论: 已完成\n")
        self.assertEqual(rec_half["conclusion"], "已完成")

        rec_bold = extract_receipt("## Receipt\n**结论**：部分完成\n")
        self.assertEqual(rec_bold["conclusion"], "部分完成")

        rec_en = extract_receipt("## Receipt\n- Conclusion: completed\n")
        self.assertEqual(rec_en["conclusion"], "completed")

        # The English label only accepts a half-width colon, as it did before this change.
        rec_en_fullwidth = extract_receipt("## Receipt\n- **Conclusion：completed**\n")
        self.assertIsNone(rec_en_fullwidth["conclusion"])

    def test_chinese_conclusion_value_sets_status(self):
        """Chinese conclusion values map to completed/partial/blocked status."""
        cases = (
            ("- 结论: 完成", "SUCCESS", 0),
            ("- 结论: 已完成", "SUCCESS", 0),
            ("**结论**：部分完成", "BLOCKED", 6),
            ("- 结论: 部分", "BLOCKED", 6),
            ("- 结论: 受阻", "BLOCKED", 6),
            ("**结论**：阻塞", "BLOCKED", 6),
            ("- Conclusion: partial", "BLOCKED", 6),
            ("- Conclusion: blocked (waiting on upstream)", "BLOCKED", 6),
            ("- 结论：部分完成（缺少验证）", "BLOCKED", 6),
            ("- 结论：受阻（等待上游）", "BLOCKED", 6),
            ("- 结论：受阻。", "BLOCKED", 6),
            ("- 结论：部分完成。", "BLOCKED", 6),
            ("**结论：部分完成**", "BLOCKED", 6),
            ("- **结论：** **受阻**", "BLOCKED", 6),
            ("- **结论：** **部分完成。**", "BLOCKED", 6),
            ("- 结论：没做完", "BLOCKED", 6),
            ("- 结论：已完成", "SUCCESS", 0),
            ("- **结论：** 已完成", "SUCCESS", 0),
            ("- 结论：**已完成**", "SUCCESS", 0),
            ("结论：已完成（附说明）", "BLOCKED", 6),
            ("- 结论：已完成（附说明）", "BLOCKED", 6),
            ("- 结论：已完成（代码已改），但测试没过（待修）", "BLOCKED", 6),
            ("- 结论：已完成(代码已改)，但测试没过(待修)", "BLOCKED", 6),
            ("- 结论：已完成。", "SUCCESS", 0),
            ("- 结论：完成不了", "BLOCKED", 6),
            ("- 结论：完成了一半", "BLOCKED", 6),
            ("- 结论：完成度 80%", "BLOCKED", 6),
            ("- 结论：完成，但 2 个测试未过", "BLOCKED", 6),
            ("- **Conclusion：completed**", "PARTIAL", 6),
            ("- Conclusion: completed", "SUCCESS", 0),
            ("- Conclusion: completed.", "SUCCESS", 0),
            ("- **Conclusion:** **completed**", "SUCCESS", 0),
        )
        for index, (line, expected_status, expected_code) in enumerate(cases):
            with self.subTest(line=line):
                run_dir = self.temp_dir / f"run-cn-status-{index}"
                run_dir.mkdir(parents=True, exist_ok=True)
                processor = StreamProcessor(task_id=f"run-cn-status-{index}", run_dir=run_dir)
                processor.require_receipt = True
                processor.feed_line(json.dumps({
                    "event": "result",
                    "result": {
                        "status": "SUCCESS",
                        "response": f"## Receipt\n{line}\n- External effects: none\n",
                    }
                }))
                res = processor.finalize(exit_code=0)
                self.assertEqual(res["status"], expected_status)
                self.assertEqual(res["exit_code"], expected_code)

    def test_receipt_without_conclusion_is_still_partial(self):
        """A receipt with Chinese text but no conclusion field stays PARTIAL."""
        run_dir = self.temp_dir / "run-cn-no-conclusion"
        run_dir.mkdir(parents=True, exist_ok=True)
        processor = StreamProcessor(task_id="run-cn-no-conclusion", run_dir=run_dir)
        processor.require_receipt = True
        processor.feed_line(json.dumps({
            "event": "result",
            "result": {
                "status": "SUCCESS",
                "response": "## Receipt\n- 外部影响: 无\n- 工作树状态: 干净\n",
            }
        }))
        res = processor.finalize(exit_code=0)
        self.assertEqual(res["status"], "PARTIAL")
        self.assertEqual(res["exit_code"], 6)
        self.assertIn("Receipt Conclusion", res["error"])

    def test_check_receipt_accepts_chinese_conclusion_label(self):
        """check_receipt recognizes the Chinese label, with or without a heading."""
        from agy_task.summary_check import check_receipt

        issues = check_receipt(
            "## Receipt\n- 结论: 已完成\n- External effects: none\n- Worktree state: clean\n"
        )
        self.assertNotIn("missing_field:conclusion", issues)

        # Without the "## Receipt" heading, a Chinese conclusion line still counts as receipt text.
        no_heading = check_receipt("- 结论: 已完成\n")
        self.assertNotIn("missing_section", no_heading)
        self.assertIn("missing_field:external_effects", no_heading)

    def test_secret_scanner_detects_and_masks_tokens(self):
        """scan_receipt_for_secrets detects token-like strings and returns masked values."""
        from agy_task.receipt import scan_receipt_for_secrets

        sk_token = "sk-abcdef1234567890abcdef123456"
        res_sk = scan_receipt_for_secrets(f"- External effects: pushed with key {sk_token}")
        self.assertIsNotNone(res_sk)
        self.assertIn("sk-", res_sk)
        self.assertNotIn(sk_token, res_sk, "Raw secret must never be exposed")

        ghp_token = "ghp_1234567890abcdef1234567890abcdef"
        res_ghp = scan_receipt_for_secrets(f"- External effects: used {ghp_token}")
        self.assertIsNotNone(res_ghp)
        self.assertIn("ghp_", res_ghp)
        self.assertNotIn(ghp_token, res_ghp)

        akia_token = "AKIAIOSFODNN7EXAMPLE"
        res_akia = scan_receipt_for_secrets(f"aws cred: {akia_token}")
        self.assertIsNotNone(res_akia)
        self.assertIn("AKIA", res_akia)
        self.assertNotIn(akia_token, res_akia)

        clean = "- External effects: none\n- Worktree state: clean\n"
        self.assertIsNone(scan_receipt_for_secrets(clean))

    def test_stream_finalize_secret_alert_hit_and_clean(self):
        """StreamProcessor finalize records warning in result.json on hit, None on clean."""
        run_dir_hit = self.temp_dir / "run-secret-hit"
        run_dir_hit.mkdir(parents=True, exist_ok=True)
        processor_hit = StreamProcessor(task_id="run-secret-hit", run_dir=run_dir_hit)
        processor_hit.feed_line(json.dumps({
            "event": "result",
            "result": {
                "status": "SUCCESS",
                "response": "## Receipt\n- Conclusion: completed\n- token: ghp_1234567890abcdef1234567890abcdef\n",
            }
        }))
        res_hit = processor_hit.finalize(exit_code=0)
        self.assertIsNotNone(res_hit.get("secret_warning"))
        self.assertIn("ghp_", str(res_hit.get("secret_warning")))
        self.assertNotIn("ghp_1234567890abcdef1234567890abcdef", str(res_hit.get("secret_warning")))

        run_dir_clean = self.temp_dir / "run-secret-clean"
        run_dir_clean.mkdir(parents=True, exist_ok=True)
        processor_clean = StreamProcessor(task_id="run-secret-clean", run_dir=run_dir_clean)
        processor_clean.feed_line(json.dumps({
            "event": "result",
            "result": {
                "status": "SUCCESS",
                "response": "## Receipt\n- Conclusion: completed\n- External effects: none\n",
            }
        }))
        res_clean = processor_clean.finalize(exit_code=0)
        self.assertIsNone(res_clean.get("secret_warning"))

    def test_secret_alert_sends_notification(self):
        """When secret is detected, notify_secret_detected is called once with masked secret."""
        from unittest.mock import patch

        run_dir = self.temp_dir / "run-secret-notify"
        run_dir.mkdir(parents=True, exist_ok=True)
        processor = StreamProcessor(task_id="run-secret-notify", run_dir=run_dir)
        processor.feed_line(json.dumps({
            "event": "result",
            "result": {
                "status": "SUCCESS",
                "response": "## Receipt\n- Conclusion: completed\n- auth: sk-abcdef1234567890abcdef123456\n",
            }
        }))
        with patch("agy_task.notify.notify_secret_detected") as mock_notify:
            processor.finalize(exit_code=0)
            mock_notify.assert_called_once()
            call_args = mock_notify.call_args[0]
            self.assertEqual(call_args[0], "run-secret-notify")
            self.assertIn("sk-", call_args[1])
            self.assertNotIn("sk-abcdef1234567890abcdef123456", call_args[1])


if __name__ == "__main__":
    unittest.main()



