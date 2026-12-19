"""Tests for repair-turn diff classification, stream timing, long-test alerts, and review briefs."""

from argparse import Namespace
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

from agy_task import build_parser
from agy_task.commands import receipt_cmd
from agy_task.repair_clock import collect_ticket_clocks
from agy_task.repair_guard import append_repair_reminder, append_review_requirements
from agy_task.repair_diff import (
    capture_turn_baseline_state,
    compute_diff_numstat,
    format_diff_summary,
)
from agy_task.repair_metrics import (
    attach_turn_metrics,
    compute_test_timing,
    format_turn_metrics_lines,
)
from agy_task.spawn_checks import prepare_spawn
from agy_task.status import cmd_status

LINK = {"repo": "owner/repo", "number": 266}


def _init_git_repo(root: Path) -> Path:
    repo = root / "repo"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    for rel, text in [("src/a.py", "a = 1\n"), ("tests/test_a.py", "def test_a(): pass\n"),
                      ("benchmarks/b.py", "x = 1\n"), ("README.md", "hi\n")]:
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True)
    return repo


class TestRepairMetrics(unittest.TestCase):
    def setUp(self) -> None:
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.root = Path(holder.name)
        self.runs = self.root / "runs"
        self.runs.mkdir()

    def test_auto_commit_diff_and_dirty_baseline_marker(self) -> None:
        repo = _init_git_repo(self.root)
        (repo / "preexisting_notes.txt").write_text("".join(f"n{i}\n" for i in range(40)), encoding="utf-8")
        start_dirty_sha, is_dirty = capture_turn_baseline_state(repo)
        self.assertTrue(is_dirty)
        (repo / "src/a.py").write_text("a = 1\nb = 2\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "turn1"], check=True)
        end_sha = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
        dirty_diff = compute_diff_numstat(
            repo, start_dirty_sha, {"src": ["src/"], "tests": ["tests/"], "tools": ["benchmarks/"]},
            end_ref=end_sha, dirty_baseline=is_dirty,
        )
        self.assertTrue(dirty_diff["dirty_baseline"])
        self.assertIn("含上轮遗留改动，仅供参考", format_diff_summary(dirty_diff))

        clean_sha, is_clean_dirty = capture_turn_baseline_state(repo)
        self.assertFalse(is_clean_dirty)
        (repo / "src/a.py").write_text("".join(f"x_{i} = {i}\n" for i in range(161)), encoding="utf-8")
        (repo / "tests/test_new.py").write_text("def test_1():\n    assert True\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "turn2"], check=True)
        commit2 = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()

        turn_dir = self.runs / "w99" / "turns" / "001"
        turn_dir.mkdir(parents=True)
        stream_path = turn_dir / "stream.ndjson"
        stream_lines = [
            {"event": "step_update", "step_update": {"step_type": "tool", "step_index": 1, "tool_name": "run_command",
             "state": "DONE", "duration_seconds": 150.0, "tool_info": {"parameters": {"CommandLine": "cd . && uv run --project . pytest -q"}}}},
            {"event": "step_update", "step_update": {"step_type": "tool", "step_index": 2, "tool_name": "run_command",
             "state": "DONE", "duration_seconds": 30.0, "tool_info": {"parameters": {"CommandLine": "pytest -m exhaustive -q"}}}},
            {"event": "step_update", "step_update": {"step_type": "tool", "step_index": 3, "tool_name": "run_command",
             "state": "DONE", "duration_seconds": 30.0, "tool_info": {"parameters": {"CommandLine": "pytest -q & sleep 30"}}}},
            {"event": "step_update", "step_update": {"step_type": "tool", "step_index": 4, "tool_name": "run_command",
             "state": "DONE", "duration_seconds": 90.0, "tool_info": {"parameters": {"CommandLine": "pytest -k 'not exhaustive' -q"}}}},
            {"event": "step_update", "step_update": {"step_type": "tool", "step_index": 5, "tool_name": "run_command",
             "state": "DONE", "duration_seconds": 220.0, "tool_info": {"parameters": {"CommandLine": "tail --pid=1 && pgrep -af rehearsal"}}}},
        ]
        stream_path.write_text("\n".join(json.dumps(x) for x in stream_lines) + "\n", encoding="utf-8")
        payload = {"status": "SUCCESS", "exit_code": 0, "duration": 19000.0, "auto_commit": commit2,
                   "started_at": "2026-11-15T10:00:00+00:00", "ended_at": "2026-11-15T10:05:00+00:00",
                   "response": "done", "receipt": "conclusion: ok"}
        m = attach_turn_metrics(payload, cwd=repo, turn_dir=turn_dir, stream_path=stream_path,
                                start_sha=clean_sha, dirty_baseline=is_clean_dirty, agent="agy", phase="repair")
        self.assertEqual(m["diff"]["src"]["added"], 161)
        self.assertEqual(m["timing"]["test_seconds"], 270.0)
        self.assertEqual(m["timing"]["unknown_timing_commands"], 1)
        self.assertEqual(m["long_test_count"], 2)
        self.assertEqual(m["long_test_minutes"], 3.0)
        self.assertTrue((turn_dir / "repair_long_tests.json").is_file())
        self.assertTrue((self.runs / "w99" / "repair_long_tests.json").is_file())
        self.assertIn("⚠ 修复轮长测试 2 条 / 3.0 分钟", format_turn_metrics_lines(payload))

        # post-pass does NOT flag repair long tests.
        post_payload = dict(payload)
        pm = attach_turn_metrics(post_payload, cwd=repo, turn_dir=turn_dir, stream_path=stream_path,
                                 start_sha=clean_sha, dirty_baseline=False, agent="agy", phase="post-pass")
        self.assertEqual(pm["long_test_count"], 0)

        run_dir = self.runs / "w99"
        (run_dir / "run.json").write_text(json.dumps({"id": "w99", "group": "worker", "latest_status": "SUCCESS", "ticket_links": [LINK]}), encoding="utf-8")
        (turn_dir / "result.json").write_text(json.dumps(payload), encoding="utf-8")
        (run_dir / "result.json").write_text(json.dumps(payload), encoding="utf-8")
        raw_buf = io.BytesIO()
        rec_out = io.TextIOWrapper(raw_buf, encoding="utf-8")
        with redirect_stdout(rec_out):
            receipt_cmd.run(Namespace(id="w99", runs_dir=str(self.runs), response=False))
        rec_out.flush()
        rec_text = raw_buf.getvalue().decode("utf-8")
        self.assertIn("diff_metrics: src +161/-2(net +159)", rec_text)
        self.assertIn("⚠ 修复轮长测试 2 条 / 3.0 分钟", rec_text)

        st_out = io.StringIO()
        with redirect_stdout(st_out):
            cmd_status(Namespace(id="w99", runs_dir=str(self.runs), group=None, active=False, ticket=None, verbose=False))
        self.assertIn("⚠ 修复轮长测试 2 条 / 3.0 分钟", st_out.getvalue())

        grp_out = io.StringIO()
        with redirect_stdout(grp_out):
            cmd_status(Namespace(id=None, runs_dir=str(self.runs), group="worker", active=False, ticket=None, verbose=False))
        self.assertIn("⚠ 修复轮长测试 2 条 / 3.0 分钟", grp_out.getvalue())

        # Clock hours come strictly from review wall-clock intervals, NOT test minutes.
        r_fail = self.runs / "r1"
        (r_fail / "turns" / "001").mkdir(parents=True)
        (r_fail / "run.json").write_text(json.dumps({"group": "review", "agent": "codex", "model": "gpt-6.1-sol", "ticket_links": [LINK], "latest_status": "SUCCESS"}), encoding="utf-8")
        rres = {"started_at": "2026-11-15T10:00:00+00:00", "ended_at": "2026-11-15T10:06:00+00:00", "response": "VERDICT: FAIL", "status": "SUCCESS"}
        (r_fail / "turns" / "001" / "result.json").write_text(json.dumps(rres), encoding="utf-8")
        clocks, _ = collect_ticket_clocks(self.runs, now=1763201160.0)
        self.assertLess(clocks[("owner/repo", 266)]["hours"], 0.15)

    def test_standalone_threshold_17_flags_18s_not_16s_through_attach_turn_metrics(self) -> None:
        repo = _init_git_repo(self.root)
        (repo / ".coding-compass.toml").write_text("long_test_seconds = 17\n", encoding="utf-8")
        turn_dir = self.runs / "w17" / "turns" / "001"
        turn_dir.mkdir(parents=True)
        stream_path = turn_dir / "stream.ndjson"

        def write_stream(duration: float) -> None:
            stream_path.write_text(json.dumps({
                "event": "step_update",
                "step_update": {
                    "step_type": "tool", "step_index": 1, "tool_name": "run_command", "state": "DONE",
                    "duration_seconds": duration,
                    "tool_info": {"parameters": {"CommandLine": "pytest -q"}},
                },
            }) + "\n", encoding="utf-8")

        payload = {"status": "SUCCESS", "started_at": "2026-11-15T10:00:00+00:00",
                   "ended_at": "2026-11-15T10:05:00+00:00"}
        write_stream(18.0)
        metrics = attach_turn_metrics(
            payload, cwd=repo, turn_dir=turn_dir, stream_path=stream_path,
            start_sha=None, agent="agy", phase="repair",
        )
        self.assertEqual(metrics["long_test_count"], 1)
        self.assertIn("17s", metrics["long_tests"][0]["reasons"][0])

        turn_dir_16 = self.runs / "w17" / "turns" / "002"
        turn_dir_16.mkdir(parents=True)
        write_stream(16.0)
        payload_16 = {"status": "SUCCESS", "started_at": "2026-11-15T10:00:00+00:00",
                      "ended_at": "2026-11-15T10:05:00+00:00"}
        metrics_16 = attach_turn_metrics(
            payload_16, cwd=repo, turn_dir=turn_dir_16, stream_path=stream_path,
            start_sha=None, agent="agy", phase="repair",
        )
        self.assertEqual(metrics_16["long_test_count"], 0)

        review = self.runs / "r17"
        (review / "turns" / "001").mkdir(parents=True)
        (review / "run.json").write_text(json.dumps({
            "group": "review", "agent": "agy", "model": "gemini-4-neon-high",
            "ticket_links": [LINK], "latest_status": "SUCCESS",
        }), encoding="utf-8")
        (review / "turns" / "001" / "result.json").write_text(json.dumps({
            "started_at": "2026-11-15T10:00:00+00:00", "ended_at": "2026-11-15T10:06:00+00:00",
            "response": "VERDICT: FAIL", "status": "SUCCESS",
        }), encoding="utf-8")
        reminder = append_repair_reminder("hello", self.runs, [LINK], "worker", repo)
        self.assertIn("单条测试超过 17 秒", reminder)

    def test_codex_stream_pytest_summary_timing_and_mixed_unknown(self) -> None:
        repo = _init_git_repo(self.root)
        codex_dir = self.runs / "c1" / "turns" / "001"
        codex_dir.mkdir(parents=True)
        codex_stream = codex_dir / "stream.ndjson"
        events = [
            {"type": "item.completed", "item": {"id": "1", "type": "command_execution", "command": "pytest -q",
             "aggregated_output": "12 passed, 1 skipped in 420.50s (0:07:00)\n", "exit_code": 0}},
            {"type": "item.completed", "item": {"id": "2", "type": "command_execution", "command": "pytest -q & sleep 30",
             "aggregated_output": "2 passed in 0.20s\n", "exit_code": 0}},
            {"type": "item.completed", "item": {"id": "3", "type": "command_execution", "command": "pytest test_x.py",
             "aggregated_output": "", "exit_code": 0}},
            {"type": "item.completed", "item": {"id": "4", "type": "command_execution", "command": "/bin/bash -lc 'pytest test_app.py -m exhaustive'",
             "aggregated_output": "1 passed in 10.00s\n", "exit_code": 0}},
        ]
        codex_stream.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")
        payload = {"status": "SUCCESS", "started_at": "2026-11-15T10:00:00+00:00", "ended_at": "2026-11-15T10:10:00+00:00"}
        cm = attach_turn_metrics(payload, cwd=repo, turn_dir=codex_dir, stream_path=codex_stream, start_sha=None, agent="codex", phase="repair")
        self.assertEqual(cm["timing"]["test_seconds"], 430.5)
        self.assertEqual(cm["timing"]["unknown_timing_commands"], 2)
        self.assertEqual(cm["long_test_count"], 2)
        self.assertEqual(cm["long_test_minutes"], 7.2)
        self.assertTrue(any("带 -m exhaustive" in item["reasons"] for item in cm["long_tests"]))
        self.assertIn("⚠ 修复轮长测试 2 条 / 7.2 分钟", format_turn_metrics_lines(payload))

        # Full-suite entry points (run_full.py, unittest discover) are timed & alerted; echo/rg text is ignored; unknown custom test stays unknown.
        agy_stream = codex_dir / "suite_cases.ndjson"
        agy_events = [
            {"event": "step_update", "step_update": {"step_type": "tool", "step_index": 1, "tool_name": "run_command",
             "state": "DONE", "duration_seconds": 150.0, "tool_info": {"parameters": {"CommandLine": "python3 skills/coding-compass/tests/run_full.py"}}}},
            {"event": "step_update", "step_update": {"step_type": "tool", "step_index": 2, "tool_name": "run_command",
             "state": "DONE", "duration_seconds": 25.0, "tool_info": {"parameters": {"CommandLine": "python3 -m unittest discover -s tests"}}}},
            {"event": "step_update", "step_update": {"step_type": "tool", "step_index": 3, "tool_name": "run_command",
             "state": "DONE", "duration_seconds": 5.0, "tool_info": {"parameters": {"CommandLine": 'echo "agy-task.py full-suite" && rg "run_full.py" docs'}}}},
            {"event": "step_update", "step_update": {"step_type": "tool", "step_index": 4, "tool_name": "run_command",
             "state": "DONE", "duration_seconds": 1.67, "tool_info": {"parameters": {"CommandLine": "python3 skills/coding-compass/scripts/agy-task.py heavy-job run --help && python3 skills/coding-compass/scripts/agy-task.py full-suite --help"}}}},
            {"event": "step_update", "step_update": {"step_type": "tool", "step_index": 5, "tool_name": "run_command",
             "state": "DONE", "duration_seconds": 2.0, "tool_info": {"parameters": {"CommandLine": "pytest --collect-only -m exhaustive && pytest --version"}}}},
        ]
        agy_stream.write_text("\n".join(json.dumps(x) for x in agy_events) + "\n", encoding="utf-8")
        apayload = {"status": "SUCCESS", "started_at": "2026-11-15T10:00:00+00:00", "ended_at": "2026-11-15T10:05:00+00:00"}
        am = attach_turn_metrics(apayload, cwd=repo, turn_dir=codex_dir, stream_path=agy_stream, start_sha=None, agent="agy", phase="repair")
        self.assertEqual(am["timing"]["test_seconds"], 175.0)
        self.assertEqual(am["timing"]["test_commands"], 2)
        self.assertEqual(am["long_test_count"], 2)

        unk_custom = codex_dir / "custom_unk.ndjson"
        unk_custom.write_text(json.dumps({"event": "step_update", "step_update": {
            "step_type": "tool", "step_index": 1, "tool_name": "run_command", "state": "DONE", "duration_seconds": 40.0,
            "tool_info": {"parameters": {"CommandLine": "./run_rehearsal.sh"}},
        }}) + "\n", encoding="utf-8")
        unk_res = compute_test_timing(unk_custom, payload["started_at"], payload["ended_at"], "agy", ["rehearsal"])
        self.assertIsNone(unk_res["test_seconds"])
        self.assertEqual(unk_res["unknown_timing_commands"], 1)

        # No summary and mixed -> timing unknown.
        only_mixed = codex_dir / "mixed.ndjson"
        only_mixed.write_text(json.dumps(events[1]) + "\n", encoding="utf-8")
        unk = compute_test_timing(only_mixed, payload["started_at"], payload["ended_at"], "codex", ["pytest"])
        self.assertIsNone(unk["test_minutes"])
        self.assertIn("未知", format_turn_metrics_lines({"turn_metrics": {"timing": unk}})[0])

    def test_review_and_spawn_brief_order_and_idempotency(self) -> None:
        repo = _init_git_repo(self.root)
        (repo / "src/a.py").write_text("a = 1\nb = 2\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "commit", "-am", "feat", "-q"], check=True)
        rev_brief = self.root / "review_brief.md"
        rev_brief.write_text("## Goal\nReview patch.\nTemp dir: /tmp/rev/\n", encoding="utf-8")
        args = build_parser().parse_args([
            "spawn", "--id", "r-test", "--brief", str(rev_brief), "--cwd", str(repo),
            "--runs-dir", str(self.runs), "--why", "review", "--group", "review",
            "--agent", "codex", "--no-account-check",
        ])
        prep = prepare_spawn(args)
        self.assertIn("回退基线", prep.prompt)
        self.assertLess(prep.prompt.index("## 审查附加要求"), prep.prompt.index("VERDICT: PASS"))
        self.assertEqual(append_review_requirements(prep.prompt, repo), prep.prompt)

        rdir = self.runs / "r1"
        (rdir / "turns" / "001").mkdir(parents=True)
        (rdir / "run.json").write_text(json.dumps({"group": "review", "agent": "codex", "model": "gpt-6.1-sol", "ticket_links": [LINK], "latest_status": "SUCCESS"}), encoding="utf-8")
        res = {"started_at": "2026-11-15T10:10:00+00:00", "ended_at": "2026-11-15T10:12:00+00:00", "response": "VERDICT: FAIL", "status": "SUCCESS"}
        (rdir / "turns" / "001" / "result.json").write_text(json.dumps(res), encoding="utf-8")
        w_brief = self.root / "w_brief.md"
        w_brief.write_text("## Goal\nFix.\nTemp dir: /tmp/w/\n", encoding="utf-8")
        prep_w = prepare_spawn(build_parser().parse_args([
            "spawn", "--id", "w2", "--brief", str(w_brief), "--cwd", str(repo),
            "--runs-dir", str(self.runs), "--ticket", "owner/repo#266",
            "--why", "fix", "--group", "worker", "--agent", "codex", "--no-account-check",
        ]))
        reminded = append_repair_reminder(prep_w.prompt, self.runs, [LINK], "worker", repo)
        self.assertLess(reminded.index("## 修复轮约束"), reminded.index("Reply contract:"))


if __name__ == "__main__":
    unittest.main()
