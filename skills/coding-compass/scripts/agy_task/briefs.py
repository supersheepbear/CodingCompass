import re
import subprocess
import sys
from pathlib import Path

from .brief_rules import extract_brief_sections, validate_brief_rules
from .compass_config import _config_root, load_compass_config_value, normalize_rel_path
from .dispatch_brief import append_quick_checks_note, get_quick_checks_note
from .ship_git import get_git_current_branch

DEFAULT_WORKER_HEADER = (
    Path(__file__).resolve().parents[2] / "references" / "worker-brief-header.md"
)
NO_BRIEF_HEADER = "none"
WORKER_BRIEF_HEADER_START = "Fresh implementation session."
WORKER_BRIEF_HEADER_END = "<!-- end-worker-brief-header -->"
SANDBOXED_BACKENDS = frozenset({"codex", "opencode", "claude"})


def has_worker_brief_header(text: str) -> bool:
    """Recognize the fixed worker header, including one after a dispatch preamble."""
    return text.startswith(WORKER_BRIEF_HEADER_START) or f"\n{WORKER_BRIEF_HEADER_START}" in text


def render_brief_header(template_text: str, variables: dict[str, str]) -> str:
    """Render a brief header template.

    Replaces {name} with variables[name].
    Treats {{ and }} as literal braces '{' and '}'.
    Raises ValueError listing all missing variable names if any are not found.
    """
    pattern = re.compile(r"(\{\{|\}\}|\{([^{}]+)\})")
    missing: list[str] = []

    for m in pattern.finditer(template_text):
        full = m.group(1)
        if full not in ("{{", "}}"):
            var_name = m.group(2).strip()
            if var_name not in variables and var_name not in missing:
                missing.append(var_name)

    if missing:
        msg = ", ".join(missing)
        raise ValueError(f"Missing brief header variable(s): {msg}")

    def repl(m: re.Match) -> str:
        full = m.group(1)
        if full == "{{":
            return "{"
        if full == "}}":
            return "}"
        var_name = m.group(2).strip()
        return str(variables.get(var_name, ""))

    return pattern.sub(repl, template_text)


def parse_var_args(var_list: list[str] | None) -> dict[str, str]:
    """Parse a list of 'name=value' strings into a dictionary."""
    vars_dict = {}
    for item in var_list or []:
        if "=" not in item:
            sys.stderr.write(
                f"Error: Invalid variable format '{item}': expected name=value\n"
            )
            sys.exit(1)
        k, _, v = item.partition("=")
        k = k.strip()
        if not k:
            sys.stderr.write(f"Error: Empty variable name in '{item}'\n")
            sys.exit(1)
        vars_dict[k] = v
    return vars_dict


def _strip_frontmatter(text: str) -> str:
    """Strip leading YAML frontmatter from included skill markdown files."""
    m = re.match(r"\A---[ \t]*\r?\n.*?\r?\n---[ \t]*(?:\r?\n|\Z)", text, re.DOTALL)
    return text[m.end() :].strip() if m else text


def expand_includes(template_text: str, base_dir: Path) -> str:
    """Expand <!-- include path/to/file.md --> directives relative to base_dir."""

    def _repl(m: re.Match) -> str:
        inc_name = m.group(1).strip()
        inc_path = (base_dir / inc_name).resolve()
        if inc_path.is_file():
            content = inc_path.read_text(encoding="utf-8").strip()
            return _strip_frontmatter(content)
        return m.group(0)

    return re.sub(r"<!--\s*include\s+([^\s>]+)\s*-->", _repl, template_text)


def get_reply_contract() -> str:
    """Return the reply contract markdown text."""
    ref_path = (
        Path(__file__).resolve().parent.parent.parent
        / "references"
        / "reply-contract.md"
    )
    if ref_path.is_file():
        return ref_path.read_text(encoding="utf-8").strip()
    return (
        "Reply contract:\n"
        "1. First reply line MUST be a scope lock:\n"
        "   `Executing: … | In scope: … | Out of scope: … | Validation: … | Authority: …`\n"
        "2. Start with `## Summary for humans` (five lines `Asked:`, `Why:`, `Did:`, `Result:`, `Left:` in Chinese, "
        "≤ 8 lines); the supervisor reads only these by default. In review replies put it before `VERDICT:`; "
        "`VERDICT:` stays last.\n"
        "3. Then `## Receipt` (first line `- Conclusion: completed | partial | blocked`), with the usual fields "
        "(Criteria, Changed files, Commit, External effects, Worktree state, Validation run, Not verified, "
        "Risks/left, Decision needed, Exit paths, Docs synced).\n"
        "4. Review receipts put their fixed 10-line block at the top of the receipt and add `## Review coverage`; "
        "the `VERDICT` line stays last."
    )


