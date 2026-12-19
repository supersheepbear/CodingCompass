"""Read-only Codex rollout JSONL and failover log parsers."""

from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
import re
from typing import Any

from .agent_stats_streams import add_opt_int, extract_usage_triple, iter_ndjson, parse_iso_timestamp

_UUID_TAIL_RE = re.compile(r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$", re.I)
_FAILOVER_HOME_RE = re.compile(r"^([0-9a-f]{32})-\d+$", re.I)
_CODEX_NEEDLES = (
    '"session_meta"', '"turn_context"', '"compacted"', '"token_usage_record"',
    '"token_count"', '"task_started"', '"task_complete"', '"turn_aborted"',
    '"function_call"', '"custom_tool_call"', '"function_call_output"', '"custom_tool_call_output"',
)


def merge_intervals_seconds(intervals: list[tuple[float, float]]) -> float:
    """Return total covered wall-clock seconds across possibly overlapping intervals."""
    valid = sorted((s, e) for s, e in intervals if e >= s)
    if not valid:
        return 0.0
    total = 0.0
    cur_s, cur_e = valid[0]
    for s, e in valid[1:]:
        if s <= cur_e:
            cur_e = max(cur_e, e)
        else:
            total += cur_e - cur_s
            cur_s, cur_e = s, e
    return total + (cur_e - cur_s)


def _peek_codex_session_id(path: Path) -> str | None:
    for ev in iter_ndjson(path):
        if ev.get("type") == "session_meta":
            p = ev.get("payload") or {}
            sid = p.get("session_id") or p.get("id")
            return str(sid).lower() if sid else None
        break
    return None


def index_codex_rollouts(
    codex_dir: Path, cutoff_epoch: float | None = None
) -> tuple[dict[str, list[Path]], list[Path]]:
    """Index Codex rollout JSONLs by session UUID, filtering by mtime before reading."""
    by_id: dict[str, list[Path]] = {}
    all_paths: list[Path] = []
    roots = [
        codex_dir / "sessions",
        codex_dir / "failover" / "retained" / "sessions",
        codex_dir / "failover" / "state" / "homes",
    ]
    for root in roots:
        if not root.is_dir():
            continue
        for path in sorted(root.rglob("*.jsonl")):
            if not path.is_file():
                continue
            if cutoff_epoch is not None:
                try:
                    if path.stat().st_mtime < cutoff_epoch:
                        continue
                except OSError:
                    continue
            all_paths.append(path)
            m = _UUID_TAIL_RE.search(path.stem)
            sid = m.group(1).lower() if m else _peek_codex_session_id(path)
            if sid:
                by_id.setdefault(sid, []).append(path)
    return by_id, all_paths


def extract_codex_stream_cids(turn_dirs: list[Path]) -> list[str]:
    """Extract thread_id values from Codex stream.ndjson thread.started events."""
    cids: list[str] = []
    for turn_dir in turn_dirs:
        for ev in iter_ndjson(turn_dir / "stream.ndjson", ('"thread.started"',)):
            if ev.get("type") == "thread.started" and ev.get("thread_id"):
                tid = str(ev["thread_id"]).lower()
                if tid not in cids:
                    cids.append(tid)
    return cids


def load_codex_failover_log(codex_dir: Path) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
    """Read failover/log.jsonl for channel attribution."""
    by_run_id: dict[str, dict[str, Any]] = {}
    picks: list[dict[str, Any]] = []
    for entry in iter_ndjson(codex_dir / "failover" / "log.jsonl"):
        rid = entry.get("run_id")
        if isinstance(rid, str) and rid and entry.get("channel"):
            by_run_id[rid] = entry
        if entry.get("action") == "pick" and entry.get("channel"):
            dt = parse_iso_timestamp(entry.get("ts"))
            if dt is not None:
                entry["_ts_epoch"] = dt.timestamp()
                picks.append(entry)
    return by_run_id, picks


def resolve_codex_channel(
    rollout_paths: list[Path],
    model_provider: str | None,
    run_json: dict[str, Any] | None,
    failover_by_id: dict[str, dict[str, Any]],
    failover_picks: list[dict[str, Any]],
    started_at: datetime | None,
) -> str | None:
    """Resolve Codex channel from failover logs, run.json provider, or session_meta."""
    for rp in rollout_paths:
        for part in rp.parts:
            m = _FAILOVER_HOME_RE.match(part)
            if m and m.group(1) in failover_by_id:
                entry = failover_by_id[m.group(1)]
                if entry.get("channel") == "relay" and entry.get("profile"):
                    return str(entry["profile"])
                return str(entry["channel"])
    acct_ref = (run_json or {}).get("account")
    if isinstance(acct_ref, str) and started_at is not None and failover_picks:
        target = started_at.timestamp()
        best: tuple[float, str] | None = None
        for entry in failover_picks:
            if entry.get("account_ref") != acct_ref:
                continue
            delta = abs(entry["_ts_epoch"] - target)
            if delta <= 30.0 and (best is None or delta < best[0]):
                best = (delta, str(entry["channel"]))
        if best is not None:
            return best[1]
    provider = (run_json or {}).get("provider")
    prof = (run_json or {}).get("profile")
    if isinstance(provider, str) and provider:
        if provider == "custom":
            if isinstance(prof, str) and prof:
                return prof
            if isinstance(acct_ref, str) and acct_ref and acct_ref != "unknown":
                return acct_ref
        return provider
    return model_provider


def _iter_codex_events(path: Path):
    """Yield (event_dict, first_dt, last_dt) tracking boundary timestamps quickly."""
    if not path.is_file():
        return
    last_raw = ""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                s = line.strip()
                if not s:
                    continue
                last_raw = s
                if not any(n in s for n in _CODEX_NEEDLES):
                    continue
                try:
                    ev = json.loads(s)
                except ValueError:
                    continue
                if isinstance(ev, dict):
                    yield ev, False
    except OSError:
        return
    if last_raw and not any(n in last_raw for n in _CODEX_NEEDLES):
        try:
            ev = json.loads(last_raw)
            if isinstance(ev, dict):
                yield ev, True
        except ValueError:
            pass


def parse_codex_rollout(path: Path, collect_requests: bool = False) -> dict[str, Any]:
    """Parse a Codex rollout JSONL file into run and optional per-request metrics."""
    session_id = model_provider = model = terminal_hint = error_type = None
    first_dt: datetime | None = None
    last_dt: datetime | None = None
    req_start_dt: datetime | None = None
    turn_start_dt: datetime | None = None
    turn_last_dt: datetime | None = None
    saw_turn_activity = False
    in_idle = False
    turn_intervals: list[tuple[float, float]] = []
    req_records = tc_reqs = compacted_count = tool_calls = 0
    rec_in = rec_out = rec_cache = tc_in = tc_out = tc_cache = None
    last_total: tuple[int | None, int | None, int | None] | None = None
    calls: dict[str, float] = {}
    intervals: list[tuple[float, float]] = []
    requests: list[dict[str, Any]] = []
    saw_req_since_tool = False
    compacted_pending = False

    for ev, tail_only in _iter_codex_events(path):
        dt = parse_iso_timestamp(ev.get("timestamp"))
        if dt is not None:
            if first_dt is None or dt < first_dt:
                first_dt = dt
            if last_dt is None or dt > last_dt:
                last_dt = dt
        if tail_only:
            if dt is not None and not in_idle and turn_start_dt is not None:
                turn_last_dt = dt
            continue
        etype = ev.get("type")
        payload = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
        if dt is not None:
            ptype_ev = payload.get("type") if etype == "event_msg" else None
            if ptype_ev == "task_started" or (in_idle and etype == "turn_context"):
                if in_idle or (turn_start_dt is not None and saw_turn_activity):
                    if turn_start_dt is not None and turn_last_dt is not None and turn_last_dt >= turn_start_dt:
                        turn_intervals.append((turn_start_dt.timestamp(), turn_last_dt.timestamp()))
                    turn_start_dt = turn_last_dt = dt
                    saw_turn_activity = False
                    in_idle = False
                elif turn_start_dt is None:
                    turn_start_dt = turn_last_dt = dt
                    in_idle = False
            elif ptype_ev in ("task_complete", "turn_aborted"):
                start = turn_start_dt if turn_start_dt is not None else first_dt
                if start is not None and dt >= start:
                    turn_intervals.append((start.timestamp(), dt.timestamp()))
                turn_start_dt = turn_last_dt = None
                saw_turn_activity = False
                in_idle = True
            elif not in_idle:
                if turn_start_dt is None:
                    turn_start_dt = dt
                turn_last_dt = dt
                if etype != "session_meta":
                    saw_turn_activity = True
        if etype == "session_meta":
            sid = payload.get("session_id") or payload.get("id")
            session_id = str(sid) if sid else session_id
            model_provider = str(payload["model_provider"]) if payload.get("model_provider") else model_provider
            if req_start_dt is None and dt is not None:
                req_start_dt = dt
        elif etype == "turn_context":
            if payload.get("model"):
                model = str(payload["model"])
            if dt is not None:
                req_start_dt = dt
        elif etype == "compacted":
            compacted_count += 1
            if collect_requests:
                if requests and saw_req_since_tool:
                    requests[-1]["compacted"] = True
                else:
                    compacted_pending = True
        elif etype == "token_usage_record":
            r_in, r_out, r_cache = extract_usage_triple(payload.get("usage"), ("input_tokens", "output_tokens", ("cached_input_tokens",)))
            if r_in is not None or r_out is not None or r_cache is not None:
                req_records += 1
                rec_in, rec_out, rec_cache = add_opt_int(rec_in, r_in), add_opt_int(rec_out, r_out), add_opt_int(rec_cache, r_cache)
                if collect_requests:
                    dur_s = (dt - req_start_dt).total_seconds() if (dt is not None and req_start_dt is not None and dt >= req_start_dt) else None
                    requests.append({
                        "timestamp": dt.isoformat() if dt else None, "model": model,
                        "input_tokens": r_in, "output_tokens": r_out, "cached_tokens": r_cache,
                        "duration_seconds": dur_s, "compacted": compacted_pending, "error": None,
                    })
                    compacted_pending = False
                    saw_req_since_tool = True
                if dt is not None:
                    req_start_dt = dt
        elif etype == "event_msg":
            ptype = payload.get("type")
            if ptype == "task_started" and dt is not None:
                req_start_dt = dt
            elif ptype == "token_count":
                info = payload.get("info") if isinstance(payload.get("info"), dict) else {}
                tot = info.get("total_token_usage") if isinstance(info.get("total_token_usage"), dict) else {}
                sig = (tot.get("input_tokens"), tot.get("output_tokens"), tot.get("cached_input_tokens"))
                if any(v is not None for v in sig) and sig != last_total:
                    prev_tot = last_total
                    last_total = sig
                    tc_reqs += 1
                    tc_in = int(sig[0]) if isinstance(sig[0], (int, float)) else tc_in
                    tc_out = int(sig[1]) if isinstance(sig[1], (int, float)) else tc_out
                    tc_cache = int(sig[2]) if isinstance(sig[2], (int, float)) else tc_cache
                    if collect_requests and req_records == 0:
                        lu = info.get("last_token_usage")
                        if isinstance(lu, dict):
                            d_in, d_out, d_c = extract_usage_triple(lu, ("input_tokens", "output_tokens", ("cached_input_tokens",)))
                        elif prev_tot is None:
                            d_in, d_out, d_c = tc_in, tc_out, tc_cache
                        else:
                            d_in = (tc_in - prev_tot[0]) if (tc_in is not None and isinstance(prev_tot[0], int)) else None
                            d_out = (tc_out - prev_tot[1]) if (tc_out is not None and isinstance(prev_tot[1], int)) else None
                            d_c = (tc_cache - prev_tot[2]) if (tc_cache is not None and isinstance(prev_tot[2], int)) else None
                        requests.append({
                            "timestamp": dt.isoformat() if dt else None, "model": model,
                            "input_tokens": d_in, "output_tokens": d_out, "cached_tokens": d_c,
                            "duration_seconds": None, "compacted": compacted_pending, "error": None,
                        })
                        compacted_pending = False
                        saw_req_since_tool = True
            elif ptype == "task_complete":
                terminal_hint = "SUCCESS"
            elif ptype == "turn_aborted":
                terminal_hint = "INTERRUPTED"
                error_type = str(payload["reason"]) if payload.get("reason") else error_type
                if collect_requests:
                    requests.append({
                        "timestamp": dt.isoformat() if dt else None, "model": model,
                        "input_tokens": None, "output_tokens": None, "cached_tokens": None,
                        "duration_seconds": None, "compacted": False, "error": error_type or "turn_aborted",
                    })
        elif etype == "response_item" and dt is not None:
            ptype, cid = payload.get("type"), payload.get("call_id")
            if ptype in ("function_call", "custom_tool_call") and cid:
                calls[str(cid)] = dt.timestamp()
                saw_req_since_tool = False
            elif ptype in ("function_call_output", "custom_tool_call_output") and cid:
                start_ep = calls.pop(str(cid), None)
                if start_ep is not None:
                    intervals.append((start_ep, dt.timestamp()))
                    tool_calls += 1
                req_start_dt = dt
                saw_req_since_tool = False

    if turn_start_dt is not None and turn_last_dt is not None and turn_last_dt >= turn_start_dt:
        turn_intervals.append((turn_start_dt.timestamp(), turn_last_dt.timestamp()))
    use_records = req_records > 0
    reqs = req_records if use_records else (tc_reqs if tc_reqs > 0 else None)
    raw_span = (last_dt - first_dt).total_seconds() if (first_dt is not None and last_dt is not None) else None
    span = merge_intervals_seconds(turn_intervals) if turn_intervals else raw_span
    tool_sec = merge_intervals_seconds(intervals) if tool_calls > 0 else (0.0 if (reqs is not None and span is not None) else None)
    return {
        "session_id": session_id, "model_provider": model_provider, "model": model,
        "started_at": first_dt, "ended_at": last_dt, "span_seconds": span, "request_count": reqs,
        "input_tokens": rec_in if use_records else tc_in, "output_tokens": rec_out if use_records else tc_out,
        "cached_tokens": rec_cache if use_records else tc_cache,
        "compacted_count": compacted_count, "tool_calls": tool_calls,
        "tool_seconds": tool_sec, "terminal_hint": terminal_hint, "error_type": error_type,
        "requests": requests if (use_records or not collect_requests) else requests,
    }


def collect_standalone_codex_runs(
    codex_dir: Path, all_rollouts: list[Path], linked_paths: set[Path], cutoff: datetime | None,
) -> list[dict[str, Any]]:
    """Convert unlinked ~/.codex/sessions rollout files into normalized run records."""
    sess_dir = codex_dir / "sessions"
    if not sess_dir.is_dir():
        return []
    sess_root = sess_dir.resolve()
    cutoff_ep = cutoff.timestamp() if cutoff is not None else None
    out: list[dict[str, Any]] = []
    for rp in all_rollouts:
        res_rp = rp.resolve()
        if res_rp in linked_paths or not res_rp.is_relative_to(sess_root):
            continue
        try:
            if cutoff_ep is not None and rp.stat().st_mtime < cutoff_ep:
                continue
        except OSError:
            continue
        pr = parse_codex_rollout(rp)
        if not pr or pr.get("request_count") is None:
            continue
        in_t, out_t, cache_t = pr["input_tokens"], pr["output_tokens"], pr["cached_tokens"]
        span, tool_s = pr["span_seconds"], pr["tool_seconds"]
        non_tool = max(0.0, span - tool_s) if (span is not None and tool_s is not None) else None
        tok_s = (out_t / non_tool) if (out_t is not None and non_tool and non_tool > 0) else None
        out.append({
            "id": pr["session_id"] or rp.stem, "agent": "codex", "model": pr["model"], "channel": pr["model_provider"],
            "started_at": pr["started_at"].isoformat() if pr["started_at"] else None,
            "_started_dt": pr["started_at"], "duration_seconds": span, "request_count": pr["request_count"],
            "input_tokens": in_t, "output_tokens": out_t, "cached_tokens": cache_t,
            "cache_hit_rate": (cache_t / in_t) if (in_t and cache_t is not None) else None,
            "output_tok_per_sec": tok_s, "throughput_basis": "non_tool" if tok_s is not None else None,
            "tool_seconds": tool_s,
            "tool_time_ratio": (min(1.0, tool_s / span) if (tool_s is not None and span and span > 0) else None),
            "status": pr["terminal_hint"], "exit_code": None, "error_type": pr["error_type"],
            "compacted_count": pr["compacted_count"], "stream_restarts": None, "api_retries": None, "cost_usd": None,
        })
    return out
