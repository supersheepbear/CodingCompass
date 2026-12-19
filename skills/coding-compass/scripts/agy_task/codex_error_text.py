"""Mask secrets in codex failover exception text while keeping diagnostics readable."""

from __future__ import annotations
import re

_MAX_ERROR_MESSAGE_LEN = 400
_PEM_BLOCK_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*(?:PRIVATE KEY|KEY|CERTIFICATE)-----"
            r"[\s\S]*?-----END [A-Z0-9 ]*(?:PRIVATE KEY|KEY|CERTIFICATE)-----"
        ),
        "[REDACTED_PEM]",
    ),
    (
        re.compile(r"-----BEGIN [A-Z0-9 ]*(?:PRIVATE KEY|KEY|CERTIFICATE)-----[\s\S]*"),
        "[REDACTED_PEM]",
    ),
)
_SECRET_VALUE_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # URL userinfo credentials (e.g. postgres://user:pass@host, redis://:pass@host)
    (re.compile(r"([A-Za-z][A-Za-z0-9+.-]*://)([^/\s:@]*:[^/\s@]+)(@)"), r"\1[REDACTED]\3"),
    # Authorization header schemes
    (re.compile(r"(?i)\b(Bearer|Basic|Token)\s+[A-Za-z0-9._~+/=-]{6,}"), r"\1 [REDACTED]"),
    # Generic env-var / config assignments whose name contains KEY/TOKEN/SECRET/PASSWORD/CREDENTIAL
    (
        re.compile(
            r"""(?i)\b("""
            r"""(?:[A-Za-z0-9]+[_-])*(?:token|secret|password|passwd|apikey|credential)(?:[_-][A-Za-z0-9]+)*"""
            r"""|(?:[A-Za-z0-9]+[_-])+key(?:[_-][A-Za-z0-9]+)*"""
            r"""|key(?:[_-][A-Za-z0-9]+)+"""
            r""")\s*([=:])\s*(?:"[^"]*"|'[^']*'|[^\s,;}\]]+)"""
        ),
        r"\1\2[REDACTED]",
    ),
    # Bare `key=...` with token-length values (avoids false positives on `KeyError: 'foo'`)
    (
        re.compile(
            r"""(?i)\b(key)\s*([=:])\s*(?:"[A-Za-z0-9+/=_-]{8,}"|'[A-Za-z0-9+/=_-]{8,}'|[A-Za-z0-9+/=_-]{8,})"""
        ),
        r"\1\2[REDACTED]",
    ),
    # Common standalone token/key prefixes and JWTs
    (
        re.compile(
            r"\b(?:sk-[A-Za-z0-9._-]{8,}|gh[pousr]_[A-Za-z0-9_]{12,}|"
            r"github_pat_[A-Za-z0-9_]{12,}|hf_[A-Za-z0-9]{12,}|"
            r"(?:AKIA|ASIA)[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{20,}|"
            r"xox[baprs]-[0-9A-Za-z-]{10,}|"
            r"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,})\b"
        ),
        "[REDACTED]",
    ),
    # Standalone literal slugs like token-secret / secret_xyz
    (
        re.compile(r"(?i)\b(?:token|secret|apikey|api_key)[-_][A-Za-z0-9._-]{4,}\b"),
        "[REDACTED]",
    ),
)


def sanitize_error_message(text: str, *, max_len: int = _MAX_ERROR_MESSAGE_LEN) -> str:
    """Mask key/token/credential patterns while keeping diagnostic error text readable."""
    raw = str(text or "")
    for pattern, replacement in _PEM_BLOCK_PATTERNS:
        raw = pattern.sub(replacement, raw)
    cleaned = " ".join(raw.split())
    if not cleaned:
        return ""
    for pattern, replacement in _SECRET_VALUE_PATTERNS:
        cleaned = pattern.sub(replacement, cleaned)
    if len(cleaned) > max_len:
        cleaned = cleaned[: max_len - 3].rstrip() + "..."
    return cleaned


def exception_details(error: Exception, stage: str) -> dict:
    """Retain class, system codes, and key/token-sanitized exception message."""
    details: dict = {"stage": stage, "exception_type": type(error).__name__}
    for name in ("errno", "winerror"):
        value = getattr(error, name, None)
        if value is not None:
            details[name] = value
    message = sanitize_error_message(str(error))
    if message:
        details["message"] = message
    return details
