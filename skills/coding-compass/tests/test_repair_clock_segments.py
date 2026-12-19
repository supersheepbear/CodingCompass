"""Tests for segmented repair clock: blocks, real roundtable resets, FAIL->PASS spans, and wait time."""

import io
import json
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from agy_task.cli import build_parser
from agy_task.decisions import cmd_note
from agy_task.repair_clock import (
    collect_ticket_clocks,
    extract_block_name,
    print_repair_reminders,
    resolve_ticket_phase,
)
from agy_task.roundtable import cmd_roundtable
from agy_task.spawn_metadata import build_spawn_metadata

LINK = {"repo": "owner/repo", "number": 696}


def _iso(day: str, hhmm: str) -> str:
    return f"{day}T{hhmm}:00+00:00"


def _write_run(root: Path, name: str, group: str, turns: list[tuple[str, str, str]], *, block: str | None = None, brief: str | None = None) -> None:
    folder = root / name
    folder.mkdir(parents=True, exist_ok=True)
    meta = {"group": group, "agent": "agy", "model": "gemini-4-neon-high", "ticket_links": [LINK], "latest_status": "SUCCESS"}
    if block is not None:
        meta["block"] = block
    (folder / "run.json").write_text(json.dumps(meta), encoding="utf-8")
    if brief is not None:
        (folder / "brief.md").write_text(brief, encoding="utf-8")
    last = None
    for idx, (start_iso, end_iso, verdict) in enumerate(turns, 1):
        tdir = folder / "turns" / f"{idx:03d}"
        tdir.mkdir(parents=True, exist_ok=True)
        last = {"started_at": start_iso, "ended_at": end_iso, "response": f"VERDICT: {verdict}" if group == "review" else verdict, "status": "SUCCESS"}
        (tdir / "result.json").write_text(json.dumps(last), encoding="utf-8")
    if last is not None:
        (folder / "result.json").write_text(json.dumps(last), encoding="utf-8")


