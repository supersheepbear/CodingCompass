"""Ticket specifier parsing, label formatting, and duration timeout parsing."""

import os
import re


def parse_ticket(ticket_str: str) -> dict | None:
    """Parse and validate an 'owner/repo#N' ticket specifier per GitHub naming rules.

    Returns dict with repo, number (positive int), and source='explicit', or None if invalid.
    """
    if not isinstance(ticket_str, str):
        return None
    ticket_str = ticket_str.strip()
    if "#" not in ticket_str or "/" not in ticket_str:
        return None
    repo_part, sep, num_part = ticket_str.partition("#")
    if not num_part.isdigit() or num_part.startswith("0"):
        return None
    try:
        num = int(num_part)
        if num <= 0:
            return None
    except ValueError:
        return None

    owner_repo = repo_part.split("/")
    if len(owner_repo) != 2:
        return None
    owner, repo = owner_repo

    # Validate owner: 1-39 chars, alphanumeric or single hyphens, no start/end hyphen
    if not re.match(r"^[a-zA-Z0-9](?:[a-zA-Z0-9]|-(?=[a-zA-Z0-9])){0,38}$", owner):
        return None

    # Validate repo: 1-100 chars, alphanumeric, period, hyphen, underscore; not '.' or '..'
    if repo in (".", "..") or not re.match(r"^[a-zA-Z0-9_.-]{1,100}$", repo):
        return None

    return {
        "repo": f"{owner}/{repo}",
        "number": num,
        "source": "explicit",
    }


def format_ticket_labels(ticket_links: list | None) -> list[str]:
    """Format ticket link dicts as 'repo#number' strings."""
    return [
        f"{t['repo']}#{t['number']}"
        for t in (ticket_links or [])
        if isinstance(t, dict) and "repo" in t and "number" in t
    ]


def parse_timeout(val: str | None) -> float | None:
    """Parse duration string (e.g. '30s', '90m', '2h', or raw float seconds)."""
    if not val:
        return None
    val = val.strip().lower()
    if val.endswith("s"):
        return float(val[:-1])
    if val.endswith("m"):
        return float(val[:-1]) * 60.0
    if val.endswith("h"):
        return float(val[:-1]) * 3600.0
    return float(val)


SHORT_TITLE_LIMIT = 8


class TitleError(ValueError):
    """A run title or review argument cannot produce a usable title."""


def _contains_cjk(text: str) -> bool:
    return any("\u3400" <= char <= "\u9fff" or "\uf900" <= char <= "\ufaff" for char in text)


def _utf8_read_as_gbk(text: str) -> bool:
    try:
        recovered = text.encode("gbk").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return False
    return recovered != text and _contains_cjk(recovered)


def has_bad_encoding(text: str | None) -> bool:
    """Detect lossy text that reached argv after a wrong code-page decode."""
    if not isinstance(text, str):
        return False
    if "\ufffd" in text:
        return True
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return True
    return _utf8_read_as_gbk(text)


def require_clean_text(value: str | None, label: str) -> None:
    if value is None:
        return
    if not isinstance(value, str):
        raise TitleError(f"{label} must be text")
    if has_bad_encoding(value):
        raise TitleError(
            f"{label} contains U+FFFD, invalid UTF-8, or UTF-8/GBK mojibake; resend it as UTF-8 "
            "(set PYTHONIOENCODING=utf-8 or pass a UTF-8 file) instead of a lossy code page"
        )


def short_title(text: str | None, limit: int = SHORT_TITLE_LIMIT) -> str:
    """Trim outer whitespace and keep at most `limit` Unicode characters."""
    return (text or "").strip()[:limit]


def effective_group(group: str | None, nested: bool = False) -> str:
    name = (group or "").strip().lower()
    return name or ("smoke" if nested else "")


def parse_review_sequence(value: str | None) -> tuple[int, int] | None:
    if value is None or not str(value).strip():
        return None
    match = re.fullmatch(r"\s*(\d+)\s*/\s*(\d+)\s*", str(value))
    if not match:
        raise TitleError("--review must be k/m (for example 1/2)")
    index, total = int(match.group(1)), int(match.group(2))
    if total < 1 or index < 1 or index > total:
        raise TitleError("--review requires 1 <= k <= m and m >= 1")
    return index, total


def validate_run_title_inputs(
    group: str | None,
    explicit_title: str | None,
    new_ticket: str | None,
    review_value: str | None,
    nested: bool = False,
    replaces_seat: str | None = None,
) -> tuple[str, tuple[int, int] | None]:
    """Validate raw argv title inputs before any ticket or process side effect."""
    run_group = effective_group(group, nested=nested)
    review = parse_review_sequence(review_value)
    if review and run_group != "review":
        raise TitleError("--review is only valid with --group review")
    if run_group == "review" and new_ticket:
        raise TitleError("--group review reviews an existing ticket; use --ticket, not --new-ticket")
    if isinstance(replaces_seat, str) and replaces_seat.strip():
        if run_group != "review":
            raise TitleError("--replaces-seat is only valid with --group review")
        seat_val = replaces_seat.strip()
        agent_part, sep, model_part = seat_val.partition("/")
        if not sep or not agent_part.strip() or not model_part.strip():
            raise TitleError(f"--replaces-seat must be 'agent/model', got '{seat_val}'")
    require_clean_text(explicit_title, "--title")
    require_clean_text(new_ticket, "--new-ticket")
    return run_group, review


def choose_short_title(
    explicit_title: str | None,
    ticket_links: list[dict] | None = None,
    new_ticket: str | None = None,
    fetch_title=None,
) -> str:
    """Explicit --title wins, then --new-ticket, then the first linked ticket title."""
    if explicit_title and explicit_title.strip():
        require_clean_text(explicit_title, "--title")
        return short_title(explicit_title)
    if new_ticket and new_ticket.strip():
        require_clean_text(new_ticket, "--new-ticket")
        return short_title(new_ticket)
    links = ticket_links or []
    if links:
        link = links[0]
        title = fetch_title(link.get("repo", ""), link.get("number", 0)) if fetch_title else ""
        if title and title.strip():
            require_clean_text(title, "ticket title")
            return short_title(title)
    return ""


def resolve_short_title(args, ticket_links=None, fetch_title=None) -> str:
    run_group = effective_group(
        getattr(args, "group", None),
        nested=bool(os.environ.get("AGY_TASK_RUN_ID")),
    )
    links = None if run_group == "review" else ticket_links
    short = getattr(args, "_title_short", "") or choose_short_title(
        getattr(args, "title", None), links, getattr(args, "new_ticket", None), fetch_title
    )
    if not short:
        short = short_title(getattr(args, "id", None))
    require_clean_text(short, "run title")
    return short or "run"


def format_run_title(
    group: str | None,
    short: str,
    ticket_number: int | None = None,
    review: tuple[int, int] | None = None,
) -> str:
    """Build the display title from a group, short name, and primary ticket."""
    run_group = (group or "").strip().lower()
    short = (short or "").strip()
    if short:
        require_clean_text(short, "run title")
    if run_group == "review":
        if ticket_number is None:
            raise TitleError("review runs require --ticket owner/repo#N")
        title = f"审查 #{ticket_number}"
        if review and review[1] > 1:
            title += f" ({review[0]}/{review[1]})"
        return title
    if not short:
        raise TitleError("no short run title available; pass --title or link a ticket with a title")
    if run_group == "investigation":
        return f"调查：{short}"
    if run_group == "smoke":
        return f"冒烟：{short}"
    if ticket_number is not None:
        return f"#{ticket_number} {short}"
    return short