def append_reply_contract(text: str) -> str:
    """Append the reply contract to a brief if not already present."""
    contract = get_reply_contract()
    if not text or not text.strip():
        return contract + "\n"
    return text.rstrip() + "\n\n" + contract + "\n"


def _model_traits(
    agent: str | None, model: str | None, source: dict | None = None
) -> dict | None:
    """Return the traits for a target from a config or snapshot, or None."""
    from .agent_config import load_agent_config
    from .model_policy import model_traits

    target = f"{(agent or '').strip()}/{(model or '').strip()}"
    try:
        return model_traits(source if source is not None else load_agent_config(), target)
    except (FileNotFoundError, OSError, ValueError):
        return None


def _executor_note_roles(
    agent: str | None, model: str | None, source: dict | None = None
) -> list[str] | None:
    traits = _model_traits(agent, model, source)
    roles = traits.get("executor_note_roles") if traits is not None else None
    return list(roles) if isinstance(roles, list) else None


def _legacy_deepseek_target(agent: str | None, model: str | None) -> bool:
    return (agent or "").strip().lower() in ("opencode", "commandcode") and "deepseek" in (
        model or ""
    ).lower()


def is_deepseek_worker(
    agent: str | None,
    model: str | None,
    *,
    task_role: str | None = None,
    source: dict | None = None,
) -> bool:
    """True when the target's configured note roles include this dispatch purpose.

    Without a purpose this is only the legacy model-attribute query; when the
    target is not configured the old brand predicate keeps its compatibility.
    """
    roles = _executor_note_roles(agent, model, source)
    if roles is None:
        return _legacy_deepseek_target(agent, model)
    if task_role is not None:
        return task_role in roles
    return bool(roles)


def is_pr_writer(
    agent: str | None, model: str | None, *, task_role: str | None = None
) -> bool:
    """True when this dispatch purpose is pr_writer, or the target is roles.pr_writer."""
    if task_role is not None:
        return task_role == "pr_writer"
    from .agent_config import load_agent_config

    target = f"{(agent or '').strip()}/{(model or '').strip()}"
    writer = (load_agent_config().get("roles") or {}).get("pr_writer")
    return bool(writer) and target == str(writer).strip()


def get_human_speak_note() -> str:
    """Return the human-speak skill body without its frontmatter."""
    ref_path = (
        Path(__file__).resolve().parent.parent.parent
        / ".."
        / "human-speak"
        / "SKILL.md"
    )
    if not ref_path.is_file():
        raise FileNotFoundError(f"Missing human-speak skill: {ref_path}")
    return _strip_frontmatter(ref_path.read_text(encoding="utf-8"))


def _delivery_manual_text() -> str:
    """Return the delivery manual text that holds the PR body template."""
    ref_path = (
        Path(__file__).resolve().parent.parent.parent
        / "references"
        / "manual"
        / "delivery.md"
    )
    if not ref_path.is_file():
        raise FileNotFoundError(f"Missing delivery manual: {ref_path}")
    return ref_path.read_text(encoding="utf-8")


def get_pr_body_template() -> str:
    """Return the fixed PR body template block from the delivery manual."""
    text = _delivery_manual_text()
    match = re.search(r"```markdown\n(.*?)\n```", text, re.DOTALL)
    if not match:
        raise ValueError("PR body template block missing from delivery.md")
    return match.group(1).strip()


