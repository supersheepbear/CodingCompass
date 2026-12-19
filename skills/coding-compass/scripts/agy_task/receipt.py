"""Receipt extraction, validation, and secret detection for worker runs."""

import os
from pathlib import Path
import re
from typing import Any, Dict, List, Optional, Union

# Shared Conclusion labels. The English label keeps its half-width colon only;
# the Chinese label accepts either colon width.
CONCLUSION_LABEL_EN = r"[-*]?\s*(?:\*\*)?(?P<en_label>Conclusion)(?:\*\*)?:"
CONCLUSION_LABEL_ZH = r"[-*]?\s*(?:\*\*)?(?P<zh_label>结论)(?:\*\*)?[：:]"
CONCLUSION_LABEL = f"{CONCLUSION_LABEL_EN}|{CONCLUSION_LABEL_ZH}"
CONCLUSION_FIELD_PATTERN = re.compile(rf"(?im)^(?:{CONCLUSION_LABEL})\s*(.+)")
CONCLUSION_LINE_PATTERN = re.compile(rf"(?im)^(?:{CONCLUSION_LABEL})\s*(?P<conclusion>.*)")

# Chinese conclusion values map to the English status the runner reacts to.
# Completed needs an exact match after trimming; partial/blocked match by prefix.
CONCLUSION_COMPLETED_VALUES = ("已完成", "完成")
CONCLUSION_VALUE_PREFIXES = (
    ("部分完成", "partial"),
    ("部分", "partial"),
    ("受阻", "blocked"),
    ("阻塞", "blocked"),
)

# Formatting marks a writer may wrap the value in; trailing punctuation to trim.
CONCLUSION_FORMAT_MARKS = "*_`"
CONCLUSION_TRAILING_PUNCT = "。.！!"


def conclusion_status_value(value: str, chinese_label: bool) -> str:
    """Map a Chinese conclusion value to English; English values keep their wording."""
    text = value
    for mark in CONCLUSION_FORMAT_MARKS:
        text = text.replace(mark, "")
    text = text.strip()
    text = text.rstrip(CONCLUSION_TRAILING_PUNCT).strip()
    if not chinese_label:
        return text
    if text in CONCLUSION_COMPLETED_VALUES:
        return "completed"
    for word, status in CONCLUSION_VALUE_PREFIXES:
        if text.startswith(word):
            return status
    return "partial"


# Patterns for required receipt fields
RECEIPT_FIELD_PATTERNS = {
    "conclusion": CONCLUSION_FIELD_PATTERN,
    "criteria": re.compile(r"(?im)^[-*]?\s*(?:\*\*)?Criteria(?:\*\*)?:\s*(.+)"),
    "changed_files": re.compile(r"(?im)^[-*]?\s*(?:\*\*)?(?:Changed files|Files changed)(?:\*\*)?:\s*(.+)"),
    "commit": re.compile(r"(?im)^[-*]?\s*(?:\*\*)?Commit(?:\*\*)?:\s*(.+)"),
    "external_effects": re.compile(r"(?im)^[-*]?\s*(?:\*\*)?External effects(?:\*\*)?:\s*(.+)"),
    "worktree_state": re.compile(r"(?im)^[-*]?\s*(?:\*\*)?(?:Final\s+)?Worktree(?:\s+state)?(?:\*\*)?:\s*(.+)"),
}

# Patterns for secret / token scanning
SECRET_PATTERNS = [
    re.compile(r"\b(sk-[a-zA-Z0-9_-]{20,})\b"),
    re.compile(r"\b(gh[pousr]_[a-zA-Z0-9]{20,})\b"),
    re.compile(r"\b(AKIA[0-9A-Z]{16})\b"),
    re.compile(r"\b(xox[baprs]-[0-9a-zA-Z]{10,})\b"),
    re.compile(r"""(?i)\b(?:key|token|secret|password|api[_-]?key)\s*[:=]\s*["']?([A-Za-z0-9+/=_-]{16,})["']?"""),
]


