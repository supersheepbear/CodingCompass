"""Text assertion helpers that print only nearby lines on failure."""

import difflib
from typing import Optional


def assert_text_in(
    needle: str,
    haystack: str,
    msg: Optional[str] = None,
    context_lines: int = 5,
) -> None:
    """Assert needle is in haystack.

    On failure, if haystack is large, formats and prints only nearby lines
    (around closest match or start/end) instead of dumping the entire haystack.
    """
    if needle in haystack:
        return

    lines = haystack.splitlines()
    total_lines = len(lines)
    needle_preview = repr(needle) if len(needle) <= 80 else f"{repr(needle[:77])}..."

    if total_lines <= context_lines * 2 + 2 and len(haystack) <= 500:
        err_msg = f"{needle_preview} not found in:\n{haystack}"
        if msg:
            err_msg = f"{msg}\n{err_msg}"
        raise AssertionError(err_msg)

    needle_first = needle.strip().splitlines()[0] if needle.strip() else needle
    best_idx, best_ratio = None, 0.0
    for idx, line in enumerate(lines):
        r = difflib.SequenceMatcher(None, needle_first, line).ratio()
        if r > best_ratio:
            best_ratio, best_idx = r, idx

    header = f"{needle_preview} not found in text ({total_lines} lines, {len(haystack)} chars)."
    if best_idx is not None and best_ratio >= 0.2:
        start = max(0, best_idx - context_lines)
        end = min(total_lines, best_idx + context_lines + 1)
        nearby = [f"{'>' if i == best_idx else ' '} {i + 1:4d}: {lines[i]}" for i in range(start, end)]
        ctx = f"Closest match (similarity {best_ratio:.2f}) at line {best_idx + 1}:\n" + "\n".join(nearby)
    else:
        head = [f"  {i + 1:4d}: {lines[i]}" for i in range(min(context_lines, total_lines))]
        tail_start = max(context_lines, total_lines - context_lines)
        tail = [f"  {i + 1:4d}: {lines[i]}" for i in range(tail_start, total_lines)]
        omitted = max(0, tail_start - min(context_lines, total_lines))
        ctx = "\n".join(head)
        if omitted > 0:
            ctx += f"\n  ... ({omitted} lines omitted) ...\n" + "\n".join(tail)

    full_msg = f"{header}\n{ctx}"
    if msg:
        full_msg = f"{msg}\n{full_msg}"
    raise AssertionError(full_msg)
