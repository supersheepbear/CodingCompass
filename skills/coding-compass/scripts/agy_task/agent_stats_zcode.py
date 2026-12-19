"""Read-only ZCode stream/result parser for run-level usage metrics."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .agent_stats_streams import add_opt_int, iter_ndjson

_ZC_NEEDLES = ('"modelRequestCount"',)


def parse_zcode_streams(turn_dirs: list[Path]) -> dict[str, Any]:
    """Sum provider request counts from each turn's ZCode result event."""
    request_count: int | None = None
    for turn_dir in turn_dirs:
        for obj in iter_ndjson(turn_dir / "stream.ndjson", _ZC_NEEDLES):
            if obj.get("type") != "result":
                continue
            usage = obj.get("usage") if isinstance(obj.get("usage"), dict) else {}
            request_count = add_opt_int(request_count, usage.get("modelRequestCount"))
    return {"request_count": request_count}


def enrich_zcode_run(
    turn_dirs: list[Path], turn_results: list[dict[str, Any]], duration_seconds: float | None
) -> dict[str, Any]:
    """Assemble ZCode run-level metrics from result.json usage and stream events."""
    st = parse_zcode_streams(turn_dirs)
    in_tok: int | None = None
    out_tok: int | None = None
    cache_tok: int | None = None
    for res in turn_results:
        usage = res.get("usage")
        if not isinstance(usage, dict):
            continue
        in_tok = add_opt_int(in_tok, usage.get("input_tokens"))
        out_tok = add_opt_int(out_tok, usage.get("output_tokens"))
        cache_tok = add_opt_int(
            cache_tok, usage.get("cached_input_tokens", usage.get("cache_read_tokens"))
        )
    cache_hit = (
        cache_tok / in_tok if cache_tok is not None and in_tok is not None and in_tok > 0 else None
    )
    tok_s, basis = None, None
    if out_tok is not None and duration_seconds and duration_seconds > 0:
        tok_s, basis = out_tok / duration_seconds, "end_to_end"
    return {
        "model": None,
        "request_count": st["request_count"],
        "input_tokens": in_tok,
        "output_tokens": out_tok,
        "cached_tokens": cache_tok,
        "cache_hit_rate": cache_hit,
        "output_tok_per_sec": tok_s,
        "throughput_basis": basis,
    }
