"""Usage aggregation (--by dimensions) and single-screen health report for agent-stats."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from .agent_stats_pricing import compute_run_cost_cny, find_unpriced_channels
from .agent_stats_report import MISSING, fmt_num, fmt_pct, fmt_tokens, percentile, render_table
from .agent_stats_streams import parse_iso_timestamp

VALID_BY_DIMS = ("day", "week", "model", "agent", "channel")
_BY_LABELS = {"day": "日期", "week": "周", "model": "模型", "agent": "代理", "channel": "渠道"}
_FAILED_STATUSES = frozenset(("ERROR", "TIMEOUT", "BLOCKED"))
_STOPPED_STATUSES = frozenset(("STOPPED", "INTERRUPTED"))


def parse_by_dims(by_arg: str | None) -> tuple[str, ...]:
    """Parse comma-separated --by grouping dimensions."""
    if by_arg is None or not by_arg.strip():
        return ("model",)
    dims: list[str] = []
    for part in by_arg.split(","):
        dim = part.strip().lower()
        if not dim:
            continue
        if dim not in VALID_BY_DIMS:
            raise ValueError(f"Invalid --by dimension '{part.strip()}'; expected one of {', '.join(VALID_BY_DIMS)}")
        if dim not in dims:
            dims.append(dim)
    return tuple(dims) if dims else ("model",)


def _dim_value(run: dict[str, Any], dim: str) -> str:
    if dim in ("day", "week"):
        dt = parse_iso_timestamp(run.get("started_at"))
        if dt is None:
            return MISSING
        local_dt = dt.astimezone()
        return local_dt.strftime("%Y-%m-%d") if dim == "day" else local_dt.strftime("%G-W%V")
    val = run.get(dim)
    return str(val) if val else MISSING


def _aggregate_usage_bucket(
    items: list[dict[str, Any]], pricing_book: dict[str, Any] | None = None,
) -> dict[str, Any]:
    req_vals = [int(x["request_count"]) for x in items if x.get("request_count") is not None]
    in_vals = [int(x["input_tokens"]) for x in items if x.get("input_tokens") is not None]
    out_vals = [int(x["output_tokens"]) for x in items if x.get("output_tokens") is not None]
    cache_vals = [int(x["cached_tokens"]) for x in items if x.get("cached_tokens") is not None]

    eff_in = 0
    matched_cache = 0
    cost_sum = 0.0
    priced_runs = 0
    has_pricing = bool(pricing_book and pricing_book.get("channels"))
    for x in items:
        r_in, r_c = x.get("input_tokens"), x.get("cached_tokens")
        if r_in is not None and r_c is not None:
            eff_in += int(r_in)
            matched_cache += int(r_c)
        if has_pricing:
            c = compute_run_cost_cny(x, pricing_book)
            if c is not None:
                cost_sum += c
                priced_runs += 1

    tok_vals = [float(x["output_tok_per_sec"]) for x in items if x.get("output_tok_per_sec") is not None]
    succ = sum(1 for x in items if x.get("status") == "SUCCESS")
    fail = sum(1 for x in items if x.get("status") in _FAILED_STATUSES)
    stop = sum(1 for x in items if x.get("status") in _STOPPED_STATUSES)
    running = sum(1 for x in items if x.get("status") in ("RUNNING", "WAITING_QUOTA"))
    out = {
        "run_count": len(items),
        "request_count": sum(req_vals) if req_vals else None,
        "input_tokens": sum(in_vals) if in_vals else None,
        "output_tokens": sum(out_vals) if out_vals else None,
        "cached_tokens": sum(cache_vals) if cache_vals else None,
        "cache_hit_rate": (matched_cache / eff_in) if eff_in > 0 else None,
        "tok_s_median": percentile(tok_vals, 0.5),
        "tok_s_p90": percentile(tok_vals, 0.9),
        "success_count": succ, "failed_count": fail, "stopped_count": stop, "running_count": running,
    }
    if has_pricing:
        out["cost_cny"] = round(cost_sum, 4) if priced_runs > 0 else None
        out["priced_runs"] = priced_runs
    return out


def summarize_usage(
    runs: list[dict[str, Any]],
    by_dims: tuple[str, ...] = ("model",),
    pricing_book: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Aggregate total requests, runs, tokens, cache hit rate, and terminal counts."""
    buckets: dict[tuple[str, ...], list[dict[str, Any]]] = {}
    for r in runs:
        key = tuple(_dim_value(r, d) for d in by_dims)
        buckets.setdefault(key, []).append(r)

    has_pricing = bool(pricing_book and pricing_book.get("channels"))
    rows: list[dict[str, Any]] = []
    for key in sorted(buckets.keys(), reverse=True):
        dims_dict = {d: (None if v == MISSING else v) for d, v in zip(by_dims, key)}
        agg = _aggregate_usage_bucket(buckets[key], pricing_book=pricing_book)
        rows.append({**dims_dict, **agg})
    res: dict[str, Any] = {
        "by": list(by_dims),
        "runs_count": len(runs),
        "totals": _aggregate_usage_bucket(runs, pricing_book=pricing_book),
        "groups": rows,
    }
    if has_pricing:
        res["has_pricing"] = True
        res["total_cost_cny"] = res["totals"].get("cost_cny")
        res["unpriced_channels"] = find_unpriced_channels(runs, pricing_book)
    return res


