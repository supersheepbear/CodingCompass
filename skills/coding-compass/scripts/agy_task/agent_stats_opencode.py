"""Read-only OpenCode stream.ndjson parser."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

from .agent_stats_streams import (
    add_opt_float,
    add_opt_int,
    iter_ndjson,
    parse_iso_timestamp,
)

_OC_NEEDLES = ('"step_start"', '"tool_use"', '"step_finish"', '"error"')


def _extract_tool_ms(part: dict[str, Any]) -> float | None:
    state = part.get("state") if isinstance(part.get("state"), dict) else {}
    tm = state.get("time") if isinstance(state.get("time"), dict) else {}
    t_start, t_end = tm.get("start"), tm.get("end")
    if (
        not isinstance(t_start, bool)
        and isinstance(t_start, (int, float))
        and not isinstance(t_end, bool)
        and isinstance(t_end, (int, float))
        and t_end >= t_start
    ):
        return float(t_end - t_start)
    return None


def _extract_step_tokens(tokens: dict[str, Any]) -> tuple[int | None, int | None, int | None]:
    raw_in = add_opt_int(None, tokens.get("input"))
    raw_out = add_opt_int(None, tokens.get("output"))
    raw_reason = add_opt_int(None, tokens.get("reasoning"))
    cache_obj = tokens.get("cache") if isinstance(tokens.get("cache"), dict) else None
    r_cache = add_opt_int(None, cache_obj.get("read")) if cache_obj is not None else None
    r_in = (raw_in + r_cache) if (raw_in is not None and r_cache is not None) else raw_in
    if raw_out is not None and raw_reason is not None:
        r_out: int | None = raw_out + raw_reason
    else:
        r_out = raw_out if raw_out is not None else raw_reason
    return r_in, r_out, r_cache


def _format_oc_error(err: Any) -> tuple[str, str]:
    if isinstance(err, dict):
        ename = str(err.get("name") or "error")
        data = err.get("data") if isinstance(err.get("data"), dict) else {}
        sc = data.get("statusCode")
        msg = data.get("message") or err.get("message") or ""
        short_err = f"{ename}({sc})" if sc else ename
        detail = f"{ename} ({sc}): {msg}" if sc and msg else (f"{ename}: {msg}" if msg else ename)
        return short_err, detail
    text = str(err or "error")
    return text, text


def parse_opencode_streams(turn_dirs: list[Path], collect_requests: bool = False) -> dict[str, Any]:
    """Parse OpenCode stream.ndjson files across turns."""
    req_count = 0
    in_tok: int | None = None
    out_tok: int | None = None
    cache_tok: int | None = None
    cost_usd: float | None = None
    tool_durs: dict[tuple[str, str], float | None] = {}
    error_types: list[str] = []
    conv_ids: list[str] = []
    requests: list[dict[str, Any]] = []

    for turn_dir in turn_dirs:
        step_start_dt: datetime | None = None
        step_tool_durs: dict[tuple[str, str], float | None] = {}
        for obj in iter_ndjson(turn_dir / "stream.ndjson", _OC_NEEDLES):
            part = obj.get("part") if isinstance(obj.get("part"), dict) else {}
            sid = obj.get("sessionID") or part.get("sessionID")
            if sid and str(sid) not in conv_ids:
                conv_ids.append(str(sid))
            kind = obj.get("type")
            if kind == "step_start":
                step_start_dt = parse_iso_timestamp(obj.get("timestamp"))
                step_tool_durs.clear()
            elif kind == "tool_use":
                key = part.get("callID") or part.get("id")
                tid = (turn_dir.name, str(key) if key is not None else f"_anon_{len(tool_durs)}")
                dur_ms = _extract_tool_ms(part)
                tool_durs[tid] = dur_ms
                if collect_requests:
                    step_tool_durs[tid] = dur_ms
            elif kind == "step_finish":
                req_count += 1
                tokens = part.get("tokens") if isinstance(part.get("tokens"), dict) else {}
                r_in, r_out, r_cache = _extract_step_tokens(tokens)
                in_tok = add_opt_int(in_tok, r_in)
                out_tok = add_opt_int(out_tok, r_out)
                cache_tok = add_opt_int(cache_tok, r_cache)
                cost_usd = add_opt_float(cost_usd, part.get("cost"))
                if collect_requests:
                    finish_dt = parse_iso_timestamp(obj.get("timestamp"))
                    dur_s: float | None = None
                    if step_start_dt is not None and finish_dt is not None and finish_dt >= step_start_dt:
                        wall_s = (finish_dt - step_start_dt).total_seconds()
                        if not step_tool_durs:
                            dur_s = wall_s
                        elif all(v is not None for v in step_tool_durs.values()):
                            step_tool_s = sum(v for v in step_tool_durs.values() if v is not None) / 1000.0
                            if wall_s - step_tool_s > 0:
                                dur_s = wall_s - step_tool_s
                    requests.append({
                        "timestamp": finish_dt.isoformat() if finish_dt else None,
                        "model": None,
                        "input_tokens": r_in, "output_tokens": r_out, "cached_tokens": r_cache,
                        "duration_seconds": dur_s, "compacted": None, "error": None,
                    })
                    step_start_dt = None
                    step_tool_durs.clear()
            elif kind == "error":
                short_err, detail = _format_oc_error(obj.get("error"))
                error_types.append(short_err)
                if collect_requests:
                    ts_dt = parse_iso_timestamp(obj.get("timestamp"))
                    requests.append({
                        "timestamp": ts_dt.isoformat() if ts_dt else None,
                        "model": None,
                        "input_tokens": None, "output_tokens": None, "cached_tokens": None,
                        "duration_seconds": None, "compacted": None, "error": detail,
                    })
                    step_start_dt = None
                    step_tool_durs.clear()

    known_tools = [v for v in tool_durs.values() if v is not None]
    tool_seconds: float | None = None
    if len(tool_durs) == 0 and req_count > 0:
        tool_seconds = 0.0
    elif known_tools:
        tool_seconds = sum(known_tools) / 1000.0

    return {
        "conversation_ids": conv_ids, "model": None,
        "request_count": req_count if req_count > 0 else None,
        "input_tokens": in_tok, "output_tokens": out_tok, "cached_tokens": cache_tok,
        "tool_count": len(tool_durs), "tool_seconds": tool_seconds,
        "error_type": error_types[-1] if error_types else None,
        "cost_usd": cost_usd, "requests": requests,
    }


def resolve_opencode_channel(
    run_json: dict[str, Any], turn_dirs: list[Path], run_dir: Path | None = None,
) -> str | None:
    """Resolve OpenCode channel from opencode-key-label.txt and optional provider name."""
    provider = str(run_json["provider"]).strip() if run_json.get("provider") else ""
    base_dir = run_dir if run_dir is not None else (turn_dirs[0].parent.parent if turn_dirs else None)
    label = ""
    if base_dir is not None:
        label_file = base_dir / "opencode-key-label.txt"
        try:
            if label_file.is_file():
                label = label_file.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            label = ""
    if label:
        prefix = provider or "opencode"
        return label if label.startswith(f"{prefix}:") else f"{prefix}:{label}"
    return provider or None


def enrich_opencode_run(
    turn_dirs: list[Path], turn_results: list[dict[str, Any]],
    run_json: dict[str, Any], duration_seconds: float | None,
    run_dir: Path | None = None,
) -> dict[str, Any]:
    """Assemble OpenCode run-level metrics from stream.ndjson and result.json."""
    st = parse_opencode_streams(turn_dirs)
    in_tok, out_tok, cache_tok = st["input_tokens"], st["output_tokens"], st["cached_tokens"]
    if in_tok is None and out_tok is None:
        for res in turn_results:
            if isinstance(u := res.get("usage"), dict):
                in_tok = add_opt_int(in_tok, u.get("input_tokens"))
                out_tok = add_opt_int(out_tok, u.get("output_tokens"))
                cache_tok = add_opt_int(cache_tok, u.get("cached_input_tokens", u.get("cache_read_tokens")))
    cache_hit = cache_tok / in_tok if (in_tok is not None and cache_tok is not None and in_tok > 0) else None
    tool_s = st["tool_seconds"]
    tok_s, basis = None, None
    if out_tok is not None and duration_seconds and duration_seconds > 0:
        if tool_s is not None and (duration_seconds - tool_s) > 0:
            tok_s, basis = out_tok / (duration_seconds - tool_s), "non_tool"
        else:
            tok_s, basis = out_tok / duration_seconds, "end_to_end"
    return {
        "model": st["model"], "channel": resolve_opencode_channel(run_json, turn_dirs, run_dir=run_dir),
        "request_count": st["request_count"], "input_tokens": in_tok, "output_tokens": out_tok,
        "cached_tokens": cache_tok, "cache_hit_rate": cache_hit, "tool_seconds": tool_s,
        "output_tok_per_sec": tok_s, "throughput_basis": basis,
        "stream_err": st["error_type"], "cost_usd": st["cost_usd"],
    }
