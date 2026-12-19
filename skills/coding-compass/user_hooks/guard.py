"""Claude Code 执行工具前的守卫：危险操作拒绝，其余按需提醒，不弹确认框。
合并请求不再提醒复盘文件：复盘只在出事时写成 PR 评论，见 references/gates.md。
G10 tests 下的文件用 spec_from_file_location 载入模块时，提醒改用 subprocess 或普通 import。
"""

import json
import os
import re
import shlex
import stat
import sys
import time
from pathlib import Path

_HOOK_DIR = Path(__file__).resolve().parent
_SCRIPTS_DIR = _HOOK_DIR.parent / "scripts"
sys.path.append(str(_SCRIPTS_DIR))  # compass_local in the repo
sys.path.insert(0, str(_HOOK_DIR))  # installed sibling modules win after install
import plan_watch
from write_checks import spec_load_reminder
from retro_state import (
    due_episode,
    is_suppressed,
    mark_blocked,
    mark_skip,
    read_counter,
    threshold_from_config, _count, repo_from_command,
)
from human_speak_check import (
    publish_denial,
    publish_writing_check,
    with_whole_command_note,
    writing_reminder,
    writing_short_reminder,
)
try:
    import compass_local
except ImportError:  # without the reader, frozen-path protection cannot be verified
    compass_local = None

EDIT_TOOLS = ("Write", "Edit", "MultiEdit", "NotebookEdit")
SHELL_TOOLS = ("Bash", "PowerShell")
DELETE_VERBS = r"\b(rm|rmdir|del|erase|Remove-Item|rd|mv|move|Move-Item|Rename-Item|truncate|shred)\b"
WRITE_VERBS = r"(\b(cp|copy|Copy-Item|Set-Content|Add-Content|Out-File|New-Item|attrib|chmod|icacls|robocopy|xcopy|tee|sed\s+-i)\b|>>?)"
# A command segment starts at line start or after ; & | ( — text inside heredocs/strings is not a command.
SEG = r"(?:^|[;&|(\n])\s*(?:\S*python\S*\s+)?"
MERGE = SEG + r"(gh\s+pr\s+merge\b|\S*agy-task\.py\s+ship\b[^\n;|&]*--merge\b)"
DANGER_GIT = (
    r"\bgit\s+push\b[^\n;|&]*(\s--force\b|\s-f\b|\s--force-with-lease\b|\s\+\S)"
    r"|\bgit\s+reset\s+[^\n;|&]*--hard\b"
    r"|\bgit\s+clean\s+[^\n;|&]*-[a-zA-Z]*f"
    r"|\bgit\s+branch\s+[^\n;|&]*-D\b"
)
ENV_PREFIX = r"(?:(?:[A-Za-z_][A-Za-z0-9_]*=[^\s;&|]*|env)\s+)*"
PUBLISH = (
    SEG
    + ENV_PREFIX
    + r"(gh\s+(pr|issue)\s+(create|edit|comment|review)\b|\S*agy-task\.py\s+ship\b(?![^\n;|&]*--help))"
)
BENCH = SEG + r"(uv\s+run\s+(python\s+)?)?\S*benchmarks[\\/]\S+\.py"
SLEEP_LOOP = r"\b(while|for|until)\b[^\n]*[\s\S]*?\b(sleep|Start-Sleep)\b"
REREAD_COMMAND = re.compile(
    r"(?<![\w.-])agy-task\.py[ \t]+(spawn|resume|ship|finish|roundtable|batch|integrate|repair-team)"
    r"(?=$|[\s;&|()<>])"
)
RETRO_SKIP_ENV = re.compile(r"AGY_RETRO_SKIP_WHY=(?:'([^']*)'|\"([^\"]*)\"|([^\s;&|]+))")
RETRO_RUNS_DIR = re.compile(r"--runs-dir(?:=|\s+)(['\"]?)([^\s;&|'\"]+)\1")
RUNS = Path.home() / ".agent-runs"
ASK_IN_CHAT = (
    "If only the user can decide, leave the question in chat and carry on with work it does not block; "
    "do not wait for an answer."
)
DANGER_GIT_REASON = (
    "Denied (G4): force push / reset --hard / clean -f / branch -D cannot run unattended. "
    "To undo a merge, use `git revert -m 1 --no-edit <merge>` or merge the fixed branch on top; "
    "to drop local edits, `git stash`; to delete a merged branch, `git branch -d`; "
    "to replace a remote branch, push a new branch name. " + ASK_IN_CHAT
)


