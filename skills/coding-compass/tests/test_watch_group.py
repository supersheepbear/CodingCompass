"""Grouped wake behaviour for user_hooks/compass-watch-all.

Tests write fake run.json/result.json under a temporary runs dir; they never
touch the real ~/.agent-runs, ~/.config/compass or ~/.local/bin.
"""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

HOOKS_DIR = Path(__file__).resolve().parent.parent / "user_hooks"
WATCH = HOOKS_DIR / "compass-watch-all"
SESSION = "sid-watch-group"

RECEIPT = (
    "Executing: review | In scope: x | Out of scope: none | Validation: smallest | Authority: worker\n\n"
    "## Receipt\n"
    "- Conclusion: {conclusion}\n"
    "- Criteria:\n"
    "  - [x] passed item\n"
    "  - [ ] failed item {failed}\n"
    "- Not verified: {not_verified}\n"
    "- Decision needed: none\n"
    "- Repair clock: n/a\n"
)


def review_payload(verdict="PASS", conclusion="completed", failed="missing doc",
                   not_verified="none", secret=None):
    text = RECEIPT.format(conclusion=conclusion, failed=failed, not_verified=not_verified)
    if secret:
        text += f"- Risks/left: token {secret}\n"
    response = text + "\n## Summary for humans\nAsked: x\n" + (f"VERDICT: {verdict}" if verdict else "")
    return {"receipt": {"text": text}, "response": response}