def format_usage_table(usage_data: dict[str, Any]) -> str:
    """Format aggregated usage groups as a readable table."""
    groups = usage_data.get("groups", [])
    if not groups:
        return "没有符合条件的用量记录。"
    by_dims: list[str] = usage_data.get("by", [])
    has_pricing = bool(usage_data.get("has_pricing"))
    headers = [_BY_LABELS[d] for d in by_dims] + [
        "runs", "请求", "输入tok", "输出tok", "缓存tok", "缓存命中",
        *(["估算(元)"] if has_pricing else []),
        "tok/s(中位/P90)", "成功", "失败", "停止",
    ]
    rows: list[list[str]] = []
    for g in groups:
        tok_pair = f"{fmt_num(g.get('tok_s_median'), '.1f')}/{fmt_num(g.get('tok_s_p90'), '.1f')}"
        cost_col = [fmt_num(g.get("cost_cny"), ".2f")] if has_pricing else []
        rows.append([str(g.get(d) or MISSING) for d in by_dims] + [
            str(g["run_count"]),
            str(g["request_count"]) if g.get("request_count") is not None else MISSING,
            fmt_tokens(g.get("input_tokens")),
            fmt_tokens(g.get("output_tokens")),
            fmt_tokens(g.get("cached_tokens")),
            fmt_pct(g.get("cache_hit_rate")),
            *cost_col,
            tok_pair,
            str(g["success_count"]), str(g["failed_count"]), str(g["stopped_count"]),
        ])
    lines = [render_table(headers, rows)]
    unpriced = usage_data.get("unpriced_channels") or []
    totals = usage_data.get("totals")
    if isinstance(totals, dict):
        tot_runs = totals.get("run_count", 0)
        tot_in = totals.get("input_tokens")
        tot_out = totals.get("output_tokens")
        tot_cache = totals.get("cached_tokens")
        tot_hit = totals.get("cache_hit_rate")
        tot_cost = totals.get("cost_cny")
    else:
        tot_runs = sum(int(g.get("run_count") or 0) for g in groups)
        in_g = [int(g["input_tokens"]) for g in groups if g.get("input_tokens") is not None]
        out_g = [int(g["output_tokens"]) for g in groups if g.get("output_tokens") is not None]
        c_g = [int(g["cached_tokens"]) for g in groups if g.get("cached_tokens") is not None]
        cost_g = [float(g["cost_cny"]) for g in groups if g.get("cost_cny") is not None]
        tot_in = sum(in_g) if in_g else None
        tot_out = sum(out_g) if out_g else None
        tot_cache = sum(c_g) if c_g else None
        tot_hit = (tot_cache / tot_in) if (tot_in and tot_cache is not None and tot_in > 0) else None
        tot_cost = sum(cost_g) if cost_g else None

    total_parts = [
        f"合计: runs={tot_runs}",
        f"输入={fmt_tokens(tot_in)}",
        f"输出={fmt_tokens(tot_out)}",
        f"缓存={fmt_tokens(tot_cache)}",
        f"缓存命中={fmt_pct(tot_hit)}",
    ]
    if has_pricing:
        cost_txt = f"{tot_cost:.2f} 元" if tot_cost is not None else MISSING
        note = "（不含未定价渠道）" if unpriced else ""
        total_parts.append(f"估算总价 = {cost_txt}{note}")
    lines.append("  ".join(total_parts))
    if has_pricing and unpriced:
        lines.append(f"提示: 以下渠道尚未定价（估算显示 {MISSING}）: {', '.join(unpriced)}；运行 `ai-price-set` 可交互配置。")
    return "\n".join(lines)


