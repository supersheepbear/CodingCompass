"""Mechanical check for text published to GitHub and for gh publish commands.

The single check function :func:`check_body` looks only at the part before the
``## 给 AI 的细节`` heading.  It reports inline code, code blocks, file paths and
command lines there, with a line number and the original line.  A mermaid fence
is allowed because tickets and PRs may show a flow chart in the plain-language
part.  Mermaid content is checked for inline code and file paths, but not for
command lines; a command inside a mermaid box is recorded as a known limit.
"""

from pathlib import Path
import re
import shlex

DETAIL_HEADING = re.compile(r"^##\s+给\s*AI\s*的细节(?:\s|$)")
URL_RE = re.compile(r"https?://[^\s，。；：、（）()\[\]<>\"']+", re.IGNORECASE)
TICKET_REF_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+#\d+")
INLINE_CODE_RE = re.compile(r"`+([^`\n]+)`+")
PATH_TOKEN_RE = re.compile(r"[^\s，。；：、（）()\[\]<>\"'`]+[/\\][^\s，。；：、（）()\[\]<>\"'`]+")
ENV_VAR = r"[A-Za-z_][A-Za-z0-9_]*=[^\s;&|]*"
ENV_PREFIX = rf"(?:(?:{ENV_VAR}|env)\s+)*"
COMMANDS = frozenset({
    "apt", "awk", "bash", "brew", "cargo", "cat", "cd", "chmod", "chown", "cp",
    "curl", "docker", "dotnet", "find", "git", "go", "gradle", "grep", "gh",
    "java", "ls", "make", "mkdir", "mv", "mvn", "node", "npm", "npx", "pip",
    "pip3", "pnpm", "powershell", "pwsh", "pytest", "python", "python3", "rm",
    "rg", "sed", "sh", "sudo", "systemctl", "touch", "uv", "wget", "yarn", "zsh",
})
SKILL_RELATIVE = Path("human-speak") / "SKILL.md"
GUIDANCE = "改成大白话，或挪到 ## 给 AI 的细节 之后。"
WHOLE_COMMAND_NOTE = "整条命令都没有执行，包括前面写文件的部分；请拆开重跑没问题的部分。"


def with_whole_command_note(reason: str) -> str:
    """Return the deny reason ending with the note that the whole command was skipped."""
    if WHOLE_COMMAND_NOTE in reason:
        return reason
    return f"{reason.rstrip()}\n{WHOLE_COMMAND_NOTE}"


def _snippet(line: str) -> str:
    return line.strip()[:120]


def _problem(line_no: int, kind: str, line: str) -> str:
    return f"第 {line_no} 行：{kind}（原文：{_snippet(line)}）"


def _is_path(token: str) -> bool:
    """Apply the final path rule; CJK text, URLs and ticket refs never count."""
    if any(ord(char) > 127 for char in token):
        return False
    if token.startswith(("/", "~/", "./", "../")):
        return True
    if re.match(r"[A-Za-z]:[\\/]", token):
        return True
    last = re.sub(r":\d+(?:-\d+)?$", "", re.split(r"[/\\]", token)[-1])
    if re.fullmatch(r"[A-Za-z0-9._~-]+\.[A-Za-z0-9]+", last):
        return True
    return len(re.findall(r"[/\\]", token)) >= 2 and bool(re.search(r"[A-Za-z]", token))


def _path_tokens(line: str) -> list[str]:
    tokens = []
    for match in PATH_TOKEN_RE.finditer(URL_RE.sub(" ", line)):
        token = match.group(0).rstrip(".,;:!?")
        if TICKET_REF_RE.fullmatch(token):
            continue
        if _is_path(token):
            tokens.append(token)
    return tokens


def _starts_command(line: str) -> bool:
    text = line.lstrip()
    if not text:
        return False
    if text.startswith("$"):
        return True
    token = text.split(None, 1)[0].rstrip("，。；：、")
    return token in COMMANDS or token.endswith(".py") or token.startswith(("./", "~/", "/"))


def _fence_problem(stripped: str) -> str | None:
    """Return a problem kind for a fence, or None for a mermaid fence."""
    info = stripped[3:].strip().lower()
    return None if info.startswith("mermaid") else "代码块"