def get_pr_body_note() -> str:
    """Return the pr_writer note built from the delivery manual's template."""
    text = _delivery_manual_text()
    template = get_pr_body_template()
    ticket_rule = re.search(r"^- 每个 ticket 写 .*$", text, re.MULTILINE)
    if not ticket_rule:
        raise ValueError("Ticket-link rule missing from delivery.md")
    return (
        "## 写 PR 正文的固定模板\n\n"
        "派写 PR 正文时按下面这份固定五节模板。发布前检查会拦：缺任一节；"
        "`大白话`、`证据`、`合并风险` 三节为空；`合并风险` 没写单向/双向门和影响范围。\n\n"
        f"```markdown\n{template}\n```\n\n"
        f"{ticket_rule.group(0)}\n"
        "- 在 `## 给 AI 的细节` 之前，任何位置都不许出现反引号、文件路径、命令、"
        "提交号、函数名和配置键；这些都只放进 `## 给 AI 的细节`。"
        "发布检查对命令只抓行首，这里按更严的标准要求任何位置都不要出现。\n"
        "- 给人看的部分可以用 mermaid 代码块画从上往下的流程图；"
        "Python、shell 这类其他代码块只能放在 `## 给 AI 的细节`。\n"
    )


def append_human_speak_note(
    text: str,
    agent: str | None,
    model: str | None,
    *,
    skip: bool = False,
    task_role: str | None = None,
) -> str:
    """Append the human-speak body and PR body note to a pr_writer's brief, once."""
    if skip or not is_pr_writer(agent, model, task_role=task_role):
        return text
    for note in (get_pr_body_note(), get_human_speak_note()):
        if note in text:
            continue
        if not text or not text.strip():
            text = note + "\n"
        else:
            text = text.rstrip() + "\n\n" + note + "\n"
    return text


def append_progress_note(text: str, temp_dir: str | None) -> str:
    """Append the timed progress instruction once; skip runs without a temp dir."""
    if not temp_dir:
        return text
    base = temp_dir.rstrip("/\\")
    note = (
        f"每 10 分钟往 `{base}/progress.md` 追加一行："
        "时间、在做什么、已确认几条发现、下一步。"
    )
    if note in text:
        return text
    if not text or not text.strip():
        return note + "\n"
    return text.rstrip() + "\n\n" + note + "\n"


def get_deepseek_intern_note() -> str:
    """Return the DeepSeek intern note from its single reference file."""
    ref_path = (
        Path(__file__).resolve().parent.parent.parent
        / "references"
        / "deepseek-intern.md"
    )
    if not ref_path.is_file():
        raise FileNotFoundError(f"Missing DeepSeek intern note reference: {ref_path}")
    return ref_path.read_text(encoding="utf-8").strip()


def is_sandboxed_backend(agent: str | None) -> bool:
    """True for backends whose system sandbox blocks host-only operations."""
    return (agent or "").strip().lower() in SANDBOXED_BACKENDS


def get_sandbox_limits_note() -> str:
    """Return the sandbox-limits note from its single reference file."""
    ref_path = (
        Path(__file__).resolve().parent.parent.parent
        / "references"
        / "sandbox-limits.md"
    )
    if not ref_path.is_file():
        raise FileNotFoundError(f"Missing sandbox limits reference: {ref_path}")
    return ref_path.read_text(encoding="utf-8").strip()


def append_sandbox_limits_note(text: str, agent: str | None, *, skip: bool = False) -> str:
    """Append the sandbox-limits note to a sandboxed backend's brief, once."""
    if skip or not is_sandboxed_backend(agent):
        return text
    note = get_sandbox_limits_note()
    if note in text:
        return text
    if not text or not text.strip():
        return note + "\n"
    return text.rstrip() + "\n\n" + note + "\n"


def append_deepseek_intern_note(
    text: str,
    agent: str | None,
    model: str | None,
    *,
    skip: bool = False,
    task_role: str | None = None,
    source: dict | None = None,
) -> str:
    """Append the configured executor note to a worker's brief, once."""
    if skip or not is_deepseek_worker(agent, model, task_role=task_role, source=source):
        return text
    note = get_deepseek_intern_note()
    if note in text:
        return text
    if not text or not text.strip():
        return note + "\n"
    return text.rstrip() + "\n\n" + note + "\n"


