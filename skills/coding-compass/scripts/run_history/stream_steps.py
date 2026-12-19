"""Normalized per-tool stream parser for tool steps and command extraction."""

import json
from pathlib import Path
from typing import List, Optional, Tuple, Union

from .stream_parsers_cc import parse_commandcode_stream
from .stream_parsers_claude import is_claude_event, parse_claude_stream
from .stream_parsers_opencode import parse_opencode_stream
from .stream_parsers_zcode import parse_zcode_stream

from .stream_parsers import (
    extract_key_arg,
    parse_agy_stream,
    parse_codex_stream,
    parse_pi_stream,
)


def infer_tool_from_stream(stream_path: Union[Path, str]) -> str:
    """Infer worker tool by scanning stream events."""
    path = Path(stream_path)
    if not path.is_file():
        return "agy"
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except Exception:
                    continue
                if not isinstance(ev, dict):
                    continue
                if (ev.get("type") == "event" and isinstance(ev.get("event"), dict)) or (
                    ev.get("type") == "result" and "sessionId" in ev and "finalText" in ev
                ):
                    return "commandcode"
                if is_claude_event(ev):
                    return "claude"
                if ev.get("event") in ("step_update", "init", "result") or "step_update" in ev:
                    return "agy"
                ev_type = ev.get("type", "")
                if ev_type in ("step_start", "step_finish", "tool_use") and isinstance(ev.get("part"), dict):
                    return "opencode"
                if "sessionId" in ev and (
                    ev_type in (
                        "session.updated", "session.titleUpdated", "session.resumed",
                        "model.streaming", "tool.updated", "streamRecovery.updated",
                        "checkpoint.created", "turn.started", "turn.completed",
                        "turn.failed",
                    )
                    or (ev_type == "result" and "response" in ev)
                ):
                    return "zcode"
                if ev_type in ("thread.started", "turn.started", "turn.completed") or (
                    ev_type in ("item.started", "item.completed") and "item" in ev
                ):
                    return "codex"
                if ev_type in (
                    "session", "agent_start", "turn_start", "turn_end",
                    "tool_execution_start", "tool_execution_end", "tool_execution_update",
                ):
                    return "pi"
    except Exception:
        pass
    return "agy"


_TOOL_PARSERS = {
    "claude": parse_claude_stream,
    "commandcode": parse_commandcode_stream,
    "opencode": parse_opencode_stream,
    "zcode": parse_zcode_stream,
    "codex": parse_codex_stream,
    "pi": parse_pi_stream,
}


def _parse_stream(stream_path: Union[Path, str], tool: Optional[str] = None) -> Tuple[List[dict], List[str], List[str]]:
    path = Path(stream_path)
    if not path.is_file():
        return [], [], []
    resolved_tool = (tool or infer_tool_from_stream(path)).lower()
    parser = _TOOL_PARSERS.get(resolved_tool, parse_agy_stream)
    return parser(path)


def parse_steps(stream_path: Union[Path, str], tool: Optional[str] = None) -> List[dict]:
    """Parse tool steps from a stream.ndjson file according to the tool."""
    steps, _, _ = _parse_stream(stream_path, tool=tool)
    return steps


def commands_and_errors(stream_path: Union[Path, str], tool: Optional[str] = None) -> Tuple[List[str], List[str]]:
    """Extract finished commands with normalized whitespace/output and errors from a stream."""
    _, commands, errors = _parse_stream(stream_path, tool=tool)
    return commands, errors