def _format_window_heading(label: str) -> str:
    low = label.strip().lower()
    if low == "all":
        return "全部"
    units = {"d": "天", "h": "小时", "w": "周", "m": "分钟", "s": "秒"}
    if len(low) >= 2 and low[-1] in units and low[:-1].replace(".", "", 1).isdigit():
        return f"近 {low[:-1]} {units[low[-1]]}"
    return f"近 {label}"


def build_report(
    runs: list[dict[str, Any]],
    *,
    since: str | None = "7d",
    now: datetime | None = None,
    slow_ratio: float = 0.65,
    compact_threshold: int = 5,
    min_model_runs: int = 3,
    pricing_book: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a compact 24h and --since overview with model median speeds and anomalous runs."""
    window_label = since.strip() if isinstance(since, str) and since.strip() else "7d"
    ref = now or datetime.now(timezone.utc)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=timezone.utc)
    cutoff_24h = ref - timedelta(hours=24)
    runs_24h = [
        r for r in runs
        if (dt := parse_iso_timestamp(r.get("started_at"))) is not None and dt >= cutoff_24h
    ]
    totals_24h = _aggregate_usage_bucket(runs_24h, pricing_book=pricing_book)
    totals_window = _aggregate_usage_bucket(runs, pricing_book=pricing_book)

    by_mc: dict[tuple[str, str | None, str | None], list[dict[str, Any]]] = {}
    for r in runs:
        by_mc.setdefault((r["agent"], r.get("model"), r.get("channel")), []).append(r)

    models: list[dict[str, Any]] = []
    model_medians: dict[tuple[str, str | None, str | None], float] = {}
    for (ag, mod, ch), items in sorted(by_mc.items(), key=lambda kv: (-len(kv[1]), kv[0][0], kv[0][1] or "", kv[0][2] or "")):
        tok_vals = [float(x["output_tok_per_sec"]) for x in items if x.get("output_tok_per_sec") is not None]
        dur_vals = [float(x["duration_seconds"]) for x in items if x.get("duration_seconds") is not None]
        cache_vals = [float(x["cache_hit_rate"]) for x in items if x.get("cache_hit_rate") is not None]
        term = [x for x in items if x.get("status") not in (None, "RUNNING", "WAITING_QUOTA")]
        succ = sum(1 for x in term if x.get("status") == "SUCCESS")
        tok_med = percentile(tok_vals, 0.5)
        if tok_med is not None and len(tok_vals) >= min_model_runs:
            model_medians[(ag, mod, ch)] = tok_med
        models.append({
            "agent": ag, "model": mod, "channel": ch, "run_count": len(items),
            "success_rate": (succ / len(term)) if term else None,
            "tok_s_median": tok_med, "duration_median": percentile(dur_vals, 0.5),
            "cache_hit_median": percentile(cache_vals, 0.5),
        })

    anomalies: list[dict[str, Any]] = []
    for r in runs:
        reasons: list[str] = []
        st = r.get("status")
        if st in _FAILED_STATUSES or st in _STOPPED_STATUSES:
            ec = f"({r['exit_code']})" if r.get("exit_code") is not None else ""
            et = f":{r['error_type']}" if r.get("error_type") and r["error_type"] != st else ""
            reasons.append(f"失败/{st}{ec}{et}")
        comp = r.get("compacted_count")
        if comp is not None and comp >= compact_threshold:
            reasons.append(f"高压缩({comp}次)")
        tok_s = r.get("output_tok_per_sec")
        med = model_medians.get((r["agent"], r.get("model"), r.get("channel")))
        if tok_s is not None and med is not None and med > 0 and tok_s < slow_ratio * med:
            reasons.append(f"偏慢({tok_s:.1f} vs 中位{med:.1f})")
        if reasons:
            anomalies.append({
                "id": r["id"], "agent": r["agent"], "model": r.get("model"), "channel": r.get("channel"),
                "started_at": r.get("started_at"), "duration_seconds": r.get("duration_seconds"),
                "output_tok_per_sec": tok_s, "compacted_count": comp, "status": st, "reasons": reasons,
            })

    return {
        "window_label": window_label, "totals_24h": totals_24h,
        "totals_window": totals_window, "models": models, "anomalies": anomalies,
        "has_pricing": bool(pricing_book and pricing_book.get("channels")),
    }


def format_report(report: dict[str, Any], max_anomalies: int = 15) -> str:
    """Format 24h and --since overview, model medians, and anomalous runs for one-screen reading."""
    w_label = str(report.get("window_label") or "7d")
    w_heading = _format_window_heading(w_label)
    has_pricing = bool(report.get("has_pricing"))
    win_headers = [
        "窗口", "runs", "请求", "输入/输出/缓存", "缓存命中",
        *(["估算(元)"] if has_pricing else []),
        "tok/s(中位/P90)", "成功/失败/停止",
    ]
    win_rows: list[list[str]] = []
    for label, key in (("24h", "totals_24h"), (w_label, "totals_window")):
        b = report[key]
        triple = "/".join([
            fmt_tokens(b.get("input_tokens")),
            fmt_tokens(b.get("output_tokens")),
            fmt_tokens(b.get("cached_tokens")),
        ])
        tok_pair = f"{fmt_num(b.get('tok_s_median'), '.1f')}/{fmt_num(b.get('tok_s_p90'), '.1f')}"
        cost_col = [fmt_num(b.get("cost_cny"), ".2f")] if has_pricing else []
        win_rows.append([
            label, str(b["run_count"]),
            str(b["request_count"]) if b.get("request_count") is not None else MISSING,
            triple, fmt_pct(b.get("cache_hit_rate")), *cost_col, tok_pair,
            f"{b['success_count']}/{b['failed_count']}/{b['stopped_count']}",
        ])
    sections = ["== 总用量对比 ==", render_table(win_headers, win_rows)]

    m_headers = ["代理", "模型", "渠道", "runs", "成功率", "tok/s中位", "时长中位", "缓存命中中位"]
    m_rows = [[
        str(m["agent"]), str(m.get("model") or MISSING), str(m.get("channel") or MISSING),
        str(m["run_count"]), fmt_pct(m.get("success_rate")),
        fmt_num(m.get("tok_s_median"), ".1f"), fmt_num(m.get("duration_median"), ".1f", "s"),
        fmt_pct(m.get("cache_hit_median")),
    ] for m in report.get("models", [])]
    sections.append(f"\n== {w_heading}各模型速度中位数 ==")
    sections.append(render_table(m_headers, m_rows) if m_rows else "没有模型记录。")

    anoms = report.get("anomalies", [])
    sections.append(f"\n== {w_heading}异常 Run（共 {len(anoms)} 条）==")
    if anoms:
        a_headers = ["run_id", "代理", "模型", "时长", "tok/s", "异常原因"]
        a_rows = [[
            str(a["id"]), str(a["agent"]), str(a.get("model") or MISSING),
            fmt_num(a.get("duration_seconds"), ".1f", "s"),
            fmt_num(a.get("output_tok_per_sec"), ".1f"),
            "; ".join(a["reasons"]),
        ] for a in anoms[:max_anomalies]]
        sections.append(render_table(a_headers, a_rows))
        if len(anoms) > max_anomalies:
            sections.append(f"（仅展示前 {max_anomalies} 条，全部请用 --json 查看）")
    else:
        sections.append("无异常 run。")
    return "\n".join(sections)
