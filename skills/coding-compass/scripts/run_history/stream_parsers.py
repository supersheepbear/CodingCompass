"""Per-tool parsers for worker run streams."""

from datetime import datetime
import json
from pathlib import Path
import re
from typing import Any, Dict, List, Tuple

_PYTEST_SUMMARY_RE = re.compile(
    r"\b\d+\s+(?:passed|failed|errors?|skipped|xfailed|xpassed|deselected)\b[^\n]*?\bin\s+(\d+(?:\.\d+)?)s\b",
    re.IGNORECASE,
)


def extract_key_arg(tool_name: str, params: Any) -> str:
    """Extract a concise representation of key tool parameters."""
    if not params or not isinstance(params, dict):
        return str(params or "")
    for k in ("CommandLine", "command", "cmd", "TargetFile", "AbsolutePath", "FilePath", "filePath", "path", "query", "Url", "url"):
        if k in params:
            return str(params[k])
    for k, v in params.items():
        if isinstance(v, str):
            return f"{k}={v}"
    return ""


def _parse_ts(val: Any) -> float | None:
    if val is None:
        return None
    if isinstance(val, (int, float)):
        return float(val)
    if isinstance(val, str):
        try:
            return datetime.fromisoformat(val.replace("Z", "+00:00")).timestamp()
        except Exception:
            pass
    return None


def parse_agy_stream(stream_path: Path) -> Tuple[List[dict], List[str], List[str]]:
    """Parse agy stream returning (steps, commands, errors)."""
    steps_by_idx: Dict[Any, dict] = {}
    ordered_indices: List[Any] = []
    commands: List[str] = []
    errors: List[str] = []
    seen_cmds: set = set()
    fallback_counter = 0

    with open(stream_path, "r", encoding="utf-8", errors="replace") as f:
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

            if ev.get("event") != "step_update":
                continue
            step = ev.get("step_update")
            if not isinstance(step, dict):
                continue
            if step.get("step_type") != "tool" and "tool_info" not in step and "CommandLine" not in step:
                continue

            tool_name = step.get("tool_name", "")
            state = step.get("state")
            step_idx = step.get("step_index")
            if step_idx is None:
                step_idx = f"idx_{fallback_counter}"
                fallback_counter += 1

            tool_info = step.get("tool_info", {})
            params = tool_info.get("parameters", {}) if isinstance(tool_info, dict) else {}
            err_obj = tool_info.get("error") if isinstance(tool_info, dict) else None
            err_msg = err_obj.get("message", "Error") if isinstance(err_obj, dict) else (str(err_obj) if err_obj else None)
            if not err_msg and state == "ERROR" and isinstance(tool_info, dict):
                err_msg = tool_info.get("output") or "Error"
            key_arg = extract_key_arg(tool_name, params)
            duration = step.get("duration_seconds")

            if step_idx not in steps_by_idx:
                ordered_indices.append(step_idx)
                steps_by_idx[step_idx] = {
                    "tool_name": tool_name, "args": key_arg, "state": state, "error": err_msg, "duration": duration,
                }
            else:
                cur = steps_by_idx[step_idx]
                if tool_name: cur["tool_name"] = cur["tool_name"] or tool_name
                if key_arg: cur["args"] = cur["args"] or key_arg
                if state: cur["state"] = state
                if err_msg: cur["error"] = err_msg
                if duration is not None: cur["duration"] = duration

            if state in (None, "", "DONE", "ERROR"):
                if step_idx not in seen_cmds:
                    seen_cmds.add(step_idx)
                    cmd = (params.get("CommandLine") or params.get("command") or params.get("cmd")) if isinstance(params, dict) else params
                    if not cmd and "CommandLine" in step:
                        cmd = step["CommandLine"]
                    if cmd and isinstance(cmd, str):
                        norm = " ".join(cmd.split())
                        out = (tool_info.get("output") or tool_info.get("result") or "") if isinstance(tool_info, dict) else ""
                        if norm:
                            commands.append(norm + " || " + str(out)[-300:])
                    if err_msg:
                        errors.append(str(err_msg).strip())

    return [steps_by_idx[i] for i in ordered_indices], commands, errors


