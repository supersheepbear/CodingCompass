"""Choose the prompt and session for a resumed turn."""

import json
import os
import re
from pathlib import Path

from .run_folders import (
    _RESUME_NEW_SESSION_HEADER,
    _read_text_or_empty,
    _resume_new_session_prompt,
)

_HANDOFF_MARKER = "【交接续做材料】"
_SWITCH_PREFIX = "原审查号额度用满，已换号续做，请以下面材料为准接着做。"
_REVIEW_PREFIX = "这是同一审查席的续审，已新开对话，上一轮结论见下。"
_STALE_COMMIT_LINE = re.compile(r"^[ \t]*(?:Baseline|HEAD)[ \t]*[:：]", re.IGNORECASE)
_STALE_COMMIT_NOTE = "（以上第一轮说明里的提交号已过期，以本轮 Current state 为准）"
_TEMP_LINE_RE = re.compile(r"(?m)^\s*Temp dir:[ \t]*([^\n]*)$")


def _previous_turn_reply(run_dir: Path, current_turn: int) -> tuple[str, str]:
    result = run_dir / "turns" / f"{current_turn - 1:03d}" / "result.json"
    try:
        data = json.loads(result.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return "UNKNOWN", ""
    status = str(data.get("status") or "UNKNOWN").upper()
    return status, str(data.get("response") or "").strip()


def _run_group(run_dir: Path) -> str | None:
    try:
        data = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    return str(data.get("group") or "").strip().lower() if isinstance(data, dict) else None


def previous_result_path(run_dir: Path, current_turn: int | None = None) -> Path:
    """Return the previous turn's result.json path for a continuation handoff."""
    if current_turn is not None and current_turn > 1:
        return run_dir / "turns" / f"{current_turn - 1:03d}" / "result.json"
    turns = run_dir / "turns"
    try:
        numbered = sorted(
            (int(entry.name) for entry in turns.iterdir()
             if entry.is_dir() and entry.name.isdecimal()),
            reverse=True,
        )
    except OSError:
        numbered = []
    for turn in numbered:
        candidate = turns / f"{turn:03d}" / "result.json"
        if candidate.is_file():
            return candidate
    return run_dir / "result.json"


def _authorized_material_dirs(
    run_dir: Path, resume_brief: str, cwd: Path | None,
) -> list[Path]:
    candidates: list[Path] = []
    for raw in _TEMP_LINE_RE.findall(resume_brief or ""):
        value = raw.strip().strip("`")
        if not value or value.lower().startswith("none") or "<run-id>" in value:
            continue
        path = Path(os.path.expandvars(os.path.expanduser(value)))
        if not path.is_absolute() and cwd is not None:
            path = cwd / path
        candidates.append(path.resolve())
    try:
        data = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        data = {}
    if isinstance(data, dict):
        raw = data.get("temp_dir")
        if isinstance(raw, str) and raw.strip():
            path = Path(os.path.expandvars(os.path.expanduser(raw.strip())))
            if not path.is_absolute() and cwd is not None:
                path = cwd / path
            candidates.append(path.resolve())
    if cwd is not None:
        candidates.append(Path(cwd).resolve())
    return list(dict.fromkeys(candidates))


def _copy_material(source: Path, directory: Path, name: str) -> Path | None:
    if not source.is_file():
        return None
    try:
        directory.mkdir(parents=True, exist_ok=True)
        destination = directory / name
        if destination.resolve() != source.resolve():
            destination.write_bytes(source.read_bytes())
        return destination
    except (OSError, ValueError):
        return None


def _copy_previous_reply(source: Path, directory: Path, name: str) -> Path | None:
    try:
        data = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    response = data.get("response") if isinstance(data, dict) else None
    body = response if isinstance(response, str) else ""
    text = f"{body}\n\n原 result.json：{source.as_posix()}\n"
    try:
        directory.mkdir(parents=True, exist_ok=True)
        destination = directory / name
        if destination.resolve() != source.resolve():
            destination.write_text(text, encoding="utf-8")
        return destination
    except (OSError, ValueError):
        return None


def _stage_continuation_materials(
    run_dir: Path, current_turn: int, resume_brief: str, cwd: Path | None,
) -> tuple[Path, Path, Path, Path]:
    from .briefs import get_review_verdict_path

    previous_source = previous_result_path(run_dir, current_turn)
    rule_source = get_review_verdict_path()
    previous_copy = None
    rule_copy = None
    for directory in _authorized_material_dirs(run_dir, resume_brief, cwd):
        if previous_copy is None:
            previous_copy = _copy_previous_reply(
                previous_source, directory, f"resume-turn-{current_turn:03d}-previous-result.json",
            )
        if rule_copy is None:
            rule_copy = _copy_material(
                rule_source, directory, f"resume-turn-{current_turn:03d}-review-verdict.md",
            )
        if previous_copy is not None and rule_copy is not None:
            break
    return previous_source, rule_source, previous_copy or previous_source, rule_copy or rule_source


def _handoff_prompt(
    run_dir: Path, current_turn: int, resume_brief: str, switched: bool = False,
    group: str | None = None, cwd: Path | None = None,
) -> str:
    if resume_brief.startswith(_HANDOFF_MARKER):
        return resume_brief
    from .briefs import get_review_verdict_path, strip_brief_tail_notes

    prefix = _SWITCH_PREFIX if switched else _REVIEW_PREFIX
    status, previous = _previous_turn_reply(run_dir, current_turn)
    if group is None:
        file_group = _run_group(run_dir)
        group = "review" if file_group is None else file_group
    resolved_group = group.strip().lower()
    if resolved_group == "review":
        previous_source, rule_source, previous_copy, rule_copy = (
            _stage_continuation_materials(run_dir, current_turn, resume_brief, cwd)
        )
        previous_path = previous_copy.as_posix()
        rule_path = rule_copy.as_posix()
        if previous_copy != previous_source:
            resume_brief = resume_brief.replace(previous_source.as_posix(), previous_path)
        if rule_copy != rule_source:
            resume_brief = resume_brief.replace(rule_source.as_posix(), rule_path)
        sections = [
            f"{_HANDOFF_MARKER}\n{prefix}",
            f"## 上一轮回执\n上一轮终态：{status}\n文件：{previous_path}",
        ]
        if rule_path not in resume_brief:
            sections.append(f"## 审查规则\n规则文件：{rule_path}")
        sections.append(f"## 本轮续审说明\n{resume_brief.lstrip()}")
        return "\n\n".join(sections)
    original = _read_text_or_empty(run_dir / "turns" / "001" / "brief.md") or _read_text_or_empty(run_dir / "brief.md")
    original = strip_brief_tail_notes(original)
    original = "\n".join(
        line for line in original.splitlines() if not _STALE_COMMIT_LINE.match(line)
    )
    return (
        f"{_HANDOFF_MARKER}\n{prefix}\n\n"
        f"## 第一轮原始说明\n{original.rstrip() or '无'}\n"
        f"{_STALE_COMMIT_NOTE}\n\n"
        f"## 上一轮回执\n上一轮终态：{status}\n{previous or '上一轮出错且没有回复'}\n\n"
        f"## 本轮续审说明\n{resume_brief.lstrip()}"
    )


def _prepare_resume_session(
    agent: str,
    current_turn: int,
    prompt: str,
    cid: str | None,
    run_dir: Path,
    run_data: dict,
    cwd: Path,
) -> tuple[str, str | None, str | None, bool]:
    """Return the prompt, resume id, old OpenCode session dir, and fresh-session flag."""
    new_session_dir = None
    if agent == "opencode" and cid:
        session_dir = run_data.get("session_cwd") or run_data.get("project")
        if (
            isinstance(session_dir, str)
            and session_dir
            and Path(session_dir).resolve() != Path(cwd).resolve()
        ):
            new_session_dir = session_dir
    resolved_group = str(run_data.get("group") or "").strip().lower()
    if current_turn > 1 and resolved_group == "review":
        prompt = _handoff_prompt(run_dir, current_turn, prompt, group=resolved_group, cwd=cwd)
        return prompt, cid, new_session_dir, True
    if new_session_dir and not prompt.startswith(_RESUME_NEW_SESSION_HEADER):
        prompt = _resume_new_session_prompt(run_dir, current_turn, prompt)
    return prompt, cid, new_session_dir, False
