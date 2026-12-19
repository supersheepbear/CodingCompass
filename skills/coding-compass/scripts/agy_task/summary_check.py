"""Deterministic checker for worker '## Summary for humans' and transcript reader."""

import json
from pathlib import Path
import re
from typing import Optional

from .receipt import check_receipt, check_receipt_fields, mask_secret, scan_receipt_for_secrets


# Jargon patterns that workers must avoid in plain-language summaries
JARGON_PATTERNS = [
    ("api", re.compile(r"\bapi\b", re.IGNORECASE)),
    ("endpoint", re.compile(r"\bendpoints?\b", re.IGNORECASE)),
    ("refactor", re.compile(r"\brefactor(?:ing|ed|s)?\b", re.IGNORECASE)),
    ("regex", re.compile(r"\bregex(?:p)?\b", re.IGNORECASE)),
    ("devtools", re.compile(r"\bdevtools\b", re.IGNORECASE)),
    ("cdp", re.compile(r"\bcdp\b", re.IGNORECASE)),
    ("unit_test", re.compile(r"\bunit[\s_-]*tests?\b", re.IGNORECASE)),
    ("fast_set", re.compile(r"\bfast[\s_-]*set\b", re.IGNORECASE)),
    ("worktree", re.compile(r"\bworktrees?\b", re.IGNORECASE)),
    ("commit_sha", re.compile(r"\bcommit[\s_-]*sha\b", re.IGNORECASE)),
    ("backticks", re.compile(r"`")),
    ("file_path", re.compile(
        r"""(?:[a-zA-Z]:[\\/][^ \t\r\n]+|/(?:[\w.-]+/)+[\w.-]+|[\w.-]+[\\/][^ \t\r\n]+\.\w+|\b\w+\.(?:py|js|ts|json|md|html|css|txt|sh|ndjson|vbs|yml|yaml)\b)"""
    )),
]

FIELD_PATTERNS = {
    "asked": re.compile(r"(?im)^[-*]?\s*(?:\*\*)?asked(?:\*\*)?:\s*(.*)"),
    "why": re.compile(r"(?im)^[-*]?\s*(?:\*\*)?why(?:\*\*)?:\s*(.*)"),
    "did": re.compile(r"(?im)^[-*]?\s*(?:\*\*)?did(?:\*\*)?:\s*(.*)"),
    "result": re.compile(r"(?im)^[-*]?\s*(?:\*\*)?result(?:\*\*)?:\s*(.*)"),
    "left": re.compile(r"(?im)^[-*]?\s*(?:\*\*)?left(?:\*\*)?:\s*(.*)"),
}
_SUMMARY_HEADING_RE = re.compile(r"^##\s+Summary for humans\s*$", re.IGNORECASE)
_SUMMARY_FIELD_LINE_RE = re.compile(
    r"(?i)^\s*[-*]?\s*(?:\*\*)?(?:asked|why|did|result|left)(?:\*\*)?\s*:"
)
_MARKDOWN_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s+")


def extract_summary_section(text: str) -> Optional[str]:
    """Return the last summary block, stopping at body content after a blank line."""
    lines = text.splitlines()
    start = None
    for index, line in enumerate(lines):
        if _SUMMARY_HEADING_RE.match(line):
            start = index
    if start is None:
        return None
    block: list[str] = []
    saw_blank = False
    for line in lines[start + 1:]:
        if _MARKDOWN_HEADING_RE.match(line):
            break
        if not line.strip():
            if block:
                saw_blank = True
            continue
        if _SUMMARY_FIELD_LINE_RE.match(line):
            block.append(line)
            saw_blank = False
            continue
        if saw_blank:
            break
        block.append(line)
    return "\n".join(block).strip()


def check_human_summary(text: Optional[str]) -> list[str]:
    """Deterministically check the '## Summary for humans' section.

    Returns a list of issue strings. An empty list means the summary is clean.
    """
    if not text or not isinstance(text, str):
        return ["missing_section"]

    raw_section = extract_summary_section(text)
    if not raw_section:
        return ["missing_section"]

    issues: list[str] = []

    # 1. Check required fields: asked, did, result, left
    for f_name, f_pat in FIELD_PATTERNS.items():
        f_match = f_pat.search(raw_section)
        if not f_match or not f_match.group(1).strip():
            issues.append(f"missing_field:{f_name}")

    # 2. Check line count (max 8 lines)
    lines = [l for l in raw_section.splitlines() if l.strip()]
    if len(lines) > 8:
        issues.append(f"over_8_lines:{len(lines)}")

    # 3. Check jargon
    for j_name, j_pat in JARGON_PATTERNS:
        if j_pat.search(raw_section):
            issues.append(f"jargon:{j_name}")

    return issues


def read_last_assistant_message(transcript_path: Path | str) -> Optional[str]:
    """Read the last assistant message from a transcript file (JSON or JSONL).

    Silently returns None on missing files or unreadable content.
    """
    p = Path(transcript_path)
    if not p.is_file():
        return None

    try:
        content = p.read_text(encoding="utf-8", errors="replace").strip()
    except Exception:
        return None

    if not content:
        return None

    # Try JSON array / dict
    try:
        data = json.loads(content)
        if isinstance(data, list):
            for item in reversed(data):
                txt = _extract_message_text(item)
                if txt is not None:
                    return txt
        elif isinstance(data, dict):
            messages = data.get("messages") or data.get("steps") or []
            if isinstance(messages, list):
                for item in reversed(messages):
                    txt = _extract_message_text(item)
                    if txt is not None:
                        return txt
    except Exception:
        pass

    # Try JSONL line by line
    last_text = None
    try:
        for line in content.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
                txt = _extract_message_text(ev)
                if txt is not None:
                    last_text = txt
            except Exception:
                continue
    except Exception:
        pass

    return last_text


def _extract_message_text(item: dict) -> Optional[str]:
    if not isinstance(item, dict):
        return None

    role = item.get("role") or item.get("source") or item.get("type")
    is_assistant = (
        role in ("assistant", "MODEL", "PLANNER_RESPONSE")
        or item.get("source") == "MODEL"
        or item.get("type") == "PLANNER_RESPONSE"
    )
    if not is_assistant:
        return None

    content = item.get("content")
    if content is None:
        content = item.get("text")
    if content is None and isinstance(item.get("message"), dict):
        content = item["message"].get("content")

    if isinstance(content, str):
        return content

    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict):
                if block.get("type") == "text" and "text" in block:
                    parts.append(block["text"])
                elif "content" in block and isinstance(block["content"], str):
                    parts.append(block["content"])
        if parts:
            return "".join(parts)

    return None
