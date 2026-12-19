"""ZCode stream-json parser producing normalized stream steps."""

import json
from pathlib import Path

from .stream_parsers import extract_key_arg

_STATUS_STATE = {
    "tool_call": "QUEUED",
    "tool_call_closed": "QUEUED",
    "tool_queued": "QUEUED",
    "tool_started": "ACTIVE",
    "tool_result_committed": "DONE",
}
_KIND_STATE = {"scheduled": "QUEUED", "started": "ACTIVE", "tool_call": "QUEUED"}
_RANK = {"QUEUED": 0, "ACTIVE": 1, "DONE": 2, "FAILED": 3}
_COMMAND_KEYS = ("command", "cmd", "CommandLine")
_TOOL_EVENT_TYPES = ("model.streaming", "session.updated", "tool.updated")


def _duration_seconds(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        return None
    return float(value) / 1000.0


def _error_text(result: object) -> str:
    if not isinstance(result, dict):
        return "Error"
    raw = result.get("error") or result.get("content") or "Error"
    text = str(raw).strip()
    return text or "Error"


def _error_message(error: object) -> str:
    if isinstance(error, dict):
        raw = error.get("message") or error.get("detail") or error.get("type") or "Error"
    else:
        raw = error or "Error"
    text = str(raw).strip()
    return text or "Error"


def _result_state(result: object) -> tuple[str, str | None]:
    if isinstance(result, dict) and (result.get("success") is False or result.get("error")):
        return "FAILED", _error_text(result)
    return "DONE", None


def _command_text(params: dict) -> str:
    for key in _COMMAND_KEYS:
        value = params.get(key)
        if isinstance(value, str) and value.strip():
            return " ".join(value.split())
    return ""


def _record_command(
    params: dict, result: object, err_msg: str | None, commands: list[str]
) -> None:
    cmd = _command_text(params)
    if not cmd:
        return
    output = str(result.get("content") or "")[-300:] if isinstance(result, dict) else ""
    if err_msg:
        output = f"{output}\nerror: {err_msg}" if output else f"error: {err_msg}"
    commands.append(f"{cmd} || {output}")


def _state_and_error(payload: dict, event_kind: str) -> tuple[str | None, str | None]:
    if event_kind == "error":
        return "FAILED", _error_message(payload.get("error"))
    if event_kind == "result":
        return _result_state(payload.get("result"))
    state = _STATUS_STATE.get(str(payload.get("status") or ""))
    return state or _KIND_STATE.get(event_kind), None


def _merge_step(
    step: dict,
    tool_name: str,
    key_arg: str,
    state: str,
    err_msg: str | None,
    duration: float | None,
) -> None:
    if tool_name:
        step["tool_name"] = tool_name
    if key_arg:
        step["args"] = key_arg
    if _RANK[state] > _RANK[step["state"]]:
        step["state"] = state
    if err_msg:
        step["error"] = err_msg
    if duration is not None:
        step["duration"] = duration


def parse_zcode_stream(path: Path) -> tuple[list[dict], list[str], list[str]]:
    """Return steps, finished shell commands with results, and tool errors."""
    steps: dict[str, dict] = {}
    commands: list[str] = []
    errors: list[str] = []
    inputs: dict[str, dict] = {}
    seen_cmds: set[str] = set()
    seen_errors: set[str] = set()

    with open(path, "r", encoding="utf-8", errors="replace") as stream:
        for line in stream:
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except Exception:
                continue
            if not isinstance(ev, dict):
                continue
            event_type = str(ev.get("type") or "")
            payload = ev.get("payload")
            if not isinstance(payload, dict):
                continue

            if event_type == "turn.failed":
                detail = str(payload.get("error") or payload.get("message") or "").strip()
                errors.append(detail or "turn.failed")
                continue
            if event_type == "turn.completed":
                if str(payload.get("resultType") or "").lower() == "error":
                    errors.append("turn.completed resultType is error")
                continue
            if event_type not in _TOOL_EVENT_TYPES:
                continue

            call_id = payload.get("toolCallId")
            if not isinstance(call_id, str) or not call_id:
                continue
            event_kind = str(payload.get("kind") or "")
            if event_type == "model.streaming" and event_kind != "tool_call":
                continue
            if event_type == "tool.updated" and event_kind not in (
                "scheduled",
                "started",
                "error",
                "result",
            ):
                continue

            state, err_msg = _state_and_error(payload, event_kind)
            if state is None:
                continue
            result = payload.get("result")

            tool_name = str(payload.get("toolName") or "tool")
            key_arg = ""
            params = payload.get("input")
            if isinstance(params, dict):
                inputs.setdefault(call_id, {}).update(params)
                key_arg = extract_key_arg(tool_name, params)
            duration = _duration_seconds(payload.get("duration"))

            if call_id not in steps:
                steps[call_id] = {
                    "tool_name": tool_name,
                    "args": key_arg,
                    "state": state,
                    "error": err_msg,
                    "duration": duration,
                }
            else:
                _merge_step(steps[call_id], tool_name, key_arg, state, err_msg, duration)

            if event_kind == "result" and call_id not in seen_cmds:
                seen_cmds.add(call_id)
                _record_command(inputs.get(call_id, {}), result, err_msg, commands)
            if err_msg and call_id not in seen_errors:
                seen_errors.add(call_id)
                errors.append(str(err_msg).strip())

    return list(steps.values()), commands, errors
