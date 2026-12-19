"""PR body HEAD line commit check and ticket ref helpers."""

import re

from .tickets import parse_ticket

_HEAD_TOKEN_RE = re.compile(
    r"(?<![/\w])HEAD[:：][ \t]*`?([0-9a-fA-F]{7,40})`?(?![0-9A-Za-z])", re.ASCII
)
_HEX_LETTER_RE = re.compile(r"[a-fA-F]")


def _head_token(line: str) -> re.Match[str] | None:
    for match in _HEAD_TOKEN_RE.finditer(line):
        if _HEX_LETTER_RE.search(match.group(1)):
            return match
    return None


def _replace_head_token(line: str, match: re.Match[str], short_sha: str) -> str:
    start, end = match.span(1)
    return f"{line[:start]}{short_sha}{line[end:]}"


def head_line_problems(body: str, commit_sha: str) -> list[str]:
    shipped = commit_sha.casefold()
    short_sha = commit_sha[:8]
    problems: list[str] = []
    in_fence = False
    for line in body.splitlines():
        if line.strip().startswith(("```", "~~~")):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        match = _head_token(line)
        if match is None:
            continue
        token = match.group(1)
        if not shipped.startswith(token.casefold()):
            fixed = _replace_head_token(line, match, short_sha)
            problems.append(
                f"PR body HEAD line names {token}, but shipping {short_sha}; "
                f"fix it to: {fixed}"
            )
    return problems


def has_head_line(body: str) -> bool:
    in_fence = False
    for line in body.splitlines():
        if line.strip().startswith(("```", "~~~")):
            in_fence = not in_fence
            continue
        if not in_fence and _head_token(line) is not None:
            return True
    return False


def rewrite_head_lines(body: str, commit_sha: str) -> tuple[str, list[str]]:
    shipped = commit_sha.casefold()
    short_sha = commit_sha[:8]
    records: list[str] = []
    out: list[str] = []
    in_fence = False
    for line in body.splitlines(keepends=True):
        if line.strip().startswith(("```", "~~~")):
            in_fence = not in_fence
            out.append(line)
            continue
        if in_fence:
            out.append(line)
            continue
        match = _head_token(line)
        if match is None or shipped.startswith(match.group(1).casefold()):
            out.append(line)
            continue
        old = match.group(1)
        out.append(_replace_head_token(line, match, short_sha))
        records.append(f"HEAD line {old} -> {short_sha}")
    return "".join(out), records


def check_pr_body_head(body: str, commit_sha: str) -> tuple[bool, str]:
    problems = head_line_problems(body, commit_sha)
    if not problems:
        return True, ""
    return False, "Refusal: " + "; ".join(problems)


def extract_ticket_number(val: str) -> str | None:
    val = str(val).strip()
    m = re.search(r"#(\d+)\b", val)
    if m:
        return m.group(1)
    m = re.search(r"^(\d+)$", val)
    return m.group(1) if m else None


def ticket_repo(val: str) -> str | None:
    """Return the explicit 'owner/repo' part of a ticket reference, or None."""
    parsed = parse_ticket(str(val))
    return parsed["repo"] if parsed else None


def ticket_ref_pattern(ref: str, keywords: str, *, require_repo: bool = False) -> re.Pattern[str] | None:
    """Build a case-insensitive pattern matching `<keyword> [owner/repo]#N` for a ticket or spec."""
    num = extract_ticket_number(ref)
    if not num:
        return None
    repo = ticket_repo(ref)
    if repo:
        prefix = re.escape(repo) if require_repo else rf"(?:{re.escape(repo)})?"
    else:
        prefix = ""
    return re.compile(rf"\b(?:{keywords})\s+{prefix}#{num}\b", re.IGNORECASE)


def strip_code_markup(text: str) -> str:
    """Drop fenced code blocks and inline backtick spans so GitHub-ignored refs do not count."""
    kept: list[str] = []
    in_fence = False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith(("```", "~~~")):
            in_fence = not in_fence
            continue
        if not in_fence:
            kept.append(line)
    return re.sub(r"`[^`\n]*`", " ", "\n".join(kept))


def missing_ref_problem(
    raw_body: str, stripped_body: str, pattern: re.Pattern[str] | None, missing: str,
) -> str | None:
    if pattern and pattern.search(stripped_body):
        return None
    match = pattern.search(raw_body) if pattern else None
    if match:
        return f"PR body has {match.group(0)} only inside backticks; GitHub ignores it, remove the backticks"
    return missing
