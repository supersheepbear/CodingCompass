"""Collect and normalize AI agent run quality metrics from local logs."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

from .agent_stats_codex import (
    collect_standalone_codex_runs,
    extract_codex_stream_cids,
    index_codex_rollouts,
    load_codex_failover_log,
    parse_codex_rollout,
    resolve_codex_channel,
)
from .agent_stats_commandcode import (
    enrich_commandcode_run,
    index_commandcode_sessions,
)
from .agent_stats_opencode import enrich_opencode_run
from .agent_stats_streams import (
    add_opt_float,
    add_opt_int,
    parse_agy_streams,
    parse_iso_timestamp,
    parse_since,
    read_json_dict,
)
from .agent_stats_zcode import enrich_zcode_run
from .run_folders import get_default_runs_dir, is_reserved_runs_entry

SUPPORTED_AGENTS = ("codex", "agy", "commandcode", "opencode", "zcode")


def find_turn_dirs(run_dir: Path) -> list[Path]:
    """Return ordered turn directories (or [run_dir] for legacy single-turn layouts)."""
    turns_dir = run_dir / "turns"
    if turns_dir.is_dir():
        return [d for d in sorted(turns_dir.iterdir()) if d.is_dir() and d.name.isdigit()]
    if (run_dir / "result.json").is_file() or (run_dir / "stream.ndjson").is_file():
        return [run_dir]
    return []


def _turn_duration_seconds(res: dict[str, Any]) -> float | None:
    dur = res.get("duration")
    if not isinstance(dur, bool) and isinstance(dur, (int, float)) and dur >= 0:
        return float(dur)
    st, en = parse_iso_timestamp(res.get("started_at")), parse_iso_timestamp(res.get("ended_at"))
    if st is not None and en is not None and en >= st:
        return (en - st).total_seconds()
    return None


def _extract_error_type(status: str | None, turn_results: list[dict[str, Any]], stream_err: str | None) -> str | None:
    if stream_err:
        return stream_err
    if not status or status in ("SUCCESS", "RUNNING", "WAITING_QUOTA"):
        return None
    latest = turn_results[-1] if turn_results else {}
    err_details = latest.get("error_details") if isinstance(latest.get("error_details"), dict) else {}
    if err_details.get("exception_type"):
        return str(err_details["exception_type"])
    err_msg = str(latest.get("error") or "")
    if any(k in err_msg.lower() for k in ("quota", "429", "rate limit")):
        return "quota/rate_limit"
    if err_msg.startswith("Command Code:"):
        parts = err_msg.split(":", 2)
        if len(parts) >= 2 and parts[1].strip():
            return parts[1].strip()
    if err_details.get("stage"):
        return f"{status}({err_details['stage']})"
    return status


def collect_cids(
    run_json: dict[str, Any], turn_results: list[dict[str, Any]], extra: list[str] = (), *, lower: bool = False
) -> list[str]:
    """Collect deduplicated conversation IDs across run.json, turn results, and stream events."""
    cids: list[str] = []
    for raw in [run_json.get("conversation_id"), *(r.get("conversation_id") for r in turn_results), *extra]:
        if raw:
            val = str(raw).lower() if lower else str(raw)
            if val not in cids:
                cids.append(val)
    return cids


def _latest_usage(turn_results: list[dict[str, Any]]) -> dict[str, Any] | None:
    for res in reversed(turn_results):
        u = res.get("usage")
        if isinstance(u, dict):
            return u
    return None


def _enrich_agy(
    turn_dirs: list[Path], turn_results: list[dict[str, Any]],
    run_json: dict[str, Any], duration_seconds: float | None,
) -> dict[str, Any]:
    st = parse_agy_streams(turn_dirs)
    req_count = st["request_count"]
    if req_count is not None:
        raw_in, out_tok, cache_tok = st["input_tokens"], st["output_tokens"], st["cached_tokens"]
    elif (u := _latest_usage(turn_results)) is not None:
        raw_in = add_opt_int(None, u.get("input_tokens"))
        out_tok = add_opt_int(None, u.get("output_tokens"))
        cache_tok = add_opt_int(None, u.get("cache_read_tokens", u.get("cached_input_tokens")))
    else:
        raw_in = out_tok = cache_tok = None
    # agy reports uncached-only input_tokens; normalize to total prompt input (uncached + cached) to match codex/commandcode.
    in_tok = (raw_in + cache_tok) if (raw_in is not None and cache_tok is not None) else raw_in
    cache_hit = cache_tok / in_tok if (in_tok is not None and cache_tok is not None and in_tok > 0) else None
    tool_s = st["tool_seconds"]
    if tool_s is not None and duration_seconds is not None and st["model_seconds"] is not None:
        tool_s = min(tool_s, max(0.0, duration_seconds - st["model_seconds"]))
    tok_s, basis = None, None
    if out_tok is not None and st["model_seconds"] and st["model_seconds"] > 0:
        tok_s, basis = out_tok / st["model_seconds"], "model"
    elif out_tok is not None and duration_seconds and duration_seconds > 0:
        tok_s, basis = out_tok / duration_seconds, "end_to_end"
    return {
        "model": st["model"], "channel": str(run_json["provider"]) if run_json.get("provider") else None,
        "request_count": req_count, "input_tokens": in_tok, "output_tokens": out_tok, "cached_tokens": cache_tok,
        "cache_hit_rate": cache_hit, "tool_seconds": tool_s, "output_tok_per_sec": tok_s, "throughput_basis": basis,
    }


def _enrich_codex(
    turn_dirs: list[Path], turn_results: list[dict[str, Any]], run_json: dict[str, Any],
    started_at: datetime | None, duration_seconds: float | None,
    codex_index: dict[str, list[Path]], failover_by_id: dict[str, dict[str, Any]],
    failover_picks: list[dict[str, Any]], linked_codex_paths: set[Path],
) -> dict[str, Any]:
    cids = collect_cids(run_json, turn_results, extract_codex_stream_cids(turn_dirs), lower=True)
    rollout_paths, seen_rp = [], set()
    for cid in cids:
        for rp in codex_index.get(cid, []):
            res_rp = rp.resolve()
            if res_rp not in seen_rp:
                seen_rp.add(res_rp)
                rollout_paths.append(rp)
                linked_codex_paths.add(res_rp)
    parsed = [pr for rp in rollout_paths if (pr := parse_codex_rollout(rp))]
    m_prov = next((pr["model_provider"] for pr in parsed if pr.get("model_provider")), None)
    model = next((pr["model"] for pr in parsed if pr.get("model")), None)
    start = started_at or min((pr["started_at"] for pr in parsed if pr.get("started_at")), default=None)
    channel = resolve_codex_channel(rollout_paths, m_prov, run_json, failover_by_id, failover_picks, start)
    spans = [pr["span_seconds"] for pr in parsed if pr.get("span_seconds") is not None]
    span_total = sum(spans) if spans else None
    dur = duration_seconds if duration_seconds is not None else span_total
    req_count = in_tok = out_tok = cache_tok = compacted = None
    tool_s: float | None = None
    stream_err: str | None = None
    for pr in parsed:
        req_count = add_opt_int(req_count, pr.get("request_count"))
        in_tok = add_opt_int(in_tok, pr.get("input_tokens"))
        out_tok = add_opt_int(out_tok, pr.get("output_tokens"))
        cache_tok = add_opt_int(cache_tok, pr.get("cached_tokens"))
        tool_s = add_opt_float(tool_s, pr.get("tool_seconds"))
        compacted = add_opt_int(compacted, pr.get("compacted_count"))
        stream_err = stream_err or pr.get("error_type")
    if in_tok is None and out_tok is None and (u := _latest_usage(turn_results)) is not None:
        in_tok = add_opt_int(None, u.get("input_tokens"))
        out_tok = add_opt_int(None, u.get("output_tokens"))
        cache_tok = add_opt_int(None, u.get("cached_input_tokens", u.get("cache_read_tokens")))
    cache_hit = cache_tok / in_tok if (in_tok is not None and cache_tok is not None and in_tok > 0) else None
    basis_span = span_total if span_total is not None else dur
    tok_s, basis = None, None
    if out_tok is not None and basis_span is not None and tool_s is not None and (basis_span - tool_s) > 0:
        tok_s, basis = out_tok / (basis_span - tool_s), "non_tool"
    elif out_tok is not None and dur and dur > 0:
        tok_s, basis = out_tok / dur, "end_to_end"
    return {
        "model": model, "channel": channel, "started_at": start, "duration_seconds": dur,
        "request_count": req_count, "input_tokens": in_tok, "output_tokens": out_tok,
        "cached_tokens": cache_tok, "cache_hit_rate": cache_hit, "tool_seconds": tool_s,
        "output_tok_per_sec": tok_s, "throughput_basis": basis,
        "compacted_count": compacted, "stream_err": stream_err,
    }


def _build_agy_task_run(
    run_dir: Path, run_json: dict[str, Any], codex_index: dict[str, list[Path]],
    failover_by_id: dict[str, dict[str, Any]], failover_picks: list[dict[str, Any]],
    cc_index: dict[str, tuple[Path, Path | None]], linked_codex_paths: set[Path],
) -> dict[str, Any]:
    run_id = str(run_json.get("run_id") or run_dir.name)
    agent = str(run_json.get("agent") or run_json.get("backend") or "")
    model = str(run_json["model"]) if run_json.get("model") else None
    turn_dirs = find_turn_dirs(run_dir)
    turn_results = [r for td in turn_dirs if (r := read_json_dict(td / "result.json")) is not None]
    if not turn_results and (top := read_json_dict(run_dir / "result.json")) is not None:
        turn_results = [top]

    starts = [parse_iso_timestamp(r.get("started_at")) for r in turn_results]
    started_at = min((dt for dt in starts if dt is not None), default=None) or parse_iso_timestamp(run_json.get("created_at"))
    turn_durs = [_turn_duration_seconds(r) for r in turn_results]
    dur = sum(d for d in turn_durs if d is not None) if turn_durs and all(d is not None for d in turn_durs) else None
    latest_res = turn_results[-1] if turn_results else {}
    status = latest_res.get("status") or run_json.get("latest_status")
    raw_ec = latest_res.get("exit_code")
    exit_code = int(raw_ec) if (not isinstance(raw_ec, bool) and isinstance(raw_ec, int)) else None

    if agent == "agy":
        extra = _enrich_agy(turn_dirs, turn_results, run_json, dur)
    elif agent == "codex":
        extra = _enrich_codex(turn_dirs, turn_results, run_json, started_at, dur, codex_index, failover_by_id, failover_picks, linked_codex_paths)
        started_at = extra.get("started_at", started_at)
        dur = extra.get("duration_seconds", dur)
    elif agent == "opencode":
        extra = enrich_opencode_run(turn_dirs, turn_results, run_json, dur, run_dir=run_dir)
    elif agent == "zcode":
        extra = enrich_zcode_run(turn_dirs, turn_results, dur)
    else:
        extra = enrich_commandcode_run(
            turn_dirs, turn_results, run_json, dur, cc_index,
            collect_cids(run_json, turn_results),
        )

    channel = str(run_json["channel"]) if run_json.get("channel") else extra.get("channel")
    tool_s = extra.get("tool_seconds")
    tool_ratio = min(1.0, tool_s / dur) if (tool_s is not None and dur and dur > 0) else None
    return {
        "id": run_id, "agent": agent, "model": model or extra.get("model"), "channel": channel,
        "started_at": started_at.isoformat() if started_at else None, "_started_dt": started_at,
        "duration_seconds": dur, "request_count": extra.get("request_count"),
        "input_tokens": extra.get("input_tokens"), "output_tokens": extra.get("output_tokens"),
        "cached_tokens": extra.get("cached_tokens"), "cache_hit_rate": extra.get("cache_hit_rate"),
        "output_tok_per_sec": extra.get("output_tok_per_sec"), "throughput_basis": extra.get("throughput_basis"),
        "tool_seconds": tool_s, "tool_time_ratio": tool_ratio,
        "status": str(status) if status else None, "exit_code": exit_code,
        "error_type": _extract_error_type(status, turn_results, extra.get("stream_err")),
        "compacted_count": extra.get("compacted_count"),
        "stream_restarts": extra.get("stream_restarts"), "api_retries": extra.get("api_retries"),
        "cost_usd": extra.get("cost_usd"),
    }


def scan_run_candidates(
    r_dir: Path, cutoff: datetime | None, agent: str | None, model: str | None, run_id: str | None
) -> list[tuple[Path, dict[str, Any]]]:
    """Scan run directories pre-filtered by mtime, agent, model, and run_id."""
    if not r_dir.is_dir():
        return []
    entries = [r_dir / run_id] if run_id else list(r_dir.iterdir())
    cutoff_ep = cutoff.timestamp() if cutoff is not None else None
    out: list[tuple[Path, dict[str, Any]]] = []
    for entry in entries:
        if not entry.is_dir() or is_reserved_runs_entry(entry.name):
            continue
        rj_path = entry / "run.json"
        if cutoff_ep is not None and not run_id:
            try:
                if rj_path.stat().st_mtime < cutoff_ep:
                    continue
            except OSError:
                continue
        rj = read_json_dict(rj_path)
        if rj is None:
            continue
        ag = str(rj.get("agent") or rj.get("backend") or "")
        if ag not in SUPPORTED_AGENTS or (agent and ag != agent):
            continue
        if model and rj.get("model") and model.lower() not in str(rj["model"]).lower():
            continue
        if cutoff is not None:
            ts_vals = [parse_iso_timestamp(rj.get(k)) for k in ("updated_at", "created_at")]
            best_ts = max((t for t in ts_vals if t is not None), default=None)
            if best_ts is not None and best_ts < cutoff:
                continue
        out.append((entry, rj))
    return out


def collect_runs(
    *, since: str | None = "24h", until: str | None = None, agent: str | None = None,
    model: str | None = None, channel: str | None = None, run_id: str | None = None,
    runs_dir: Path | None = None, codex_dir: Path | None = None,
    commandcode_dir: Path | None = None, now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Collect normalized per-run quality metrics from local logs."""
    cutoff = parse_since(since, now=now)
    until_dt = parse_since(until, now=now) if until else None
    cutoff_ep = cutoff.timestamp() if cutoff is not None else None
    r_dir = runs_dir if runs_dir is not None else get_default_runs_dir()
    c_dir = codex_dir if codex_dir is not None else (Path.home() / ".codex")
    cc_dir = commandcode_dir if commandcode_dir is not None else (Path.home() / ".commandcode")

    candidates = scan_run_candidates(r_dir, cutoff, agent, model, run_id)
    need_codex = (agent in (None, "codex")) and c_dir.is_dir() and (
        not run_id or not candidates or any(str(rj.get("agent") or rj.get("backend")) == "codex" for _, rj in candidates)
    )
    need_cc = any(str(rj.get("agent") or rj.get("backend")) == "commandcode" for _, rj in candidates) and cc_dir.is_dir()
    codex_index, all_rollouts = index_codex_rollouts(c_dir, cutoff_epoch=cutoff_ep) if need_codex else ({}, [])
    failover_by_id, failover_picks = load_codex_failover_log(c_dir) if need_codex else ({}, [])
    cc_index = index_commandcode_sessions(cc_dir, cutoff_epoch=cutoff_ep) if need_cc else {}

    linked_codex: set[Path] = set()
    records = [_build_agy_task_run(e, rj, codex_index, failover_by_id, failover_picks, cc_index, linked_codex) for e, rj in candidates]
    if need_codex and (not run_id or not records):
        records.extend(collect_standalone_codex_runs(c_dir, all_rollouts, linked_codex, cutoff))

    filtered: list[dict[str, Any]] = []
    for rec in records:
        if run_id and rec["id"] != run_id or agent and rec["agent"] != agent:
            continue
        if model and (not rec["model"] or model.lower() not in rec["model"].lower()):
            continue
        if channel and (not rec["channel"] or channel.lower() not in rec["channel"].lower()):
            continue
        dt = rec.pop("_started_dt", None)
        if dt is not None and ((cutoff is not None and dt < cutoff) or (until_dt is not None and dt > until_dt)):
            continue
        filtered.append(rec)

    filtered.sort(key=lambda r: (r["started_at"] or "", r["id"]), reverse=True)
    return filtered
