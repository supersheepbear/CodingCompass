"""Prepare spawn/resume briefs: repair doc checks and plan-file copies."""

import re
from argparse import Namespace
from pathlib import Path
import shutil
import sys

import platform_ops

from .brief_rules import extract_brief_sections
from .compass_config import _config_root

_PATH_RE = re.compile(r"(?:~[\\/]|[A-Za-z]:[\\/]|/)[^\s`'\"<>]*")
_TOKEN_STRIP = "()[]{}<>`\"'，。；：、,.;:!?"
_DOC_CHECK_NAMES = ("test_lint_skills.py", "test_docs_rules.py")
_PLAN_COPY_HEADING = "## 计划文件副本"
_PLAN_READONLY_NOTE = "读不到原路径时读副本，不要在 plans/ 下写东西。"
_QUICK_CHECKS_NOTE = (
    "## 快速检查（Compass 仓库）\n\n"
    "送审前在仓库根目录运行这三项快速检查，把输出贴进回执：\n"
    "- `python3 skills/coding-compass/tests/test_lint_skills.py`\n"
    "- `python3 skills/coding-compass/tests/test_docs_rules.py`\n"
    "- `python3 skills/coding-compass/tests/test_size_limits.py`"
)


def get_quick_checks_note() -> str:
    """Return the three quick checks appended to Compass repository briefs."""
    return _QUICK_CHECKS_NOTE


def is_compass_repo(cwd: Path | None) -> bool:
    """True when cwd sits inside a repository rooted at Compass itself."""
    if cwd is None:
        return False
    return (_config_root(Path(cwd)) / "skills" / "coding-compass").is_dir()


def append_quick_checks_note(text: str, cwd: Path | None) -> str:
    """Append the Compass quick checks once; skip other repositories."""
    if not is_compass_repo(cwd):
        return text
    note = get_quick_checks_note()
    if note in text:
        return text
    if not text or not text.strip():
        return note + "\n"
    return text.rstrip() + "\n\n" + note + "\n"


def append_spawn_tail(
    text: str,
    args: Namespace,
    *,
    agent: str,
    model: str | None,
    group: str | None,
    task_role: str | None,
    reply_contract: bool,
    cwd: Path,
) -> str:
    """Append the spawn brief tail using the dispatch flags on args."""
    from .briefs import append_brief_tail

    return append_brief_tail(
        text,
        agent=agent,
        model=model,
        group=group,
        task_role=task_role,
        reply_contract=reply_contract,
        deepseek_note=not getattr(args, "no_deepseek_note", False),
        human_speak_note=not getattr(args, "no_human_speak_note", False),
        cwd=cwd,
    )


def _fallback_target_prompt(
    text: str,
    *,
    agent: str,
    model: str,
    group: str | None,
    task_role: str | None,
    options: dict | None,
    cwd: Path | None = None,
) -> str:
    """Keep a complete worker brief and adapt the tail of other standard briefs."""
    from .briefs import (
        append_brief_tail,
        has_worker_brief_header,
        strip_brief_tail_notes,
    )

    if options is None:
        return text
    if not has_worker_brief_header(text):
        text = strip_brief_tail_notes(text)
    return append_brief_tail(
        text,
        agent=agent,
        model=model,
        group=group,
        task_role=task_role,
        reply_contract=options["reply_contract"],
        review_verdict=options["review_verdict"],
        deepseek_note=options["deepseek_note"],
        human_speak_note=options["human_speak_note"],
        cwd=cwd,
    )


def _repo_doc_check_paths(cwd: Path) -> list[str]:
    """Return the doc checks that actually exist in the target repository."""
    root = _config_root(Path(cwd))
    for prefix in ("skills/coding-compass/", ""):
        paths = [f"{prefix}tests/{name}" for name in _DOC_CHECK_NAMES]
        if all((root / path).is_file() for path in paths):
            return paths
    return []


def _validation_section(brief: str) -> str | None:
    return next(
        (text for name, text in extract_brief_sections(brief) if name == "Validation"),
        None,
    )


def append_repair_doc_checks(brief: str, cwd: Path) -> str:
    """Append repository doc checks to the Validation section once."""
    if is_compass_repo(cwd) and get_quick_checks_note() in brief:
        return brief
    paths = _repo_doc_check_paths(cwd)
    if not paths:
        return brief
    normalized = brief.replace("\r\n", "\n").replace("\r", "\n")
    section = _validation_section(normalized)
    python = platform_ops.python_command()
    if section is None:
        block = "## Validation\n" + "\n".join(
            f"- 修复轮文档检查：`{python} {path}`" for path in paths
        )
        return normalized.rstrip() + "\n\n" + block + "\n"
    lines = [
        f"- 修复轮文档检查：`{python} {path}`"
        for path in paths
        if f"`{python} {path}`" not in section
    ]
    if not lines:
        return brief
    brief = normalized
    start = brief.find(section)
    end = start + len(section)
    tail = brief[end:].lstrip("\n")
    rewritten = f"{brief[:end].rstrip()}\n\n" + "\n".join(lines) + "\n"
    return rewritten + (f"\n{tail}" if tail else "")


def _plan_roots(runs_dir: Path | None) -> list[Path]:
    roots = []
    if runs_dir is not None:
        roots.append((Path(runs_dir).expanduser() / "_plans").resolve())
    roots.append(Path("~/.agent-runs/_plans").expanduser().resolve())
    return list(dict.fromkeys(roots))


def copy_plan_files(brief: str, temp_dir: str | None, runs_dir: Path | None) -> str:
    """Copy plan-directory files into Temp dir and list the copies."""
    if not temp_dir:
        return brief
    destination_root = Path(temp_dir)
    if not destination_root.is_dir():
        return brief
    roots = _plan_roots(runs_dir)
    mappings: list[tuple[str, Path]] = []
    seen: set[tuple[str, str]] = set()
    for match in _PATH_RE.finditer(brief):
        raw = match.group(0)
        token = raw.rstrip(_TOKEN_STRIP)
        if not token:
            continue
        candidate = Path(token).expanduser()
        if not candidate.is_absolute():
            continue
        try:
            resolved = candidate.resolve()
        except (OSError, RuntimeError):
            continue
        if not any(resolved.is_relative_to(root) for root in roots):
            continue
        if not resolved.is_file():
            continue
        relative = None
        for root in roots:
            try:
                relative = resolved.relative_to(root)
            except ValueError:
                continue
            break
        if relative is None:
            continue
        destination = destination_root / "plans" / relative
        if destination.resolve() == resolved:
            continue
        try:
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(resolved, destination)
        except OSError as exc:
            sys.stderr.write(f"Warning: Cannot copy plan file {resolved}: {exc}\n")
            continue
        key = (token, destination.as_posix())
        if key not in seen:
            seen.add(key)
            mappings.append((token, destination))
    if not mappings:
        return brief
    lines = [f"- {token} → {destination.as_posix()}" for token, destination in mappings]
    block = f"{_PLAN_COPY_HEADING}\n" + "\n".join(lines) + f"\n{_PLAN_READONLY_NOTE}"
    return brief.rstrip() + "\n\n" + block + "\n"


def prepare_dispatch_brief(
    brief: str,
    *,
    cwd: Path,
    runs_dir: Path | None,
    temp_dir: str | None,
    repair_round: bool,
) -> str:
    """Apply repair doc checks and plan-file copies to a dispatched brief."""
    if repair_round:
        brief = append_repair_doc_checks(brief, cwd)
    return copy_plan_files(brief, temp_dir, runs_dir)
