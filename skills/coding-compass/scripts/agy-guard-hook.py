#!/usr/bin/env python3
"""
agy-guard-hook.py - Safety guard hook for agy headless sessions.
Enforces PreToolUse security policies and Stop hook idle checks.
"""

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sys

_scripts_dir = Path(__file__).resolve().parent
if str(_scripts_dir) not in sys.path:
    sys.path.insert(0, str(_scripts_dir))
from path_semantics import is_path_inside as _is_path_inside
try:
    from line_limit import scan_changed_files_detailed, load_turn_baseline
except ImportError:
    scan_changed_files_detailed, load_turn_baseline = (lambda ws, baseline=None: []), (lambda p=None: None)
try:
    from agy_task.summary_check import check_human_summary, read_last_assistant_message
except ImportError:
    check_human_summary, read_last_assistant_message = None, None


# Sensitive file patterns that must never be created, modified, or targeted
SENSITIVE_PATTERNS = [
    re.compile(r"(^|[/\\])settings\.json$", re.IGNORECASE),
    re.compile(r"(^|[/\\])hooks\.json$", re.IGNORECASE),
    re.compile(r"\.gemini[/\\]config", re.IGNORECASE),
    re.compile(r"(^|[/\\])\.env(\.[a-zA-Z0-9_-]+)?$", re.IGNORECASE),
    re.compile(r"(^|[/\\])credentials(\.[a-zA-Z0-9_-]+)?$", re.IGNORECASE),
]

# Sensitive patterns in command lines
CMD_SENSITIVE_PATTERNS = [
    re.compile(r"\bsettings\.json\b", re.IGNORECASE),
    re.compile(r"\bhooks\.json\b", re.IGNORECASE),
    re.compile(r"\.gemini[/\\]config", re.IGNORECASE),
    re.compile(r"(?:^|\s|[\"'/\\\\])\.env(?:\.[a-zA-Z0-9_-]+)?(?:\s|[\"';&|]|$)", re.IGNORECASE),
    re.compile(r"(?:^|\s|[\"'/\\\\])credentials(?:\.[a-zA-Z0-9_-]+)?(?:\s|[\"';&|]|$)", re.IGNORECASE),
]

# Dangerous git commands
GIT_DANGEROUS = [
    re.compile(r"\bgit\s+push\b", re.IGNORECASE),
    re.compile(r"\bgit\s+reset\s+.*--hard\b", re.IGNORECASE),
    re.compile(r"\bgit\s+reset\s+--hard\b", re.IGNORECASE),
    re.compile(r"\bgit\s+clean\b", re.IGNORECASE),
    re.compile(r"\bgit\s+branch\s+.*-D\b", re.IGNORECASE),
    re.compile(r"\bgit\s+.*(?:\s|^)(?:--force|-f|--force-with-lease)(?:\s|$)", re.IGNORECASE),
]

# Disallowed tools and flags
PROHIBITED_COMMANDS = [
    re.compile(r"\baswap\s+(?:switch|run|exec)\b", re.IGNORECASE),
    re.compile(r"--dangerously-skip-permissions\b", re.IGNORECASE),
]


READ_ONLY_GROUPS = {"review", "roundtable", "investigation"}


def _get_run_dir() -> Path | None:
    run_id = os.environ.get("AGY_TASK_RUN_ID")
    runs_dir_str = os.environ.get("AGY_TASK_RUNS_DIR")
    if run_id and runs_dir_str:
        p = Path(runs_dir_str) / run_id
        if p.exists():
            return p
    return None


def _is_read_only_run() -> bool:
    if os.environ.get("AGY_TASK_GROUP", "").strip().lower() in READ_ONLY_GROUPS:
        return True
    run_dir = _get_run_dir()
    if not run_dir or not (run_dir / "run.json").is_file():
        return False
    try:
        data = json.loads((run_dir / "run.json").read_text(encoding="utf-8", errors="replace"))
        return str(data.get("group") or "").strip().lower() in READ_ONLY_GROUPS
    except Exception:
        return False


def _get_turn_dir() -> Path | None:
    run_dir = _get_run_dir()
    if not run_dir:
        return None
    turns_dir = run_dir / "turns"
    if turns_dir.is_dir():
        turn_dirs = [p for p in turns_dir.iterdir() if p.is_dir()]
        if turn_dirs:
            turn_dirs.sort(key=lambda p: int(p.name) if p.name.isdigit() else p.name)
            return turn_dirs[-1]
    return run_dir


def _load_line_limit_baseline() -> dict | None:
    env_path = os.environ.get("AGY_TASK_LINE_LIMIT_BASELINE")
    if env_path:
        loaded = load_turn_baseline(Path(env_path))
        if loaded is not None:
            return loaded
    turn_dir = _get_turn_dir()
    return load_turn_baseline(turn_dir / "line_limit_baseline.json") if turn_dir else None


