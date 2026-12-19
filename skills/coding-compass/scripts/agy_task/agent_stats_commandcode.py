"""Read-only Command Code stream.ndjson and session JSONL parsers."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

from .agent_stats_streams import (
    add_opt_float,
    add_opt_int,
    extract_usage_triple,
    iter_ndjson,
    parse_iso_timestamp,
)

_CC_NEEDLES = (
    '"model_request_', '"tool_completed"', '"tool_errored"',
    '"stream_restart"', '"api_retry"', '"run_error"', '"run_start"', '"result"',
)


def index_commandcode_sessions(
    commandcode_dir: Path, cutoff_epoch: float | None = None
) -> dict[str, tuple[Path, Path | None]]:
    """Index ~/.commandcode/projects/<slug>/<session-id>.jsonl by session ID."""
    projects_dir = commandcode_dir / "projects"
    index: dict[str, tuple[Path, Path | None]] = {}
    if not projects_dir.is_dir():
        return index
    for path in projects_dir.glob("*/*.jsonl"):
        if path.name.endswith(".checkpoints.jsonl"):
            continue
        if cutoff_epoch is not None:
            try:
                if path.stat().st_mtime < cutoff_epoch:
                    continue
            except OSError:
                continue
        meta = path.with_suffix(".meta.json")
        index[path.stem] = (path, meta if meta.is_file() else None)
    return index


def parse_commandcode_streams(turn_dirs: list[Path], collect_requests: bool = False) -> dict[str, Any]:
    """Parse Command Code stream.ndjson files across turns."""
    req_count = 0
    in_tok: int | None = None
    out_tok: int | None = None
    cache_tok: int | None = None
    model: str | None = None
    tool_ids: set[tuple[str, str]] = set()
    tool_dur_ms: float | None = None
    restarts = retries = 0
    error_types: list[str] = []
    conv_ids: list[str] = []
    requests: list[dict[str, Any]] = []
    pending_notes: list[str] = []

    for turn_dir in turn_dirs:
        for obj in iter_ndjson(turn_dir / "stream.ndjson", _CC_NEEDLES):
            sid = obj.get("sessionId")
            if sid and str(sid) not in conv_ids:
                conv_ids.append(str(sid))
            ev = obj.get("event") if obj.get("type") == "event" else obj
            if not isinstance(ev, dict):
                continue
            kind = ev.get("type")
            if kind in ("model_request_start", "model_request_end") and ev.get("model") and not model:
                model = str(ev["model"])
            if kind == "model_request_end":
                req_count += 1
                r_in, r_out, r_cache = extract_usage_triple(
                    ev.get("usage"), ("inputTokens", "outputTokens", ("cacheReadTokens",))
                )
                in_tok = add_opt_int(in_tok, r_in)
                out_tok = add_opt_int(out_tok, r_out)
                cache_tok = add_opt_int(cache_tok, r_cache)
                if collect_requests:
                    requests.append({
                        "model": ev.get("model") or model,
                        "input_tokens": r_in, "output_tokens": r_out, "cached_tokens": r_cache,
                        "duration_seconds": None, "compacted": None,
                        "error": ", ".join(pending_notes) if pending_notes else None,
                    })
                    pending_notes.clear()
            elif kind in ("tool_completed", "tool_errored"):
                tool_ids.add((turn_dir.name, str(ev.get("toolCallId") or len(tool_ids))))
                dur_ms = ev.get("durationMs")
                if not isinstance(dur_ms, bool) and isinstance(dur_ms, (int, float)):
                    tool_dur_ms = (tool_dur_ms or 0.0) + float(dur_ms)
            elif kind == "stream_restart":
                restarts += 1
                pending_notes.append(f"stream_restart#{ev.get('attempt', restarts)}")
            elif kind == "api_retry":
                retries += 1
                pending_notes.append("api_retry")
            elif kind == "run_error":
                err = ev.get("error")
                ename = str(err["name"]) if isinstance(err, dict) and err.get("name") else "run_error"
                error_types.append(ename)
                if collect_requests:
                    msg = err.get("message") if isinstance(err, dict) else None
                    requests.append({
                        "model": model, "input_tokens": None, "output_tokens": None, "cached_tokens": None,
                        "duration_seconds": None, "compacted": None,
                        "error": f"{ename}: {msg}" if msg else ename,
                    })

    tool_seconds: float | None = None
    if len(tool_ids) == 0 and req_count > 0:
        tool_seconds = 0.0
    elif tool_dur_ms is not None:
        tool_seconds = tool_dur_ms / 1000.0

    return {
        "conversation_ids": conv_ids, "model": model,
        "request_count": req_count if req_count > 0 else None,
        "input_tokens": in_tok, "output_tokens": out_tok, "cached_tokens": cache_tok,
        "tool_count": len(tool_ids), "tool_seconds": tool_seconds,
        "stream_restarts": restarts, "api_retries": retries,
        "error_type": error_types[-1] if error_types else None,
        "requests": requests,
    }


def parse_commandcode_session_jsonl(jsonl_path: Path) -> dict[str, Any]:
    """Parse ~/.commandcode/projects/<slug>/<cid>.jsonl for usage, model, cost, and timestamps."""
    req_count = 0
    in_tok: int | None = None
    out_tok: int | None = None
    cache_tok: int | None = None
    cost_usd: float | None = None
    model: str | None = None
    started_at: datetime | None = None
    first_user_ms: float | None = None
    requests: list[dict[str, Any]] = []

    for obj in iter_ndjson(jsonl_path, ('"session"', '"message"')):
        if obj.get("type") == "session" and started_at is None:
            started_at = parse_iso_timestamp(obj.get("timestamp"))
        elif obj.get("type") == "message":
            msg = obj.get("message") if isinstance(obj.get("message"), dict) else {}
            role = msg.get("role")
            meta = msg.get("meta") if isinstance(msg.get("meta"), dict) else {}
            created_ms = meta.get("createdAt")
            if role == "user" and first_user_ms is None and isinstance(created_ms, (int, float)):
                first_user_ms = float(created_ms)
            elif role == "assistant":
                req_count += 1
                if obj.get("model") and not model:
                    model = str(obj["model"])
                u = obj.get("usage") if isinstance(obj.get("usage"), dict) else {}
                r_in, r_out, r_cache = extract_usage_triple(u, ("inputTokens", "outputTokens", ("cacheReadTokens",)))
                in_tok = add_opt_int(in_tok, r_in)
                out_tok = add_opt_int(out_tok, r_out)
                cache_tok = add_opt_int(cache_tok, r_cache)
                cost_usd = add_opt_float(cost_usd, u.get("costUsd"))
                ts_dt = parse_iso_timestamp(created_ms) or parse_iso_timestamp(obj.get("timestamp"))
                dur_s = ((float(created_ms) - first_user_ms) / 1000.0) if (
                    req_count == 1 and first_user_ms is not None and isinstance(created_ms, (int, float)) and created_ms >= first_user_ms
                ) else None
                requests.append({
                    "timestamp": ts_dt.isoformat() if ts_dt else None,
                    "model": obj.get("model") or model,
                    "input_tokens": r_in, "output_tokens": r_out, "cached_tokens": r_cache,
                    "duration_seconds": dur_s,
                })

    return {
        "model": model, "started_at": started_at,
        "request_count": req_count if req_count > 0 else None,
        "input_tokens": in_tok, "output_tokens": out_tok, "cached_tokens": cache_tok,
        "cost_usd": cost_usd, "requests": requests,
    }


def enrich_commandcode_run(
    turn_dirs: list[Path], turn_results: list[dict[str, Any]], run_json: dict[str, Any],
    duration_seconds: float | None, cc_index: dict[str, tuple[Path, Path | None]],
    cids: list[str],
) -> dict[str, Any]:
    """Assemble Command Code run-level metrics from stream.ndjson, result.json, and session JSONL."""
    st = parse_commandcode_streams(turn_dirs)
    model = st["model"]
    in_tok, out_tok, cache_tok = st["input_tokens"], st["output_tokens"], st["cached_tokens"]
    if in_tok is None and out_tok is None:
        for res in turn_results:
            if isinstance(u := res.get("usage"), dict):
                in_tok = add_opt_int(in_tok, u.get("input_tokens"))
                out_tok = add_opt_int(out_tok, u.get("output_tokens"))
                cache_tok = add_opt_int(cache_tok, u.get("cached_input_tokens", u.get("cache_read_tokens")))
    req_count = st["request_count"]
    cost_usd: float | None = None
    for cid in [*cids, *(c for c in st["conversation_ids"] if c not in cids)]:
        if cid in cc_index:
            cc_info = parse_commandcode_session_jsonl(cc_index[cid][0])
            model = model or cc_info.get("model")
            cost_usd = add_opt_float(cost_usd, cc_info.get("cost_usd"))
            if in_tok is None and out_tok is None:
                in_tok, out_tok, cache_tok = cc_info.get("input_tokens"), cc_info.get("output_tokens"), cc_info.get("cached_tokens")
            if req_count is None:
                req_count = cc_info.get("request_count")
    cache_hit = cache_tok / in_tok if (in_tok is not None and cache_tok is not None and in_tok > 0) else None
    tool_s = st["tool_seconds"]
    tok_s, basis = None, None
    if out_tok is not None and duration_seconds and duration_seconds > 0:
        if tool_s is not None and (duration_seconds - tool_s) > 0:
            tok_s, basis = out_tok / (duration_seconds - tool_s), "non_tool"
        else:
            tok_s, basis = out_tok / duration_seconds, "end_to_end"
    return {
        "model": model, "channel": str(run_json["provider"]) if run_json.get("provider") else None,
        "request_count": req_count, "input_tokens": in_tok, "output_tokens": out_tok,
        "cached_tokens": cache_tok, "cache_hit_rate": cache_hit, "tool_seconds": tool_s,
        "output_tok_per_sec": tok_s, "throughput_basis": basis,
        "stream_restarts": st["stream_restarts"], "api_retries": st["api_retries"],
        "stream_err": st["error_type"], "cost_usd": cost_usd,
    }