def parse_codex_stream(stream_path: Path) -> Tuple[List[dict], List[str], List[str]]:
    """Parse codex stream returning (steps, commands, errors)."""
    steps_by_id: Dict[Any, dict] = {}
    ordered_ids: List[Any] = []
    commands: List[str] = []
    errors: List[str] = []
    seen_cmds: set = set()
    start_times: Dict[Any, float] = {}
    fallback_counter = 0

    with open(stream_path, "r", encoding="utf-8", errors="replace") as f:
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

            ev_type = ev.get("type", "")
            item = ev.get("item")
            if not isinstance(item, dict):
                continue
            item_type = item.get("type", "")
            if item_type not in ("command_execution", "web_search", "mcp_tool_call", "file_change"):
                continue

            item_id = item.get("id")
            if not item_id:
                item_id = f"item_{fallback_counter}"
                fallback_counter += 1

            tool_name = item_type
            cmd = ""
            if item_type == "command_execution":
                cmd = item.get("command") or ""
            elif item_type == "web_search":
                cmd = item.get("query") or item.get("action") or ""
            elif item_type == "mcp_tool_call":
                tool_name = item.get("tool_name") or item.get("name") or item_type
                cmd = extract_key_arg(tool_name, item.get("arguments") or item.get("args") or item.get("input") or {})
            elif item_type == "file_change":
                cmd = item.get("path") or item.get("file_path") or ""

            status = item.get("status", "")
            exit_code = item.get("exit_code")
            output = item.get("aggregated_output", "")
            item_err = item.get("error") or item.get("message")

            dur = item.get("duration") if item.get("duration") is not None else item.get("duration_seconds")
            if dur is None:
                dur = ev.get("duration") if ev.get("duration") is not None else ev.get("duration_seconds")
            ts = _parse_ts(ev.get("timestamp") or ev.get("created_at") or item.get("created_at") or item.get("timestamp"))
            if ts is not None and ev_type == "item.started":
                start_times[item_id] = ts
            elif dur is None and ts is not None and item_id in start_times:
                dur = round(ts - start_times[item_id], 3)
            if dur is None and item_type == "command_execution" and isinstance(output, str) and output:
                if matches := _PYTEST_SUMMARY_RE.findall(output):
                    dur = float(matches[-1])
            duration = float(dur) if dur is not None else None

            err_msg = None
            if status == "failed" or (exit_code is not None and exit_code != 0) or (item_err and status != "completed" and ev_type != "item.started"):
                state = "FAILED"
                err_msg = str(item_err or output.strip() or f"Exited with code {exit_code}")
            elif ev_type == "item.started" or status == "in_progress":
                state = "ACTIVE"
            else:
                state = "DONE"

            if item_id not in steps_by_id:
                ordered_ids.append(item_id)
                steps_by_id[item_id] = {
                    "tool_name": tool_name, "args": cmd, "state": state, "error": err_msg, "duration": duration,
                }
            else:
                cur = steps_by_id[item_id]
                if tool_name: cur["tool_name"] = tool_name
                if cmd: cur["args"] = cmd
                if state: cur["state"] = state
                if err_msg: cur["error"] = err_msg
                if duration is not None: cur["duration"] = duration

            if ev_type == "item.completed" or status in ("completed", "failed") or exit_code is not None or state == "FAILED":
                if item_id not in seen_cmds:
                    seen_cmds.add(item_id)
                    if item_type == "command_execution" and cmd:
                        norm = " ".join(cmd.split())
                        if norm:
                            commands.append(norm + " || " + str(output)[-300:])
                    if err_msg:
                        errors.append(err_msg.strip())

    return [steps_by_id[i] for i in ordered_ids], commands, errors


def parse_pi_stream(stream_path: Path) -> Tuple[List[dict], List[str], List[str]]:
    """Parse pi stream returning (steps, commands, errors)."""
    steps_by_id: Dict[Any, dict] = {}
    ordered_ids: List[Any] = []
    commands: List[str] = []
    errors: List[str] = []
    seen_cmds: set = set()
    pi_call_cmds: Dict[str, str] = {}
    fallback_counter = 0

    with open(stream_path, "r", encoding="utf-8", errors="replace") as f:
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

            ev_type = ev.get("type", "")
            if ev_type not in ("tool_execution_start", "tool_execution_end", "tool_execution_update"):
                continue

            call_id = ev.get("toolCallId")
            if not call_id:
                call_id = f"pi_call_{fallback_counter}"
                fallback_counter += 1

            tool_name = ev.get("toolName") or "tool"
            args_obj = ev.get("args") or ev.get("input") or {}
            key_arg = extract_key_arg(tool_name, args_obj)

            if ev_type == "tool_execution_start":
                if key_arg:
                    pi_call_cmds[call_id] = key_arg
                if call_id not in steps_by_id:
                    ordered_ids.append(call_id)
                    steps_by_id[call_id] = {
                        "tool_name": tool_name, "args": key_arg, "state": "ACTIVE", "error": None, "duration": None,
                    }
                else:
                    steps_by_id[call_id]["state"] = "ACTIVE"
                    if key_arg: steps_by_id[call_id]["args"] = key_arg

            elif ev_type == "tool_execution_end":
                is_err = ev.get("isError", False)
                dur_ms = ev.get("durationMs")
                duration = (dur_ms / 1000.0) if dur_ms is not None else ev.get("duration_seconds")
                res = ev.get("result") or {}
                sc = res.get("structuredContent") if isinstance(res, dict) else None
                if not isinstance(sc, dict):
                    sc = {}
                exit_code = sc.get("exit_code")
                c_cmd = key_arg or pi_call_cmds.get(call_id, "")

                out = sc.get("output", "") or ""
                if not out and isinstance(res, dict) and "content" in res:
                    texts = [c.get("text", "") for c in res["content"] if isinstance(c, dict) and c.get("type") == "text"]
                    if texts: out = "".join(texts)

                err_msg = None
                if is_err or (exit_code is not None and exit_code != 0):
                    state = "FAILED"
                    err_msg = (res.get("error") if isinstance(res, dict) else None) or sc.get("error") or (out.strip() if exit_code != 0 and out else None)
                    if not err_msg and isinstance(res, str): err_msg = res
                    if not err_msg: err_msg = f"exit {exit_code}" if exit_code is not None else "Error"
                else:
                    state = "DONE"

                if call_id not in steps_by_id:
                    ordered_ids.append(call_id)
                    steps_by_id[call_id] = {
                        "tool_name": tool_name, "args": c_cmd, "state": state, "error": err_msg, "duration": duration,
                    }
                else:
                    cur = steps_by_id[call_id]
                    if tool_name: cur["tool_name"] = tool_name
                    if c_cmd: cur["args"] = c_cmd
                    cur["state"] = state
                    cur["error"] = err_msg
                    if duration is not None: cur["duration"] = duration

                if call_id not in seen_cmds:
                    seen_cmds.add(call_id)
                    if c_cmd:
                        norm = " ".join(c_cmd.split())
                        if norm:
                            commands.append(norm + " || " + str(out)[-300:])
                    if err_msg:
                        errors.append(str(err_msg).strip())

    return [steps_by_id[i] for i in ordered_ids], commands, errors