class TestSegmentedRepairClock(unittest.TestCase):
    def test_extract_block_name_from_brief_and_note(self):
        self.assertEqual(extract_block_name("Block: 1B\n## Goal\nFix"), "1B")
        self.assertEqual(extract_block_name("块：2A\n## Goal\nFix"), "2A")
        self.assertEqual(extract_block_name("- **阶段**: 设计\n## Goal\nDesign"), "设计")
        self.assertEqual(extract_block_name("[块:2B] 统一卡口"), "2B")
        self.assertIsNone(extract_block_name("Do not block this PR for minor issues"))
        self.assertIsNone(extract_block_name("把这一块代码整理一下"))

    def test_cross_block_ticket_resets_rounds_and_shows_total_as_side_note(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, d1, d2 = Path(tmp), "2026-11-25", "2026-11-28"
            turns_1a = [(_iso(d1, "10:00"), _iso(d1, "10:05"), "FAIL")]
            for i in range(1, 10):
                h, m = 10 + (i * 15) // 60, (i * 15) % 60
                _write_run(root, f"fix-1a-{i}", "worker", [(_iso(d1, f"{h:02d}:{m:02d}"), _iso(d1, f"{h:02d}:{m+4:02d}"), "ok")], brief="块: 1A\n## Goal\nfix")
                turns_1a.append((_iso(d1, f"{h:02d}:{m+5:02d}"), _iso(d1, f"{h:02d}:{m+10:02d}"), "FAIL" if i < 9 else "PASS"))
            _write_run(root, "rev-1a", "review", turns_1a, brief="块: 1A\n## Goal\nreview 1A")
            _write_run(root, "rev-1b-r1", "review", [(_iso(d2, "00:00"), _iso(d2, "00:10"), "FAIL")], brief="Block: 1B\n## Goal\nreview 1B")

            clocks, incomplete = collect_ticket_clocks(root, now=datetime.fromisoformat(_iso(d2, "00:20")).timestamp())
            self.assertEqual(incomplete, [])
            clock = clocks[("owner/repo", 696)]
            self.assertEqual((clock["block"], clock["rounds"], clock["total_rounds"]), ("1B", 0, 9))
            self.assertAlmostEqual(clock["hours"], 10 / 60, places=2)
            self.assertGreater(clock["total_wait_hours"], 50.0)

            out = io.StringIO()
            print_repair_reminders(root, [LINK], brief="Block: 1B\n## Goal\nfix", clocks=clocks, stream=out)
            text = out.getvalue()
            for needle in ("[块 1B]", "0/8 轮", "总累计", "等待"):
                self.assertIn(needle, text)
            for forbidden in ("常规上限", "延长上限", "主管拍板继续", "停止该工单"):
                self.assertNotIn(forbidden, text)
            self.assertIsNone(resolve_ticket_phase(root, [LINK], clocks=clocks, block="2A"))

    def test_real_roundtable_cli_with_ticket_restarts_new_segment(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, day = Path(tmp), "2026-11-27"
            q_file = root / "q.md"
            q_file.write_text("Block: 2B\n## 议题\n统一卡口\n", encoding="utf-8")
            _write_run(root, "rev-2b-1", "review", [(_iso(day, "10:00"), _iso(day, "10:10"), "FAIL"), (_iso(day, "10:30"), _iso(day, "10:40"), "FAIL")], block="2B")
            _write_run(root, "fix-2b-1", "worker", [(_iso(day, "10:15"), _iso(day, "10:25"), "ok")], block="2B")

            def _fake_seat(**kw):
                sdir = Path(kw["runs_dir"]) / kw["task_id"]
                tdir = sdir / "turns" / "001"
                tdir.mkdir(parents=True, exist_ok=True)
                (sdir / "run.json").write_text(json.dumps({
                    "run_id": kw["task_id"], "group": kw.get("group"), "agent": kw.get("agent"),
                    "model": kw.get("model"), "ticket_links": kw.get("ticket_links") or [], "latest_status": "SUCCESS",
                }), encoding="utf-8")
                res = {"started_at": _iso(day, "11:30"), "ended_at": _iso(day, "12:00"), "response": "Support: 收成唯一卡口", "status": "SUCCESS"}
                (tdir / "result.json").write_text(json.dumps(res), encoding="utf-8")
                (sdir / "result.json").write_text(json.dumps(res), encoding="utf-8")
                return 0

            rt_args = build_parser().parse_args([
                "roundtable", "--id", "rt-real-2b", "--question", str(q_file),
                "--why", "2B 同根二次打回开圆桌", "--ticket", "owner/repo#696",
                "--runs-dir", str(root), "--cwd", str(root),
            ])
            fake_assign = [{"seat_index": 1, "role": "架构师", "base_role": "架构师", "agent": "agy", "model": "gemini-4-neon-high", "model_info": {"effort": "high"}, "reused_default": False}]
            with patch("agy_task.roundtable.assign_roundtable_roles", return_value=(fake_assign, [])), \
                    patch("agy_task.roundtable.run_headless_agy", side_effect=_fake_seat):
                self.assertEqual(cmd_roundtable(rt_args), 0)

            rt_meta = json.loads((root / "_roundtables" / "rt-real-2b" / "roundtable.json").read_text(encoding="utf-8"))
            self.assertEqual((rt_meta["tickets"], rt_meta["block"]), (["owner/repo#696"], "2B"))

            _write_run(root, "rev-2b-post", "review", [(_iso(day, "14:00"), _iso(day, "14:10"), "FAIL"), (_iso(day, "14:35"), _iso(day, "14:40"), "FAIL")], block="2B")
            _write_run(root, "fix-2b-post", "worker", [(_iso(day, "14:15"), _iso(day, "14:30"), "ok")], block="2B")

            clocks, _ = collect_ticket_clocks(root, now=datetime.fromisoformat(_iso(day, "14:40")).timestamp())
            clock = clocks[("owner/repo", 696)]
            self.assertEqual((clock["block"], clock["after_roundtable"], clock["rounds"], clock["total_rounds"]), ("2B", True, 1, 2))
            out = io.StringIO()
            print_repair_reminders(root, [LINK], clocks=clocks, stream=out)
            for needle in ("1/8 轮", "圆桌后", "总累计 2 轮"):
                self.assertIn(needle, out.getvalue())

    def test_hours_count_only_fail_to_pass_spans_and_list_wait_separately(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, day = Path(tmp), "2026-11-27"
            _write_run(root, "rev-1", "review", [(_iso(day, "10:00"), _iso(day, "10:10"), "FAIL"), (_iso(day, "10:30"), _iso(day, "10:40"), "PASS")])
            _write_run(root, "fix-1", "worker", [(_iso(day, "10:15"), _iso(day, "10:25"), "ok")])

            clocks, _ = collect_ticket_clocks(root, now=datetime.fromisoformat(_iso(day, "20:40")).timestamp())
            clock = clocks[("owner/repo", 696)]
            self.assertEqual(clock["phase"], "post-pass")
            self.assertAlmostEqual(clock["hours"], 0.5, places=2)
            self.assertAlmostEqual(clock["wait_hours"], 10.0, places=2)

            out = io.StringIO()
            print_repair_reminders(root, [LINK], clocks=clocks, stream=out)
            self.assertIn("0.50/3 小时", out.getvalue())
            self.assertIn("等待 10.00 小时", out.getvalue())
            self.assertNotIn("常规上限", out.getvalue())

            _write_run(root, "rev-2", "review", [(_iso(day, "20:30"), _iso(day, "20:40"), "FAIL")])
            clocks2, _ = collect_ticket_clocks(root, now=datetime.fromisoformat(_iso(day, "21:10")).timestamp())
            clock2 = clocks2[("owner/repo", 696)]
            self.assertEqual(clock2["phase"], "repair")
            self.assertAlmostEqual(clock2["hours"], 1.0, places=2)
            self.assertAlmostEqual(clock2["wait_hours"], 10.0, places=2)

    def test_note_block_and_new_segment_flags_drive_segmentation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, day, parser = Path(tmp), "2026-11-27", build_parser()
            _write_run(root, "rev-a", "review", [(_iso(day, "10:00"), _iso(day, "10:10"), "FAIL"), (_iso(day, "10:30"), _iso(day, "10:40"), "PASS")])
            _write_run(root, "fix-a", "worker", [(_iso(day, "10:15"), _iso(day, "10:25"), "ok")])

            cmd_note(parser.parse_args(["note", "--why", "开始块 2B", "--ticket", "owner/repo#696", "--block", "2B", "--runs-dir", str(root), "--parent", "sess-test"]))
            dec_file = root / "_plans" / "sess-test" / "decisions.jsonl"
            rec = json.loads(dec_file.read_text(encoding="utf-8").splitlines()[0])
            self.assertEqual(rec["block"], "2B")
            rec["ts"] = _iso(day, "12:00")
            dec_file.write_text(json.dumps(rec, ensure_ascii=False) + "\n", encoding="utf-8")

            _write_run(root, "rev-b", "review", [(_iso(day, "13:00"), _iso(day, "13:10"), "FAIL")])
            clocks, _ = collect_ticket_clocks(root, now=datetime.fromisoformat(_iso(day, "13:20")).timestamp())
            self.assertEqual((clocks[("owner/repo", 696)]["block"], clocks[("owner/repo", 696)]["rounds"]), ("2B", 0))

            cmd_note(parser.parse_args(["note", "--why", "圆桌收敛重开", "--ticket", "owner/repo#696", "--block", "2B", "--new-segment", "--runs-dir", str(root), "--parent", "sess-test"]))
            lines = dec_file.read_text(encoding="utf-8").splitlines()
            rec2 = json.loads(lines[-1])
            self.assertTrue(rec2["new_segment"])
            rec2["ts"] = _iso(day, "14:00")
            lines[-1] = json.dumps(rec2, ensure_ascii=False)
            dec_file.write_text("\n".join(lines) + "\n", encoding="utf-8")

            _write_run(root, "rev-b2", "review", [(_iso(day, "14:10"), _iso(day, "14:20"), "FAIL")], block="2B")
            clocks2, _ = collect_ticket_clocks(root, now=datetime.fromisoformat(_iso(day, "14:30")).timestamp())
            clock2 = clocks2[("owner/repo", 696)]
            self.assertEqual((clock2["block"], clock2["after_roundtable"], clock2["rounds"]), ("2B", True, 0))

    def test_spawn_block_arg_and_brief_fallback_metadata(self):
        parser = build_parser()
        a1 = parser.parse_args(["spawn", "--id", "w1", "--brief", "b.md", "--cwd", ".", "--why", "test", "--block", "1B"])
        a2 = parser.parse_args(["spawn", "--id", "w2", "--brief", "b.md", "--cwd", ".", "--why", "test"])
        kw = {"run_group": "worker", "run_title": "#696 work", "spec_data": None, "agent_name": "agy", "model_name": "gemini-4-hydrogen-high", "profile": None}
        self.assertEqual(build_spawn_metadata(a1, "## Goal\nWork", {"effort": "high"}, **kw)["block"], "1B")
        self.assertEqual(build_spawn_metadata(a2, "块: 2A\n## Goal\nWork", {"effort": "high"}, **kw)["block"], "2A")


if __name__ == "__main__":
    unittest.main()
