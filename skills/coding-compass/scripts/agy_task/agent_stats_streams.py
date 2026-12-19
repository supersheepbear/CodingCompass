"""Read-only agy stream/transcript parsers and shared timestamp/JSON helpers."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
from typing import Any

_SINCE_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([smhdw])\s*$", re.I)
_UNIT_SECONDS = {"s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0, "w": 604800.0}
_AGY_NEEDLES = ('"DONE"', '"ERROR"', '"init"')


def parse_iso_timestamp(value: Any) -> datetime | None:
    """Parse an ISO-8601 string or epoch timestamp into a UTC datetime, or return None."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        sec = float(value) / 1000.0 if value > 1e12 else float(value)
        return datetime.fromtimestamp(sec, tz=timezone.utc)
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def parse_since(since: str | None, now: datetime | None = None) -> datetime | None:
    """Parse a relative duration (24h, 7d) or ISO date into a UTC cutoff."""
    if since is None:
        return None
    text = since.strip()
    if not text or text.lower() == "all":
        return None
    ref = now or datetime.now(timezone.utc)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=timezone.utc)
    m = _SINCE_RE.match(text)
    if m:
        amount = float(m.group(1))
        if amount <= 0:
            raise ValueError(f"Invalid --since duration (must be > 0): {since}")
        return ref - timedelta(seconds=amount * _UNIT_SECONDS[m.group(2).lower()])
    parsed = parse_iso_timestamp(text)
    if parsed is not None:
        return parsed
    raise ValueError(f"Invalid --since value: {since}")


def read_json_dict(path: Path) -> dict[str, Any] | None:
    """Read a JSON object from path, returning None when missing or invalid."""
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def add_opt_int(acc: int | None, raw: Any) -> int | None:
    """Accumulate an optional numeric integer without coercing missing values to 0."""
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return acc
    return int(raw) if acc is None else acc + int(raw)


def add_opt_float(acc: float | None, raw: Any) -> float | None:
    """Accumulate an optional numeric float without coercing missing values to 0."""
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return acc
    return float(raw) if acc is None else acc + float(raw)


def extract_usage_triple(u: Any, keys: tuple[str, str, tuple[str, ...]]) -> tuple[int | None, int | None, int | None]:
    """Extract (input, output, cached) token ints from a usage dict without defaulting missing keys to 0."""
    if not isinstance(u, dict):
        return None, None, None
    r_in = add_opt_int(None, u.get(keys[0]))
    r_out = add_opt_int(None, u.get(keys[1]))
    raw_c = next((u.get(k) for k in keys[2] if u.get(k) is not None), None)
    return r_in, r_out, add_opt_int(None, raw_c)


def iter_ndjson(path: Path, needles: tuple[str, ...] | None = None):
    """Yield parsed JSON dict objects from NDJSON, pre-filtering lines by substring."""
    if not path.is_file():
        return
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                if needles is not None and not any(n in line for n in needles):
                    continue
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if isinstance(obj, dict):
                    yield obj
    except OSError:
        return


def parse_agy_streams(turn_dirs: list[Path], collect_requests: bool = False) -> dict[str, Any]:
    """Parse agy stream.ndjson files across turns without guessing missing fields."""
    req_count = 0
    model_seconds: float | None = None
    in_tok: int | None = None
    out_tok: int | None = None
    cache_tok: int | None = None
    model: str | None = None
    tool_durs: dict[tuple[str, Any], float | None] = {}
    fb_tools = 0
    fb_tool_dur: float | None = None
    conv_ids: list[str] = []
    requests: list[dict[str, Any]] = []

    for turn_dir in turn_dirs:
        for ev in iter_ndjson(turn_dir / "stream.ndjson", _AGY_NEEDLES):
            ev_type = ev.get("event")
            if ev_type == "init":
                cid = ev.get("conversation_id")
                if cid and str(cid) not in conv_ids:
                    conv_ids.append(str(cid))
                init_obj = ev.get("init")
                if isinstance(init_obj, dict) and init_obj.get("model") and not model:
                    model = str(init_obj["model"])
                continue
            if ev_type != "step_update":
                continue
            step = ev.get("step_update")
            if not isinstance(step, dict):
                continue
            st, state = step.get("step_type"), step.get("state")
            if st == "agent_response" and state == "DONE":
                req_count += 1
                dur = step.get("duration_seconds")
                dur_f = float(dur) if (not isinstance(dur, bool) and isinstance(dur, (int, float))) else None
                model_seconds = add_opt_float(model_seconds, dur_f)
                r_in, r_out, r_cache = extract_usage_triple(
                    step.get("usage"), ("input_tokens", "output_tokens", ("cache_read_tokens", "cached_input_tokens"))
                )
                in_tok = add_opt_int(in_tok, r_in)
                out_tok = add_opt_int(out_tok, r_out)
                cache_tok = add_opt_int(cache_tok, r_cache)
                if collect_requests:
                    requests.append({
                        "cid": step.get("conversation_id"), "step_index": step.get("step_index"),
                        "input_tokens": r_in, "output_tokens": r_out, "cached_tokens": r_cache,
                        "duration_seconds": dur_f, "compacted": None, "error": None,
                    })
            elif st == "tool" and state in ("DONE", "ERROR"):
                dur = step.get("duration_seconds")
                dur_f = float(dur) if (not isinstance(dur, bool) and isinstance(dur, (int, float))) else None
                s_idx = step.get("step_index")
                if s_idx is not None:
                    tool_durs[(turn_dir.name, s_idx)] = dur_f
                else:
                    fb_tools += 1
                    fb_tool_dur = add_opt_float(fb_tool_dur, dur_f)

    total_tools = len(tool_durs) + fb_tools
    known = [v for v in tool_durs.values() if v is not None]
    tool_seconds: float | None = None
    if total_tools == 0 and req_count > 0:
        tool_seconds = 0.0
    elif known or fb_tool_dur is not None:
        tool_seconds = sum(known) + (fb_tool_dur or 0.0)

    return {
        "conversation_ids": conv_ids, "model": model,
        "request_count": req_count if req_count > 0 else None,
        "model_seconds": model_seconds,
        "input_tokens": in_tok, "output_tokens": out_tok, "cached_tokens": cache_tok,
        "tool_count": total_tools, "tool_seconds": tool_seconds, "requests": requests,
    }


def parse_agy_transcript(brain_dir: Path, cid: str) -> tuple[dict[Any, str], list[str]]:
    """Read agy transcript.jsonl PLANNER_RESPONSE timestamps by step_index and order."""
    tp = brain_dir / cid / ".system_generated" / "logs" / "transcript.jsonl"
    by_idx: dict[Any, str] = {}
    ordered: list[str] = []
    for obj in iter_ndjson(tp, ('"PLANNER_RESPONSE"',)):
        if obj.get("type") != "PLANNER_RESPONSE":
            continue
        ts = obj.get("created_at")
        if isinstance(ts, str) and ts.strip():
            dt = parse_iso_timestamp(ts)
            iso = dt.isoformat() if dt else ts
            ordered.append(iso)
            if obj.get("step_index") is not None:
                by_idx[obj["step_index"]] = iso
    return by_idx, ordered
