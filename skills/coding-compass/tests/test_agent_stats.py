"""Synthetic unit and CLI tests for agent-stats.py (never touches real user logs)."""

from __future__ import annotations

import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

TESTS_DIR = Path(__file__).resolve().parent
SCRIPTS_DIR = TESTS_DIR.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from agy_task.agent_stats import collect_runs  # noqa: E402
from agy_task.agent_stats_report import format_runs_table, format_summary_table, summarize_runs  # noqa: E402

_SPEC = importlib.util.spec_from_file_location("agent_stats_cli", SCRIPTS_DIR / "agent-stats.py")
assert _SPEC and _SPEC.loader
agent_stats_cli = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(agent_stats_cli)


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


class TestAgentStats(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="test_agent_stats_"))
        self.runs_dir = self.tmp / "runs"
        self.codex_dir = self.tmp / "codex"
        self.cc_dir = self.tmp / "commandcode"
        self.runs_dir.mkdir()
        self.codex_dir.mkdir()
        self.cc_dir.mkdir()

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_codex_failover_rollout_merges_overlapping_tools_and_channel(self) -> None:
        cid = "01a1f251-1e4a-7e23-87af-884f25b3d0d1"
        run_dir = self.runs_dir / "rv_codex"
        _write_json(run_dir / "run.json", {
            "run_id": "rv_codex", "agent": "codex", "model": "gpt-6.2-sol",
            "created_at": "2026-11-19T05:00:00+00:00", "latest_status": "SUCCESS",
            "conversation_id": None, "provider": "openai", "account": "acct_1",
        })
        _write_jsonl(run_dir / "turns" / "001" / "stream.ndjson", [{"type": "thread.started", "thread_id": cid}])
        _write_json(run_dir / "turns" / "001" / "result.json", {
            "status": "SUCCESS", "exit_code": 0, "duration": 100.0,
            "started_at": "2026-11-19T05:00:00+00:00", "ended_at": "2026-11-19T05:01:40+00:00",
        })
        home_id = "aaaa1111bbbb2222cccc3333dddd4444"
        _write_jsonl(self.codex_dir / "failover" / "log.jsonl", [{
            "run_id": home_id, "action": "pick", "channel": "official", "account_ref": "acct_1",
            "ts": "2026-11-19T05:00:00Z",
        }])
        rollout = self.codex_dir / "failover" / "state" / "homes" / f"{home_id}-1" / "sessions" / "2026" / "11" / "19" / f"rollout-2026-11-19T00-00-00-{cid}.jsonl"
        _write_jsonl(rollout, [
            {"timestamp": "2026-11-19T05:00:00.000Z", "type": "session_meta", "payload": {"session_id": cid, "model_provider": "openai"}},
            {"timestamp": "2026-11-19T05:00:10.000Z", "type": "response_item", "payload": {"type": "function_call", "call_id": "c1"}},
            {"timestamp": "2026-11-19T05:00:15.000Z", "type": "response_item", "payload": {"type": "function_call", "call_id": "c2"}},
            {"timestamp": "2026-11-19T05:00:20.000Z", "type": "response_item", "payload": {"type": "function_call_output", "call_id": "c1"}},
            {"timestamp": "2026-11-19T05:00:25.000Z", "type": "response_item", "payload": {"type": "function_call_output", "call_id": "c2"}},
            {"timestamp": "2026-11-19T05:00:50.000Z", "type": "compacted", "payload": {}},
            {"timestamp": "2026-11-19T05:00:55.000Z", "type": "token_usage_record", "payload": {"usage": {"input_tokens": 600, "cached_input_tokens": 450, "output_tokens": 170}}},
            {"timestamp": "2026-11-19T05:01:40.000Z", "type": "token_usage_record", "payload": {"usage": {"input_tokens": 400, "cached_input_tokens": 350, "output_tokens": 170}}},
        ])
        runs = collect_runs(since="all", runs_dir=self.runs_dir, codex_dir=self.codex_dir, commandcode_dir=self.cc_dir)
        self.assertEqual(len(runs), 1)
        r = runs[0]
        self.assertEqual(r["channel"], "official")
        self.assertEqual(r["request_count"], 2)
        self.assertEqual((r["input_tokens"], r["output_tokens"], r["cached_tokens"]), (1000, 340, 800))
        self.assertAlmostEqual(r["cache_hit_rate"], 0.8)
        self.assertAlmostEqual(r["tool_seconds"], 15.0)
        self.assertAlmostEqual(r["tool_time_ratio"], 0.15)
        self.assertAlmostEqual(r["output_tok_per_sec"], 340.0 / 85.0)
        self.assertEqual(r["compacted_count"], 1)
        self.assertEqual((r["status"], r["exit_code"]), ("SUCCESS", 0))

    def test_codex_resumed_multiturn_excludes_idle_gaps_from_tok_s(self) -> None:
        cid = "01a1f251-1e4a-7e23-87af-884f25b3d0d2"
        run_dir = self.runs_dir / "rv_codex_idle"
        _write_json(run_dir / "run.json", {
            "run_id": "rv_codex_idle", "agent": "codex", "model": "gpt-6.2-sol",
            "created_at": "2026-11-19T05:00:00+00:00", "latest_status": "SUCCESS",
            "provider": "custom", "profile": "acct-c-1",
        })
        _write_jsonl(run_dir / "turns" / "001" / "stream.ndjson", [{"type": "thread.started", "thread_id": cid}])
        _write_json(run_dir / "turns" / "001" / "result.json", {
            "status": "SUCCESS", "exit_code": 0, "duration": 20.0,
            "started_at": "2026-11-19T05:00:00+00:00", "ended_at": "2026-11-19T05:00:20+00:00",
        })
        _write_jsonl(run_dir / "turns" / "002" / "stream.ndjson", [{"type": "thread.started", "thread_id": cid}])
        _write_json(run_dir / "turns" / "002" / "result.json", {
            "status": "SUCCESS", "exit_code": 0, "duration": 20.0,
            "started_at": "2026-11-19T06:00:00+00:00", "ended_at": "2026-11-19T06:00:20+00:00",
        })
        rollout = self.codex_dir / "sessions" / "2026" / "11" / "19" / f"rollout-2026-11-19T00-00-00-{cid}.jsonl"
        _write_jsonl(rollout, [
            {"timestamp": "2026-11-19T05:00:00.000Z", "type": "session_meta", "payload": {"session_id": cid, "model_provider": "custom"}},
            {"timestamp": "2026-11-19T05:00:00.000Z", "type": "event_msg", "payload": {"type": "task_started"}},
            {"timestamp": "2026-11-19T05:00:20.000Z", "type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": {"input_tokens": 1000, "cached_input_tokens": 800, "output_tokens": 400}}}},
            {"timestamp": "2026-11-19T05:00:20.000Z", "type": "event_msg", "payload": {"type": "task_complete"}},
            # 1-hour idle gap before resume turn 2
            {"timestamp": "2026-11-19T06:00:00.000Z", "type": "event_msg", "payload": {"type": "task_started"}},
            {"timestamp": "2026-11-19T06:00:20.000Z", "type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": {"input_tokens": 2000, "cached_input_tokens": 1800, "output_tokens": 800}}}},
            {"timestamp": "2026-11-19T06:00:20.000Z", "type": "event_msg", "payload": {"type": "task_complete"}},
        ])
        runs = collect_runs(since="all", runs_dir=self.runs_dir, codex_dir=self.codex_dir, commandcode_dir=self.cc_dir)
        self.assertEqual(len(runs), 1)
        self.assertAlmostEqual(runs[0]["output_tok_per_sec"], 800.0 / 40.0)

    def test_codex_standalone_session_with_token_count_dedup_and_missing_exit_code(self) -> None:
        sid = "01a1f06a-1046-7c53-9aa2-842af0df8d39"
        rollout = self.codex_dir / "sessions" / "2026" / "11" / "19" / "custom_rollout.jsonl"
        _write_jsonl(rollout, [
            {"timestamp": "2026-11-19T04:00:00.000Z", "type": "session_meta", "payload": {"session_id": sid, "model_provider": "synthetic-p1"}},
            {"timestamp": "2026-11-19T04:00:01.000Z", "type": "turn_context", "payload": {"model": "gpt-6.1-sol"}},
            {"timestamp": "2026-11-19T04:00:11.000Z", "type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": {"input_tokens": 100, "cached_input_tokens": 50, "output_tokens": 20}}}},
            {"timestamp": "2026-11-19T04:00:11.100Z", "type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": {"input_tokens": 100, "cached_input_tokens": 50, "output_tokens": 20}}}},
            {"timestamp": "2026-11-19T04:00:21.000Z", "type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": {"input_tokens": 300, "cached_input_tokens": 200, "output_tokens": 100}}}},
            {"timestamp": "2026-11-19T04:00:21.000Z", "type": "event_msg", "payload": {"type": "turn_aborted", "reason": "interrupted"}},
        ])
        runs = collect_runs(since="all", runs_dir=self.runs_dir, codex_dir=self.codex_dir, commandcode_dir=self.cc_dir)
        self.assertEqual(len(runs), 1)
        r = runs[0]
        self.assertEqual((r["id"], r["model"], r["channel"]), (sid, "gpt-6.1-sol", "synthetic-p1"))
        self.assertEqual(r["request_count"], 2)
        self.assertEqual((r["input_tokens"], r["output_tokens"], r["cached_tokens"]), (300, 100, 200))
        self.assertIsNone(r["exit_code"])
        self.assertEqual(r["status"], "INTERRUPTED")
        self.assertIn("无", format_runs_table(runs))

    def test_codex_relay_channel_resolves_specific_profile(self) -> None:
        from agy_task.agent_stats_codex import resolve_codex_channel

        ch = resolve_codex_channel(
            [self.codex_dir / "failover" / "state" / "homes" / ("a" * 32 + "-1") / "rollout.jsonl"],
            "custom",
            None,
            {"a" * 32: {"channel": "relay", "profile": "acct-a-1"}},
            [],
            None,
        )
        self.assertEqual(ch, "acct-a-1")

    def test_agy_multiturn_uses_stream_without_double_counting_and_caps_parallel_tools(self) -> None:
        run_dir = self.runs_dir / "agy_multi"
        _write_json(run_dir / "run.json", {
            "run_id": "agy_multi", "agent": "agy", "model": "gemini-4-hydrogen-high",
            "created_at": "2026-11-19T03:00:00+00:00", "latest_status": "SUCCESS",
        })
        _write_jsonl(run_dir / "turns" / "001" / "stream.ndjson", [
            {"event": "step_update", "step_update": {"step_type": "agent_response", "state": "DONE", "duration_seconds": 4.0, "usage": {"input_tokens": 100, "output_tokens": 200, "cache_read_tokens": 300}}},
            {"event": "step_update", "step_update": {"step_type": "tool", "step_index": 2, "state": "ACTIVE", "tool_name": "read_file"}},
            {"event": "step_update", "step_update": {"step_type": "tool", "step_index": 2, "state": "DONE", "tool_name": "read_file", "duration_seconds": 8.0}},
            {"event": "step_update", "step_update": {"step_type": "tool", "step_index": 3, "state": "DONE", "tool_name": "read_file", "duration_seconds": 8.0}},
        ])
        _write_json(run_dir / "turns" / "001" / "result.json", {
            "status": "SUCCESS", "exit_code": 0, "duration": 10.0,
            "started_at": "2026-11-19T03:00:00+00:00", "usage": {"input_tokens": 100, "output_tokens": 200, "cache_read_tokens": 300},
        })
        _write_jsonl(run_dir / "turns" / "002" / "stream.ndjson", [
            {"event": "step_update", "step_update": {"step_type": "agent_response", "state": "DONE", "duration_seconds": 6.0, "usage": {"input_tokens": 150, "output_tokens": 300, "cache_read_tokens": 450}}},
        ])
        _write_json(run_dir / "turns" / "002" / "result.json", {
            "status": "SUCCESS", "exit_code": 0, "duration": 10.0,
            "started_at": "2026-11-19T03:01:00+00:00", "usage": {"input_tokens": 250, "output_tokens": 500, "cache_read_tokens": 750},
        })
        runs = collect_runs(since="all", runs_dir=self.runs_dir, codex_dir=self.codex_dir, commandcode_dir=self.cc_dir)
        self.assertEqual(len(runs), 1)
        r = runs[0]
        self.assertEqual(r["request_count"], 2)
        self.assertEqual((r["input_tokens"], r["output_tokens"], r["cached_tokens"]), (1000, 500, 750))
        self.assertLessEqual(r["cached_tokens"], r["input_tokens"])
        self.assertAlmostEqual(r["cache_hit_rate"], 750 / 1000)
        self.assertAlmostEqual(r["output_tok_per_sec"], 500 / 10.0)
        self.assertAlmostEqual(r["tool_seconds"], 10.0)
        self.assertAlmostEqual(r["tool_time_ratio"], 0.5)

    def test_commandcode_error_and_killed_missing_usage_fallback(self) -> None:
        cid = "cc-1111"
        run1 = self.runs_dir / "cc_err6"
        _write_json(run1 / "run.json", {
            "run_id": "cc_err6", "agent": "commandcode", "model": "deepseek/deepseek-v4.1-flash",
            "created_at": "2026-11-19T02:00:00+00:00", "conversation_id": cid,
        })
        _write_jsonl(run1 / "turns" / "001" / "stream.ndjson", [
            {"type": "event", "sessionId": cid, "event": {"type": "model_request_end", "usage": {"inputTokens": 1000, "outputTokens": 200, "cacheReadTokens": 800}}},
            {"type": "event", "sessionId": cid, "event": {"type": "tool_completed", "toolCallId": "t1", "durationMs": None}},
            {"type": "event", "sessionId": cid, "event": {"type": "stream_restart", "attempt": 1}},
            {"type": "event", "sessionId": cid, "event": {"type": "run_error", "error": {"name": "TransportError", "message": "terminated"}}},
        ])
        _write_json(run1 / "turns" / "001" / "result.json", {
            "status": "ERROR", "exit_code": 6, "duration": 20.0,
            "started_at": "2026-11-19T02:00:00+00:00", "usage": {"input_tokens": 1000, "output_tokens": 200, "cached_input_tokens": 800},
        })
        _write_jsonl(self.cc_dir / "projects" / "proj-a" / f"{cid}.jsonl", [
            {"type": "session", "id": cid, "timestamp": "2026-11-19T02:00:00Z"},
            {"type": "message", "message": {"role": "assistant"}, "usage": {"inputTokens": 1000, "outputTokens": 200, "cacheReadTokens": 800, "costUsd": 0.012}},
        ])
        run2 = self.runs_dir / "cc_kill"
        _write_json(run2 / "run.json", {
            "run_id": "cc_kill", "agent": "commandcode", "model": "deepseek/deepseek-v4.1-flash",
            "created_at": "2026-11-19T01:00:00+00:00",
        })
        _write_jsonl(run2 / "turns" / "001" / "stream.ndjson", [
            {"type": "event", "event": {"type": "model_request_end", "usage": {"inputTokens": 500, "outputTokens": 100, "cacheReadTokens": 400}}},
        ])
        _write_json(run2 / "turns" / "001" / "result.json", {
            "status": "ERROR", "exit_code": -9, "duration": 10.0, "usage": None,
            "started_at": "2026-11-19T01:00:00+00:00",
        })

        runs = collect_runs(since="all", runs_dir=self.runs_dir, codex_dir=self.codex_dir, commandcode_dir=self.cc_dir)
        by_id = {r["id"]: r for r in runs}
        r1 = by_id["cc_err6"]
        self.assertIsNone(r1["tool_seconds"])
        self.assertIsNone(r1["tool_time_ratio"])
        self.assertEqual((r1["error_type"], r1["exit_code"], r1["stream_restarts"]), ("TransportError", 6, 1))
        self.assertAlmostEqual(r1["cost_usd"], 0.012)
        self.assertAlmostEqual(r1["output_tok_per_sec"], 10.0)
        r2 = by_id["cc_kill"]
        self.assertEqual((r2["input_tokens"], r2["output_tokens"], r2["cached_tokens"]), (500, 100, 400))

    def test_opencode_stream_tokens_tool_timing_and_error_fallback(self) -> None:
        run_ok = self.runs_dir / "oc_ok"
        _write_json(run_ok / "run.json", {
            "run_id": "oc_ok", "agent": "opencode", "model": "relay/deepseek-v4.1-flash",
            "created_at": "2026-11-21T10:00:00+00:00",
        })
        (run_ok / "opencode-key-label.txt").write_text("user4\n", encoding="utf-8")
        _write_jsonl(run_ok / "turns" / "001" / "stream.ndjson", [
            {"type": "step_start", "timestamp": 1795306087000, "sessionID": "ses_oc1", "part": {"type": "step-start"}},
            {"type": "tool_use", "timestamp": 1795306089000, "sessionID": "ses_oc1", "part": {
                "type": "tool", "tool": "read", "callID": "c1",
                "state": {"status": "completed", "time": {"start": 1795306088000, "end": 1795306090000}},
            }},
            {"type": "step_finish", "timestamp": 1795306091000, "sessionID": "ses_oc1", "part": {
                "type": "step-finish", "reason": "tool-calls",
                "tokens": {"input": 600, "output": 80, "reasoning": 20, "cache": {"read": 1400}}, "cost": 0,
            }},
            {"type": "step_start", "timestamp": 1795306091000, "sessionID": "ses_oc1", "part": {"type": "step-start"}},
            {"type": "step_finish", "timestamp": 1795306097000, "sessionID": "ses_oc1", "part": {
                "type": "step-finish", "reason": "stop",
                "tokens": {"input": 200, "output": 100, "reasoning": 0, "cache": {"read": 1800}}, "cost": 0,
            }},
        ])
        _write_json(run_ok / "turns" / "001" / "result.json", {
            "status": "SUCCESS", "exit_code": 0, "duration": 10.0,
            "started_at": "2026-11-21T10:00:00+00:00",
        })

        run_err = self.runs_dir / "oc_err"
        _write_json(run_err / "run.json", {
            "run_id": "oc_err", "agent": "opencode", "model": "relay/deepseek-v4.1-flash",
            "created_at": "2026-11-21T09:00:00+00:00",
        })
        _write_jsonl(run_err / "turns" / "001" / "stream.ndjson", [
            {"type": "tool_use", "sessionID": "ses_oc2", "part": {"type": "tool", "callID": "c1", "state": {"status": "error"}}},
            {"type": "error", "timestamp": 1795302401000, "sessionID": "ses_oc2", "error": {"name": "APIError", "data": {"statusCode": 401, "message": "missing_api_key"}}},
        ])
        _write_json(run_err / "turns" / "001" / "result.json", {
            "status": "ERROR", "exit_code": 1, "duration": 2.0, "started_at": "2026-11-21T09:00:00+00:00",
            "usage": {"input_tokens": 100, "output_tokens": 20, "cached_input_tokens": 50},
        })

        runs = collect_runs(since="all", agent="opencode", runs_dir=self.runs_dir, codex_dir=self.codex_dir, commandcode_dir=self.cc_dir)
        by_id = {r["id"]: r for r in runs}
        self.assertEqual(set(by_id), {"oc_ok", "oc_err"})
        ok = by_id["oc_ok"]
        self.assertEqual(ok["channel"], "opencode:user4")
        self.assertEqual(ok["request_count"], 2)
        self.assertEqual((ok["input_tokens"], ok["output_tokens"], ok["cached_tokens"]), (4000, 200, 3200))
        self.assertAlmostEqual(ok["cache_hit_rate"], 0.8)
        self.assertAlmostEqual(ok["tool_seconds"], 2.0)
        self.assertAlmostEqual(ok["output_tok_per_sec"], 200.0 / 8.0)
        self.assertEqual(ok["throughput_basis"], "non_tool")
        err = by_id["oc_err"]
        self.assertIsNone(err["tool_seconds"])
        self.assertEqual(err["error_type"], "APIError(401)")
        self.assertEqual((err["input_tokens"], err["output_tokens"], err["cached_tokens"]), (100, 20, 50))
        self.assertAlmostEqual(err["output_tok_per_sec"], 10.0)
        self.assertEqual(err["throughput_basis"], "end_to_end")

    def test_missing_fields_render_as_wu_never_zero(self) -> None:
        _write_json(self.runs_dir / "_reserved" / "run.json", {"run_id": "_reserved", "agent": "agy"})
        _write_json(self.runs_dir / "bare_run" / "run.json", {
            "run_id": "bare_run", "agent": "agy", "created_at": "2026-11-19T02:00:00+00:00", "latest_status": "RUNNING",
        })
        _write_json(self.runs_dir / "no_cache" / "run.json", {
            "run_id": "no_cache", "agent": "agy", "model": "gemini-4-hydrogen-high",
            "created_at": "2026-11-19T02:01:00+00:00",
        })
        _write_jsonl(self.runs_dir / "no_cache" / "turns" / "001" / "stream.ndjson", [
            {"event": "step_update", "step_update": {"step_type": "agent_response", "state": "DONE", "usage": {"input_tokens": 50, "output_tokens": 10}}},
        ])
        runs = collect_runs(since="all", runs_dir=self.runs_dir, codex_dir=self.codex_dir, commandcode_dir=self.cc_dir)
        by_id = {r["id"]: r for r in runs}
        self.assertNotIn("_reserved", by_id)
        bare = by_id["bare_run"]
        for k in ("model", "duration_seconds", "request_count", "input_tokens", "output_tokens", "cached_tokens", "cache_hit_rate", "output_tok_per_sec", "tool_time_ratio", "exit_code"):
            self.assertIsNone(bare[k])
        self.assertIsNone(by_id["no_cache"]["cached_tokens"])
        self.assertIsNone(by_id["no_cache"]["cache_hit_rate"])
        line = [l for l in format_runs_table([bare]).splitlines() if "bare_run" in l][0]
        self.assertGreaterEqual(line.count("无"), 10)

    def test_summary_slow_alert_and_cli_options(self) -> None:
        synthetic_runs = [
            {"id": f"f{i}", "agent": "agy", "model": "m-fast", "channel": None, "started_at": f"2026-11-1{i}T12:00:00+00:00", "duration_seconds": 10.0, "output_tok_per_sec": 100.0 + i * 10, "cache_hit_rate": 0.9, "output_tokens": 1000, "status": "SUCCESS", "exit_code": 0, "error_type": None}
            for i in range(1, 4)
        ] + [
            {"id": "s1", "agent": "agy", "model": "m-fast", "channel": None, "started_at": "2026-11-19T12:00:00+00:00", "duration_seconds": 30.0, "output_tok_per_sec": 40.0, "cache_hit_rate": 0.9, "output_tokens": 1200, "status": "SUCCESS", "exit_code": 0, "error_type": None},
            {"id": "s2", "agent": "agy", "model": "m-fast", "channel": None, "started_at": "2026-11-19T13:00:00+00:00", "duration_seconds": 40.0, "output_tok_per_sec": 50.0, "cache_hit_rate": 0.9, "output_tokens": 2000, "status": "ERROR", "exit_code": 1, "error_type": "RateLimit"},
        ]
        summary = summarize_runs(synthetic_runs)
        self.assertEqual(len(summary["slow_alerts"]), 1)
        alert = summary["slow_alerts"][0]
        self.assertAlmostEqual(alert["tok_s_median"], 45.0)
        self.assertAlmostEqual(alert["baseline_tok_s_median"], 120.0)
        self.assertIn("慢模型提醒", format_summary_table(summary))

        _write_json(self.runs_dir / "cli_r1" / "run.json", {
            "run_id": "cli_r1", "agent": "agy", "model": "gemini-4-neon-high",
            "created_at": "2026-11-19T05:00:00+00:00",
        })
        _write_json(self.runs_dir / "cli_r1" / "turns" / "001" / "result.json", {
            "status": "SUCCESS", "exit_code": 0, "duration": 10.0,
            "started_at": "2026-11-19T05:00:00+00:00", "usage": {"input_tokens": 100, "output_tokens": 500, "cache_read_tokens": 100},
        })
        out = io.StringIO()
        with patch("sys.stdout", out):
            code = agent_stats_cli.main([
                "runs", "--since", "all", "--agent", "agy", "--model", "neon", "--json",
                "--runs-dir", str(self.runs_dir), "--codex-dir", str(self.codex_dir), "--commandcode-dir", str(self.cc_dir),
            ])
        self.assertEqual(code, 0)
        payload = json.loads(out.getvalue())
        self.assertEqual(len(payload["runs"]), 1)
        self.assertEqual(payload["runs"][0]["id"], "cli_r1")

        err = io.StringIO()
        with patch("sys.stderr", err):
            bad_code = agent_stats_cli.main(["runs", "--since", "bogus", "--runs-dir", str(self.runs_dir)])
        self.assertEqual(bad_code, 2)


if __name__ == "__main__":
    unittest.main()
