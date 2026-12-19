"""Claude Code session transcript parsing and command extraction."""

import json
from pathlib import Path
import re
from typing import List, Optional

from .common import _TRANSCRIPT_CACHE, _TRANSCRIPT_COMMANDS_CACHE


def extract_transcript_commands(file_path: Path) -> List[str]:
    """Extract commands from assistant tool_use blocks in a transcript, cached by mtime."""
    if not file_path.exists():
        return []
    try:
        st = file_path.stat()
        mtime = (st.st_mtime_ns, st.st_size)
    except Exception:
        return []

    cache_key = str(file_path.resolve())
    if cache_key in _TRANSCRIPT_COMMANDS_CACHE:
        cached_mtime, cached_cmds = _TRANSCRIPT_COMMANDS_CACHE[cache_key]
        if cached_mtime == mtime:
            return cached_cmds

    commands: List[str] = []
    try:
        with open(file_path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                if "tool_use" not in line:
                    continue
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                if rec.get("type") == "assistant":
                    msg = rec.get("message", {})
                    content = msg.get("content")
                    if isinstance(content, list):
                        for block in content:
                            if isinstance(block, dict) and block.get("type") == "tool_use":
                                inp = block.get("input", {})
                                if isinstance(inp, dict):
                                    cmd = inp.get("command") or inp.get("CommandLine") or inp.get("cmd")
                                    if cmd and isinstance(cmd, str):
                                        commands.append(cmd)
                                    for v in inp.values():
                                        if isinstance(v, str) and "agy-task.py" in v:
                                            if v not in commands:
                                                commands.append(v)
    except Exception:
        pass

    _TRANSCRIPT_COMMANDS_CACHE[cache_key] = (mtime, commands)
    return commands


def command_matches_run(cmd: str, run_id: str) -> bool:
    """Check if command contains agy-task.py and --id <run_id>."""
    if "agy-task.py" not in cmd:
        return False
    pattern = r"--id(?:=|\s+)['\"]?" + re.escape(run_id) + r"(['\"\s]|$)"
    return bool(re.search(pattern, cmd))


def parse_claude_transcript(file_path: Path) -> Optional[dict]:
    """Parse a single Claude Code session transcript (.jsonl)."""
    if not file_path.exists():
        return None

    try:
        st = file_path.stat()
        mtime = st.st_mtime_ns
        size = st.st_size
    except Exception:
        return None

    cache_key = str(file_path.resolve())
    if cache_key in _TRANSCRIPT_CACHE:
        cached_mtime, cached_size, cached_data = _TRANSCRIPT_CACHE[cache_key]
        if cached_mtime == mtime and cached_size == size:
            return cached_data

    session_id = file_path.stem
    custom_title = None
    ai_title = None
    project_cwd = None
    earliest_ts = None
    latest_ts = None
    latest_summary = None

    try:
        with open(file_path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except Exception:
                    continue

                rec_type = rec.get("type")
                ts = rec.get("timestamp")
                if ts:
                    if earliest_ts is None or ts < earliest_ts:
                        earliest_ts = ts
                    if latest_ts is None or ts > latest_ts:
                        latest_ts = ts

                if rec_type == "custom-title":
                    ct = rec.get("customTitle")
                    if ct:
                        custom_title = ct
                    continue

                if rec_type == "ai-title":
                    at = rec.get("aiTitle")
                    if isinstance(at, str) and at:
                        ai_title = at
                    continue

                if rec_type == "user":
                    if not project_cwd and rec.get("cwd"):
                        project_cwd = rec.get("cwd")

                    if rec.get("isMeta"):
                        continue
                    if rec.get("toolUseResult") is not None:
                        continue

                elif rec_type == "assistant":
                    msg = rec.get("message", {})
                    content = msg.get("content")
                    if isinstance(content, list):
                        for block in content:
                            if not isinstance(block, dict):
                                continue
                            if block.get("type") == "tool_use" and block.get("name") == "mcp__ccd_turn__wrap_up":
                                inp = block.get("input", {})
                                if isinstance(inp, dict) and isinstance(inp.get("recap"), str) and inp["recap"]:
                                    latest_summary = inp["recap"]

    except Exception:
        return None

    session_data = {
        "id": session_id,
        "title": custom_title or ai_title or session_id,
        "project": project_cwd or "unknown",
        "started_at": earliest_ts,
        "last_activity_at": latest_ts,
        "summary": latest_summary,
        "recap": latest_summary,
    }

    _TRANSCRIPT_CACHE[cache_key] = (mtime, size, session_data)
    return session_data