def _home(home: Path | None) -> Path:
    return Path(home) if home is not None else Path.home()


def _load_config(home: Path | None) -> tuple[dict | None, str | None]:
    """Return (config, error). ``config`` is {} for a not-yet-configured machine."""
    if compass_local is None:
        return None, "shared local configuration reader is missing"
    try:
        return compass_local.load_local_config(home), None
    except compass_local.LocalConfigError as exc:
        return None, str(exc)


def _field_text(value: object, key: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(key)
    return value


def _string_list(value: object, key: str, *, strip: bool = True) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(item, str) and item.strip() for item in value):
        raise ValueError(key)
    return [item.strip() for item in value] if strip else value


def _path_prefix(text: str) -> str:
    """Return a root-anchored regex for a full path prefix, not a substring."""
    text = text.replace("\\", "/")
    match = re.match(r"^([A-Za-z]):/(.*)$", text)
    if match:
        drive, rest = match.group(1), match.group(2)
        tail = r"[\\/]+".join(re.escape(part) for part in rest.split("/") if part)
        return rf"[{drive}{drive.lower()}]:[\\/]+{tail}(?![\w.-])"
    parts = [part for part in text.split("/") if part]
    tail = r"[\\/]+".join(re.escape(part) for part in parts)
    return rf"(?<![\w.:\\/-])/{tail}(?![\w.-])"


def _join_prefixes(patterns: list[str]) -> str:
    return "|".join(f"(?:{pattern})" for pattern in patterns)


def _path_values(entry: object, key: str, home: Path) -> list[str]:
    """Validate and expand a configured path list against the passed home only."""
    values = _string_list(entry, key)
    expanded = []
    for value in values:
        if re.match(r"^[A-Za-z]:[\\/]", value):
            expanded.append(value.replace("\\", "/"))
            continue
        if compass_local is None:
            raise ValueError(key)
        expanded.append(str(compass_local.local_path(value, home)).replace("\\", "/"))
    return expanded


def _frozen_rule(cfg: dict, home: Path) -> tuple[str | None, str, str | None]:
    """Return (regex, label, field_error) for the configured frozen paths."""
    if not cfg:
        return None, "", None  # only a new, unconfigured machine reaches this branch
    hooks = cfg.get("hooks")
    if not isinstance(hooks, dict) or "frozen_paths" not in hooks:
        return None, "", "hooks.frozen_paths"
    try:
        values = _path_values(hooks["frozen_paths"], "hooks.frozen_paths", home)
    except (ValueError, TypeError):
        return None, "", "hooks.frozen_paths"
    if not values:
        return None, "", None
    label = ", ".join(values)
    return _join_prefixes([_path_prefix(value) for value in values]), label, None


def _g7_rule(cfg: dict, home: Path) -> str | None:
    """Return the configured supervisor code-root regex, or None when unset."""
    hooks = cfg.get("hooks")
    if not isinstance(hooks, dict):
        return None
    try:
        values = _path_values(hooks.get("supervisor_code_roots", []), "hooks.supervisor_code_roots", home)
    except (ValueError, TypeError):
        return None
    if not values:
        return None
    return _join_prefixes([_path_prefix(value) for value in values])


def _join_lines(cmd: str) -> str:
    # Keep one separator if a continued line has whitespace around the break.
    cmd = re.sub(r"[ \t]+\\\n[ \t]*|\\\n[ \t]+", " ", cmd)
    return cmd.replace("\\\n", "")


def _normalize_command(cmd: str) -> str:
    return _join_lines(cmd).replace("'", "").replace('"', "")


