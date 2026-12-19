"""Per-request history collection and table formatting for agent-stats."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

from .agent_stats import collect_cids, find_turn_dirs, scan_run_candidates
from .agent_stats_codex import (
    extract_codex_stream_cids,
    index_codex_rollouts,
    load_codex_failover_log,
    parse_codex_rollout,
    resolve_codex_channel,
)
from .agent_stats_commandcode import (
    index_commandcode_sessions,
    parse_commandcode_session_jsonl,
    parse_commandcode_streams,
)
from .agent_stats_opencode import parse_opencode_streams, resolve_opencode_channel
from .agent_stats_report import MISSING, fmt_dt, fmt_num, fmt_tokens, render_table
from .agent_stats_streams import parse_agy_streams, parse_agy_transcript, parse_iso_timestamp, parse_since, read_json_dict
from .run_folders import get_default_runs_dir


def _req_record(
    *, ts: str | None, run_id: str, agent: str, model: str | None, channel: str | None,
    in_tok: int | None, out_tok: int | None, cache_tok: int | None,
    duration_seconds: float | None, compacted: bool | None, error: str | None,
) -> dict[str, Any]:
    return {
        "timestamp": ts, "run_id": run_id, "agent": agent, "model": model, "channel": channel,
        "input_tokens": in_tok, "output_tokens": out_tok, "cached_tokens": cache_tok,
        "duration_seconds": duration_seconds, "compacted": compacted, "error": error,
    }


def _collect_agy_requests(
    run_id: str, run_json: dict[str, Any], turn_dirs: list[Path],
    turn_results: list[dict[str, Any]], brain_dir: Path,
) -> list[dict[str, Any]]:
    st = parse_agy_streams(turn_dirs, collect_requests=True)
    model = str(run_json["model"]) if run_json.get("model") else st["model"]
    channel = str(run_json["channel"]) if run_json.get("channel") else (
        str(run_json["provider"]) if run_json.get("provider") else None
    )
    cids = collect_cids(run_json, turn_results, st["conversation_ids"])
    by_idx: dict[Any, str] = {}
    ordered: list[str] = []
    for cid in cids:
        if brain_dir.is_dir():
            idx_map, ord_list = parse_agy_transcript(brain_dir, cid)
            by_idx.update(idx_map)
            ordered.extend(ord_list)

    out: list[dict[str, Any]] = []
    for pos, req in enumerate(st["requests"]):
        s_idx = req.get("step_index")
        ts = by_idx.get(s_idx) if s_idx is not None else None
        if ts is None and pos < len(ordered) and len(ordered) == len(st["requests"]):
            ts = ordered[pos]
        r_in, r_cache = req["input_tokens"], req["cached_tokens"]
        norm_in = (r_in + r_cache) if (r_in is not None and r_cache is not None) else r_in
        out.append(_req_record(
            ts=ts, run_id=run_id, agent="agy", model=model, channel=channel,
            in_tok=norm_in, out_tok=req["output_tokens"], cache_tok=r_cache,
            duration_seconds=req["duration_seconds"], compacted=None, error=req["error"],
        ))
    return out


def _collect_codex_requests(
    run_id: str, run_json: dict[str, Any], turn_dirs: list[Path], turn_results: list[dict[str, Any]],
    codex_index: dict[str, list[Path]], failover_by_id: dict[str, dict[str, Any]],
    failover_picks: list[dict[str, Any]], linked_paths: set[Path],
) -> list[dict[str, Any]]:
    cids = collect_cids(run_json, turn_results, extract_codex_stream_cids(turn_dirs), lower=True)
    rollout_paths: list[Path] = []
    seen_rp: set[Path] = set()
    for cid in cids:
        for rp in codex_index.get(cid, []):
            res = rp.resolve()
            if res not in seen_rp:
                seen_rp.add(res)
                rollout_paths.append(rp)
                linked_paths.add(res)

    base_model = str(run_json["model"]) if run_json.get("model") else None
    out: list[dict[str, Any]] = []
    for rp in rollout_paths:
        pr = parse_codex_rollout(rp, collect_requests=True)
        if not pr:
            continue
        channel = str(run_json["channel"]) if run_json.get("channel") else resolve_codex_channel(
            [rp], pr.get("model_provider"), run_json, failover_by_id, failover_picks, pr.get("started_at")
        )
        for req in pr["requests"]:
            out.append(_req_record(
                ts=req["timestamp"], run_id=run_id, agent="codex",
                model=req.get("model") or base_model or pr.get("model"), channel=channel,
                in_tok=req["input_tokens"], out_tok=req["output_tokens"], cache_tok=req["cached_tokens"],
                duration_seconds=req["duration_seconds"], compacted=req["compacted"], error=req["error"],
            ))
    return out


def _collect_cc_requests(
    run_id: str, run_json: dict[str, Any], turn_dirs: list[Path],
    turn_results: list[dict[str, Any]], cc_index: dict[str, tuple[Path, Path | None]],
) -> list[dict[str, Any]]:
    st = parse_commandcode_streams(turn_dirs, collect_requests=True)
    model = str(run_json["model"]) if run_json.get("model") else st["model"]
    channel = str(run_json["channel"]) if run_json.get("channel") else (
        str(run_json["provider"]) if run_json.get("provider") else None
    )
    cc_reqs: list[dict[str, Any]] = []
    for cid in collect_cids(run_json, turn_results, st["conversation_ids"]):
        if cid in cc_index:
            cc_info = parse_commandcode_session_jsonl(cc_index[cid][0])
            cc_reqs.extend(cc_info.get("requests") or [])
            model = model or cc_info.get("model")

    stream_reqs = st["requests"]
    out: list[dict[str, Any]] = []
    if stream_reqs:
        # Match timestamps/Turn-1 duration from session .jsonl when counts align on non-error entries.
        normal_count = sum(1 for r in stream_reqs if r.get("input_tokens") is not None or r.get("output_tokens") is not None)
        can_align = len(cc_reqs) == normal_count and normal_count > 0
        cc_idx = 0
        for req in stream_reqs:
            ts, dur = None, None
            if req.get("input_tokens") is not None or req.get("output_tokens") is not None:
                if can_align and cc_idx < len(cc_reqs):
                    ts = cc_reqs[cc_idx].get("timestamp")
                    dur = cc_reqs[cc_idx].get("duration_seconds")
                cc_idx += 1
            out.append(_req_record(
                ts=ts, run_id=run_id, agent="commandcode", model=req.get("model") or model, channel=channel,
                in_tok=req["input_tokens"], out_tok=req["output_tokens"], cache_tok=req["cached_tokens"],
                duration_seconds=dur, compacted=None, error=req["error"],
            ))
    elif cc_reqs:
        for req in cc_reqs:
            out.append(_req_record(
                ts=req.get("timestamp"), run_id=run_id, agent="commandcode",
                model=req.get("model") or model, channel=channel,
                in_tok=req["input_tokens"], out_tok=req["output_tokens"], cache_tok=req["cached_tokens"],
                duration_seconds=req.get("duration_seconds"), compacted=None, error=None,
            ))
    return out


def _collect_opencode_requests(
    run_id: str, run_json: dict[str, Any], turn_dirs: list[Path], run_dir: Path | None = None,
) -> list[dict[str, Any]]:
    st = parse_opencode_streams(turn_dirs, collect_requests=True)
    model = str(run_json["model"]) if run_json.get("model") else st["model"]
    channel = str(run_json["channel"]) if run_json.get("channel") else resolve_opencode_channel(
        run_json, turn_dirs, run_dir=run_dir,
    )
    return [
        _req_record(
            ts=req.get("timestamp"), run_id=run_id, agent="opencode",
            model=req.get("model") or model, channel=channel,
            in_tok=req["input_tokens"], out_tok=req["output_tokens"], cache_tok=req["cached_tokens"],
            duration_seconds=req["duration_seconds"], compacted=None, error=req["error"],
        )
        for req in st["requests"]
    ]


def collect_requests(
    *, since: str | None = "24h", until: str | None = None, agent: str | None = None,
    model: str | None = None, channel: str | None = None, run_id: str | None = None,
    runs_dir: Path | None = None, codex_dir: Path | None = None,
    commandcode_dir: Path | None = None, brain_dir: Path | None = None, now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Collect per-request records across codex, agy, commandcode, and opencode."""
    cutoff = parse_since(since, now=now)
    until_dt = parse_since(until, now=now) if until else None
    cutoff_ep = cutoff.timestamp() if cutoff is not None else None
    r_dir = runs_dir if runs_dir is not None else get_default_runs_dir()
    c_dir = codex_dir if codex_dir is not None else (Path.home() / ".codex")
    cc_dir = commandcode_dir if commandcode_dir is not None else (Path.home() / ".commandcode")
    b_dir = brain_dir if brain_dir is not None else (Path.home() / ".gemini" / "antigravity-cli" / "brain")

    candidates = scan_run_candidates(r_dir, cutoff, agent, model, run_id)
    need_codex = (agent in (None, "codex")) and c_dir.is_dir() and (
        not run_id or not candidates or any(str(rj.get("agent") or rj.get("backend")) == "codex" for _, rj in candidates)
    )
    need_cc = any(str(rj.get("agent") or rj.get("backend")) == "commandcode" for _, rj in candidates) and cc_dir.is_dir()
    codex_index, all_rollouts = index_codex_rollouts(c_dir, cutoff_epoch=cutoff_ep) if need_codex else ({}, [])
    failover_by_id, failover_picks = load_codex_failover_log(c_dir) if need_codex else ({}, [])
    cc_index = index_commandcode_sessions(cc_dir, cutoff_epoch=cutoff_ep) if need_cc else {}

    linked_codex: set[Path] = set()
    records: list[dict[str, Any]] = []
    for entry, rj in candidates:
        rid = str(rj.get("run_id") or entry.name)
        ag = str(rj.get("agent") or rj.get("backend") or "")
        turn_dirs = find_turn_dirs(entry)
        turn_results = [r for td in turn_dirs if (r := read_json_dict(td / "result.json")) is not None]
        if ag == "agy":
            records.extend(_collect_agy_requests(rid, rj, turn_dirs, turn_results, b_dir))
        elif ag == "codex":
            records.extend(_collect_codex_requests(rid, rj, turn_dirs, turn_results, codex_index, failover_by_id, failover_picks, linked_codex))
        elif ag == "commandcode":
            records.extend(_collect_cc_requests(rid, rj, turn_dirs, turn_results, cc_index))
        elif ag == "opencode":
            records.extend(_collect_opencode_requests(rid, rj, turn_dirs, run_dir=entry))

    if need_codex and (c_dir / "sessions").is_dir() and (not run_id or not records):
        sess_root = (c_dir / "sessions").resolve()
        for rp in all_rollouts:
            res_rp = rp.resolve()
            if res_rp in linked_codex or not res_rp.is_relative_to(sess_root):
                continue
            pr = parse_codex_rollout(rp, collect_requests=True)
            if not pr:
                continue
            sid = pr.get("session_id") or rp.stem
            if run_id and sid != run_id:
                continue
            for req in pr["requests"]:
                records.append(_req_record(
                    ts=req["timestamp"], run_id=sid, agent="codex",
                    model=req.get("model") or pr.get("model"), channel=pr.get("model_provider"),
                    in_tok=req["input_tokens"], out_tok=req["output_tokens"], cache_tok=req["cached_tokens"],
                    duration_seconds=req["duration_seconds"], compacted=req["compacted"], error=req["error"],
                ))

    filtered: list[dict[str, Any]] = []
    for rec in records:
        if run_id and rec["run_id"] != run_id or agent and rec["agent"] != agent:
            continue
        if model and (not rec["model"] or model.lower() not in rec["model"].lower()):
            continue
        if channel and (not rec["channel"] or channel.lower() not in rec["channel"].lower()):
            continue
        dt = parse_iso_timestamp(rec["timestamp"])
        if dt is not None and ((cutoff is not None and dt < cutoff) or (until_dt is not None and dt > until_dt)):
            continue
        filtered.append(rec)

    filtered.sort(key=lambda r: (r["timestamp"] or "", r["run_id"]), reverse=True)
    return filtered


def format_requests_table(requests: list[dict[str, Any]]) -> str:
    """Format per-request records as a one-line-per-request table."""
    if not requests:
        return "没有符合条件的模型请求记录。"
    headers = ["时间", "run_id", "代理", "模型", "渠道", "输入/输出/缓存", "耗时", "压缩", "错误"]
    rows: list[list[str]] = []
    for r in requests:
        triple = "/".join([
            fmt_tokens(r.get("input_tokens")),
            fmt_tokens(r.get("output_tokens")),
            fmt_tokens(r.get("cached_tokens")),
        ])
        comp = MISSING if r.get("compacted") is None else ("是" if r["compacted"] else "否")
        rows.append([
            fmt_dt(r.get("timestamp")), str(r["run_id"]), str(r["agent"]),
            str(r.get("model") or MISSING), str(r.get("channel") or MISSING),
            triple, fmt_num(r.get("duration_seconds"), ".1f", "s"),
            comp, str(r.get("error") or MISSING),
        ])
    return render_table(headers, rows)
