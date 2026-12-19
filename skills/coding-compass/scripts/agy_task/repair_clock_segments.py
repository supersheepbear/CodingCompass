"""Block/roundtable segmentation and FAIL->PASS interval computation for repair clocks."""

import json
import re
from datetime import UTC, datetime
from pathlib import Path

from .ship_review_checks import is_authorized_reviewer_run
from .tickets import parse_ticket

_BLOCK_LINE_RE = re.compile(
    r"^\s*(?:[-*]\s*)?(?:\*\*)?(?:block|stage|phase|块|阶段|子块)(?:\*\*)?\s*[:：]\s*([^\s,，。;；\)\]}]+)",
    re.IGNORECASE | re.MULTILINE,
)
_BLOCK_TAG_RE = re.compile(
    r"\[(?:block|stage|phase|块|阶段|子块)\s*[:：]\s*([^\s\]\[,，。;；]+)\]",
    re.IGNORECASE,
)
_TRAILING_PUNCT = ".,;:)]}，。；：、）】"


def parse_iso_timestamp(value: object) -> float | None:
    """Parse an ISO-8601 timestamp string to UTC epoch seconds, or None."""
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
        return parsed.replace(tzinfo=parsed.tzinfo or UTC).timestamp()
    except ValueError:
        return None


def norm_block(name: str | None) -> str | None:
    """Normalize a block/stage name for case-insensitive matching."""
    if not isinstance(name, str):
        return None
    cleaned = name.strip().rstrip(_TRAILING_PUNCT)
    return cleaned.casefold() if cleaned else None


def extract_block_name(text: str | None) -> str | None:
    """Extract an explicit block/stage marker from a brief, title, or note."""
    if not isinstance(text, str) or not text.strip():
        return None
    for regex in (_BLOCK_LINE_RE, _BLOCK_TAG_RE):
        if match := regex.search(text):
            cleaned = match.group(1).strip().rstrip(_TRAILING_PUNCT)
            if cleaned:
                return cleaned
    return None


def run_block_label(folder: Path, run: dict) -> str | None:
    """Resolve a run's block label from run.json, brief.md, or title."""
    explicit = run.get("block")
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip()
    for brief_path in (folder / "brief.md", folder / "turns" / "001" / "brief.md"):
        if brief_path.is_file():
            try:
                head = brief_path.read_text(encoding="utf-8", errors="replace")[:4096]
            except OSError:
                continue
            if label := extract_block_name(head):
                return label
    return extract_block_name(run.get("title"))


def collect_note_markers(runs_dir: Path, ticket_key_fn) -> dict[tuple[str, int], list[tuple[float, str | None, bool]]]:
    """Read block and segment-reset markers recorded via `agy-task.py note`."""
    markers: dict[tuple[str, int], list[tuple[float, str | None, bool]]] = {}
    plans_dir = runs_dir / "_plans"
    if not plans_dir.is_dir():
        return markers
    try:
        files = sorted(plans_dir.glob("*/decisions.jsonl"))
    except OSError:
        return markers
    for dec_file in files:
        try:
            lines = dec_file.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for line in lines:
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if not isinstance(rec, dict) or rec.get("kind") != "note":
                continue
            ts = parse_iso_timestamp(rec.get("ts"))
            if ts is None:
                continue
            block_val = rec.get("block")
            block = block_val.strip() if isinstance(block_val, str) and block_val.strip() else extract_block_name(rec.get("why"))
            is_reset = bool(rec.get("new_segment"))
            if block is None and not is_reset:
                continue
            for raw_ticket in rec.get("tickets") or []:
                parsed = parse_ticket(str(raw_ticket)) if isinstance(raw_ticket, str) else raw_ticket
                if (key := ticket_key_fn(parsed)) is not None:
                    markers.setdefault(key, []).append((ts, block, is_reset))
    for items in markers.values():
        items.sort(key=lambda item: item[0])
    return markers