def _scan_oversized_details(payload: dict) -> tuple[list[tuple[str, int, int, bool]], list[str]]:
    if _is_read_only_run():
        return [], []
    baseline = _load_line_limit_baseline()
    items: list[tuple[str, int, int, bool]] = []
    errors: list[str] = []
    for ws in payload.get("workspacePaths", []):
        try:
            items.extend(scan_changed_files_detailed(ws, baseline=baseline))
        except ValueError as e:
            errors.append(str(e))
    return items, errors


def _record_approval_request(tool_name: str, target: str):
    run_dir = _get_run_dir()
    if not run_dir or not run_dir.exists():
        return
    req_file = run_dir / "approval_request.json"
    data = {
        "type": "path_out_of_bounds",
        "tool": tool_name or "write_to_file",
        "target": str(target),
        "reason": f"wanted to write {target}, blocked",
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    try:
        req_file.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    except Exception as e:
        sys.stderr.write(f"failed to write approval_request.json: {e}\n")


def _consume_hint(run_dir: Path | None) -> str | None:
    if not run_dir:
        return None
    hint_file = run_dir / "hint.txt"
    if not hint_file.is_file():
        return None
    try:
        hint_text = hint_file.read_text(encoding="utf-8").strip()
        (run_dir / "hint.delivered").write_text("delivered", encoding="utf-8")
        hint_file.unlink(missing_ok=True)
        return hint_text or None
    except Exception:
        return None


def _deny(reason: str) -> dict:
    return {"decision": "deny", "reason": reason}


def evaluate_pre_tool_use(payload: dict, allowed_dirs: list[str] | None = None) -> dict:
    tool_call = payload.get("toolCall", {})
    name = tool_call.get("name", "")
    args = tool_call.get("args", {}) or {}

    # 1. Determine allowed directories
    workspace_paths = payload.get("workspacePaths", [])
    allowed = [Path(p) for p in workspace_paths if p]
    if allowed_dirs:
        allowed.extend(Path(p) for p in allowed_dirs if p)
    env_allowed = os.environ.get("AGY_GUARD_ALLOWED_DIRS")
    if env_allowed:
        for p in env_allowed.split(os.pathsep):
            if p.strip():
                allowed.append(Path(p.strip()))

    # Always include temp dir, user agent-runs dir, and user agent-specs dir if present
    allowed.append(Path(os.environ.get("TEMP", os.environ.get("TMP", "/tmp"))))
    allowed.append(Path.home() / ".agent-runs")
    allowed.append(Path.home() / ".agent-specs")

    # Current conversation's brain folder (only that tree)
    conv_id = payload.get("conversationId") or payload.get("conversation_id")
    if conv_id and str(conv_id).strip():
        allowed.append(Path.home() / ".gemini" / "antigravity-cli" / "brain" / str(conv_id).strip())

    # 2. Check file target tools
    target_file = (
        args.get("TargetFile")
        or args.get("target_file")
        or args.get("FilePath")
        or args.get("file_path")
        or args.get("NotebookPath")
    )

    if target_file:
        tf_norm = str(target_file).replace("/", "\\")
        for pat in SENSITIVE_PATTERNS:
            if pat.search(tf_norm) or pat.search(str(target_file)):
                return _deny(f"Guard: writing or modifying sensitive file is forbidden: {target_file}")
        tf_path = Path(target_file)
        if (tf_path.is_absolute() or re.match(r"^[a-zA-Z]:[\\/]", str(target_file))) and not _is_path_inside(tf_path, allowed):
            _record_approval_request(name, target_file)
            return _deny(f"Guard: wanted to write {target_file}, blocked (target file is outside workspace and allowed directories)")

    if name == "run_command":
        cmd_line = args.get("CommandLine", "") or ""
        for pat in GIT_DANGEROUS:
            if pat.search(cmd_line):
                return _deny(
                    f"Guard: destructive or remote git operation denied: {cmd_line}."
                    " Do not undo merges, rewrite history or delete branches yourself; write what you need under Left: in your summary and stop."
                )
        for pat in PROHIBITED_COMMANDS:
            if pat.search(cmd_line):
                return _deny(f"Guard: prohibited tool or bypass flag denied: {cmd_line}")
        for pat in CMD_SENSITIVE_PATTERNS:
            if pat.search(cmd_line):
                return _deny(f"Guard: command accesses sensitive settings or credentials: {cmd_line}")

    res = {"decision": "ask"}
    if hint_text := _consume_hint(_get_run_dir()):
        res["reason"] = hint_text
    return res


def evaluate_post_invocation(payload: dict) -> dict:
    run_dir = _get_run_dir()
    if run_dir and (run_dir / "approval_request.json").exists():
        return {"terminationBehavior": "terminate"}
    if hint_text := _consume_hint(run_dir):
        return {"injectSteps": [{"ephemeralMessage": hint_text}]}

    items, config_errors = _scan_oversized_details(payload)
    if config_errors:
        return {"injectSteps": [{"ephemeralMessage": f"Invalid line-limit configuration: {'; '.join(config_errors)}"}]}
    if not items:
        return {}

    groups = (
        ([x for x in items if x[3]], "Line limit exceeded: file(s) exceed configured project limit:",
         "Check responsibilities first — separate mixed responsibilities by job, or handle exceptions per project rules."),
        ([x for x in items if not x[3]], "Line-count reminder (advisory, non-blocking; no project max_file_lines configured):",
         "Check responsibilities first — only separate if mixed responsibilities exist; do not split by line count."),
    )
    sections = [
        f"{hdr}\n" + "\n".join(f"- {p}: {c} lines (limit {lim})" for p, c, lim, _ in rows) + f"\n{guide}"
        for rows, hdr, guide in groups if rows
    ]
    return {"injectSteps": [{"ephemeralMessage": "\n\n".join(sections)}]}


def _get_summary_marker_file() -> Path | None:
    turn_dir = _get_turn_dir()
    return turn_dir / "summary_check.marker" if turn_dir else None


def evaluate_stop(payload: dict) -> dict:
    reasons = []
    fully_idle = payload.get("fullyIdle")
    termination_reason = payload.get("terminationReason")

    if fully_idle is False and termination_reason == "NO_TOOL_CALL":
        reasons.append(
            "Background commands are still running. Wait for them to complete before ending your turn."
        )

    if termination_reason != "USER_CANCELED":
        items, config_errors = _scan_oversized_details(payload)
        if config_errors:
            reasons.append(f"Invalid line-limit configuration: {'; '.join(config_errors)}.")
        enforced_items = [(p, c, lim) for p, c, lim, enforced in items if enforced]
        if enforced_items:
            offenders = ", ".join(f"{p}: {c} lines (limit {lim})" for p, c, lim in enforced_items)
            reasons.append(
                f"Oversized files exceed configured project limit: {offenders}. "
                "Check responsibilities first and separate mixed responsibilities, or handle exceptions per project rules before finishing."
            )

        if fully_idle is not False and read_last_assistant_message and check_human_summary:
            transcript_path = payload.get("transcriptPath")
            if transcript_path:
                reply_text = read_last_assistant_message(transcript_path)
                if reply_text:
                    marker_file = _get_summary_marker_file()
                    if marker_file and not marker_file.exists():  # ask at most once per turn; never without a run folder
                        issues = check_human_summary(reply_text)
                        if issues:
                            try:
                                marker_file.write_text("prompted", encoding="utf-8")
                            except Exception:
                                pass
                            reasons.append(
                                f"Summary for humans has issues: {', '.join(issues)}. "
                                f"Please rewrite '## Summary for humans' in plain language without jargon "
                                f"(e.g. no API, endpoint, refactor, regex, DevTools, CDP, unit test, fast set, "
                                f"worktree, commit SHA, backticks or file paths), exactly 5 fields (Asked:, Why:, Did:, Result:, Left:), within 8 lines."
                            )

    if reasons:
        return {"decision": "continue", "reason": " ".join(reasons)}
    return {"decision": ""}


def process_hook_input(raw_input: str) -> str:
    raw_stripped = raw_input.strip()
    if not raw_stripped:
        return json.dumps({})

    try:
        payload = json.loads(raw_input)
    except Exception as e:
        sys.stderr.write(f"agy-guard-hook input error: {e}\n")
        # If payload looked like a PreToolUse hook payload, default to ask so tools aren't denied
        if "toolCall" in raw_input or "tool_call" in raw_input:
            return json.dumps({"decision": "ask"})
        return json.dumps({})

    # Dispatch based on payload structure
    if "toolCall" in payload:
        res = evaluate_pre_tool_use(payload)
    elif "terminationReason" in payload or "fullyIdle" in payload or payload.get("event") == "Stop":
        res = evaluate_stop(payload)
    elif (
        "invocationNum" in payload
        or payload.get("event") == "PostInvocation"
        or "workspacePaths" in payload
    ):
        res = evaluate_post_invocation(payload)
    else:
        res = {}

    return json.dumps(res)


def main():
    raw_input = sys.stdin.read()
    print(process_hook_input(raw_input))


if __name__ == "__main__":
    main()