def check_body(text: str) -> list[str]:
    """Return problems found before the ``## 给 AI 的细节`` heading."""
    problems: list[str] = []
    in_fence = False
    fence = ""
    mermaid = False
    for line_no, line in enumerate((text or "").splitlines(), 1):
        stripped = line.lstrip()
        if in_fence:
            if stripped.startswith(fence):
                in_fence, mermaid = False, False
                continue
            if not mermaid:
                continue
        else:
            if DETAIL_HEADING.match(line):
                break
            if stripped.startswith("```") or stripped.startswith("~~~"):
                kind = _fence_problem(stripped)
                if kind:
                    problems.append(_problem(line_no, kind, line))
                in_fence, fence, mermaid = True, stripped[:3], kind is None
                continue
        for match in INLINE_CODE_RE.finditer(line):
            problems.append(_problem(line_no, f"反引号包住的代码词 `{match.group(1)}`", line))
        for token in _path_tokens(line):
            problems.append(_problem(line_no, f"文件路径 {token}", line))
        if not mermaid and _starts_command(line):
            problems.append(_problem(line_no, "命令行", line))
    return problems


def _option(tokens: list[str], names: tuple[str, ...]) -> tuple[bool, str | None]:
    for index, token in enumerate(tokens):
        for name in names:
            if token == name:
                return True, tokens[index + 1] if index + 1 < len(tokens) else None
            if token.startswith(name + "="):
                return True, token.split("=", 1)[1]
            if name.startswith("-") and not name.startswith("--") and token.startswith(name) and token != name:
                return True, token[len(name):]
    return False, None


def _segments(command: str) -> list[str]:
    parts, buf, quote, escaped = [], [], None, False
    for char in command.replace("\\\n", " ").replace("\\\r\n", " "):
        if escaped:
            buf.append(char)
            escaped = False
        elif char == "\\" and quote != "'":
            buf.append(char)
            escaped = True
        elif quote:
            buf.append(char)
            if char == quote:
                quote = None
        elif char in "'\"":
            quote = char
            buf.append(char)
        elif char in ";|&\n":
            if "".join(buf).strip():
                parts.append("".join(buf))
            buf = []
        else:
            buf.append(char)
    if "".join(buf).strip():
        parts.append("".join(buf))
    return parts


GH_PUBLISH = re.compile(
    rf"^\s*{ENV_PREFIX}(?:\S*python\S*\s+)?gh\s+(pr|issue)\s+(create|edit|comment|review)\b"
)


def _strip_frontmatter(text: str) -> str:
    lines = text.splitlines()
    if lines and lines[0].strip() == "---":
        for index, line in enumerate(lines[1:], 1):
            if line.strip() == "---":
                return "\n".join(lines[index + 1:]).lstrip()
    return text


def _skill_candidates(home: Path | None = None) -> list[Path]:
    home_dir = Path(home).expanduser() if home is not None else Path.home()
    module = Path(__file__).resolve()
    installed = module.parent.parent / "skills" / SKILL_RELATIVE
    repo = module.parents[2] / SKILL_RELATIVE
    return [installed,
            home_dir / ".agents" / "skills" / SKILL_RELATIVE,
            home_dir / ".claude" / "skills" / SKILL_RELATIVE,
            repo]


def read_writing_prompt(
    home: Path | None = None, *, candidates: list[Path] | None = None
) -> tuple[str | None, list[Path]]:
    """Return the human-speak skill body and the lookup paths; text is None when missing."""
    paths = list(candidates) if candidates is not None else _skill_candidates(home)
    for path in paths:
        try:
            return _strip_frontmatter(path.read_text(encoding="utf-8")), paths
        except (OSError, UnicodeError):
            continue
    return None, paths


def writing_reminder(home: Path | None = None, *, candidates: list[Path] | None = None) -> str:
    """Return the G5 reminder with the live human-speak writing instructions."""
    prompt, paths = read_writing_prompt(home, candidates=candidates)
    lines = [
        "Reminder (G5): 每次发工单、评论或 PR 正文都要按下面的写作指令原文写；"
        "开头给人看，代码词、路径、命令只放 `## 给 AI 的细节`。"
    ]
    if prompt:
        lines.append(prompt)
    else:
        lines.append("读不到 human-speak 写作指令原文；查找位置：" + "、".join(str(path) for path in paths))
    return "\n".join(lines)


def writing_short_reminder(home: Path | None = None, *, candidates: list[Path] | None = None) -> str | None:
    """Return the one-line G5 reminder for later publishes, or None when the skill is missing."""
    paths = list(candidates) if candidates is not None else _skill_candidates(home)
    for path in paths:
        try:
            body = _strip_frontmatter(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError):
            continue
        if body:
            return (
                "Reminder (G5): 本会话已看过写作规范全文（今天/24 小时内只注入一次），照它写：开头给人看，"
                f"代码词、路径、命令只放 `## 给 AI 的细节`。规范：{path.as_posix()}"
            )
    return None


