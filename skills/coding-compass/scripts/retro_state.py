"""Shared merge-counter state, periodic-retro due checks, and skip/block markers.

The CLI reads and writes this state under the runs folder; the guard hook uses the
same functions to decide whether the next spawn or ship must wait for a retro.
"""

import json
import os
import uuid
from datetime import UTC, datetime
from pathlib import Path

DEFAULT_EVERY_MERGED = 8
COUNTER_SCHEMA_VERSION = 1
RETRO_INTERVAL_SECONDS = 24 * 3600
REMINDER_TEMPLATE = "已合并 {count} 张，该复盘了：见 manual/process-qe.md 的定期复盘"


def counter_path(runs_dir: Path) -> Path:
    return Path(runs_dir).expanduser().resolve() / "_retro" / "counter.json"


def read_counter(runs_dir: Path) -> dict:
    """Return the counter document; missing or unusable files read as empty state."""
    path = counter_path(runs_dir)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def write_counter(runs_dir: Path, payload: dict) -> None:
    """Replace the counter document atomically through a same-directory temp file."""
    path = counter_path(runs_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".counter.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    try:
        tmp.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def now_iso() -> str:
    return datetime.now(UTC).isoformat()


def threshold_from_config(config: dict | None) -> int:
    """Return retro.every_merged, defaulting to 8; raise ValueError on a bad value."""
    retro = (config or {}).get("retro")
    if retro is None:
        return DEFAULT_EVERY_MERGED
    if not isinstance(retro, dict):
        raise ValueError("retro must be an object")
    value = retro.get("every_merged", DEFAULT_EVERY_MERGED)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError("retro.every_merged must be an integer >= 0")
    return value


def _parse_stamp(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return stamp if stamp.tzinfo is not None else stamp.replace(tzinfo=UTC)


def ticket_repo_key(ticket: object) -> str | None:
    """Return the lowercased owner/repo part of an owner/repo#N ticket id."""
    if not isinstance(ticket, str):
        return None
    repo_part, sep, number = ticket.strip().partition("#")
    if not sep or not number.isdigit() or repo_part.count("/") != 1:
        return None
    owner, name = repo_part.split("/")
    if not owner or not name:
        return None
    return repo_part.casefold()


def repo_from_cwd(cwd: str | Path | None = None) -> str | None:
    """Resolve the current GitHub owner/repo from git's origin remote."""
    import git_remotes

    return git_remotes.resolve_git_github_repo(cwd or Path.cwd())


def repo_from_command(cmd: str, cwd: str | Path | None = None) -> str | None:
    """Resolve the repo from an explicit --cwd argument, else the session cwd."""
    import shlex

    base = Path(cwd).expanduser() if cwd else Path.cwd()
    target = base
    try:
        tokens = shlex.split(cmd)
    except ValueError:
        tokens = []
    for index, token in enumerate(tokens):
        value = None
        if token == "--cwd" and index + 1 < len(tokens):
            value = tokens[index + 1]
        elif token.startswith("--cwd="):
            value = token.split("=", 1)[1]
        if value:
            path = Path(value).expanduser()
            target = path if path.is_absolute() else base / path
            break
    return repo_from_cwd(target)


def _bare_ticket(entry: str) -> bool:
    text = entry.strip()
    number = text[1:] if text.startswith("#") else text
    return bool(number) and number.isdigit()


def _count(data: dict, repo: str | None = None) -> int:
    entries = data.get("merged_tickets")
    if not isinstance(entries, list):
        return 0
    target = repo.strip().casefold() if isinstance(repo, str) and repo.strip() else None
    if target is None:
        return sum(1 for entry in entries if isinstance(entry, str))
    count = 0
    for entry in entries:
        if not isinstance(entry, str):
            continue
        key = ticket_repo_key(entry)
        if key == target or (key is None and _bare_ticket(entry)):
            count += 1
    return count


def due_episode(
    data: dict, threshold: int, *, repo: str | None = None,
    now: datetime | None = None,
) -> tuple[str, str] | None:
    """Return (kind, signature) when a retro is due, else None.

    ``kind`` is "count" or "time"; ``signature`` names this due episode so the
    guard blocks it once and a skip only covers this episode.
    """
    if threshold <= 0:
        return None
    count = _count(data, repo)
    prefix = f"{repo.strip().casefold()}:" if isinstance(repo, str) and repo.strip() else ""
    if count >= threshold:
        return "count", f"count:{prefix}{threshold}:{count // threshold}"
    done = _parse_stamp(data.get("done_at"))
    current = now or datetime.now(UTC)
    if done is not None and count >= 1:
        elapsed = (current - done).total_seconds()
        if elapsed >= RETRO_INTERVAL_SECONDS:
            days = int(elapsed // RETRO_INTERVAL_SECONDS)
            return "time", f"time:{prefix}{data.get('done_at')}:{days}"
    return None


def is_suppressed(data: dict, signature: str) -> bool:
    """Return True when this due episode was already blocked once or skipped."""
    return data.get("block_signature") == signature or data.get("skip_signature") == signature


def mark_blocked(runs_dir: Path, signature: str, *, at: str | None = None) -> None:
    """Remember that this due episode has already blocked one decision command."""
    stamp = at or now_iso()
    data = read_counter(runs_dir)
    write_counter(
        runs_dir,
        {**data, "updated_at": stamp, "blocked_at": stamp, "block_signature": signature},
    )


def mark_skip(runs_dir: Path, reason: str, signature: str, *, at: str | None = None) -> dict:
    """Record an explicit skip reason with the due episode it covers."""
    stamp = at or now_iso()
    data = read_counter(runs_dir)
    payload = {
        **data,
        "schema_version": COUNTER_SCHEMA_VERSION,
        "updated_at": stamp,
        "skip_at": stamp,
        "skip_reason": reason,
        "skip_signature": signature,
    }
    write_counter(runs_dir, payload)
    return payload


def clear_suppression(data: dict) -> dict:
    """Return the counter without block/skip markers so a fresh cycle starts clean."""
    cleaned = dict(data)
    for key in ("blocked_at", "block_signature", "skip_at", "skip_reason", "skip_signature"):
        cleaned.pop(key, None)
    return cleaned