def _compute_segment_clock(
    seg_events: list[tuple],
    *,
    end_bound: float,
    unavailable: set[str],
    config: dict,
    block_display: str | None,
    segment_index: int,
    after_roundtable: bool,
) -> dict | None:
    """Compute rounds, FAIL->PASS repair hours, wait hours, and phase for one segment."""
    fails = [ev[1] for ev in seg_events if ev[2] == "FAIL"]
    if not fails:
        return None
    first = min(fails)
    auth_cache: dict[int, bool] = {}

    def _is_auth(run_obj: dict) -> bool:
        oid = id(run_obj)
        if oid not in auth_cache:
            auth_cache[oid] = is_authorized_reviewer_run(run_obj, unavailable, config)[0]
        return auth_cache[oid]

    def _is_blocking(ev: tuple) -> bool:
        verdict, run_obj, status_ok = ev[2], ev[4], ev[5]
        if verdict == "BLOCK":
            return status_ok and _is_auth(run_obj)
        if verdict != "FAIL":
            return False
        has_id = isinstance(run_obj, dict) and any(run_obj.get(k) for k in ("agent", "backend", "model"))
        return (status_ok and _is_auth(run_obj)) if has_id else True

    blockers = [(ev[0], ev[1]) for ev in seg_events if _is_blocking(ev)]
    latest_blocker = max((end for _, end in blockers), default=0.0)
    formal_passes = [ev[1] for ev in seg_events if ev[2] == "PASS" and ev[5] and _is_auth(ev[4]) and ev[1] > latest_blocker]

    intervals: list[tuple[float, float]] = []
    open_fail: float | None = None
    for start, end, verdict, _, run_obj, status_ok, _ in sorted(seg_events, key=lambda r: (r[1], r[0])):
        if verdict == "FAIL" or (verdict == "BLOCK" and status_ok and _is_auth(run_obj)):
            if open_fail is None:
                open_fail = end
        elif verdict == "PASS" and status_ok and _is_auth(run_obj):
            if any(b_start < end and b_end > start for b_start, b_end in blockers):
                continue
            if open_fail is not None and end >= open_fail:
                intervals.append((open_fail, end))
                open_fail = None
            elif intervals and end > intervals[-1][1] and start <= intervals[-1][1]:
                intervals[-1] = (intervals[-1][0], end)
    if open_fail is not None:
        intervals.append((open_fail, max(end_bound, open_fail)))

    repair_sec = sum(max(0.0, e - s) for s, e in intervals)
    wait_sec = max(0.0, max(0.0, end_bound - first) - repair_sec)

    repairs = sorted(ev[1] for ev in seg_events if ev[2] == "repair" and ev[1] > first)
    batches, last_end, last_repair, estimated = 0, first, None, False
    for start, end, verdict, _, _run_obj, _status_ok, _ in sorted(seg_events, key=lambda r: r[:4]):
        if verdict == "repair" or start < first or end <= first:
            continue
        repair = max((stamp for stamp in repairs if stamp <= start), default=None)
        new_repair = repair is not None and repair != last_repair
        if new_repair or start >= last_end:
            batches += 1
            if not new_repair:
                estimated = True
        last_end = max(last_end, end)
        last_repair = repair

    return {
        "block": block_display, "segment_index": segment_index, "after_roundtable": after_roundtable,
        "rounds": batches, "hours": repair_sec / 3600.0, "wait_hours": wait_sec / 3600.0,
        "first_fail": first, "last_event": max(ev[1] for ev in seg_events),
        "approximate": any(ev[3] for ev in seg_events), "estimated_rounds": estimated,
        "phase": "post-pass" if formal_passes else "repair", "has_fail": True,
    }