def mask_secret(secret: str) -> str:
    """Mask a token-like string so the actual secret is never printed."""
    s = secret.strip()
    if len(s) <= 8:
        return "****"
    if s.startswith("sk-"):
        return f"sk-...{s[-4:]}"
    if s.startswith("gh") and "_" in s[:5]:
        prefix = s[:4]
        return f"{prefix}...{s[-4:]}"
    if s.startswith("AKIA"):
        return f"AKIA...{s[-4:]}"
    return f"{s[:4]}...{s[-4:]}"


GENERIC_TOKEN_PATTERN = re.compile(r"[A-Za-z0-9_\-+=.%]{24,}")


def _mask_generic_token(match: "re.Match") -> str:
    token = match.group(0)
    if not (any(ch.isalpha() for ch in token) and any(ch.isdigit() for ch in token)):
        return token
    return mask_secret(token)


def mask_line(line: str) -> str:
    line = GENERIC_TOKEN_PATTERN.sub(_mask_generic_token, line)
    for pattern in SECRET_PATTERNS:
        line = pattern.sub(
            lambda match: mask_secret(match.group(1) if match.lastindex else match.group(0)),
            line,
        )
    return line


def error_detail_lines(data: dict, skip_stderr_tail: bool) -> list[str]:
    """Render string/number fields of error_details as masked key=value lines."""
    details = data.get("error_details")
    if not isinstance(details, dict):
        return []
    lines = []
    for key, value in details.items():
        if skip_stderr_tail and key == "stderr_tail":
            continue
        if isinstance(value, bool) or not isinstance(value, (str, int, float)):
            continue
        lines.append(mask_line(f"{key}={value}")[:300])
    return lines


def stderr_tail_lines(stderr_file: Path) -> list[str]:
    """Return the last 10 lines of this turn's stderr, or [] when unavailable."""
    try:
        with stderr_file.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            handle.seek(max(0, handle.tell() - 65536))
            data = handle.read()
    except OSError:
        return []
    text = data.decode("utf-8", errors="replace")
    if not text.strip():
        return []
    return [mask_line(line)[:300] for line in text.splitlines()[-10:]]


def scan_receipt_for_secrets(text: Optional[str]) -> Optional[str]:
    """Scan receipt text for token-like strings.

    Returns masked secret string if a potential secret is detected, None otherwise.
    """
    if not text or not isinstance(text, str):
        return None

    for pat in SECRET_PATTERNS:
        match = pat.search(text)
        if match:
            raw_secret = match.group(1) if match.lastindex else match.group(0)
            return mask_secret(raw_secret)

    return None


KNOWN_CONCLUSION_VALUES = ("completed", "partial", "blocked")


def _known_conclusion_value(value: str, chinese_label: bool) -> bool:
    """Return whether a Conclusion value belongs to the known status vocabulary."""
    text = value
    for mark in CONCLUSION_FORMAT_MARKS:
        text = text.replace(mark, "")
    text = text.strip().rstrip(CONCLUSION_TRAILING_PUNCT).strip()
    if chinese_label:
        if text in CONCLUSION_COMPLETED_VALUES:
            return True
        return any(text.startswith(word) for word, _ in CONCLUSION_VALUE_PREFIXES)
    return text.lower() in KNOWN_CONCLUSION_VALUES


def find_fallback_conclusion(text: Optional[str]) -> Optional[dict]:
    """Find the last valid Conclusion bullet after the final fence marker line.

    Used only when a reply has no "## Receipt" heading. Fence detection is
    deliberately coarse: any line that starts with three or more backticks or
    tildes (after leading spaces) counts as a marker, and only lines below the
    last marker are inspected. Returns None when no bullet with a known
    conclusion value remains, so callers keep the missing receipt path.
    """
    if not text or not isinstance(text, str):
        return None
    lines = text.splitlines()
    marker_start = 0
    for index, line in enumerate(lines):
        if re.match(r"^(?:`{3,}|~{3,})", line.lstrip()):
            marker_start = index + 1
    found = None
    for line in lines[marker_start:]:
        stripped = line.lstrip()
        if stripped.startswith(">"):
            continue
        if not stripped.startswith("- "):
            continue
        match = CONCLUSION_LINE_PATTERN.match(stripped)
        if not match:
            continue
        value = match.group("conclusion").strip()
        chinese = bool(match.group("zh_label"))
        if not _known_conclusion_value(value, chinese):
            continue
        found = {"conclusion": value, "conclusion_label": "结论" if chinese else "Conclusion"}
    return found