def _matches_wait_command(cmd: str, cfg: dict) -> bool:
    cmd = _normalize_command(cmd)
    if "agy-task.py wait" in cmd:
        return True
    try:
        configured = _string_list(
            cfg.get("hooks", {}).get("wait_commands", []), "hooks.wait_commands", strip=False,
        )
    except ValueError:
        return False
    return any(command in cmd for command in configured)


def _state_dir(cfg: dict, home: Path) -> Path:
    """Return the configured hook state directory, defaulting to the old HOME path."""
    default = _home(home) / ".claude" / "hooks" / "state"
    if not cfg:
        return default
    hooks = cfg.get("hooks")
    if not isinstance(hooks, dict) or "state_dir" not in hooks:
        return default
    try:
        value = _field_text(hooks["state_dir"], "hooks.state_dir")
        return compass_local.local_path(value, _home(home))
    except (ValueError, TypeError):
        return default


def strip_bodies(cmd: str) -> str:
    """移除命令中的多行文本，防止把正文当成要执行的命令。"""
    cmd = re.sub(
        r"<<-?[ \t]*(['\"]?)([\w-]+)\1([^\n]*)\n[\s\S]*?^[ \t]*\2[ \t]*(?=\r?$)",
        r"<<HEREDOC\3", cmd, flags=re.MULTILINE,
    )
    return re.sub(r"@(['\"])\n[\s\S]*?\n\1@", "@HERESTRING@", cmd)


def running_workers() -> list[str]:
    """列出最近六小时内更新、仍标为运行中的会话。"""
    alive = []
    cutoff = time.time() - 6 * 3600
    for f in RUNS.glob("*/run.json"):
        try:
            if f.stat().st_mtime < cutoff:
                continue
            record = json.loads(f.read_text(encoding="utf-8"))
            if isinstance(record, dict) and record.get("latest_status") == "RUNNING":
                alive.append(f.parent.name)
        except (OSError, ValueError, RecursionError):
            continue
    return alive


def is_publish(event: dict) -> bool:
    """判断这次操作是否向 GitHub 发布内容或交付改动。"""
    if event.get("tool_name", "") not in ("Bash", "PowerShell"):
        return False
    data = event.get("tool_input") if isinstance(event.get("tool_input"), dict) else {}
    return bool(re.search(PUBLISH, strip_bodies(str(data.get("command") or ""))))



def _wait_reminder(cmd: str, cfg: dict, state: Path, event: dict, home: Path | None = None) -> str | None:
    try:
        reminder = plan_watch.wait_text_for(_normalize_command(cmd), event, home, _matches_wait_command(cmd, cfg))
        if not reminder:
            return None
        session_id = event.get("session_id")
        marker = state / f"{session_id}.wait-reminder" if session_id else None
        if marker is not None:
            try:
                stamp = marker.stat()
                if not stat.S_ISREG(stamp.st_mode):
                    marker = None
                elif time.time() - stamp.st_mtime < 15 * 60:
                    return None
            except FileNotFoundError:
                pass
            except (OSError, ValueError):
                marker = None

        if marker is not None:
            try:
                state.mkdir(parents=True, exist_ok=True)
                marker.touch()
            except (OSError, ValueError):
                pass  # State is optional, so still return the prepared reminder.
        return reminder
    except Exception:
        # A failure in this reminder must not interrupt the command.
        return None


WRITING_FULL_SECONDS = 24 * 60 * 60


