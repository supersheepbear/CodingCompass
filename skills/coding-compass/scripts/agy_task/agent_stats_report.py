"""Summary aggregation and human-readable / JSON report formatters for agent-stats."""

from __future__ import annotations

from typing import Any
import unicodedata

from .agent_stats_streams import parse_iso_timestamp

MISSING = "无"


def _disp_width(text: str) -> int:
    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1 for ch in text)


def _pad(text: str, width: int) -> str:
    return text + " " * max(0, width - _disp_width(text))


def percentile(values: list[float], q: float) -> float | None:
    """Compute linear-interpolated percentile q in [0, 1], or None if empty."""
    if not values:
        return None
    s = sorted(values)
    k = q * (len(s) - 1)
    lo = int(k)
    hi = min(lo + 1, len(s) - 1)
    return s[lo] + (k - lo) * (s[hi] - s[lo])


def summarize_runs(
    runs: list[dict[str, Any]],
    *,
    slow_ratio_threshold: float = 0.70,
    min_baseline_runs: int = 2,
    min_day_runs: int = 2,
) -> dict[str, Any]:
    """Summarize runs by (date, agent, model, channel) with median, P90, and slow alerts."""
    groups_map: dict[tuple[str, str, str | None, str | None], list[dict[str, Any]]] = {}
    by_mc: dict[tuple[str, str | None, str | None], list[tuple[str, float]]] = {}

    for r in runs:
        dt = parse_iso_timestamp(r.get("started_at"))
        day = dt.astimezone().strftime("%Y-%m-%d") if dt is not None else MISSING
        key = (day, r["agent"], r.get("model"), r.get("channel"))
        groups_map.setdefault(key, []).append(r)
        if r.get("output_tok_per_sec") is not None:
            by_mc.setdefault((r["agent"], r.get("model"), r.get("channel")), []).append(
                (day, float(r["output_tok_per_sec"]))
            )

    groups: list[dict[str, Any]] = []
    slow_alerts: list[dict[str, Any]] = []
    ordered_keys = sorted(
        groups_map.keys(),
        key=lambda k: (k[0], k[1], k[2] or "", k[3] or ""),
        reverse=True,
    )
    for day, ag, mod, ch in ordered_keys:
        items = groups_map[(day, ag, mod, ch)]
        tok_vals = [float(x["output_tok_per_sec"]) for x in items if x.get("output_tok_per_sec") is not None]
        dur_vals = [float(x["duration_seconds"]) for x in items if x.get("duration_seconds") is not None]
        cache_vals = [float(x["cache_hit_rate"]) for x in items if x.get("cache_hit_rate") is not None]
        out_vals = [float(x["output_tokens"]) for x in items if x.get("output_tokens") is not None]
        term = [x for x in items if x.get("status") not in (None, "RUNNING", "WAITING_QUOTA")]
        succ = sum(1 for x in term if x.get("status") == "SUCCESS")
        err_counts: dict[str, int] = {}
        for x in term:
            if x.get("status") != "SUCCESS":
                lbl = x.get("error_type") or str(x.get("status"))
                if x.get("exit_code") is not None:
                    lbl = f"{lbl}({x['exit_code']})"
                err_counts[lbl] = err_counts.get(lbl, 0) + 1

        tok_med = percentile(tok_vals, 0.5)
        other_vals = [v for d, v in by_mc.get((ag, mod, ch), []) if d != day]
        baseline_med = percentile(other_vals, 0.5) if len(other_vals) >= min_baseline_runs else None
        slow = False
        slow_ratio: float | None = None
        if len(tok_vals) >= min_day_runs and tok_med is not None and baseline_med is not None and baseline_med > 0:
            slow_ratio = tok_med / baseline_med
            if slow_ratio < slow_ratio_threshold:
                slow = True
                slow_alerts.append({
                    "date": day, "agent": ag, "model": mod, "channel": ch,
                    "tok_s_median": tok_med, "baseline_tok_s_median": baseline_med, "ratio": slow_ratio,
                })

        groups.append({
            "date": day, "agent": ag, "model": mod, "channel": ch,
            "run_count": len(items),
            "success_rate": (succ / len(term)) if term else None,
            "success_count": succ, "terminal_count": len(term),
            "error_counts": err_counts,
            "tok_s_median": tok_med, "tok_s_p90": percentile(tok_vals, 0.9),
            "duration_median": percentile(dur_vals, 0.5), "duration_p90": percentile(dur_vals, 0.9),
            "cache_hit_median": percentile(cache_vals, 0.5),
            "output_tokens_median": percentile(out_vals, 0.5),
            "slow": slow, "baseline_tok_s_median": baseline_med, "slow_ratio": slow_ratio,
        })

    return {"runs_count": len(runs), "groups": groups, "slow_alerts": slow_alerts}


def fmt_num(val: float | int | None, fmt: str = ".1f", suffix: str = "") -> str:
    """Format an optional number or return MISSING."""
    if val is None:
        return MISSING
    return f"{val:{fmt}}{suffix}"


def fmt_tokens(val: int | float | None) -> str:
    """Format token counts cleanly in M or K units (e.g. 1000000 -> '1 M')."""
    if val is None:
        return MISSING
    num = float(val)
    if abs(num) >= 1_000_000:
        scaled, unit = num / 1_000_000.0, " M"
    elif abs(num) >= 1_000:
        scaled, unit = num / 1_000.0, " K"
    else:
        return str(int(val)) if isinstance(val, int) or num.is_integer() else f"{num:.1f}"
    txt = f"{scaled:.2f}".rstrip("0").rstrip(".")
    return f"{txt}{unit}"


