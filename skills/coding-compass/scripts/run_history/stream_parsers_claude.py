"""Claude Code stream-json parser producing normalized stream steps."""

import json
from pathlib import Path

from .stream_parsers import _parse_ts, extract_key_arg


def is_claude_event(ev: dict) -> bool:
    """Claude Code stream-json lines carry session_id with system/assistant/user/result types."""
    return "session_id" in ev and ev.get("type") in ("system", "assistant", "user", "result")


def parse_claude_stream(path: Path) -> tuple[list[dict], list[str], list[str]]:
    """Return steps, finished shell commands with output tails, and tool errors."""
    steps: dict[str, dict] = {}
    started: dict[str, float | None] = {}
    commands: list[str] = []
    errors: list[str] = []
    with open(path, "r", encoding="utf-8", errors="replace") as stream:
        for line in stream:
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if not isinstance(ev, dict) or ev.get("parent_tool_use_id"):
                continue
            msg = ev.get("message")
            blocks = msg.get("content") if isinstance(msg, dict) else None
            if not isinstance(blocks, list):
                continue
            ts = _parse_ts(ev.get("timestamp"))
            for b in blocks:
                if not isinstance(b, dict) or not b.get("id" if b.get("type") == "tool_use" else "tool_use_id"):
                    continue
                if ev.get("type") == "assistant" and b.get("type") == "tool_use":
                    name = str(b.get("name") or "tool")
                    params = b.get("input") if isinstance(b.get("input"), dict) else {}
                    steps[b["id"]] = {"tool_name": name.lower(), "args": extract_key_arg(name, params),
                                      "state": "ACTIVE", "error": None, "duration": None}
                    started[b["id"]] = ts
                elif ev.get("type") == "user" and b.get("type") == "tool_result" and b["tool_use_id"] in steps:
                    step = steps[b["tool_use_id"]]
                    content = b.get("content")
                    text = content if isinstance(content, str) else " ".join(
                        str(c.get("text") or "") for c in content or [] if isinstance(c, dict))
                    failed = bool(b.get("is_error"))
                    step["state"] = "FAILED" if failed else "DONE"
                    t0 = started.get(b["tool_use_id"])
                    if t0 is not None and ts is not None and ts >= t0:
                        step["duration"] = ts - t0
                    if failed:
                        step["error"] = text.strip()[:300] or "Error"
                        errors.append(step["error"])
                    if step["tool_name"] == "bash" and step["args"]:
                        commands.append(f"{' '.join(step['args'].split())} || {text[-300:]}")
    return list(steps.values()), commands, errors