def check_receipt(text_or_dict: Union[str, Dict[str, Any], None]) -> List[str]:
    """Deterministically check the '## Receipt' section for missing required fields.

    Returns a list of issue strings. An empty list means the receipt is clean.
    """
    if text_or_dict is None:
        return ["missing_section"]

    if isinstance(text_or_dict, dict):
        raw_text = text_or_dict.get("text") or ""
    elif isinstance(text_or_dict, str):
        pattern = r"(?:^|\r?\n)## Receipt\s*\r?\n(.*?)(?=(?:\r?\n## )|\Z)"
        matches = list(re.finditer(pattern, text_or_dict, re.DOTALL))
        if not matches:
            if find_fallback_conclusion(text_or_dict) is None:
                return ["missing_section"]
            raw_text = text_or_dict
        else:
            raw_text = matches[-1].group(1).strip()
    else:
        return ["missing_section"]

    if not raw_text.strip():
        return ["missing_section"]

    issues: List[str] = []
    for f_name, f_pat in RECEIPT_FIELD_PATTERNS.items():
        if not f_pat.search(raw_text):
            issues.append(f"missing_field:{f_name}")

    return issues


check_receipt_fields = check_receipt


def extract_receipt(text: Optional[str]) -> Optional[dict]:
    """Extract ## Receipt section into a structured dictionary.

    Returns:
    - dict with text, conclusion (str or None), conclusion_label (str or None),
      full_suite_runs (int or None), external_effects (str or None),
      worktree_state (str or None).
    - None when neither a ## Receipt heading nor a Conclusion line is present.
    """
    if not text or not isinstance(text, str):
        return None

    pattern = r"(?:^|\r?\n)## Receipt\s*\r?\n(.*?)(?=(?:\r?\n## )|\Z)"
    matches = list(re.finditer(pattern, text, re.DOTALL))
    fallback = None
    if not matches:
        # A writer may omit the heading but still give a valid Conclusion bullet.
        fallback = find_fallback_conclusion(text)
        if fallback is None:
            return None
        raw_section = text.strip()
    else:
        raw_section = matches[-1].group(1).strip()
    receipt: dict = {
        "text": raw_section,
        "conclusion": None,
        "conclusion_label": None,
        "full_suite_runs": None,
        "external_effects": None,
        "worktree_state": None,
        "worktree": None,
    }

    if fallback is not None:
        receipt["conclusion"] = fallback["conclusion"]
        receipt["conclusion_label"] = fallback["conclusion_label"]
    else:
        c_match = CONCLUSION_LINE_PATTERN.search(raw_section)
        if c_match:
            receipt["conclusion"] = c_match.group("conclusion").strip()
            receipt["conclusion_label"] = "结论" if c_match.group("zh_label") else "Conclusion"

    fs_match = re.search(
        r"(?im)^[-*]?\s*(?:\*\*)?full[-_ ]suite(?:[-_ ]runs?)?(?: count)?(?:\*\*)?:\s*(\d+)",
        raw_section,
    )
    if fs_match:
        try:
            receipt["full_suite_runs"] = int(fs_match.group(1))
        except ValueError:
            pass

    ee_match = re.search(r"(?im)^[-*]?\s*(?:\*\*)?External effects(?:\*\*)?:\s*(.*)", raw_section)
    if ee_match:
        receipt["external_effects"] = ee_match.group(1).strip()

    wt_match = re.search(r"(?im)^[-*]?\s*(?:\*\*)?(?:Final\s+)?Worktree(?:\s+state)?(?:\*\*)?:\s*(.*)", raw_section)
    if wt_match:
        val = wt_match.group(1).strip()
        receipt["worktree_state"] = val
        receipt["worktree"] = val

    return receipt

