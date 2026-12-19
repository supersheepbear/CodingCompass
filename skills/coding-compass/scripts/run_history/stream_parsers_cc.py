"""Command Code's wrapped tool events as normalized stream steps."""

import json
from pathlib import Path

from .stream_parsers import extract_key_arg


def _output(result):
    if isinstance(result, list):
        return "".join(str(part.get("text", "")) for part in result if isinstance(part, dict))
    if isinstance(result, dict):
        return _output(result.get("content", result.get("output", "")))
    return str(result or "")


def parse_commandcode_stream(path: Path) -> tuple[list[dict], list[str], list[str]]:
    """Return steps, finished shell commands with results, and tool errors."""
    steps, inputs, finished = {}, {}, set()
    commands, errors = [], []
    states = {"tool_queued": "QUEUED", "tool_running": "ACTIVE", "tool_update": "ACTIVE",
              "tool_completed": "DONE", "tool_errored": "FAILED"}
    with open(path, encoding="utf-8", errors="replace") as stream:
        for line in stream:
            try:
                wrapper = json.loads(line)
            except ValueError:
                continue
            ev = wrapper.get("event") if isinstance(wrapper, dict) and wrapper.get("type") == "event" else None
            if not isinstance(ev, dict) or ev.get("type") not in states or not ev.get("toolCallId"):
                continue
            call_id, kind = ev["toolCallId"], ev["type"]
            step = steps.setdefault(call_id, {"tool_name": "tool", "args": "", "state": "QUEUED",
                                              "error": None, "duration": None})
            step["tool_name"] = ev.get("toolName") or step["tool_name"]
            params = ev.get("input")
            if isinstance(params, dict):
                inputs[call_id] = params
                step["args"] = extract_key_arg(step["tool_name"], {"path": params["file_path"]}
                                               if "file_path" in params else params)
            if call_id in finished:
                continue
            step["state"] = states[kind]
            if ev.get("durationMs") is not None:
                try:
                    step["duration"] = float(ev["durationMs"]) / 1000.0
                except (TypeError, ValueError, OverflowError):
                    pass
            error = ev.get("error")
            if error or kind == "tool_errored":
                step["state"] = "FAILED"
                step["error"] = str(error.get("message", error) if isinstance(error, dict) else error or "Error")
            if kind not in ("tool_completed", "tool_errored"):
                continue
            finished.add(call_id)
            params = inputs.get(call_id, {})
            command = params.get("command") or params.get("cmd") or params.get("CommandLine")
            if command:
                output = _output(ev.get("result"))[-300:]
                if step["error"]:
                    output += "\nerror: " + step["error"]
                commands.append(" ".join(str(command).split()) + " || " + output)
            if step["error"]:
                errors.append(step["error"].strip())
    return list(steps.values()), commands, errors