def append_brief_tail(
    text: str,
    *,
    agent: str | None,
    model: str | None,
    group: str | None,
    task_role: str | None = None,
    source: dict | None = None,
    reply_contract: bool = True,
    review_verdict: bool = True,
    review_continuation: bool = False,
    deepseek_note: bool = True,
    human_speak_note: bool = True,
    cwd: Path | None = None,
) -> str:
    """Append the model- and purpose-specific brief sections in delivery order."""
    if reply_contract and get_reply_contract() not in text:
        text = append_reply_contract(text)
    if review_verdict:
        text = append_review_verdict(text, group, continuation=review_continuation)
    text = append_deepseek_intern_note(
        text, agent, model, skip=not deepseek_note, task_role=task_role, source=source
    )
    text = append_sandbox_limits_note(text, agent)
    text = append_quick_checks_note(text, cwd)
    return append_human_speak_note(
        text, agent, model, skip=not human_speak_note, task_role=task_role
    )


def strip_brief_tail_notes(text: str) -> str:
    """Drop target-specific notes so a new target can rebuild its own tail."""
    for note in (
        get_deepseek_intern_note(),
        get_sandbox_limits_note(),
        get_quick_checks_note(),
        get_pr_body_note(),
        get_human_speak_note(),
    ):
        if note and note in text:
            text = text.replace(note, "", 1)
    return text


def get_review_verdict_path() -> Path:
    """Return the path to the single review verdict rule reference."""
    return Path(__file__).resolve().parent.parent.parent / "references" / "review-verdict.md"


def get_review_verdict_rule() -> str:
    """Return the review verdict rule text from the single reference file."""
    ref_path = get_review_verdict_path()
    if not ref_path.is_file():
        raise FileNotFoundError(f"Missing review verdict rule reference: {ref_path}")
    return ref_path.read_text(encoding="utf-8").strip()


def append_review_verdict(text: str, group: str | None, *, continuation: bool = False) -> str:
    """Append the verdict rule to first-round review briefs; continuations get only its path."""
    if (group or "").strip().lower() != "review":
        return text
    if continuation:
        rule_path = get_review_verdict_path().as_posix()
        line = f"审查标准文件：{rule_path}（续审只附规则文件路径，不重复全文）"
        if rule_path in text:
            return text
        return (text.rstrip() + "\n\n" + line + "\n") if text.strip() else line + "\n"
    rule = get_review_verdict_rule()
    if rule in text:
        return text
    if not text or not text.strip():
        return rule + "\n"
    return text.rstrip() + "\n\n" + rule + "\n"


def append_project_review_rules(text: str, cwd: Path) -> str:
    """Append declared repository review rule files to a review brief.

    The list comes only from the unified project config reader. Missing or
    unreadable declared files are refusals, not silently absent rules. Each
    declared path is checked again on every call even when its body is already
    present, and duplicate paths inject their body once.
    """
    raw, source, err = load_compass_config_value(Path(cwd), "review_rules")
    if err:
        raise ValueError(err)
    if raw is None:
        return text
    if not isinstance(raw, list):
        raise ValueError(
            f"Refusal: Invalid review_rules in {source}: expected a list of relative file path strings"
        )
    if not raw:
        return text
    root = _config_root(Path(cwd))
    rules: list[tuple[str, str]] = []
    seen: set[str] = set()
    for idx, item in enumerate(raw):
        if not isinstance(item, str) or not item.strip():
            raise ValueError(
                f"Refusal: Invalid review_rules[{idx}] in {source}: expected a non-empty relative file path string"
            )
        norm = normalize_rel_path(item)
        why = None
        if not norm or norm == ".":
            why = "path is empty"
        elif Path(norm).is_absolute() or re.match(r"^[A-Za-z]:", norm):
            why = "must be relative"
        elif ".." in Path(norm).parts:
            why = "escapes repository root"
        if why:
            raise ValueError(
                f"Refusal: Invalid review_rules[{idx}] '{item}' in {source}: {why}"
            )
        candidate = (root / norm).resolve()
        try:
            candidate.relative_to(root)
        except ValueError:
            raise ValueError(
                f"Refusal: Invalid review_rules[{idx}] '{item}' in {source}: escapes repository root"
            )
        if candidate.is_dir():
            raise ValueError(
                f"Refusal: Invalid review_rules[{idx}] '{item}' in {source}: must be a file, not a directory"
            )
        if not candidate.is_file():
            raise ValueError(
                f"Refusal: Cannot read review_rules[{idx}] '{item}' in {source}: file not found"
            )
        try:
            body = candidate.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeError) as exc:
            raise ValueError(
                f"Refusal: Cannot read review_rules[{idx}] '{item}' in {source}: {exc}"
            )
        if norm in seen:
            continue
        seen.add(norm)
        quoted = "\n".join(f"> {line}" for line in body.splitlines())
        if f"> 规则文件：{norm}\n{quoted}" in text:
            continue
        rules.append((norm, quoted))
    if not rules:
        return text
    block = "\n".join(
        [
            "本次审查必须加载以下项目规则"
            "（review_rules；键说明见 compass 技能目录下的 references/project-config.md）：",
            "===== 项目审查规则开始 =====",
            "\n>\n".join(f"> 规则文件：{norm}\n{quoted}" for norm, quoted in rules),
            "===== 项目审查规则结束 =====",
        ]
    )
    return text.rstrip() + "\n\n" + block + "\n"


