"""Worker run folder parsing and tool step extraction."""

import json
from pathlib import Path
import time
from typing import Any, Dict, List, Optional

from .common import is_reserved_runs_entry
from .timing import (
    derive_run_status,
    derive_turn_status,
    derive_turn_timing,
    make_turn_dict,
)


from .stream_steps import extract_key_arg, infer_tool_from_stream, parse_steps


def parse_tool_steps_from_stream(stream_path: Path, tool: Optional[str] = None) -> List[dict]:
    """Parse tool steps from a stream.ndjson file according to the tool."""
    return parse_steps(stream_path, tool=tool)


def parse_worker_run(
    run_folder: Path,
    stall_threshold_seconds: float = 600.0,
    now: Optional[float] = None,
    include_steps: bool = True,
) -> Optional[dict]:
    """Parse a single worker run folder (either #2 contract or legacy)."""
    if not run_folder.is_dir():
        return None
    if is_reserved_runs_entry(run_folder.name):
        return None

    if now is None:
        now = time.time()

    from .tickets import infer_ticket_links

    run_id = run_folder.name
    run_json_file = run_folder / "run.json"
    turns_dir = run_folder / "turns"

    # Default metadata
    metadata = {
        "run_id": run_id, "title": run_id, "kind": "worker", "backend": "agy",
        "model": None, "effort": "medium", "cwd": None,
        "project": None, "branch": None, "repo": None, "created_at": None,
        "updated_at": None, "turn_count": 1, "latest_status": "UNKNOWN",
        "conversation_id": None, "parent_session_id": None, "parent_run_id": None,
        "parent_transcript_hint": None, "raw_log": None, "ticket_links": [],
        "approval_request": None,
    }

    raw_meta = {}
    if run_json_file.exists():
        try:
            raw_meta = json.loads(run_json_file.read_text(encoding="utf-8", errors="replace"))
            metadata.update(raw_meta)
        except Exception:
            pass

    tool = raw_meta.get("agent") or raw_meta.get("backend")
    if not tool and include_steps:
        cand_stream = None
        if (turns_dir / "001" / "stream.ndjson").is_file():
            cand_stream = turns_dir / "001" / "stream.ndjson"
        elif (run_folder / "stream.ndjson").is_file():
            cand_stream = run_folder / "stream.ndjson"
        elif turns_dir.is_dir():
            for t_dir in sorted(turns_dir.iterdir()):
                s_file = t_dir / "stream.ndjson"
                if s_file.is_file():
                    cand_stream = s_file
                    break
        tool = infer_tool_from_stream(cand_stream) if cand_stream else "agy"

    tool = tool or "agy"
    metadata["backend"] = tool
    metadata["agent"] = tool
    metadata["tool"] = tool

    approval_file = run_folder / "approval_request.json"
    approval_req = None
    if approval_file.is_file():
        try:
            d = json.loads(approval_file.read_text(encoding="utf-8", errors="replace"))
            if isinstance(d, dict):
                approval_req = {k: d.get(k) for k in ("type", "tool", "target", "timestamp")}
        except Exception:
            approval_req = None
    metadata["approval_request"] = approval_req

    if not metadata.get("ticket_links") and (include_steps or "#" in str(metadata.get("title"))):
        inferred = infer_ticket_links(
            title=metadata.get("title"),
            cwd=metadata.get("cwd"),
            project=metadata.get("project"),
            repo=metadata.get("repo"),
            runs_dir=run_folder.parent,
        )
        metadata["ticket_links"] = inferred

    # Read turns
    turns: List[dict] = []
    if turns_dir.exists() and turns_dir.is_dir():
        turn_subdirs = []
        for p in turns_dir.iterdir():
            if p.is_dir() and p.name.isdigit():
                turn_subdirs.append(p)
        turn_subdirs.sort(key=lambda p: int(p.name))

        for tdir in turn_subdirs:
            tnum = int(tdir.name)
            brief_file = tdir / "brief.md"
            brief_text = brief_file.read_text(encoding="utf-8", errors="replace") if brief_file.exists() else ""

            res_file = tdir / "result.json"
            res_data = {}
            if res_file.exists():
                try:
                    res_data = json.loads(res_file.read_text(encoding="utf-8", errors="replace"))
                except Exception:
                    pass

            stream_file = tdir / "stream.ndjson"
            tool_steps = parse_tool_steps_from_stream(stream_file, tool=tool) if include_steps else []

            reply_text = res_data.get("response", "")
            raw_status = res_data.get("status", metadata.get("latest_status", "UNKNOWN"))
            duration = res_data.get("duration") if res_data.get("duration") is not None else res_data.get("duration_seconds", 0.0)
            usage = res_data.get("usage")
            raw_log = res_data.get("raw_log") or metadata.get("raw_log")

            turn_status = derive_turn_status(
                tdir,
                run_folder=run_folder,
                stall_threshold_seconds=stall_threshold_seconds,
                now=now,
            )

            turn_created_at = None
            for p in (brief_file, stream_file, tdir):
                if p.exists():
                    try:
                        turn_created_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(p.stat().st_mtime))
                        break
                    except Exception: pass
            turn_created_at = turn_created_at or metadata.get("created_at") or ""

            timing = derive_turn_timing(
                res_file=res_file,
                res_data=res_data,
                brief_file=brief_file,
                stream_file=stream_file,
                fallback_dir=tdir,
                now=now,
            )

            t_sum = res_data.get("summary")
            if t_sum is None and "summary" not in res_data:
                try:
                    from agy_task.stream import extract_human_summary
                    t_sum = extract_human_summary(reply_text)
                except Exception:
                    pass

            t_turn = make_turn_dict(
                turn_num=tnum,
                turn_status=turn_status,
                turn_created_at=turn_created_at,
                timing=timing,
                brief_text=brief_text,
                reply_text=reply_text,
                raw_status=raw_status,
                duration=duration,
                usage=usage,
                tool_steps=tool_steps,
                raw_log=raw_log,
                summary=t_sum,
                approval_request=approval_req,
            )
            if "receipt" in res_data:
                t_turn["receipt"] = res_data["receipt"]
                t_turn["reply"]["receipt"] = res_data["receipt"]
            turns.append(t_turn)
    else:
        # Legacy folder tolerance: single turn from top-level files
        brief_file = run_folder / "brief.md"
        if not brief_file.exists():
            brief_file = run_folder / "brief.txt"
        brief_text = brief_file.read_text(encoding="utf-8", errors="replace") if brief_file.exists() else ""

        res_file = run_folder / "result.json"
        res_data = {}
        if res_file.exists():
            try:
                res_data = json.loads(res_file.read_text(encoding="utf-8", errors="replace"))
            except Exception:
                pass

        stream_file = run_folder / "stream.ndjson"
        tool_steps = parse_tool_steps_from_stream(stream_file, tool=tool) if include_steps else []

        reply_text = res_data.get("response", "")
        raw_status = res_data.get("status", metadata.get("latest_status", "UNKNOWN"))
        duration = res_data.get("duration") if res_data.get("duration") is not None else res_data.get("duration_seconds", 0.0)
        usage = res_data.get("usage")

        if not metadata.get("created_at"):
            try:
                metadata["created_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(run_folder.stat().st_mtime))
            except Exception:
                pass

        if metadata.get("latest_status") == "UNKNOWN" and raw_status and raw_status != "UNKNOWN":
            metadata["latest_status"] = raw_status

        turn_status = derive_turn_status(
            run_folder,
            run_folder=run_folder,
            stall_threshold_seconds=stall_threshold_seconds,
            now=now,
        )
        turn_created_at = metadata.get("created_at") or ""

        raw_log = res_data.get("raw_log") or metadata.get("raw_log")
        timing = derive_turn_timing(
            res_file=res_file,
            res_data=res_data,
            brief_file=brief_file,
            stream_file=stream_file,
            fallback_dir=run_folder,
            now=now,
        )

        t_sum = res_data.get("summary")
        if t_sum is None and "summary" not in res_data:
            try:
                from agy_task.stream import extract_human_summary
                t_sum = extract_human_summary(reply_text)
            except Exception:
                pass

        t_turn = make_turn_dict(
            turn_num=1,
            turn_status=turn_status,
            turn_created_at=turn_created_at,
            timing=timing,
            brief_text=brief_text,
            reply_text=reply_text,
            raw_status=raw_status,
            duration=duration,
            usage=usage,
            tool_steps=tool_steps,
            raw_log=raw_log,
            summary=t_sum,
            approval_request=approval_req,
        )
        if "receipt" in res_data:
            t_turn["receipt"] = res_data["receipt"]
            t_turn["reply"]["receipt"] = res_data["receipt"]
        turns.append(t_turn)

    overall_status = derive_run_status(run_folder, stall_threshold_seconds=stall_threshold_seconds, now=now)
    thread = dict(metadata)
    top_res = run_folder / "result.json"
    if top_res.is_file():
        try:
            trd = json.loads(top_res.read_text(encoding="utf-8", errors="replace"))
            if "receipt" in trd:
                thread["receipt"] = trd["receipt"]
        except Exception: pass
    if "receipt" not in thread and turns and "receipt" in turns[-1]:
        thread["receipt"] = turns[-1]["receipt"]
    thread["status"] = overall_status
    # Preserve current raw status when display derivation folds STOPPED into failure.
    thread["raw_status"] = turns[-1]["reply"]["status"] if turns else metadata.get("latest_status")
    thread["approval_request"] = approval_req
    thread["raw_log"] = metadata.get("raw_log") or (turns and turns[0]["reply"].get("raw_log"))
    thread["summary"] = turns[-1].get("summary") if turns else None
    thread["reply_first_line"] = turns[-1].get("reply_first_line", "") if turns else ""
    thread["turns"] = turns
    thread["turn_count"] = len(turns)
    thread["timeline"] = [dict(t) for t in turns]
    thread["nested_runs"] = []
    if thread.get("latest_status") == "UNKNOWN" and overall_status:
        thread["latest_status"] = (
            "BLOCKED" if overall_status == "blocked" else (
                overall_status.upper() if overall_status in ("done", "failed") else overall_status
            )
        )
    return thread