class WatchGroupTest(unittest.TestCase):
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_watch_group_"))
        self.home = self.temp_dir / "home"
        self.home.mkdir()
        self.runs = self.temp_dir / "runs"
        self.runs.mkdir()
        self.procs = []

    def tearDown(self):
        for proc in self.procs:
            if proc.poll() is None:
                proc.kill()
                proc.communicate()
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def env(self, **extra):
        clean = {
            key: value for key, value in os.environ.items()
            if key not in ("AGY_TASK_RUNS_DIR", "COMPASS_WATCH_RUNS_DIR", "AGY_TASK_RUN_ID",
                           "CLAUDE_CODE_SESSION_ID")
        }
        clean.update({
            "HOME": str(self.home),
            "CODING_COMPASS_TEST": "1",
            "COMPASS_WATCH_RUNS_DIR": str(self.runs),
            "COMPASS_WATCH_POLL": "0.05",
        })
        clean.update(extra)
        return clean

    def make_run(self, run_id, *, group=None, activity=None, status="RUNNING", session=SESSION):
        folder = self.runs / run_id
        folder.mkdir(parents=True)
        data = {"run_id": run_id, "latest_status": status, "parent_session_id": session}
        if group is not None:
            data["group"] = group
        if activity is not None:
            data["review_activity_id"] = activity
        (folder / "run.json").write_text(json.dumps(data), encoding="utf-8")

    def write_json(self, path, payload):
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(payload), encoding="utf-8")
        os.replace(tmp, path)

    def finish(self, run_id, status="SUCCESS", **fields):
        folder = self.runs / run_id
        self.write_json(folder / "result.json", {"status": status, **fields})
        data = json.loads((folder / "run.json").read_text(encoding="utf-8"))
        data["latest_status"] = status
        self.write_json(folder / "run.json", data)

    def finish_turn(self, run_id, receipt_text, response, status="SUCCESS"):
        """Write a turn-shaped result.json like agy-task runner produces."""
        folder = self.runs / run_id
        turn = folder / "turns" / "001"
        turn.mkdir(parents=True, exist_ok=True)
        self.write_json(turn / "result.json", {
            "status": status,
            "exit_code": 0,
            "response": response,
            "receipt": {"text": receipt_text, "conclusion": None},
            "num_turns": 1,
            "usage": {},
        })
        data = json.loads((folder / "run.json").read_text(encoding="utf-8"))
        data["latest_status"] = status
        data["turn_count"] = 1
        self.write_json(folder / "run.json", data)

    def start(self, **extra):
        proc = subprocess.Popen(
            ["bash", str(WATCH), SESSION],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            env=self.env(**extra),
        )
        self.procs.append(proc)
        first = proc.stdout.readline()
        self.assertIn("watching", first)
        return proc, first

    def wait_for(self, proc, timeout=10):
        out, err = proc.communicate(timeout=timeout)
        self.assertEqual(proc.returncode, 0, err)
        return out, err

    def test_review_seats_wait_until_the_whole_activity_finishes(self):
        for index in (1, 2, 3):
            self.make_run(f"w-seat-{index}", group="review", activity="act-493",
                          session=SESSION)
        proc, first = self.start()
        self.finish("w-seat-1", **review_payload())
        self.finish("w-seat-2", **review_payload(verdict="FAIL", conclusion="partial"))
        time.sleep(0.3)
        self.assertIsNone(proc.poll(), "two finished seats must not wake while seat 3 runs")
        self.finish("w-seat-3", **review_payload())
        out, _err = self.wait_for(proc)
        combined = first + out
        for index in (1, 2, 3):
            self.assertIn(f"[w-seat-{index}] SUCCESS", combined)
        self.assertEqual(combined.count("  Conclusion: completed"), 2)
        self.assertEqual(combined.count("  Conclusion: partial"), 1)
        self.assertEqual(combined.count("  Criteria: "), 3)
        self.assertEqual(combined.count("  Not verified: none"), 3)
        self.assertEqual(combined.count("  Decision needed: none"), 3)
        self.assertEqual(combined.count("  Repair clock: n/a"), 3)
        self.assertEqual(combined.count("  VERDICT: PASS"), 2)
        self.assertEqual(combined.count("  VERDICT: FAIL"), 1)

    def test_group_member_error_wakes_at_once(self):
        for index in (1, 2, 3):
            self.make_run(f"w-tax-{index}", group="review", activity="act-494")
        proc, first = self.start()
        self.finish("w-tax-1", **review_payload())
        self.finish("w-tax-2", status="ERROR")
        out, _err = self.wait_for(proc)
        combined = first + out
        self.assertIn("[w-tax-2] ERROR", combined)
        self.assertNotIn("[w-tax-1]", combined)
        self.assertNotIn("[w-tax-3]", combined)
        self.assertIn("  Conclusion: missing (status=ERROR, 不算通过)", combined)
        self.assertIn("  VERDICT: missing (status=ERROR, 不算通过)", combined)

    def test_ungrouped_run_wakes_as_soon_as_it_finishes(self):
        self.make_run("w-solo")
        proc, first = self.start()
        self.finish("w-solo", **review_payload(verdict=None), group=None)
        out, _err = self.wait_for(proc)
        combined = first + out
        self.assertIn("[w-solo] SUCCESS", combined)
        self.assertIn("  Conclusion: completed", combined)
        self.assertIn("  Criteria: - [ ] failed item missing doc", combined)
        self.assertNotIn("  VERDICT:", combined)

    def test_batch_runs_wait_for_the_batch(self):
        self.make_run("batch-abc12345-t1", group="batch")
        self.make_run("batch-abc12345-t2", group="batch")
        proc, first = self.start()
        self.finish("batch-abc12345-t1", **review_payload(verdict=None))
        time.sleep(0.3)
        self.assertIsNone(proc.poll(), "one batch task finishing must not wake the batch")
        self.finish("batch-abc12345-t2", **review_payload(verdict=None))
        out, _err = self.wait_for(proc)
        combined = first + out
        self.assertIn("[batch-abc12345-t1] SUCCESS", combined)
        self.assertIn("[batch-abc12345-t2] SUCCESS", combined)
        self.assertEqual(combined.count("  Conclusion: completed"), 2)
        self.assertNotIn("  VERDICT:", combined)

    def test_wake_summary_masks_tokens(self):
        secret = "sk-abcdefghijklmnopqrstuvwx0123"
        self.make_run("w-secret")
        proc, first = self.start()
        self.finish("w-secret", **review_payload(verdict=None, not_verified=f"leaked {secret}"))
        out, _err = self.wait_for(proc)
        combined = first + out
        self.assertIn("  Not verified: leaked sk-...0123", combined)
        self.assertNotIn(secret, combined)

    def test_inline_criteria_failure_and_empty_field_stays_missing(self):
        receipt = (
            "## Receipt\n"
            "- Conclusion:\n"
            "- Criteria: [ ] inline failed\n"
            "- Not verified: none\n"
            "- Decision needed: none\n"
            "- Repair clock: n/a\n"
        )
        self.make_run("w-inline", group="review", activity="act-495")
        proc, first = self.start()
        self.finish_turn("w-inline", receipt, receipt + "\nVERDICT: PASS")
        out, _err = self.wait_for(proc)
        combined = first + out
        self.assertIn("  Criteria: [ ] inline failed", combined)
        self.assertIn("  Conclusion: missing", combined)
        self.assertIn("  Repair clock: n/a", combined)

    def test_verdict_must_be_last_line_unindented(self):
        receipt = (
            "## Receipt\n"
            "- Conclusion: completed\n"
            "- Criteria: all passed\n"
            "- Not verified: none\n"
            "- Decision needed: none\n"
            "- Repair clock: n/a\n"
        )
        self.make_run("w-indent", group="review", activity="act-496")
        proc, first = self.start()
        self.finish_turn("w-indent", receipt, receipt + "\n  VERDICT: PASS")
        out, _err = self.wait_for(proc)
        combined = first + out
        self.assertIn("  VERDICT: missing", combined)
        self.assertNotIn("  VERDICT: PASS", combined)

    def test_non_success_status_annotates_conclusion_and_verdict(self):
        receipt = (
            "## Receipt\n"
            "- Conclusion: completed\n"
            "- Criteria: all passed\n"
            "- Not verified: none\n"
            "- Decision needed: none\n"
            "- Repair clock: n/a\n"
        )
        self.make_run("w-timeout", group="review", activity="act-497")
        proc, first = self.start()
        self.finish_turn("w-timeout", receipt, receipt + "\nVERDICT: PASS", status="TIMEOUT")
        out, _err = self.wait_for(proc)
        combined = first + out
        self.assertIn("[w-timeout] TIMEOUT", combined)
        self.assertIn("  Conclusion: completed (status=TIMEOUT, 不算通过)", combined)
        self.assertIn("  VERDICT: PASS (status=TIMEOUT, 不算通过)", combined)
        self.assertNotIn("VERDICT: PASS\n", combined)

    def test_roundtable_round_wakes_after_all_its_seats(self):
        self.make_run("rt-wake-r1-1-alpha", group="roundtable")
        self.make_run("rt-wake-r1-2-beta", group="roundtable")
        proc, first = self.start()
        self.finish("rt-wake-r1-1-alpha", **review_payload(verdict=None))
        time.sleep(0.3)
        self.assertIsNone(proc.poll(), "one roundtable seat finishing must not wake the round")
        self.finish("rt-wake-r1-2-beta", **review_payload(verdict=None))
        out, _err = self.wait_for(proc)
        combined = first + out
        self.assertIn("[rt-wake-r1-1-alpha] SUCCESS", combined)
        self.assertIn("[rt-wake-r1-2-beta] SUCCESS", combined)
        self.assertEqual(combined.count("  Conclusion: completed"), 2)

    def test_roundtable_error_seat_waits_for_round_then_wakes_with_it(self):
        for index in (1, 2, 3):
            self.make_run(f"rt-err-r1-{index}-seat", group="roundtable")
        proc, first = self.start()
        self.finish("rt-err-r1-2-seat", status="ERROR")
        time.sleep(0.3)
        self.assertIsNone(proc.poll(), "an error seat must not wake the round early")
        self.finish("rt-err-r1-3-seat", **review_payload(verdict=None))
        time.sleep(0.3)
        self.assertIsNone(proc.poll(), "a still-running seat keeps the round unread")
        self.finish("rt-err-r1-1-seat", **review_payload(verdict=None))
        out, _err = self.wait_for(proc)
        combined = first + out
        self.assertIn("[rt-err-r1-1-seat] SUCCESS", combined)
        self.assertIn("[rt-err-r1-2-seat] ERROR", combined)
        self.assertIn("[rt-err-r1-3-seat] SUCCESS", combined)
        self.assertIn("  Conclusion: missing (status=ERROR, 不算通过)", combined)

    def test_finished_roundtable_round_wakes_without_waiting_for_next_round(self):
        self.make_run("rt-next-r1-1-alpha", group="roundtable")
        self.make_run("rt-next-r1-2-beta", group="roundtable")
        self.make_run("rt-next-r2-1-alpha", group="roundtable")
        proc, first = self.start()
        self.finish("rt-next-r1-1-alpha", **review_payload(verdict=None))
        self.finish("rt-next-r1-2-beta", **review_payload(verdict=None))
        out, _err = self.wait_for(proc)
        combined = first + out
        self.assertIn("[rt-next-r1-1-alpha] SUCCESS", combined)
        self.assertIn("[rt-next-r1-2-beta] SUCCESS", combined)
        self.assertNotIn("[rt-next-r2-1-alpha]", combined)


if __name__ == "__main__":
    unittest.main()