def apply_brief_header(
    prompt: str,
    header_file: str | None,
    var_list: list[str] | None,
) -> str:
    """If header_file is specified, render it with var_list and prepend to prompt."""
    if not header_file:
        return prompt

    h_path = Path(header_file).resolve()
    header = _render_brief_template(_read_brief_template(h_path), h_path, var_list)
    return header.rstrip() + "\n\n" + prompt.lstrip() if prompt.strip() else header


def _read_brief_template(h_path: Path) -> str:
    if not h_path.is_file():
        sys.stderr.write(f"Error: Brief header file not found: {h_path}\n")
        sys.exit(1)
    return h_path.read_text(encoding="utf-8")


def _render_brief_template(
    template_text: str, h_path: Path, var_list: list[str] | None
) -> str:
    template_text = template_text.split("<!-- brief-examples:", 1)[0]
    template_text = expand_includes(template_text, h_path.parent)
    vars_dict = parse_var_args(var_list)

    try:
        return render_brief_header(template_text, vars_dict)
    except ValueError as e:
        sys.stderr.write(f"Error: {e}\n")
        sys.exit(1)


def apply_spawn_brief_header(
    prompt: str,
    header_file: str | None,
    var_list: list[str] | None,
    *,
    cwd: Path,
    writable: bool,
) -> tuple[str, int | None, bool]:
    """Return the brief, its body offset, and whether to append the standard contract."""
    use_default = header_file is None and writable
    if header_file == NO_BRIEF_HEADER or (not header_file and not use_default):
        return prompt, 0, True

    header_path = Path(header_file).resolve() if header_file else DEFAULT_WORKER_HEADER
    if use_default and has_worker_brief_header(prompt):
        return prompt, None, True
    template = _read_brief_template(header_path)
    standard = use_default
    if not use_default:
        try:
            built_in = DEFAULT_WORKER_HEADER.read_text(encoding="utf-8")
            standard = template.rstrip("\n") == built_in.rstrip("\n")
        except (OSError, UnicodeError):
            standard = False
    if standard and has_worker_brief_header(prompt):
        return prompt, None, True

    if use_default:
        try:
            branch = get_git_current_branch(cwd) or "detached"
        except (OSError, subprocess.SubprocessError):
            branch = "unknown"
        var_list = [f"worktree={cwd}", f"branch={branch}", *(var_list or [])]
    rendered = _render_brief_template(
        template, DEFAULT_WORKER_HEADER if standard else header_path, var_list
    )
    prefix = rendered.rstrip() + "\n\n"
    return prefix + (prompt if standard else prompt.lstrip()), len(prefix), standard


REQUIRED_HEADINGS = [
    "## Goal",
    "## Why",
    "## Current state",
    "## Completion criteria",
    "## Validation",
]


def validate_brief(brief_text: str) -> list[str]:
    """Validate brief structure. Returns a list of error strings if invalid."""
    errors = []
    missing_headings = []
    headings = {name for name, _ in extract_brief_sections(brief_text)}
    for heading in REQUIRED_HEADINGS:
        if heading.removeprefix("## ") not in headings:
            missing_headings.append(heading)

    if missing_headings:
        errors.append(f"Missing required heading(s): {', '.join(missing_headings)}")

    errors.extend(validate_brief_rules(brief_text))
    return errors
