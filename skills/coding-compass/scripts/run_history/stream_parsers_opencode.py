"""OpenCode stream.ndjson parser producing normalized stream steps."""

import json
from pathlib import Path

from .stream_parsers import extract_key_arg


def _tool_duration_seconds(state_obj: dict) -> float | None:
    tm = state_obj.get("time")
    if not isinstance(tm, dict):
        return None
    t_start, t_end = tm.get("start"), tm.get("end")
    if (
        not isinstance(t_start, bool)
        and isinstance(t_start, (int, float))
        and not isinstance(t_end, bool)
        and isinstance(t_end, (int, float))
        and t_end >= t_start
    ):
        return float(t_end - t_start) / 1000.0
    return None


def parse_opencode_stream(path: Path) -> tuple[list[dict], list[str], list[str]]:
    """Return steps, finished shell commands with results, and tool errors."""
    steps: dict[str, dict] = {}
    commands: list[str] = []
    errors: list[str] = []
    seen_cmds: set[str] = set()
    fallback_counter = 0

    with open(path, "r", encoding="utf-8", errors="replace") as stream:
        for line in stream:
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except Exception:
                continue
            if not isinstance(ev, dict) or ev.get("type") != "tool_use":
                continue
            part = ev.get("part")
            if not isinstance(part, dict):
                continue

            raw_id = part.get("callID") or part.get("id")
            if raw_id:
                call_id = str(raw_id)
            else:
                call_id = f"oc_call_{fallback_counter}"
                fallback_counter += 1

            tool_name = str(part.get("tool") or "tool")
            state_obj = part.get("state") if isinstance(part.get("state"), dict) else {}
            raw_status = str(state_obj.get("status") or "").lower()
            params = state_obj.get("input")
            key_arg = extract_key_arg(tool_name, params) if isinstance(params, dict) else ""
            duration = _tool_duration_seconds(state_obj)
            err_val = state_obj.get("error")

            if raw_status == "error" or err_val:
                state = "FAILED"
                err_msg = str(
                    err_val.get("message", err_val) if isinstance(err_val, dict) else err_val or "Error"
                )
            elif raw_status == "completed":
                state = "DONE"
                err_msg = None
            elif raw_status in ("pending", "queued"):
                state = "QUEUED"
                err_msg = None
            else:
                state = "ACTIVE"
                err_msg = None

            if call_id not in steps:
                steps[call_id] = {
                    "tool_name": tool_name,
                    "args": key_arg,
                    "state": state,
                    "error": err_msg,
                    "duration": duration,
                }
            else:
                cur = steps[call_id]
                if tool_name:
                    cur["tool_name"] = tool_name
                if key_arg:
                    cur["args"] = cur["args"] or key_arg
                cur["state"] = state
                if err_msg:
                    cur["error"] = err_msg
                if duration is not None:
                    cur["duration"] = duration

            if state in ("DONE", "FAILED") and call_id not in seen_cmds:
                seen_cmds.add(call_id)
                cmd = (
                    params.get("command") or params.get("cmd") or params.get("CommandLine")
                    if isinstance(params, dict)
                    else None
                )
                if cmd and isinstance(cmd, str):
                    norm = " ".join(cmd.split())
                    if norm:
                        output = str(state_obj.get("output") or "")[-300:]
                        if err_msg:
                            output = f"{output}\nerror: {err_msg}" if output else f"error: {err_msg}"
                        commands.append(f"{norm} || {output}")
                if err_msg:
                    errors.append(err_msg.strip())

    return list(steps.values()), commands, errors