def fmt_pct(val: float | None) -> str:
    """Format an optional ratio in [0, 1] as percentage or return MISSING."""
    if val is None:
        return MISSING
    return f"{val * 100:.1f}%"


def fmt_dt(iso_str: str | None) -> str:
    """Format an ISO timestamp in local time or return MISSING."""
    dt = parse_iso_timestamp(iso_str)
    if dt is None:
        return MISSING
    return dt.astimezone().strftime("%Y-%m-%d %H:%M")


def _fmt_tok_triple(r: dict[str, Any]) -> str:
    parts = [
        fmt_tokens(r.get("input_tokens")),
        fmt_tokens(r.get("output_tokens")),
        fmt_tokens(r.get("cached_tokens")),
    ]
    return "/".join(parts)


def _fmt_error_code(r: dict[str, Any]) -> str:
    ec = r.get("exit_code")
    et = r.get("error_type")
    if ec is None and not et:
        return MISSING
    ec_str = str(ec) if ec is not None else MISSING
    if et and r.get("status") != "SUCCESS":
        return f"{ec_str}({et})"
    return ec_str


def render_table(headers: list[str], rows: list[list[str]]) -> str:
    """Render an aligned text table accounting for CJK double-width characters."""
    widths = [_disp_width(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], _disp_width(cell))
    lines = [" | ".join(_pad(h, widths[i]) for i, h in enumerate(headers))]
    lines.append("-|-".join("-" * widths[i] for i in range(len(headers))))
    for row in rows:
        lines.append(" | ".join(_pad(cell, widths[i]) for i, cell in enumerate(row)))
    return "\n".join(lines)


def format_runs_table(runs: list[dict[str, Any]]) -> str:
    """Format normalized run records as a compact one-line-per-run table."""
    if not runs:
        return "没有符合条件的运行记录。"
    headers = [
        "ID", "代理", "模型", "渠道", "开始时间", "总时长",
        "请求", "输入/输出/缓存", "缓存命中", "tok/s", "工具占比", "终态", "错误码",
    ]
    rows: list[list[str]] = []
    for r in runs:
        rows.append([
            str(r.get("id") or MISSING),
            str(r.get("agent") or MISSING),
            str(r.get("model") or MISSING),
            str(r.get("channel") or MISSING),
            fmt_dt(r.get("started_at")),
            fmt_num(r.get("duration_seconds"), ".1f", "s"),
            str(r["request_count"]) if r.get("request_count") is not None else MISSING,
            _fmt_tok_triple(r),
            fmt_pct(r.get("cache_hit_rate")),
            fmt_num(r.get("output_tok_per_sec"), ".1f"),
            fmt_pct(r.get("tool_time_ratio")),
            str(r.get("status") or MISSING),
            _fmt_error_code(r),
        ])
    return render_table(headers, rows)


def format_summary_table(summary: dict[str, Any]) -> str:
    """Format model/date summary table and slow-model alerts."""
    groups = summary.get("groups", [])
    if not groups:
        return "没有可汇总的运行记录。"
    headers = [
        "日期", "代理", "模型", "渠道", "次数", "成功率",
        "时长(中位/P90)", "tok/s(中位/P90)", "缓存命中(中位)", "输出tok(中位)", "错误类型", "状态",
    ]
    rows: list[list[str]] = []
    for g in groups:
        dur_pair = f"{fmt_num(g['duration_median'], '.1f', 's')}/{fmt_num(g['duration_p90'], '.1f', 's')}"
        tok_pair = f"{fmt_num(g['tok_s_median'], '.1f')}/{fmt_num(g['tok_s_p90'], '.1f')}"
        err_map = g.get("error_counts") or {}
        err_str = ", ".join(f"{k}:{v}" for k, v in sorted(err_map.items())) if err_map else MISSING
        if g.get("slow"):
            pct_drop = (1.0 - float(g["slow_ratio"])) * 100.0
            flag = f"慢(基线{g['baseline_tok_s_median']:.1f},降{pct_drop:.0f}%)"
        elif g.get("tok_s_median") is None:
            flag = MISSING
        else:
            flag = "正常"
        rows.append([
            str(g["date"]), str(g["agent"]), str(g.get("model") or MISSING),
            str(g.get("channel") or MISSING), str(g["run_count"]),
            fmt_pct(g.get("success_rate")), dur_pair, tok_pair,
            fmt_pct(g.get("cache_hit_median")),
            fmt_num(g.get("output_tokens_median"), ".0f"),
            err_str, flag,
        ])
    out = [render_table(headers, rows)]
    alerts = summary.get("slow_alerts", [])
    if alerts:
        out.append("\n慢模型提醒（明显低于自身近期中位数）:")
        for a in alerts:
            drop = (1.0 - float(a["ratio"])) * 100.0
            out.append(
                f"  - {a['date']} {a['agent']} / {a.get('model') or MISSING} "
                f"(渠道 {a.get('channel') or MISSING}): 中位 {a['tok_s_median']:.1f} tok/s "
                f"vs 近期基线 {a['baseline_tok_s_median']:.1f} tok/s (下降 {drop:.0f}%)"
            )
    else:
        out.append("\n慢模型提醒: 无")
    return "\n".join(out)