def build_ticket_clock(
    records: list[tuple],
    note_markers: list[tuple[float, str | None, bool]],
    *,
    now: float,
    unavailable: set[str],
    config: dict,
) -> dict | None:
    """Segment a ticket's events by block and roundtable boundaries, computing active and total clocks."""
    block_notes = [(ts, blk) for ts, blk, _ in note_markers if blk is not None]

    def _inherited_block(ts: float) -> str | None:
        inherited = None
        for n_ts, n_blk in block_notes:
            if n_ts <= ts:
                inherited = n_blk
            else:
                break
        return inherited

    timeline = [
        (s, e, k, a, r, ok, blk if blk is not None else _inherited_block(s))
        for s, e, k, a, r, ok, blk in records
    ]
    timeline.extend((ts, ts, "roundtable", False, {}, True, blk) for ts, blk, reset in note_markers if reset)
    timeline.sort(key=lambda r: (r[0], r[1], 0 if r[2] == "roundtable" else 1))

    display_by_norm: dict[str | None, str | None] = {None: None}
    raw_segments: list[dict] = []
    current_by_norm: dict[str | None, dict] = {}
    last_active_norm: str | None = None

    def _open_seg(norm_key: str | None, display: str | None, ts: float, *, after_rt: bool) -> dict:
        prev = current_by_norm.get(norm_key)
        seg = {
            "norm": norm_key, "block": display, "index": (prev["index"] + 1) if prev else 1,
            "after_rt": after_rt, "events": [], "start_ts": ts, "end_ts": ts, "closed_at": None,
        }
        raw_segments.append(seg)
        current_by_norm[norm_key] = seg
        return seg

    for ev in timeline:
        start, end, kind, _, _, _, eff_blk = ev
        norm = norm_block(eff_blk)
        if norm is not None:
            display_by_norm[norm] = eff_blk
        if kind == "roundtable":
            target_norm = norm if norm is not None else last_active_norm
            prev = current_by_norm.get(target_norm)
            if prev is not None and prev["events"]:
                prev["closed_at"] = end
                _open_seg(target_norm, display_by_norm.get(target_norm, eff_blk), end, after_rt=True)
            continue
        seg = current_by_norm.get(norm) or _open_seg(norm, display_by_norm.get(norm), start, after_rt=False)
        seg["events"].append(ev)
        seg["end_ts"] = max(seg["end_ts"], end)
        last_active_norm = norm

    if block_notes:
        latest_note_ts, latest_note_blk = block_notes[-1]
        latest_norm = norm_block(latest_note_blk)
        if latest_norm is not None:
            display_by_norm[latest_norm] = latest_note_blk
            if latest_norm not in current_by_norm:
                _open_seg(latest_norm, latest_note_blk, latest_note_ts, after_rt=False)
                last_active_norm = latest_norm

    computed_segments, blocks_map = [], {}
    for pos, seg in enumerate(raw_segments):
        if seg["closed_at"] is not None:
            end_bound = seg["closed_at"]
        elif seg is current_by_norm.get(last_active_norm):
            end_bound = now
        else:
            later = [s["start_ts"] for s in raw_segments[pos + 1:] if s["start_ts"] >= seg["end_ts"]]
            end_bound = later[0] if later else seg["end_ts"]

        cseg = _compute_segment_clock(
            seg["events"], end_bound=end_bound, unavailable=unavailable, config=config,
            block_display=seg["block"], segment_index=seg["index"], after_roundtable=seg["after_rt"],
        )
        if cseg is not None:
            computed_segments.append(cseg)
            blocks_map[seg["norm"]] = cseg
        elif seg["norm"] is not None or seg["after_rt"]:
            blocks_map[seg["norm"]] = {
                "block": seg["block"], "segment_index": seg["index"], "after_roundtable": seg["after_rt"],
                "rounds": 0, "hours": 0.0, "wait_hours": 0.0, "first_fail": None, "last_event": seg["end_ts"],
                "approximate": False, "estimated_rounds": False, "phase": None, "has_fail": False,
            }

    if not computed_segments:
        return None

    total_rounds = sum(s["rounds"] for s in computed_segments)
    total_hours = sum(s["hours"] for s in computed_segments)
    first_ever_fail = min(s["first_fail"] for s in computed_segments)
    result = dict(blocks_map.get(last_active_norm) or computed_segments[-1])
    result.update(
        total_rounds=total_rounds,
        total_hours=total_hours,
        total_wait_hours=max(0.0, (now - first_ever_fail) / 3600.0 - total_hours),
        first_ever_fail=first_ever_fail,
        segments=computed_segments,
        blocks=blocks_map,
    )
    return result


def select_clock_view(clock: dict, block: str | None) -> tuple[dict, bool]:
    """Return (active segment dict, is_fresh_block) for the requested block or latest segment."""
    if block is not None and isinstance(clock.get("blocks"), dict):
        norm = norm_block(block)
        if norm in clock["blocks"]:
            return clock["blocks"][norm], False
        return {
            "block": block, "segment_index": 1, "after_roundtable": False,
            "rounds": 0, "hours": 0.0, "wait_hours": 0.0, "approximate": False,
            "estimated_rounds": False, "phase": None, "has_fail": False,
        }, True
    return clock, False
