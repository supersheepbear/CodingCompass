"""Synthetic tests for agent-stats requests, usage, report, unified filters, and mtime pre-filtering."""

from __future__ import annotations

import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

TESTS_DIR = Path(__file__).resolve().parent
SCRIPTS_DIR = TESTS_DIR.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from agy_task.agent_stats import collect_runs  # noqa: E402
from agy_task.agent_stats_requests import collect_requests, format_requests_table  # noqa: E402
from agy_task.agent_stats_usage import build_report, format_report, format_usage_table, parse_by_dims, summarize_usage  # noqa: E402

_SPEC = importlib.util.spec_from_file_location("agent_stats_cli", SCRIPTS_DIR / "agent-stats.py")
assert _SPEC and _SPEC.loader
agent_stats_cli = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(agent_stats_cli)


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")


class TestAgentStatsQueries(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="test_agent_stats_q_"))
        self.runs_dir = self.tmp / "runs"
        self.codex_dir = self.tmp / "codex"
        self.cc_dir = self.tmp / "commandcode"
        self.brain_dir = self.tmp / "brain"
        for d in (self.runs_dir, self.codex_dir, self.cc_dir, self.brain_dir):
            d.mkdir()

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_requests_per_agent_compaction_transcript_and_errors(self) -> None:
        # 1. Codex: token_usage_record followed by compacted (real log order) + tool call timing
        cid_cx = "11111111-1111-1111-1111-111111111111"
        _write_json(self.runs_dir / "r_cx" / "run.json", {
            "run_id": "r_cx", "agent": "codex", "model": "gpt-6.2-sol",
            "created_at": "2026-11-19T05:00:00+00:00", "conversation_id": cid_cx, "provider": "openai",
        })
        _write_jsonl(self.codex_dir / "sessions" / "2026" / "11" / "19" / f"rollout-2026-{cid_cx}.jsonl", [
            {"timestamp": "2026-11-19T05:00:00.000Z", "type": "turn_context", "payload": {"model": "gpt-6.2-sol"}},
            {"timestamp": "2026-11-19T05:00:10.000Z", "type": "token_usage_record", "payload": {"usage": {"input_tokens": 500, "cached_input_tokens": 400, "output_tokens": 100}}},
            {"timestamp": "2026-11-19T05:00:10.010Z", "type": "compacted", "payload": {}},
            {"timestamp": "2026-11-19T05:00:11.000Z", "type": "response_item", "payload": {"type": "function_call", "call_id": "c1"}},
            {"timestamp": "2026-11-19T05:00:15.000Z", "type": "response_item", "payload": {"type": "function_call_output", "call_id": "c1"}},
            {"timestamp": "2026-11-19T05:00:25.000Z", "type": "token_usage_record", "payload": {"usage": {"input_tokens": 300, "cached_input_tokens": 200, "output_tokens": 50}}},
        ])

        # 2. agy: transcript.jsonl provides created_at aligned by step_index
        cid_agy = "agy-conv-1"
        _write_json(self.runs_dir / "r_agy" / "run.json", {
            "run_id": "r_agy", "agent": "agy", "model": "gemini-4-hydrogen-high",
            "created_at": "2026-11-19T06:00:00+00:00", "conversation_id": cid_agy,
        })
        _write_jsonl(self.runs_dir / "r_agy" / "turns" / "001" / "stream.ndjson", [
            {"event": "step_update", "step_update": {"step_index": 1, "step_type": "agent_response", "state": "DONE", "duration_seconds": 4.2, "usage": {"input_tokens": 100, "output_tokens": 50, "cache_read_tokens": 200}}},
        ])
        _write_jsonl(self.brain_dir / cid_agy / ".system_generated" / "logs" / "transcript.jsonl", [
            {"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-11-19T06:00:01Z"},
        ])

        # 3. commandcode: stream + session jsonl (Turn-1 duration, Turn-2 None, stream_restart & run_error)
        cid_cc = "cc-conv-1"
        _write_json(self.runs_dir / "r_cc" / "run.json", {
            "run_id": "r_cc", "agent": "commandcode", "model": "deepseek/deepseek-v4.1-flash",
            "created_at": "2026-11-19T04:00:00+00:00", "conversation_id": cid_cc,
        })
        _write_jsonl(self.runs_dir / "r_cc" / "turns" / "001" / "stream.ndjson", [
            {"type": "event", "event": {"type": "model_request_end", "usage": {"inputTokens": 200, "outputTokens": 40, "cacheReadTokens": 100}}},
            {"type": "event", "event": {"type": "stream_restart", "attempt": 1}},
            {"type": "event", "event": {"type": "model_request_end", "usage": {"inputTokens": 300, "outputTokens": 60, "cacheReadTokens": 200}}},
            {"type": "event", "event": {"type": "run_error", "error": {"name": "TransportError", "message": "dropped"}}},
        ])
        _write_jsonl(self.cc_dir / "projects" / "p" / f"{cid_cc}.jsonl", [
            {"type": "session", "id": cid_cc, "timestamp": "2026-11-19T04:00:00Z"},
            {"type": "message", "timestamp": "2026-11-19T04:00:01Z", "message": {"role": "user", "meta": {"createdAt": 1795060800000}}},
            {"type": "message", "timestamp": "2026-11-19T04:00:06Z", "message": {"role": "assistant", "meta": {"createdAt": 1795060805000}}, "usage": {"inputTokens": 200, "outputTokens": 40, "cacheReadTokens": 100}},
            {"type": "message", "timestamp": "2026-11-19T04:00:20Z", "message": {"role": "assistant", "meta": {"createdAt": 1795060820000}}, "usage": {"inputTokens": 300, "outputTokens": 60, "cacheReadTokens": 200}},
        ])

        reqs = collect_requests(
            since="all", runs_dir=self.runs_dir, codex_dir=self.codex_dir,
            commandcode_dir=self.cc_dir, brain_dir=self.brain_dir,
        )
        self.assertEqual(len(reqs), 6)
        cx_reqs = [r for r in reqs if r["run_id"] == "r_cx"]
        self.assertEqual(len(cx_reqs), 2)
        self.assertEqual((cx_reqs[0]["compacted"], cx_reqs[1]["compacted"]), (False, True))
        self.assertAlmostEqual(cx_reqs[0]["duration_seconds"], 10.0)
        self.assertAlmostEqual(cx_reqs[1]["duration_seconds"], 10.0)

        agy_reqs = [r for r in reqs if r["run_id"] == "r_agy"]
        self.assertEqual(len(agy_reqs), 1)
        self.assertEqual(agy_reqs[0]["timestamp"], "2026-11-19T06:00:01+00:00")
        self.assertEqual((agy_reqs[0]["input_tokens"], agy_reqs[0]["cached_tokens"]), (300, 200))
        self.assertLessEqual(agy_reqs[0]["cached_tokens"], agy_reqs[0]["input_tokens"])
        self.assertIsNone(agy_reqs[0]["compacted"])

        cc_reqs = [r for r in reqs if r["run_id"] == "r_cc"]
        self.assertEqual(len(cc_reqs), 3)
        by_err = {r["error"]: r for r in cc_reqs}
        self.assertIn("TransportError: dropped", by_err)
        self.assertEqual(by_err["stream_restart#1"]["duration_seconds"], None)
        self.assertAlmostEqual(by_err[None]["duration_seconds"], 5.0)
        self.assertIn("无", format_requests_table(reqs))

    def test_usage_multidim_mixed_cache_hit_tok_s_and_status_counts(self) -> None:
        runs = [
            {"id": "a1", "agent": "agy", "model": "m-agy", "channel": None, "started_at": "2026-11-19T12:00:00+00:00", "request_count": 10, "input_tokens": 400, "output_tokens": 50, "cached_tokens": 300, "output_tok_per_sec": 20.0, "status": "SUCCESS"},
            {"id": "c1", "agent": "codex", "model": "m-cx", "channel": "official", "started_at": "2026-11-19T13:00:00+00:00", "request_count": 5, "input_tokens": 600, "output_tokens": 80, "cached_tokens": 300, "output_tok_per_sec": 10.0, "status": "ERROR"},
            {"id": "c2", "agent": "codex", "model": "m-cx", "channel": "official", "started_at": "2026-11-19T14:00:00+00:00", "request_count": 2, "input_tokens": None, "output_tokens": None, "cached_tokens": None, "output_tok_per_sec": None, "status": "STOPPED"},
        ]
        u_day = summarize_usage(runs, by_dims=parse_by_dims("day"))
        self.assertEqual(len(u_day["groups"]), 1)
        g = u_day["groups"][0]
        self.assertEqual((g["run_count"], g["request_count"]), (3, 17))
        self.assertEqual((g["success_count"], g["failed_count"], g["stopped_count"]), (1, 1, 1))
        self.assertAlmostEqual(g["cache_hit_rate"], 0.6)
        self.assertAlmostEqual(g["tok_s_median"], 15.0)
        self.assertAlmostEqual(g["tok_s_p90"], 19.0)

        u_dm = summarize_usage(runs, by_dims=parse_by_dims("day,model"))
        self.assertEqual(len(u_dm["groups"]), 2)
        rendered = format_usage_table(u_dm)
        self.assertIn("缓存命中", rendered)
        self.assertIn("tok/s(中位/P90)", rendered)

        u_wk = summarize_usage(runs, by_dims=parse_by_dims("week,agent,channel"))
        self.assertEqual(len(u_wk["groups"]), 2)
        with self.assertRaises(ValueError):
            parse_by_dims("day,unknown")

    def test_agy_large_cache_read_normalizes_input_above_cache(self) -> None:
        # Regression: raw agy input_tokens (uncached delta) can be 35x smaller than cache_read_tokens.
        run_dir = self.runs_dir / "agy_big_cache"
        _write_json(run_dir / "run.json", {
            "run_id": "agy_big_cache", "agent": "agy", "model": "gemini-4-hydrogen-high",
            "created_at": "2026-11-19T05:00:00+00:00",
        })
        _write_jsonl(run_dir / "turns" / "001" / "stream.ndjson", [
            {"event": "step_update", "step_update": {"step_index": 1, "step_type": "agent_response", "state": "DONE", "duration_seconds": 5.0, "usage": {"input_tokens": 1000, "output_tokens": 250, "cache_read_tokens": 35000}}},
        ])
        _write_json(run_dir / "turns" / "001" / "result.json", {
            "status": "SUCCESS", "exit_code": 0, "duration": 5.0, "started_at": "2026-11-19T05:00:00+00:00",
        })
        runs = collect_runs(since="all", runs_dir=self.runs_dir, codex_dir=self.codex_dir, commandcode_dir=self.cc_dir)
        self.assertEqual(len(runs), 1)
        self.assertEqual((runs[0]["input_tokens"], runs[0]["cached_tokens"]), (36000, 35000))
        self.assertLessEqual(runs[0]["cached_tokens"], runs[0]["input_tokens"])
        self.assertAlmostEqual(runs[0]["cache_hit_rate"], 35000 / 36000)

        usage = summarize_usage(runs, by_dims=("model",))
        ug = usage["groups"][0]
        self.assertLessEqual(ug["cached_tokens"], ug["input_tokens"])
        self.assertAlmostEqual(ug["cache_hit_rate"], 35000 / 36000)
        self.assertAlmostEqual(ug["tok_s_median"], 50.0)
        self.assertAlmostEqual(ug["tok_s_p90"], 50.0)

        reqs = collect_requests(since="all", runs_dir=self.runs_dir, codex_dir=self.codex_dir, commandcode_dir=self.cc_dir, brain_dir=self.brain_dir)
        self.assertEqual((reqs[0]["input_tokens"], reqs[0]["cached_tokens"]), (36000, 35000))
        self.assertLessEqual(reqs[0]["cached_tokens"], reqs[0]["input_tokens"])

    def test_commandcode_usage_matches_runs_tok_s_with_tool_duration(self) -> None:
        # Reproduces Sol probe_usage_consistency.py: usage must deduct tool duration just like runs.
        cid = "c1"
        run_dir = self.runs_dir / "cc_cons"
        _write_json(run_dir / "run.json", {
            "run_id": "cc_cons", "agent": "commandcode", "model": "m", "provider": "p",
            "conversation_id": cid, "created_at": "2026-11-19T05:00:00+00:00",
        })
        _write_jsonl(run_dir / "turns" / "001" / "stream.ndjson", [
            {"type": "event", "sessionId": cid, "event": {"type": "model_request_end", "model": "m", "usage": {"inputTokens": 100, "outputTokens": 100, "cacheReadTokens": 50}}},
            {"type": "event", "sessionId": cid, "event": {"type": "tool_completed", "toolCallId": "t1", "durationMs": 5000}},
        ])
        _write_json(run_dir / "turns" / "001" / "result.json", {
            "status": "SUCCESS", "exit_code": 0, "duration": 20.0, "started_at": "2026-11-19T05:00:00+00:00",
        })
        _write_jsonl(self.cc_dir / "projects" / "p" / f"{cid}.jsonl", [
            {"type": "session", "timestamp": "2026-11-19T05:00:00Z"},
            {"type": "message", "message": {"role": "assistant"}, "usage": {"inputTokens": 100, "outputTokens": 100, "cacheReadTokens": 50}},
        ])
        out_runs, out_usage = io.StringIO(), io.StringIO()
        common = ["--since", "all", "--json", "--runs-dir", str(self.runs_dir), "--codex-dir", str(self.codex_dir), "--commandcode-dir", str(self.cc_dir)]
        with patch("sys.stdout", out_runs):
            self.assertEqual(agent_stats_cli.main(["runs", *common]), 0)
        with patch("sys.stdout", out_usage):
            self.assertEqual(agent_stats_cli.main(["usage", *common]), 0)
        run_tok_s = json.loads(out_runs.getvalue())["runs"][0]["output_tok_per_sec"]
        usage_tok_s = json.loads(out_usage.getvalue())["groups"][0]["tok_s_median"]
        self.assertAlmostEqual(run_tok_s, 100.0 / 15.0)
        self.assertAlmostEqual(usage_tok_s, run_tok_s)

    def test_commandcode_usage_falls_back_to_stream_when_session_usage_empty(self) -> None:
        # Reproduces Sol probe_usage_fallback.py: empty usage in session jsonl falls back to stream.ndjson.
        cid = "c1"
        run_dir = self.runs_dir / "cc_fb"
        _write_json(run_dir / "run.json", {
            "run_id": "cc_fb", "agent": "commandcode", "model": "m", "provider": "p",
            "conversation_id": cid, "created_at": "2026-11-19T05:00:00+00:00",
        })
        _write_jsonl(run_dir / "turns" / "001" / "stream.ndjson", [
            {"type": "event", "sessionId": cid, "event": {"type": "model_request_end", "model": "m", "usage": {"inputTokens": 100, "outputTokens": 100, "cacheReadTokens": 50}}},
        ])
        _write_json(run_dir / "turns" / "001" / "result.json", {
            "status": "SUCCESS", "exit_code": 0, "duration": 20.0, "started_at": "2026-11-19T05:00:00+00:00",
        })
        _write_jsonl(self.cc_dir / "projects" / "p" / f"{cid}.jsonl", [
            {"type": "session", "timestamp": "2026-11-19T05:00:00Z"},
            {"type": "message", "message": {"role": "assistant"}, "usage": {}},
        ])
        out_usage = io.StringIO()
        with patch("sys.stdout", out_usage):
            self.assertEqual(agent_stats_cli.main([
                "usage", "--since", "all", "--json",
                "--runs-dir", str(self.runs_dir), "--codex-dir", str(self.codex_dir), "--commandcode-dir", str(self.cc_dir),
            ]), 0)
        grp = json.loads(out_usage.getvalue())["groups"][0]
        self.assertEqual((grp["input_tokens"], grp["output_tokens"], grp["cached_tokens"]), (100, 100, 50))

    def test_report_window_labels_reflect_since_argument(self) -> None:
        out_txt, out_json = io.StringIO(), io.StringIO()
        base = ["report", "--since", "30d", "--runs-dir", str(self.runs_dir), "--codex-dir", str(self.codex_dir), "--commandcode-dir", str(self.cc_dir)]
        with patch("sys.stdout", out_txt):
            self.assertEqual(agent_stats_cli.main(base), 0)
        with patch("sys.stdout", out_json):
            self.assertEqual(agent_stats_cli.main([*base, "--json"]), 0)
        txt = out_txt.getvalue()
        self.assertIn("30d", txt)
        self.assertIn("30 天", txt)
        self.assertNotIn("7d", txt)
        self.assertNotIn("近 7 天", txt)
        payload = json.loads(out_json.getvalue())
        self.assertEqual(payload["window_label"], "30d")
        self.assertIn("totals_window", payload)
        self.assertNotIn("totals_7d", payload)

    def test_report_anomalies_unified_filters_and_mtime_prefilter(self) -> None:
        now_dt = "2026-11-19T12:00:00+00:00"
        runs_7d = [
            {"id": f"ok{i}", "agent": "codex", "model": "gpt-6.2-sol", "channel": "official", "started_at": f"2026-11-1{i+3}T10:00:00+00:00", "duration_seconds": 100.0, "request_count": 10, "input_tokens": 1000, "output_tokens": 3000, "cached_tokens": 900, "cache_hit_rate": 0.9, "output_tok_per_sec": 30.0, "compacted_count": 0, "status": "SUCCESS", "exit_code": 0, "error_type": None}
            for i in range(3)
        ] + [
            {"id": "slow_cmp", "agent": "codex", "model": "gpt-6.2-sol", "channel": "official", "started_at": "2026-11-19T10:00:00+00:00", "duration_seconds": 500.0, "request_count": 40, "input_tokens": 2000, "output_tokens": 5000, "cached_tokens": 1500, "cache_hit_rate": 0.75, "output_tok_per_sec": 12.0, "compacted_count": 8, "status": "ERROR", "exit_code": 6, "error_type": "TransportError"},
        ]
        from agy_task.agent_stats_streams import parse_iso_timestamp
        rep = build_report(runs_7d, now=parse_iso_timestamp(now_dt))
        self.assertEqual(rep["totals_24h"]["run_count"], 1)
        self.assertEqual(rep["totals_window"]["run_count"], 4)
        self.assertAlmostEqual(rep["totals_24h"]["tok_s_median"], 12.0)
        self.assertAlmostEqual(rep["totals_window"]["tok_s_median"], 30.0)
        self.assertAlmostEqual(rep["totals_window"]["tok_s_p90"], 30.0)
        self.assertEqual(len(rep["anomalies"]), 1)
        reasons = " ".join(rep["anomalies"][0]["reasons"])
        self.assertIn("高压缩(8次)", reasons)
        self.assertIn("偏慢", reasons)
        self.assertIn("失败/ERROR(6)", reasons)
        self.assertIn("== 总用量对比 ==", format_report(rep))

        # mtime pre-filter: stale run.json with invalid JSON is skipped without failing when --since 24h is used
        stale_dir = self.runs_dir / "stale_bad"
        stale_dir.mkdir()
        stale_rj = stale_dir / "run.json"
        stale_rj.write_text("{corrupt json", encoding="utf-8")
        old_ts = time.time() - 10 * 86400
        os.utime(stale_rj, (old_ts, old_ts))

        _write_json(self.runs_dir / "fresh_r" / "run.json", {
            "run_id": "fresh_r", "agent": "agy", "model": "gemini-4-neon-high",
            "channel": "paid", "created_at": "2026-11-19T05:00:00+00:00",
        })
        _write_json(self.runs_dir / "fresh_r" / "turns" / "001" / "result.json", {
            "status": "SUCCESS", "exit_code": 0, "duration": 10.0,
            "started_at": "2026-11-19T05:00:00+00:00", "usage": {"input_tokens": 50, "output_tokens": 100, "cache_read_tokens": 50},
        })
        got = collect_runs(
            since="24h", until="2026-11-19T06:00:00+00:00", channel="paid", run_id="fresh_r",
            runs_dir=self.runs_dir, codex_dir=self.codex_dir, commandcode_dir=self.cc_dir,
            now=parse_iso_timestamp(now_dt),
        )
        self.assertEqual([r["id"] for r in got], ["fresh_r"])

        out = io.StringIO()
        with patch("sys.stdout", out):
            rc = agent_stats_cli.main([
                "usage", "--since", "all", "--by", "day,model", "--channel", "paid", "--run", "fresh_r", "--json",
                "--runs-dir", str(self.runs_dir), "--codex-dir", str(self.codex_dir), "--commandcode-dir", str(self.cc_dir),
            ])
        self.assertEqual(rc, 0)
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["groups"][0]["run_count"], 1)

    def test_opencode_cli_subcommands_runs_requests_usage_and_report(self) -> None:
        run_dir = self.runs_dir / "oc_cli"
        _write_json(run_dir / "run.json", {
            "run_id": "oc_cli", "agent": "opencode", "model": "relay/deepseek-v4.1-flash",
            "created_at": "2026-11-21T10:00:00+00:00",
        })
        (run_dir / "opencode-key-label.txt").write_text("acct5\n", encoding="utf-8")
        _write_jsonl(run_dir / "turns" / "001" / "stream.ndjson", [
            {"type": "step_start", "timestamp": 1795306087000, "sessionID": "ses_cli", "part": {"type": "step-start"}},
            {"type": "tool_use", "timestamp": 1795306088000, "sessionID": "ses_cli", "part": {
                "type": "tool", "tool": "read", "callID": "c1",
                "state": {"status": "completed", "time": {"start": 1795306087500, "end": 1795306088500}},
            }},
            {"type": "step_finish", "timestamp": 1795306090000, "sessionID": "ses_cli", "part": {
                "type": "step-finish", "reason": "stop",
                "tokens": {"input": 500, "output": 120, "reasoning": 30, "cache": {"read": 1500}}, "cost": 0,
            }},
        ])
        _write_json(run_dir / "turns" / "001" / "result.json", {
            "status": "SUCCESS", "exit_code": 0, "duration": 6.0, "started_at": "2026-11-21T10:00:00+00:00",
        })
        common = [
            "--since", "all", "--agent", "opencode", "--runs-dir", str(self.runs_dir),
            "--codex-dir", str(self.codex_dir), "--commandcode-dir", str(self.cc_dir),
        ]
        for cmd in ("runs", "requests", "usage", "report"):
            out_json, out_txt = io.StringIO(), io.StringIO()
            with patch("sys.stdout", out_json):
                self.assertEqual(agent_stats_cli.main([cmd, *common, "--json"]), 0)
            with patch("sys.stdout", out_txt):
                self.assertEqual(agent_stats_cli.main([cmd, *common]), 0)
            self.assertIn("relay/deepseek-v4.1-flash", out_txt.getvalue())
            data = json.loads(out_json.getvalue())
            if cmd == "requests":
                self.assertEqual(len(data["requests"]), 1)
                self.assertEqual(data["requests"][0]["channel"], "opencode:acct5")
                self.assertAlmostEqual(data["requests"][0]["duration_seconds"], 2.0)
                self.assertEqual((data["requests"][0]["input_tokens"], data["requests"][0]["output_tokens"], data["requests"][0]["cached_tokens"]), (2000, 150, 1500))
            elif cmd == "report":
                self.assertEqual(len(data["models"]), 1)
                m = data["models"][0]
                self.assertEqual((m["agent"], m["model"], m["channel"], m["run_count"]), ("opencode", "relay/deepseek-v4.1-flash", "opencode:acct5", 1))
                self.assertAlmostEqual(m["tok_s_median"], 30.0)
                self.assertAlmostEqual(m["cache_hit_median"], 0.75)


if __name__ == "__main__":
    unittest.main()
