"""Synthetic tests for CNY channel pricing and cost estimation in agent-stats."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

TESTS_DIR = Path(__file__).resolve().parent
SCRIPTS_DIR = TESTS_DIR.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import importlib.util  # noqa: E402

_CLI_SPEC = importlib.util.spec_from_file_location("agent_stats_cli", SCRIPTS_DIR / "agent-stats.py")
assert _CLI_SPEC and _CLI_SPEC.loader
agent_stats_cli = importlib.util.module_from_spec(_CLI_SPEC)
_CLI_SPEC.loader.exec_module(agent_stats_cli)

from agy_task.agent_stats_pricing import (  # noqa: E402
    compute_run_cost_cny,
    load_pricing,
    remove_channel_price,
    upsert_channel_price,
)
from agy_task.agent_stats_report import fmt_tokens  # noqa: E402
from agy_task.agent_stats_usage import build_report, format_report, format_usage_table, summarize_usage  # noqa: E402


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")


class TestAgentStatsPricing(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="test_agent_pricing_"))
        self.runs_dir = self.tmp / "runs"
        self.codex_dir = self.tmp / "codex"
        self.cc_dir = self.tmp / "commandcode"
        self.pricing = self.tmp / "pricing.json"
        for d in (self.runs_dir, self.codex_dir, self.cc_dir):
            d.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_dated_price_versions_and_glob_specificity(self) -> None:
        upsert_channel_price(
            "acct-b-*",
            input_per_1m=2.0,
            cached_per_1m=0.2,
            output_per_1m=10.0,
            multiplier=1.0,
            effective_from="",
            path=self.pricing,
        )
        upsert_channel_price(
            "acct-b-*",
            input_per_1m=4.0,
            cached_per_1m=0.4,
            output_per_1m=20.0,
            multiplier=0.5,
            effective_from="2026-12-05",
            path=self.pricing,
        )
        upsert_channel_price(
            "acct-b-1",
            input_per_1m=10.0,
            cached_per_1m=1.0,
            output_per_1m=30.0,
            multiplier=1.0,
            effective_from="2026-12-01",
            path=self.pricing,
        )
        book = load_pricing(self.pricing)

        # Before 2026-12-05 uses earlier version of glob rule for acct-b-2
        r_old = {
            "channel": "acct-b-2",
            "started_at": "2026-12-03T12:00:00+00:00",
            "input_tokens": 1_500_000,
            "cached_tokens": 500_000,
            "output_tokens": 100_000,
        }
        # uncached = 1M * 2.0 + cached = 0.5M * 0.2 + out = 0.1M * 10 = 3.1 CNY
        self.assertAlmostEqual(compute_run_cost_cny(r_old, book), 3.1)

        # On 2026-12-06 uses new dated version with 0.5 multiplier
        r_new = {**r_old, "started_at": "2026-12-06T12:00:00+00:00"}
        # (1M * 4.0 + 0.5M * 0.4 + 0.1M * 20) * 0.5 = 3.1 CNY
        self.assertAlmostEqual(compute_run_cost_cny(r_new, book), 3.1)

        # Exact rule overrides glob rule
        r_exact = {**r_old, "channel": "acct-b-1"}
        # 1M * 10.0 + 0.5M * 1.0 + 0.1M * 30 = 13.5 CNY
        self.assertAlmostEqual(compute_run_cost_cny(r_exact, book), 13.5)

        # Remove one dated version keeps the earlier version
        _, removed = remove_channel_price("acct-b-*", effective_from="2026-12-05", path=self.pricing)
        self.assertTrue(removed)
        book2 = load_pricing(self.pricing)
        self.assertEqual(len(book2["channels"]["acct-b-*"]), 1)

    def test_cli_price_set_list_remove_and_usage_report_cost(self) -> None:
        run_ok = self.runs_dir / "oc_1"
        _write_json(run_ok / "run.json", {
            "run_id": "oc_1", "agent": "opencode", "model": "relay/deepseek-v4.1-flash-eco",
            "created_at": "2026-12-06T01:00:00+00:00",
        })
        (run_ok / "opencode-key-label.txt").write_text("acct5\n", encoding="utf-8")
        _write_jsonl(run_ok / "turns" / "001" / "stream.ndjson", [
            {"type": "step_finish", "timestamp": 1796519000000, "sessionID": "s1", "part": {
                "type": "step-finish", "reason": "stop",
                "tokens": {"input": 1_000_000, "output": 500_000, "reasoning": 0, "cache": {"read": 1_000_000}}, "cost": 0,
            }},
        ])
        _write_json(run_ok / "turns" / "001" / "result.json", {
            "status": "SUCCESS", "exit_code": 0, "duration": 10.0, "started_at": "2026-12-06T01:00:00+00:00",
        })

        run_unpriced = self.runs_dir / "cc_1"
        _write_json(run_unpriced / "run.json", {
            "run_id": "cc_1", "agent": "agy", "model": "gemini-4-hydrogen-high",
            "channel": "agy-free", "created_at": "2026-12-06T02:00:00+00:00",
        })
        _write_json(run_unpriced / "turns" / "001" / "result.json", {
            "status": "SUCCESS", "exit_code": 0, "duration": 5.0,
            "started_at": "2026-12-06T02:00:00+00:00",
            "usage": {"input_tokens": 1000, "output_tokens": 100, "cached_input_tokens": 500},
        })

        common = [
            "--pricing", str(self.pricing), "--runs-dir", str(self.runs_dir),
            "--codex-dir", str(self.codex_dir), "--commandcode-dir", str(self.cc_dir),
        ]
        # Set price via CLI
        out = io.StringIO()
        with patch("sys.stdout", out):
            rc = agent_stats_cli.main([
                "price", "set", "opencode:*", "--in", "2", "--cached", "0.2", "--out", "8", *common,
            ])
        self.assertEqual(rc, 0)
        self.assertIn("opencode:*", out.getvalue())

        # List prices & unpriced recent channel
        out_list = io.StringIO()
        with patch("sys.stdout", out_list):
            rc = agent_stats_cli.main(["price", "list", "--since", "all", *common])
        self.assertEqual(rc, 0)
        self.assertIn("agy-free", out_list.getvalue())

        # Usage --by day,channel computes 1M*2 + 1M*0.2 + 0.5M*8 = 6.20 CNY
        out_u = io.StringIO()
        with patch("sys.stdout", out_u):
            rc = agent_stats_cli.main([
                "usage", "--since", "all", "--by", "day,channel", "--json", *common,
            ])
        self.assertEqual(rc, 0)
        u_data = json.loads(out_u.getvalue())
        self.assertTrue(u_data["has_pricing"])
        self.assertEqual(u_data["unpriced_channels"], ["agy-free"])
        by_ch = {g["channel"]: g for g in u_data["groups"]}
        self.assertAlmostEqual(by_ch["opencode:acct5"]["cost_cny"], 6.2)
        self.assertIsNone(by_ch["agy-free"]["cost_cny"])
        self.assertAlmostEqual(u_data["total_cost_cny"], 6.2)

        rendered_u = format_usage_table(u_data)
        self.assertIn("估算(元)", rendered_u)
        self.assertIn("6.20", rendered_u)
        self.assertIn("估算总价 = 6.20 元", rendered_u)
        self.assertIn("agy-free", rendered_u)

        # Report renders cost column cleanly too
        out_rep = io.StringIO()
        with patch("sys.stdout", out_rep):
            rc = agent_stats_cli.main(["report", "--since", "all", *common])
        self.assertEqual(rc, 0)
        self.assertIn("估算(元)", out_rep.getvalue())
        self.assertIn("6.20", out_rep.getvalue())

        # Remove via CLI
        out_rm = io.StringIO()
        with patch("sys.stdout", out_rm):
            rc = agent_stats_cli.main(["price", "remove", "opencode:*", "--yes", *common])
        self.assertEqual(rc, 0)
        self.assertEqual(load_pricing(self.pricing)["channels"], {})

        # Batch set & batch remove multiple channels at once
        out_multi = io.StringIO()
        with patch("sys.stdout", out_multi):
            rc = agent_stats_cli.main([
                "price", "set", "acct-d-1", "acct-d-2",
                "--in", "3", "--cached", "0.3", "--out", "15", *common,
            ])
        self.assertEqual(rc, 0)
        book_multi = load_pricing(self.pricing)["channels"]
        self.assertIn("acct-d-1", book_multi)
        self.assertIn("acct-d-2", book_multi)

        out_multi_rm = io.StringIO()
        with patch("sys.stdout", out_multi_rm):
            rc = agent_stats_cli.main([
                "price", "remove", "acct-d-1", "acct-d-2", "--yes", *common,
            ])
        self.assertEqual(rc, 0)
        self.assertEqual(load_pricing(self.pricing)["channels"], {})

        # Range expansion helper preserves order without duplicates
        self.assertEqual(
            agent_stats_cli._expand_target_tokens(["1,3-4", "custom", "3"], ["a", "b", "c", "d"]),
            ["a", "c", "d", "custom"],
        )

    def test_codex_api_only_filters_out_non_relay_channels(self) -> None:
        (self.codex_dir / "acct-b-1.config.toml").write_text('model = "gpt-6.1-sol"\n', encoding="utf-8")
        (self.codex_dir / "config.toml").write_text('model = "gpt-6.1-sol"\n', encoding="utf-8")
        (self.codex_dir / "failover.toml").write_text('fallback_profiles = ["acct-b-1", "acct-a-1"]\n', encoding="utf-8")

        for rid, ag, ch in (
            ("r_t2", "codex", "acct-b-1"),
            ("r_acct-a", "codex", "acct-a-1"),
            ("r_openai", "codex", "openai"),
            ("r_oc", "opencode", "opencode:acct5"),
        ):
            rdir = self.runs_dir / rid
            _write_json(rdir / "run.json", {
                "run_id": rid, "agent": ag, "model": "m", "channel": ch,
                "created_at": "2026-12-06T01:00:00+00:00",
            })
            _write_json(rdir / "turns" / "001" / "result.json", {
                "status": "SUCCESS", "exit_code": 0, "duration": 2.0,
                "started_at": "2026-12-06T01:00:00+00:00",
                "usage": {"input_tokens": 1_000_000, "output_tokens": 100_000, "cached_input_tokens": 0},
            })

        common = [
            "--codex-api-only", "--pricing", str(self.pricing), "--runs-dir", str(self.runs_dir),
            "--codex-dir", str(self.codex_dir), "--commandcode-dir", str(self.cc_dir),
        ]
        out_list = io.StringIO()
        with patch("sys.stdout", out_list):
            rc = agent_stats_cli.main(["price", "list", "--json", *common])
        self.assertEqual(rc, 0)
        unpriced = json.loads(out_list.getvalue())["unpriced_recent"]
        self.assertEqual(unpriced, ["acct-a-1", "acct-b-1"])

        with patch("sys.stdout", io.StringIO()):
            self.assertEqual(agent_stats_cli.main(["price", "set", "acct-b-*", "--in", "2", "--out", "10", *common]), 0)

        out_u = io.StringIO()
        with patch("sys.stdout", out_u):
            self.assertEqual(agent_stats_cli.main(["usage", "--since", "all", "--by", "channel", "--json", *common]), 0)
        data_u = json.loads(out_u.getvalue())
        self.assertEqual({g["channel"] for g in data_u["groups"]}, {"acct-a-1", "acct-b-1"})
        self.assertEqual(data_u["unpriced_channels"], ["acct-a-1"])

    def test_fmt_tokens_compact_and_no_cost_flag(self) -> None:
        self.assertEqual(fmt_tokens(None), "无")
        self.assertEqual(fmt_tokens(0), "0")
        self.assertEqual(fmt_tokens(500), "500")
        self.assertEqual(fmt_tokens(1_000), "1 K")
        self.assertEqual(fmt_tokens(1_500), "1.5 K")
        self.assertEqual(fmt_tokens(1_000_000), "1 M")
        self.assertEqual(fmt_tokens(1_250_000), "1.25 M")
        self.assertEqual(fmt_tokens(88_557_648), "88.56 M")

        upsert_channel_price("opencode:*", input_per_1m=2, cached_per_1m=0.2, output_per_1m=8, path=self.pricing)
        rdir = self.runs_dir / "oc_nocost"
        _write_json(rdir / "run.json", {
            "run_id": "oc_nocost", "agent": "opencode", "model": "m",
            "created_at": "2026-12-06T01:00:00+00:00",
        })
        (rdir / "opencode-key-label.txt").write_text("main\n", encoding="utf-8")
        _write_json(rdir / "turns" / "001" / "result.json", {
            "status": "SUCCESS", "exit_code": 0, "duration": 2.0,
            "started_at": "2026-12-06T01:00:00+00:00",
            "usage": {"input_tokens": 1_000_000, "output_tokens": 500_000, "cached_input_tokens": 500_000},
        })
        out = io.StringIO()
        with patch("sys.stdout", out):
            rc = agent_stats_cli.main([
                "usage", "--agent", "opencode", "--no-cost", "--by", "channel", "--since", "all",
                "--pricing", str(self.pricing), "--runs-dir", str(self.runs_dir),
                "--codex-dir", str(self.codex_dir), "--commandcode-dir", str(self.cc_dir),
            ])
        self.assertEqual(rc, 0)
        txt = out.getvalue()
        self.assertIn("1 M", txt)
        self.assertIn("500 K", txt)
        self.assertIn("合计:", txt)
        self.assertNotIn("估算(元)", txt)
        self.assertNotIn("尚未定价", txt)


if __name__ == "__main__":
    unittest.main()