def _writing_note(state: Path, event: dict, home: Path) -> str:
    """Return the full writing rules once per session per day, then one line and the path."""
    session_id = str(event.get("session_id") or "")
    if not session_id:
        return writing_reminder(home)
    marker = state / f"{session_id}.writing-full"
    try:
        stamp = os.lstat(marker)
    except FileNotFoundError:
        stamp = None
    except (OSError, ValueError):
        return writing_reminder(home)
    if stamp is not None and stat.S_ISREG(stamp.st_mode):
        if time.time() - stamp.st_mtime < WRITING_FULL_SECONDS:
            return writing_short_reminder(home) or writing_reminder(home)
        try:
            os.utime(marker, None, follow_symlinks=False)
        except (OSError, ValueError):
            pass
        return writing_reminder(home)
    if stamp is not None:
        return writing_reminder(home)
    try:
        state.mkdir(parents=True, exist_ok=True)
        flags = (os.O_WRONLY | os.O_CREAT | os.O_EXCL
                 | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0))
        fd = os.open(marker, flags, 0o666)
        os.close(fd)
    except (OSError, ValueError):
        pass
    return writing_reminder(home)

def _config_deny(out, error: str, reason: str) -> dict:
    return out(
        "deny",
        f"Denied (G3): local configuration is unusable ({error}; check hooks.frozen_paths). "
        f"Read-only tools still work; fix the configuration before writing. {reason}".strip(),
    )


def _retro_runs_dir(cmd: str, home: Path) -> Path:
    """Resolve the runs folder the command itself will use for retro state."""
    match = RETRO_RUNS_DIR.search(cmd)
    if match:
        return Path(match.group(2)).expanduser().resolve()
    env_dir = os.environ.get("AGY_TASK_RUNS_DIR") or os.environ.get("CODING_COMPASS_SUITE_RUNS_DIR")
    if env_dir and env_dir.strip():
        return Path(env_dir).expanduser().resolve()
    return Path(home) / ".agent-runs"


def _retro_skip_reason(cmd: str) -> str | None:
    match = RETRO_SKIP_ENV.search(cmd)
    if not match:
        return None
    value = next((group for group in match.groups() if group is not None), "")
    return value.strip() or None


def _retro_block_message(kind: str, data: dict, threshold: int, repo: str | None) -> str:
    count = _count(data, repo)
    if kind == "count":
        why = f"已合并 {count} 张，达到阈值 {threshold}"
    else:
        why = f"距上次复盘已超过 24 小时，期间合并了 {count} 张"
    return (
        f"Denied (R1): 定期复盘到点了（{why}）。先按 "
        "skills/coding-compass/references/manual/process-qe.md 的「定期复盘」做一次，"
        "贴好评论后跑 `agy-task.py retro-done --note <评论链接>` 清零；这次先跳过就在同一条命令前加 "
        '`AGY_RETRO_SKIP_WHY="理由"` 重跑，理由会记进复盘状态。'
        "只读命令（status、receipt、wait、roles）和 investigation 派发不受影响。"
    )


def _retro_decision(segment: str) -> bool:
    tokens = shlex.split(segment)
    while tokens and re.match(r"[A-Za-z_][A-Za-z0-9_]*=", tokens[0]):
        tokens = tokens[1:]
    index = 1 if tokens and tokens[0].replace("\\", "/").rsplit("/", 1)[-1].startswith("python") else 0
    while index < len(tokens) and tokens[index].startswith("-"):
        index += 1
    rest = tokens[index:]
    if len(rest) < 2 or rest[0].replace("\\", "/").rsplit("/", 1)[-1] != "agy-task.py":
        return False
    if rest[1] not in ("spawn", "ship", "finish"):
        return False
    sub, args = rest[1], rest[2:]
    if "-h" in args or "--help" in args or "--dry-run" in args:
        return False
    if sub == "finish" and "--ship" not in args:
        return False
    return "--group=investigation" not in args and not any(
        args[i:i + 2] == ["--group", "investigation"] for i in range(len(args)))


def _retro_guard(cmd: str, cfg: dict, home: Path, cwd: str | None) -> str | None:
    """Return a deny message when this spawn/ship hits one unhandled retro cycle."""
    try:
        decisions = [_retro_decision(segment) for segment in re.split(r"\|\||&&|;|\|", _join_lines(cmd))]
        if not any(decisions):
            return None
        threshold = threshold_from_config(cfg)
        if threshold <= 0:
            return None
        runs_dir = _retro_runs_dir(cmd, home)
        repo = repo_from_command(cmd, cwd)
        data = read_counter(runs_dir)
        episode = due_episode(data, threshold, repo=repo)
        if episode is None:
            return None
        kind, signature = episode
        if skip := _retro_skip_reason(cmd):
            try:
                mark_skip(runs_dir, skip, signature)
            except OSError:
                pass
            return None
        if is_suppressed(data, signature):
            return None
        try:
            mark_blocked(runs_dir, signature)
        except OSError:
            pass
        return _retro_block_message(kind, data, threshold, repo)
    except Exception:
        return None