def _body_path(path_text: str, cwd: str | None) -> Path:
    path = Path(path_text).expanduser()
    return path if path.is_absolute() else Path(cwd or ".").expanduser() / path


WRITE_TARGET_RE = re.compile(r"(?:>>?\s*|\btee\b\s+(?:-a\s+)?)([^\s;&|]+)")


def _written_paths(command: str) -> set[str]:
    paths = set()
    for match in WRITE_TARGET_RE.finditer(command):
        target = match.group(1).strip("\"'")
        if target and not target.startswith("&"):
            paths.add(target)
    return paths


def _changes_directory(segment: str) -> bool:
    return bool(re.match(r"(?:cd|pushd)(?:\s|$)", segment.lstrip(" \t(")))


def _absolute_body_path(path_text: str) -> bool:
    return path_text.startswith("~") or Path(path_text).is_absolute() or bool(re.match(r"[A-Za-z]:[\\/]", path_text))


def _read_text(path_text: str, cwd: str | None) -> tuple[str | None, str | None, bool]:
    path = _body_path(path_text, cwd)
    try:
        return path.read_text(encoding="utf-8"), None, False
    except FileNotFoundError:
        return None, None, True
    except (OSError, UnicodeError) as exc:
        return None, f"读不到正文文件 {path}（{exc}），这次不检查正文，请自己按 human-speak 核对。", False


def publish_writing_check(command: str, cwd: str | None = None) -> tuple[list[str], list[str]] | None:
    """Check every gh issue/pr publish command; None when the command has none."""
    problems: list[str] = []
    warnings: list[str] = []
    written = _written_paths(command)
    found = False
    seen_cd = False
    for segment in _segments(command):
        if _changes_directory(segment):
            seen_cd = True
            continue
        match = GH_PUBLISH.match(segment)
        if not match:
            continue
        found = True
        try:
            tokens = shlex.split(segment, posix=True)
        except ValueError:
            warnings.append("Reminder (G5): 无法解析这次发布命令的参数，这次不检查正文，请自己按 human-speak 核对。")
            continue
        body, _ = _option(tokens, ("--body", "-b"))
        body_file, body_path = _option(tokens, ("--body-file", "-F"))
        title, title_value = _option(tokens, ("--title", "-t"))
        if body:
            problems.append("把正文直接写在 --body/-b 里了；改用 --body-file/-F 传一个正文文件。")
        if body_file:
            if body_path is not None and body_path.strip() == "-":
                problems.append("--body-file/-F - 从标准输入读正文，没有用文件；改用 --body-file <文件>。")
            elif not body_path:
                warnings.append("Reminder (G5): --body-file/-F 没有给出文件路径，这次不检查正文。")
            elif "$" not in body_path and body_path in written:
                path = _body_path(body_path, cwd)
                problems.append(f"正文文件 {path} 在同一条命令里先写后发；先单独一条命令写好文件，再用另一条命令发布。")
            elif seen_cd and not _absolute_body_path(body_path):
                warnings.append(f"Reminder (G5): 命令里先 cd/pushd 到别处，相对正文路径 {body_path} 无法确定；这次不检查正文，请自己按 human-speak 核对。")
            else:
                content, error, missing = _read_text(body_path, cwd)
                if missing:
                    path = _body_path(body_path, cwd)
                    warnings.append(f"Reminder (G5): 读不到正文文件 {path}，这次不检查正文，请自己按 human-speak 核对。")
                elif error:
                    warnings.append(f"Reminder (G5): {error}")
                else:
                    problems.extend(f"正文 {body_path}：{item}" for item in check_body(content or ""))
        if match.group(1) == "pr" and match.group(2) == "create":
            if any(token in ("--fill", "-f") or token.startswith("--fill=") for token in tokens):
                problems.append("--fill/-f 让 gh 自己生成正文，没有用文件传入；改用 --body-file <文件>。")
        if title and title_value:
            problems.extend(f"标题：{item}" for item in check_body(title_value))
    return (problems, warnings) if found else None


def publish_denial(
    problems: list[str], home: Path | None = None, *, candidates: list[Path] | None = None
) -> str:
    """Return the deny reason for publish text that must be rewritten."""
    listed = "\n".join(f"- {item}" for item in problems)
    reason = f"Denied (G5): 发布内容还是黑话，先改再发。\n{listed}\n{GUIDANCE}\n{writing_reminder(home, candidates=candidates)}"
    return with_whole_command_note(reason)
