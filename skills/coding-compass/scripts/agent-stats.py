#!/usr/bin/env python3
"""Read-only CLI to inspect AI agent call quality across codex, agy, commandcode, and opencode."""

from __future__ import annotations

import argparse
from datetime import datetime
import json
from pathlib import Path
import sys

if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

from agy_task.agent_stats import SUPPORTED_AGENTS, collect_runs  # noqa: E402
from agy_task.agent_stats_pricing import (  # noqa: E402
    discover_codex_api_channels,
    find_unpriced_channels,
    format_pricing_table,
    get_default_pricing_path,
    latest_entry_for_display,
    load_pricing,
    match_price_entry,
    remove_channel_price,
    upsert_channel_price,
)
from agy_task.agent_stats_report import format_runs_table, format_summary_table, summarize_runs  # noqa: E402
from agy_task.agent_stats_requests import collect_requests, format_requests_table  # noqa: E402
from agy_task.agent_stats_streams import parse_since  # noqa: E402
from agy_task.agent_stats_usage import (  # noqa: E402
    build_report,
    format_report,
    format_usage_table,
    parse_by_dims,
    summarize_usage,
)


def _add_common_flags(parser: argparse.ArgumentParser, default_since: str) -> None:
    parser.add_argument("--since", default=default_since, help=f"Start time (e.g. 24h, 7d, 30d, all; default: {default_since})")
    parser.add_argument("--until", default=None, help="End time (relative e.g. 1h or ISO date/datetime)")
    parser.add_argument("--agent", choices=SUPPORTED_AGENTS, default=None, help="Filter by agent")
    parser.add_argument("--model", default=None, help="Filter by model substring (case-insensitive)")
    parser.add_argument("--channel", default=None, help="Filter by channel substring (case-insensitive)")
    parser.add_argument("--run", dest="run_id", default=None, help="Filter by exact run ID")
    parser.add_argument("--json", action="store_true", dest="json_out", help="Output machine-readable JSON")
    parser.add_argument("--runs-dir", type=Path, default=None, help="Override ~/.agent-runs directory")
    parser.add_argument("--codex-dir", type=Path, default=None, help="Override ~/.codex directory")
    parser.add_argument("--commandcode-dir", type=Path, default=None, help="Override ~/.commandcode directory")
    parser.add_argument("--brain-dir", type=Path, default=None, help="Override ~/.gemini/antigravity-cli/brain directory")


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser for agent-stats."""
    epilog = (
        "常用示例:\n"
        "  agent-stats usage --by day,channel          查看近7天每日各渠道用量与人民币花费\n"
        "  agent-stats price set                       按交互提示配置/修改渠道人民币单价\n"
        "  agent-stats price list                      查看已配单价及近7天未定价渠道\n"
        "  agent-stats price remove                    按提示移除渠道定价"
    )
    parser = argparse.ArgumentParser(
        prog="agent-stats.py",
        description=__doc__,
        epilog=epilog,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="command", required=True)

    _add_common_flags(sub.add_parser("runs", help="List per-run quality metrics"), "24h")
    _add_common_flags(sub.add_parser("summary", help="Summarize median and P90 metrics by model and date"), "7d")
    _add_common_flags(sub.add_parser("requests", help="List per-request model call history"), "24h")

    usage_p = sub.add_parser("usage", help="Aggregate total usage, CNY cost, and outcomes")
    _add_common_flags(usage_p, "7d")
    usage_p.add_argument("--by", default="model", help="Comma-separated dimensions: day,week,model,agent,channel (default: model)")
    usage_p.add_argument("--pricing", type=Path, default=None, help="Override pricing.json path")
    usage_p.add_argument("--no-cost", action="store_true", help="Omit CNY cost column and unpriced prompts")
    usage_p.add_argument("--codex-api-only", action="store_true", help="Only include channels managed by codex_api")

    report_p = sub.add_parser("report", help="Single-screen 24h/7d usage, model speed medians, and anomalies")
    _add_common_flags(report_p, "7d")
    report_p.add_argument("--pricing", type=Path, default=None, help="Override pricing.json path")
    report_p.add_argument("--no-cost", action="store_true", help="Omit CNY cost column and unpriced prompts")
    report_p.add_argument("--codex-api-only", action="store_true", help="Only include channels managed by codex_api")

    price_p = sub.add_parser(
        "price",
        help="Configure CNY per-1M-token channel pricing (defaults to list)",
        epilog="示例:\n  agent-stats price set\n  agent-stats price set 'acct-b-*' --in 1.5 --cached 0.15 --out 12",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    price_p.add_argument("--pricing", type=Path, default=None, help="Override pricing.json path")
    price_p.add_argument("--json", action="store_true", dest="json_out", help="Output machine-readable JSON")
    price_p.add_argument("--codex-api-only", action="store_true", help="Only list/select codex_api-managed channels")
    price_sub = price_p.add_subparsers(dest="price_action")

    p_list = price_sub.add_parser("list", help="List configured CNY prices and unpriced recent channels")
    p_list.add_argument("--since", default="7d", help="Window to scan for unpriced channels (default: 7d)")
    p_list.add_argument("--json", action="store_true", dest="json_out", default=argparse.SUPPRESS, help="Output machine-readable JSON")
    p_list.add_argument("--pricing", type=Path, default=argparse.SUPPRESS, help="Override pricing.json path")
    p_list.add_argument("--codex-api-only", action="store_true", default=argparse.SUPPRESS, help="Only list codex_api-managed channels")
    p_list.add_argument("--runs-dir", type=Path, default=None, help="Override ~/.agent-runs directory")
    p_list.add_argument("--codex-dir", type=Path, default=None, help="Override ~/.codex directory")
    p_list.add_argument("--commandcode-dir", type=Path, default=None, help="Override ~/.commandcode directory")

    p_set = price_sub.add_parser("set", help="Set or update CNY price for one or more channels / globs")
    p_set.add_argument("targets", nargs="*", help="One or more channel names/globs (e.g. acct-b-1 acct-b-2 or acct-b-*)")
    p_set.add_argument("--in", dest="input_per_1m", type=float, default=None, help="Non-cached input CNY per 1M tokens")
    p_set.add_argument("--cached", dest="cached_per_1m", type=float, default=None, help="Cached input CNY per 1M tokens")
    p_set.add_argument("--out", dest="output_per_1m", type=float, default=None, help="Output CNY per 1M tokens")
    p_set.add_argument("--mult", dest="multiplier", type=float, default=None, help="Multiplier / discount (default: 1.0)")
    p_set.add_argument("--from", dest="effective_from", default=None, help="Effective date YYYY-MM-DD (empty = all dates)")
    p_set.add_argument("--json", action="store_true", dest="json_out", default=argparse.SUPPRESS, help="Output machine-readable JSON")
    p_set.add_argument("--pricing", type=Path, default=argparse.SUPPRESS, help="Override pricing.json path")
    p_set.add_argument("--codex-api-only", action="store_true", default=argparse.SUPPRESS, help="Only select codex_api-managed channels")
    p_set.add_argument("--runs-dir", type=Path, default=None, help="Override ~/.agent-runs directory")
    p_set.add_argument("--codex-dir", type=Path, default=None, help="Override ~/.codex directory")
    p_set.add_argument("--commandcode-dir", type=Path, default=None, help="Override ~/.commandcode directory")

    p_rm = price_sub.add_parser("remove", help="Remove one or more channel price rules or dated versions")
    p_rm.add_argument("targets", nargs="*", help="Channel name(s) or glob pattern(s) to remove")
    p_rm.add_argument("--from", dest="effective_from", default=None, help="Remove only this YYYY-MM-DD version")
    p_rm.add_argument("-y", "--yes", action="store_true", help="Skip confirmation prompt")
    p_rm.add_argument("--json", action="store_true", dest="json_out", default=argparse.SUPPRESS, help="Output machine-readable JSON")
    p_rm.add_argument("--pricing", type=Path, default=argparse.SUPPRESS, help="Override pricing.json path")
    p_rm.add_argument("--runs-dir", type=Path, default=None, help="Override ~/.agent-runs directory")
    p_rm.add_argument("--codex-dir", type=Path, default=None, help="Override ~/.codex directory")
    p_rm.add_argument("--commandcode-dir", type=Path, default=None, help="Override ~/.commandcode directory")
    return parser


def _prompt_float(label: str, default: float | None = None) -> float:
    suffix = f" [直接回车 = {default:g}]" if default is not None else ""
    while True:
        raw = input(f"{label}{suffix}: ").strip()
        if not raw and default is not None:
            return default
        try:
            val = float(raw)
            if val < 0:
                print("不能为负数，请重新输入。")
                continue
            return val
        except ValueError:
            print("请输入有效数字（例如 1.5 或 0）。")


def _expand_target_tokens(tokens: list[str], choices: list[str]) -> list[str]:
    """Expand numbers, start-end ranges, and comma/space-separated channel names without duplicates."""
    out: list[str] = []
    for raw in tokens:
        for part in raw.replace(",", " ").split():
            tok = part.strip()
            if not tok:
                continue
            if choices and tok.isdigit():
                idx = int(tok)
                if not (1 <= idx <= len(choices)):
                    raise ValueError(f"无效编号 {tok}（范围 1..{len(choices)}）。")
                cand = [choices[idx - 1]]
            elif choices and "-" in tok and tok.replace("-", "", 1).isdigit():
                lo_s, hi_s = tok.split("-", 1)
                lo, hi = int(lo_s), int(hi_s)
                if not (1 <= lo <= hi <= len(choices)):
                    raise ValueError(f"无效编号范围 {tok}（范围 1..{len(choices)}）。")
                cand = [choices[i - 1] for i in range(lo, hi + 1)]
            else:
                cand = [tok]
            for name in cand:
                if name not in out:
                    out.append(name)
    return out


def _recent_unpriced_list(args: argparse.Namespace, book: dict) -> list[str]:
    if getattr(args, "codex_api_only", False):
        today_str = datetime.now().astimezone().strftime("%Y-%m-%d")
        return [
            ch for ch in discover_codex_api_channels(getattr(args, "codex_dir", None))
            if match_price_entry(ch, today_str, book)[1] is None
        ]
    try:
        runs = collect_runs(
            since=getattr(args, "since", "7d") or "7d",
            runs_dir=getattr(args, "runs_dir", None),
            codex_dir=getattr(args, "codex_dir", None),
            commandcode_dir=getattr(args, "commandcode_dir", None),
        )
        return find_unpriced_channels(runs, book)
    except Exception:
        return []


def _handle_price(args: argparse.Namespace) -> int:
    action = getattr(args, "price_action", None) or "list"
    p_path = getattr(args, "pricing", None) or get_default_pricing_path()
    book = load_pricing(p_path)

    if action == "list":
        unpriced = _recent_unpriced_list(args, book)
        if args.json_out:
            print(json.dumps({
                "pricing_path": str(p_path), "unpriced_recent": unpriced, **book,
            }, indent=2, ensure_ascii=False))
        else:
            print(format_pricing_table(book, pricing_path=p_path, unpriced_recent=unpriced))
        return 0

    if action == "set":
        raw_targets = [t.strip() for t in (args.targets or []) if t.strip()]
        in_p, cached_p, out_p, mult, eff_from = (
            args.input_per_1m, args.cached_per_1m, args.output_per_1m, args.multiplier, args.effective_from,
        )
        today_str = datetime.now().astimezone().strftime("%Y-%m-%d")
        if not raw_targets or in_p is None or out_p is None:
            if not sys.stdin.isatty():
                raise ValueError(
                    "非交互模式请提供渠道名与单价，例如: "
                    "agent-stats price set 'acct-b-*' --in 1.5 --cached 0.15 --out 12"
                )
            unpriced = _recent_unpriced_list(args, book)
            if getattr(args, "codex_api_only", False):
                choices = discover_codex_api_channels(getattr(args, "codex_dir", None))
            else:
                choices = sorted(set(book["channels"].keys()) | set(unpriced))
            if not raw_targets:
                if choices:
                    print("可选渠道（支持空格多选、范围如 1-4、或通配符如 acct-b-*）:")
                    today_d = datetime.now().astimezone().strftime("%Y-%m-%d")
                    for idx, ch in enumerate(choices, 1):
                        priced = match_price_entry(ch, today_d, book)[1] is not None
                        tag = "已定价" if priced else "未定价"
                        print(f"  {idx:2d}. {ch}  [{tag}]")
                typed = input("请输入编号（可多个如 1 2 或 4-7）或渠道名称/通配符（直接回车取消）: ").strip()
                if not typed:
                    print("已取消。")
                    return 0
                targets = _expand_target_tokens([typed], choices)
            else:
                targets = _expand_target_tokens(raw_targets, choices)
            if not targets:
                print("已取消。")
                return 0
            cur = next(
                (latest_entry_for_display(book["channels"][t], today_str) for t in targets if t in book["channels"]),
                None,
            )
            label_disp = ", ".join(targets)
            print(f"正在为 [{label_disp}]（共 {len(targets)} 项）统一配置人民币价格（单位: 元 / 百万 tokens）")
            if in_p is None:
                in_p = _prompt_float("  非缓存输入单价 (元/1M)", cur["input_per_1m"] if cur else None)
            if cached_p is None:
                cached_p = _prompt_float("  缓存命中单价 (元/1M)", cur["cached_per_1m"] if cur else in_p)
            if out_p is None:
                out_p = _prompt_float("  输出单价 (元/1M)", cur["output_per_1m"] if cur else None)
            if mult is None:
                mult = _prompt_float("  倍率/折扣", cur["multiplier"] if cur else 1.0)
            if eff_from is None:
                hint = f"直接回车 = 今天 {today_str}（保留历史旧价），输入 all = 适用全部日期" if cur else "直接回车 = 适用全部日期，或填 YYYY-MM-DD"
                raw_dt = input(f"  生效日期 ({hint}): ").strip()
                if raw_dt.lower() == "all":
                    eff_from = ""
                elif raw_dt:
                    eff_from = raw_dt
                else:
                    eff_from = today_str if cur else ""
        else:
            targets = _expand_target_tokens(raw_targets, [])
            if cached_p is None:
                cached_p = in_p
            if mult is None:
                mult = 1.0
            if eff_from is not None and eff_from.strip().lower() == "all":
                eff_from = ""

        saved_path = p_path
        entry: dict = {}
        for tgt in targets:
            saved_path, entry = upsert_channel_price(
                tgt,
                input_per_1m=in_p,
                cached_per_1m=cached_p,
                output_per_1m=out_p,
                multiplier=mult,
                effective_from=eff_from,
                path=p_path,
            )
        if args.json_out:
            payload = {"pricing_path": str(saved_path), "channels": targets, "entry": entry}
            if len(targets) == 1:
                payload["channel"] = targets[0]
            print(json.dumps(payload, indent=2, ensure_ascii=False))
        else:
            dt_label = entry["from"] or "全部日期"
            print(
                f"已保存 [{', '.join(targets)}] ({dt_label}) 到 {saved_path}: "
                f"输入={entry['input_per_1m']:g}元/1M, 缓存={entry['cached_per_1m']:g}元/1M, "
                f"输出={entry['output_per_1m']:g}元/1M, 倍率={entry['multiplier']:g}"
            )
            print("提示: 现在可运行 `ai-cost`（或 `agent-stats usage --by day,channel`）查看每日估算花费。")
        return 0

    if action == "remove":
        channels = sorted(book["channels"].keys())
        raw_targets = [t.strip() for t in (args.targets or []) if t.strip()]
        if not raw_targets:
            if not channels:
                print("当前没有已配置的渠道价格。")
                return 0
            if not sys.stdin.isatty():
                raise ValueError("非交互模式请指定要移除的渠道名，例如: agent-stats price remove <渠道> --yes")
            for idx, ch in enumerate(channels, 1):
                print(f"  {idx:2d}. {ch}")
            typed = input("请输入要移除的编号（可多个如 1 2 或 1-3）或名称（直接回车取消）: ").strip()
            if not typed:
                print("已取消。")
                return 0
            targets = _expand_target_tokens([typed], channels)
        else:
            targets = _expand_target_tokens(raw_targets, channels if sys.stdin.isatty() else [])
        if not targets:
            print("已取消。")
            return 0
        if not args.yes and sys.stdin.isatty():
            scope = f"日期 {args.effective_from}" if args.effective_from else "全部定价"
            if input(f"确认移除 [{', '.join(targets)}] 的{scope}？输入 y 确认: ").strip().lower() != "y":
                print("已取消。")
                return 0
        saved_path = p_path
        removed_list: list[str] = []
        for tgt in targets:
            saved_path, removed = remove_channel_price(tgt, effective_from=args.effective_from, path=p_path)
            if removed:
                removed_list.append(tgt)
        if args.json_out:
            payload_rm: dict = {"pricing_path": str(saved_path), "channels": targets, "removed": bool(removed_list), "removed_channels": removed_list}
            if len(targets) == 1:
                payload_rm["channel"] = targets[0]
            print(json.dumps(payload_rm, ensure_ascii=False))
        elif removed_list:
            print(f"已移除 [{', '.join(removed_list)}] 的定价记录 ({saved_path})。")
        else:
            print(f"未找到匹配的定价记录: {', '.join(targets)}")
        return 0

    raise ValueError(f"Unknown price action: {action}")


def main(argv: list[str] | None = None) -> int:
    """Run the agent-stats CLI and return process exit code."""
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "price":
        try:
            return _handle_price(args)
        except (ValueError, EOFError, KeyboardInterrupt) as err:
            sys.stderr.write(f"Error: {err}\n")
            return 2

    common_kw = {
        "since": args.since, "until": args.until, "agent": args.agent, "model": args.model,
        "channel": args.channel, "run_id": args.run_id, "runs_dir": args.runs_dir,
        "codex_dir": args.codex_dir, "commandcode_dir": args.commandcode_dir,
    }
    try:
        if args.command == "requests":
            reqs = collect_requests(**common_kw, brain_dir=args.brain_dir)
            if args.json_out:
                print(json.dumps({"since": args.since, "until": args.until, "requests": reqs}, indent=2, ensure_ascii=False))
            else:
                print(format_requests_table(reqs))
            return 0

        by_dims = parse_by_dims(args.by) if args.command == "usage" else None
        want_pricing = args.command in ("usage", "report") and not getattr(args, "no_cost", False)
        pricing_book = load_pricing(getattr(args, "pricing", None)) if want_pricing else None
        runs = collect_runs(**common_kw)
        if getattr(args, "codex_api_only", False) and args.command in ("usage", "report"):
            allowed_channels = set(discover_codex_api_channels(args.codex_dir))
            runs = [r for r in runs if r.get("channel") in allowed_channels]
        if args.command == "runs":
            if args.json_out:
                print(json.dumps({"since": args.since, "until": args.until, "runs": runs}, indent=2, ensure_ascii=False))
            else:
                print(format_runs_table(runs))
        elif args.command == "summary":
            summary = summarize_runs(runs)
            if args.json_out:
                print(json.dumps({"since": args.since, "until": args.until, **summary}, indent=2, ensure_ascii=False))
            else:
                print(format_summary_table(summary))
        elif args.command == "usage":
            assert by_dims is not None
            usage = summarize_usage(runs, by_dims=by_dims, pricing_book=pricing_book)
            if args.json_out:
                print(json.dumps({"since": args.since, "until": args.until, **usage}, indent=2, ensure_ascii=False))
            else:
                print(format_usage_table(usage))
        else:
            ref_now = parse_since(args.until) if args.until else None
            report = build_report(runs, since=args.since, now=ref_now, pricing_book=pricing_book)
            if args.json_out:
                print(json.dumps({"since": args.since, "until": args.until, **report}, indent=2, ensure_ascii=False))
            else:
                print(format_report(report))
    except ValueError as err:
        sys.stderr.write(f"Error: {err}\n")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