def _reread_before_tool(cmd: str, state: Path, event: dict, home: Path) -> str | None:
    """Start the A7 timer and add the daily roadmap reminder before decision commands."""
    notes = []
    sid = str(event.get("session_id") or "")
    decision = event.get("tool_name") == "Bash" and bool(REREAD_COMMAND.search(_normalize_command(cmd)))
    target = plan_watch.recovery_target(cmd, event, decision, sid)
    try:
        if sid:
            from after import reread_reminder

            note = reread_reminder(sid, state, event=event, home=home,
                                   check_due=decision, recovery_cwd=target)
            if note:
                notes.append(note)
    except Exception:
        pass
    try:
        if decision and sid:
            from roadmap_state import daily_note

            note = daily_note(state, target, caller_cwd=event.get("cwd") or ".")
            if note:
                notes.append(note)
    except Exception:
        pass
    return "\n".join(notes) or None


def _command_pointer(cmd: str, state: Path, event: dict, home: Path) -> str | None:
    """Name this decision command's reference; each file has its own 60-minute throttle."""
    try:
        sid = str(event.get("session_id") or "")
        if not sid:
            return None
        from after import command_pointer

        return command_pointer(sid, state, event=event, home=home, command=cmd)
    except Exception:
        return None


def decide(event: dict, state: Path | None = None, home: Path | None = None) -> dict | None:
    """检查执行前事件，返回提醒或拒绝结果；无需处理时返回 None。"""
    tool = event.get("tool_name", "")
    data = event.get("tool_input")
    if not isinstance(data, dict):
        data = {}
    cfg, config_error = _load_config(home)
    base_home = _home(home)
    state = state or _state_dir(cfg or {}, base_home)
    cmd = strip_bodies(str(data.get("command") or "")) if tool in SHELL_TOOLS else ""
    reread_note = _reread_before_tool(cmd, state, event, base_home)
    pointer_note = _command_pointer(cmd, state, event, base_home)

    def out(decision: str | None, reason: str = "", context: str = "") -> dict:
        spec: dict = {"hookEventName": "PreToolUse"}
        if decision:
            spec.update(
                permissionDecision=decision,
                permissionDecisionReason=with_whole_command_note(reason),
            )
        if reread_note or pointer_note or context:
            spec["additionalContext"] = "\n".join(filter(None, (reread_note, pointer_note, context)))
        return {"hookSpecificOutput": spec}

    writable = tool in EDIT_TOOLS or tool in SHELL_TOOLS

    # A present but broken local document blocks writes once; read-only tools continue.
    if config_error is not None:
        if writable:
            return _config_deny(out, config_error, ASK_IN_CHAT)
        return None

    frozen, frozen_label, frozen_error = _frozen_rule(cfg, base_home)
    if frozen_error is not None:
        if writable:
            return _config_deny(out, frozen_error, ASK_IN_CHAT)
        return None

    retro_note = _retro_guard(cmd, cfg or {}, base_home, event.get("cwd"))
    if retro_note is not None:
        return out("deny", retro_note)

    # G8 SendMessage
    if tool in ("SendMessage", "mcp__ccd_session_mgmt__send_message"):
        return out(
            None,
            context="Reminder (G8): only message a session that is idle or when the user asked; "
            "a busy session gets it queued after its turn and it cannot be withdrawn. "
            "Otherwise hand the text to the user to type.",
        )

    supervisor_code = _g7_rule(cfg, base_home)

    if tool in EDIT_TOOLS:
        path = str(data.get("file_path") or data.get("notebook_path") or "")
        # G3 frozen data
        if frozen is not None and re.search(frozen, path):
            return out(
                "deny",
                f"Denied (G3): frozen data is read-only: {path}. Write to a new folder outside it.",
            )
        # G7 supervisor does not edit code, G10 tests load modules by file path
        notes = []
        if supervisor_code is not None and re.search(supervisor_code, path):
            notes.append("Reminder (G7): under compass the supervisor dispatches src/ and tests/ changes "
                         "to workers instead of editing them itself.")
        note = spec_load_reminder(path, data)
        if note:
            notes.append(note)
        return out(None, context="\n".join(notes)) if notes else None

    if tool not in SHELL_TOOLS:
        return None
    # G3 frozen data
    if frozen is not None and re.search(frozen, cmd):
        if re.search(DELETE_VERBS, cmd):
            return out(
                "deny",
                f"Denied (G3): frozen data ({frozen_label}) must not be deleted or moved. "
                "Leave it in place. " + ASK_IN_CHAT,
            )
        if re.search(
            WRITE_VERBS, re.sub(r"\d*>>?\s*(/dev/null|\$null|NUL)\b|\d*>&\d", "", cmd)
        ):
            return out(
                "deny",
                f"Denied (G3): this command may write into frozen data ({frozen_label}), "
                "which is read-only. Write outputs to a new folder outside those paths. " + ASK_IN_CHAT,
            )
    # A7 also applies to ship --merge. Other merge handling stays with the user in chat.
    merge = re.search(MERGE, cmd)
    # G4 dangerous git
    if not merge and re.search(DANGER_GIT, cmd):
        return out("deny", DANGER_GIT_REASON)
    if merge:
        note = _wait_reminder(cmd, cfg, state, event, base_home)
        return out(None, context=note) if reread_note or pointer_note or note else None
    notes = []
    # G5 human-facing writing style: check every publish, not just the first.
    if is_publish(event):
        try:
            result = publish_writing_check(cmd, event.get("cwd"))
        except Exception as exc:
            result = ([], [f"Reminder (G5): 发布内容检查失败（{exc}），这次放行。"])
        problems, warnings = result or ([], [])
        if problems:
            return out("deny", publish_denial(problems, base_home))
        notes.extend(warnings)
        notes.append(_writing_note(state, event, base_home))
    # G6 benchmark on a busy machine
    if re.search(BENCH, cmd):
        alive = running_workers()
        if alive:
            notes.append(
                f"Reminder (G6): compass workers are running ({', '.join(alive[:5])}); "
                "final timings must run on an idle host, so this result is not reliable."
            )
    # G9 polling
    if re.search(SLEEP_LOOP, cmd):
        notes.append(
            "Reminder (G9): keep at most one background wait and do not sleep-poll; "
            "you are notified when a background command finishes."
        )
    # G11 找出等待期间还能并行派发的任务；计划维护提醒共用同一个节流标记
    if tool == "Bash":
        reminder = _wait_reminder(cmd, cfg, state, event, base_home)
        if reminder:
            notes.append(reminder)
    return out(None, context="\n".join(notes)) if notes or reread_note or pointer_note else None


def handle(event: dict, state: Path | None = None, stream=None, home: Path | None = None) -> dict | None:
    """输出提醒后再记录会话；输出失败时，下次发布仍会提醒。
    state 默认按本机 hooks.state_dir，stream 默认使用标准输出；返回提醒对象或 None。
    """
    cfg, _error = _load_config(home)
    state = state or _state_dir(cfg or {}, _home(home))
    result = decide(event, state=state, home=home)
    if not result:
        return None
    print(json.dumps(result), file=stream or sys.stdout, flush=True)
    return result


def main() -> None:
    """Read the event from stdin and print the decision."""
    try:
        event = json.load(sys.stdin)
    except (json.JSONDecodeError, ValueError):
        return
    if not isinstance(event, dict):
        return
    handle(event)


if __name__ == "__main__":
    main()
