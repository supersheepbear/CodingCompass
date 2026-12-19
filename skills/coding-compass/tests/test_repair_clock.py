"""Repair clocks and performance reminders use recorded review outcomes."""
from argparse import Namespace
from contextlib import redirect_stdout
from datetime import datetime
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from agy_task.repair_clock import cached_issue_title, collect_ticket_clocks, print_repair_reminders
from agy_task.status import cmd_status

LINK = {"repo": "owner/repo", "number": 93}


class TestRepairClock(unittest.TestCase):
    def write_run(self, root, name, group, turns, task_role=None):
        folder = root / name
        folder.mkdir()
        info = {"group": group, "ticket_links": [LINK], "latest_status": "SUCCESS"}
        if task_role:
            info["task_role"] = task_role
        (folder / "run.json").write_text(json.dumps(info), encoding="utf-8")
        for number, (start, end, verdict) in enumerate(turns, 1):
            turn = folder / "turns" / f"{number:03d}"
            turn.mkdir(parents=True)
            data = {"started_at": f"2026-10-25T{start}:00+00:00", "ended_at": f"2026-10-25T{end}:00+00:00",
                    "response": f"VERDICT: {verdict}"}
            (turn / "result.json").write_text(json.dumps(data), encoding="utf-8")
        # The top-level copy must never double-count the last turn.
        (folder / "result.json").write_text(json.dumps(data), encoding="utf-8")

    def test_clock_preserves_first_fail_across_turns_and_groups_reviewers(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.write_run(root, "review", "review", [("10:00", "10:10", "FAIL"), ("10:30", "10:40", "FAIL"),
                                                       ("11:00", "11:10", "PASS")])
            self.write_run(root, "repair1", "worker", [("10:12", "10:25", "PASS")])
            self.write_run(root, "review_other", "review", [("10:31", "10:42", "FAIL")])
            self.write_run(root, "repair2", "worker", [("10:45", "10:55", "PASS")])
            self.write_run(root, "damaged_turn", "review", [("09:00", "09:10", "FAIL"), ("10:00", "10:10", "FAIL")])
            (root / "damaged_turn" / "run.json").write_text(json.dumps({"group": "review", "ticket_links": [{**LINK, "number": 94}]}), encoding="utf-8")
            (root / "damaged_turn" / "turns" / "001" / "result.json").write_text("{broken", encoding="utf-8")
            (root / "broken").mkdir()
            (root / "broken" / "run.json").write_text("[]", encoding="utf-8")
            (root / "_reserved").mkdir()
            clocks, incomplete = collect_ticket_clocks(root, datetime.fromisoformat("2026-10-25T12:10:00+00:00").timestamp())
            clock = clocks[("owner/repo", 93)]
            self.assertEqual(clock["rounds"], 2)
            self.assertEqual(clock["hours"], 2)
            self.assertTrue(incomplete)
            self.assertEqual(clocks[("owner/repo", 94)]["hours"], 2)
            out = io.StringIO()
            print_repair_reminders(root, [LINK], clocks=clocks, incomplete=incomplete, stream=out)
            self.assertIn("修复时钟: 2/8 轮, 2.00/3 小时", out.getvalue())
            self.assertIn("三分之二", out.getvalue())
            self.assertIn("可能少算", out.getvalue())
            with redirect_stdout(out), patch("agy_task.status.check_and_mark_interrupted", return_value=False):
                cmd_status(Namespace(runs_dir=str(root), id=["review"], group=None, verbose=False))
            self.assertGreaterEqual(out.getvalue().count("修复时钟:"), 2)

    def test_extended_cap_messages_follow_normal_then_extended_limits(self):
        with tempfile.TemporaryDirectory() as tmp:
            for rounds, hours, expected, forbidden in (
                    (6, 0.0, "三分之二", ("可延长", "主管拍板继续", "询问用户")),
                    (8, 0.0, "可延长", ("三分之二", "主管拍板继续", "询问用户")),
                    (16, 0.0, "已达延长上限：如果还在修，仍在收敛就由主管拍板继续，并参考开源做法；不收敛就开大圆桌。已经通过的不用理会",
                     ("三分之二", "可延长", "停止该工单", "询问用户")),
                    (0, 3.0, "可延长", ("三分之二", "主管拍板继续", "询问用户")),
                    (0, 6.0, "已达延长上限：如果还在修，仍在收敛就由主管拍板继续，并参考开源做法；不收敛就开大圆桌。已经通过的不用理会",
                     ("三分之二", "可延长", "停止该工单", "询问用户"))):
                with self.subTest(rounds=rounds, hours=hours):
                    clocks = {("owner/repo", 93): {"rounds": rounds, "hours": hours,
                                                   "approximate": False}}
                    out = io.StringIO()
                    print_repair_reminders(Path(tmp), [LINK], clocks=clocks, stream=out)
                    text = out.getvalue()
                    self.assertIn(expected, text)
                    for needle in forbidden:
                        self.assertNotIn(needle, text)

    def test_timing_reminder_needs_fail_and_performance_review(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.write_run(root, "review", "review", [("10:00", "10:10", "FAIL")])
            for kwargs in ({"brief": "Goal: 提速"}, {"spec": {"title": "speed up parsing"}}):
                out = io.StringIO()
                print_repair_reminders(root, [LINK], group="review", stream=out, **kwargs)
                self.assertIn("空闲主机", out.getvalue())
                self.assertIn("再复查", out.getvalue())
            for links, group, brief in (([LINK], "worker", "perf"), ([LINK], "review", "fix formatting"),
                                        ([{"repo": "owner/repo", "number": 94}], "review", "perf")):
                out = io.StringIO()
                print_repair_reminders(root, links, group=group, brief=brief, stream=out)
                self.assertNotIn("代表用例", out.getvalue())
            cache_dir = root / "_tickets"
            cache_dir.mkdir()
            cache_file = cache_dir / "owner__repo.json"
            for cache, kwargs in (({"issue_titles": {"93": "perf parsing"}}, {}),
                                  ({"tickets": [{"number": 93, "title": "提速"}]}, {}),
                                  ({"tickets": [{"number": 85, "title": "speed parsing"}]}, {"spec": {"repo": "owner/repo", "number": 85}}),
                                  ({}, {})):
                cache_file.write_text(json.dumps(cache), encoding="utf-8")
                out = io.StringIO()
                def lookup_after_clock(*args):
                    self.assertIn("修复时钟:", out.getvalue())
                    return cached_issue_title(*args)
                with patch("subprocess.run", side_effect=AssertionError("提醒禁止联网")), patch("agy_task.repair_clock.cached_issue_title", side_effect=lookup_after_clock) as lookup:
                    print_repair_reminders(root, [LINK], group="review", stream=out, **kwargs)
                self.assertEqual("代表用例" in out.getvalue(), bool(cache))
                self.assertTrue(lookup.called)
                self.assertIn("修复时钟:", out.getvalue().splitlines()[0])

    def test_unreadable_only_review_warns_without_claiming_no_fail(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.write_run(root, "review", "review", [("10:00", "10:10", "FAIL")])
            result = root / "review" / "turns" / "001" / "result.json"
            result.write_text("{broken", encoding="utf-8")
            clocks, incomplete = collect_ticket_clocks(root)
            self.assertEqual(clocks, {})
            self.assertTrue(incomplete)
            out = io.StringIO()
            print_repair_reminders(root, [LINK], clocks=clocks, incomplete=incomplete, stream=out)
            self.assertIn("无法确认历史 FAIL", out.getvalue())
            self.assertIn("review", out.getvalue())
            self.assertNotIn("修复时钟:", out.getvalue())

    def test_reminder_names_incomplete_runs_and_lists_at_most_five(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.write_run(root, "review", "review", [("10:00", "10:10", "FAIL")])
            names = [f"missing-{index}" for index in range(6)]
            for name in names:
                folder = root / name
                folder.mkdir()
                (folder / "run.json").write_text(json.dumps({
                    "group": "review", "ticket_links": [LINK],
                    "latest_status": "SUCCESS"}), encoding="utf-8")
            corrupt = root / "corrupt"
            (corrupt / "turns" / "001").mkdir(parents=True)
            (corrupt / "run.json").write_text(json.dumps({
                "group": "review", "ticket_links": [LINK],
                "latest_status": "SUCCESS"}), encoding="utf-8")
            (corrupt / "turns" / "001" / "result.json").write_text("{broken", encoding="utf-8")

            clocks, incomplete = collect_ticket_clocks(root)
            self.assertEqual(incomplete, ["corrupt", *names])
            out = io.StringIO()
            print_repair_reminders(root, [LINK], clocks=clocks, incomplete=incomplete, stream=out)
            text = out.getvalue()
            self.assertIn("corrupt", text)
            self.assertIn("missing-3", text)
            self.assertNotIn("missing-4", text)
            self.assertIn("共 7 个", text)
            self.assertIn("可能少算", text)

    def test_config_read_failure_is_reported_instead_of_using_old_lineup(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.write_run(root, "review", "review", [("10:00", "10:10", "FAIL")])
            with patch("agy_task.repair_clock.load_agent_config", side_effect=OSError("bad config")):
                clocks, incomplete = collect_ticket_clocks(root)
            self.assertEqual(clocks, {})
            self.assertIn("无法读取模型配置", incomplete[0])
            out = io.StringIO()
            print_repair_reminders(root, [LINK], clocks=clocks, incomplete=incomplete, stream=out)
            self.assertIn("无法确认历史 FAIL", out.getvalue())
            self.assertIn("无法读取模型配置", out.getvalue())

    def _write_agent_review(self, root, name, verdict, minute, *, task_role=None):
        folder = root / name
        folder.mkdir()
        run = {
            "run_id": name, "group": "review", "agent": "opencode",
            "model": "relay/deepseek-v4.1-flash-eco", "latest_status": "SUCCESS",
            "conversation_id": f"cid-{name}", "ticket_links": [LINK],
        }
        if task_role is not None:
            run["task_role"] = task_role
        (folder / "run.json").write_text(json.dumps(run), encoding="utf-8")
        result = {
            "status": "SUCCESS", "verdict": verdict, "response": f"VERDICT: {verdict}",
            "started_at": f"2026-12-01T{minute}:00+00:00",
            "ended_at": f"2026-12-01T{minute}:10+00:00",
        }
        (folder / "result.json").write_text(json.dumps(result), encoding="utf-8")

    def test_legacy_lineup_none_keeps_executor_repair_phase(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write_agent_review(root, "legacy-fail", "FAIL", "01")
            self._write_agent_review(root, "legacy-pass", "PASS", "02")
            now = datetime.fromisoformat("2026-12-01T03:00:00+00:00").timestamp()
            clocks, incomplete = collect_ticket_clocks(root, now)
            self.assertEqual(incomplete, [])
            self.assertEqual(clocks[("owner/repo", 93)]["phase"], "post-pass")

    def test_pre_reviewer_runs_do_not_feed_the_repair_clock(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write_agent_review(root, "pre-fail", "FAIL", "01", task_role="pre_reviewer")
            self._write_agent_review(root, "pre-pass", "PASS", "02", task_role="pre_reviewer")
            clocks, incomplete = collect_ticket_clocks(root)
            self.assertEqual(incomplete, [])
            self.assertNotIn(("owner/repo", 93), clocks)

    def test_missing_activity_snapshot_is_not_silently_treated_as_legacy(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / "review-modern"
            folder.mkdir()
            (folder / "run.json").write_text(json.dumps({
                "group": "review", "ticket_links": [LINK], "latest_status": "SUCCESS",
                "review_activity_id": "missing-activity", "review_sequence": {"k": 1, "m": 1},
                "review_config_fingerprint": "0" * 64, "model_config_version": 2,
            }), encoding="utf-8")
            (folder / "turns" / "001").mkdir(parents=True)
            (folder / "turns" / "001" / "result.json").write_text(json.dumps({
                "started_at": "2026-10-25T10:00:00+00:00",
                "ended_at": "2026-10-25T10:10:00+00:00",
                "response": "VERDICT: FAIL",
            }), encoding="utf-8")
            clocks, incomplete = collect_ticket_clocks(root)
            self.assertEqual(clocks, {})
            self.assertIn("review-modern", incomplete)

    def test_later_review_batches_estimate_missing_repairs_after_known_repair(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.write_run(root, "review", "review", [
                ("10:00", "10:10", "FAIL"), ("10:30", "10:40", "FAIL"),
                ("11:00", "11:10", "FAIL"), ("11:30", "11:40", "PASS")])
            self.write_run(root, "repair", "worker", [("10:12", "10:25", "PASS")])
            self.write_run(root, "second_reviewer", "review", [("10:31", "10:42", "FAIL")])
            clocks, incomplete = collect_ticket_clocks(root)
            clock = clocks[("owner/repo", 93)]
            self.assertFalse(incomplete)
            self.assertEqual(clock["rounds"], 3)
            self.assertTrue(clock["estimated_rounds"])
            out = io.StringIO()
            print_repair_reminders(root, [LINK], clocks=clocks, stream=out)
            self.assertIn("轮数按复查批次估算", out.getvalue())

    def test_implementation_round_does_not_print_closeout_reminder(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out = io.StringIO()
            print_repair_reminders(root, [LINK], group="worker", task_role="worker",
                                   dispatch=True, stream=out)
            self.assertNotIn("按收口规则先写判定矩阵再派修", out.getvalue())

    def test_pre_review_fail_still_prints(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.write_run(root, "pre", "review", [("10:00", "10:10", "FAIL")],
                           task_role="pre_reviewer")
            out = io.StringIO()
            print_repair_reminders(root, [LINK], group="worker", task_role="worker",
                                   dispatch=True, stream=out)
            self.assertIn("若这次修的和上轮被打回的是同一处", out.getvalue())

    def test_strong_fail_with_late_passes_still_prints(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.write_run(root, "review", "review", [
                ("10:00", "10:10", "FAIL"), ("10:12", "10:20", "PASS"),
                ("10:21", "10:30", "PASS"),
            ])
            out = io.StringIO()
            print_repair_reminders(root, [LINK], group="worker", task_role="worker",
                                   dispatch=True, stream=out)
            self.assertIn("若这次修的和上轮被打回的是同一处", out.getvalue())

    def test_read_only_roles_do_not_print_closeout_reminder(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.write_run(root, "review", "review", [("10:00", "10:10", "FAIL")])
            for group, task_role in (("review", None), ("investigation", "card_writer"),
                                     (None, "pr_writer"), ("roundtable", None),
                                     ("docs", None), ("smoke", None)):
                with self.subTest(group=group, task_role=task_role):
                    out = io.StringIO()
                    print_repair_reminders(root, [LINK], group=group, task_role=task_role,
                                           dispatch=True, stream=out)
                    self.assertNotIn("按收口规则先写判定矩阵再派修", out.getvalue())

    def test_new_run_repair_prints_from_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.write_run(root, "review1", "review", [("10:00", "10:10", "FAIL")])
            self.write_run(root, "repair1", "worker", [("10:12", "10:20", "PASS")])
            out = io.StringIO()
            print_repair_reminders(root, [LINK], group="worker", task_role="worker",
                                   dispatch=True, stream=out)
            self.assertIn("若这次修的和上轮被打回的是同一处", out.getvalue())

    def test_english_performance_keywords_require_whole_words(self):
        clocks = {("owner/repo", 93): {"rounds": 0, "hours": 0, "approximate": False}}
        with tempfile.TemporaryDirectory() as tmp:
            for brief, expected in (("Perform a read-only review", False),
                                    ("Review perfect formatting", False),
                                    ("review perf changes", True),
                                    ("review PERFORMANCE changes", True),
                                    ("speed up parsing", True), ("提速", True)):
                with self.subTest(brief=brief):
                    out = io.StringIO()
                    print_repair_reminders(Path(tmp), [LINK], clocks=clocks,
                                           group="review", brief=brief, stream=out)
                    self.assertEqual("代表用例" in out.getvalue(), expected)


if __name__ == "__main__":
    unittest.main()
