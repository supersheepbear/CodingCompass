"""Validate and persist the per-run codex channel selection."""

from __future__ import annotations
import json
from pathlib import Path

from compass_local import load_local_config

CHANNELS = ("auto", "official", "relay")
RELAY_ALLOCATION_ERRORS = (
    "relay_capacity_full", "relay_lock_busy", "relay_allocation_failed",
)


def normalize(value: object) -> str | None:
    """Return a canonical channel name, or None when no option was supplied."""
    if value is None:
        return None
    cleaned = str(value).strip().lower()
    if cleaned not in CHANNELS:
        raise ValueError("--codex-channel must be auto, official, or relay")
    return cleaned


def local_default() -> str:
    """Read the machine-wide default channel, treating a missing key as auto."""
    data = load_local_config()
    if "codex_channel" not in data:
        return "auto"
    try:
        channel = normalize(data["codex_channel"])
    except ValueError:
        channel = None
    if channel is None:
        raise ValueError("codex_channel must be auto, official, or relay")
    return channel


def validate_agent(agent: str | None, channel: str | None) -> None:
    """Reject a channel option on any backend other than codex."""
    if channel is not None and (agent or "").strip().lower() != "codex":
        raise ValueError("--codex-channel only applies to codex")


def from_run_json(path: Path | None) -> str:
    """Read the saved channel from run.json; missing or invalid data means auto."""
    if path is None:
        return "auto"
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return "auto"
    try:
        return normalize(data.get("codex_channel")) or "auto" if isinstance(data, dict) else "auto"
    except ValueError:
        return "auto"


def reserve_existing_relay(profile: str, runs_dir: Path, task_id: str | None):
    """Reserve the saved relay profile when the list and per-profile cap allow it."""
    from .agent_config import get_agent_limits
    from .concurrency import RelayReservation
    reservation = RelayReservation(runs_dir, task_id)
    names = get_agent_limits("codex").get("profiles") or []
    try:
        reserved = reservation.pick(exclude=tuple(name for name in names if name != profile))
    except Exception:
        reservation.release()
        return None
    if reserved == profile:
        return reservation
    reservation.release()
    return None


def preflight_error(agent: str | None, channel: str | None) -> str | None:
    """Return a one-line refusal for an explicit channel that cannot run now."""
    if (agent or "").strip().lower() != "codex" or (channel or "auto") != "official":
        return None
    try:
        from .codex_failover import enabled
        return None if enabled() else "official_channel_requires_failover"
    except Exception:
        return "official_channel_requires_failover"


def seat_unavailable(error: str | None, stderr: str | None, processor, exit_code: int,
                     timed_out: bool, stdout: bytes | str | None = None) -> bool:
    """True when a failed codex child looks like a dead login, quota, or relay seat."""
    from .codex_failover import _api, _UNAVAILABLE_EXTRA, bounded_signal, codex_balance_exhausted
    if exit_code == 0 or timed_out:
        return False
    if getattr(processor, "quota_detected", False):
        return True
    if stdout is None:
        sf = getattr(processor, "stream_file", None)
        if sf and Path(sf).is_file():
            try:
                stdout = Path(sf).read_text(encoding="utf-8", errors="replace")
            except OSError:
                stdout = ""
    sup = _api().supervise
    events_text = " ".join(sup._event_messages(stdout))
    text = f"{error or ''} {stderr or ''} {events_text}"
    return codex_balance_exhausted(text) or bounded_signal(text, (*sup.SIGNALS, *_UNAVAILABLE_EXTRA))


def effective_profile(channel: str | None, profile: str | None) -> str | None:
    """Let the explicit channel choose the provider instead of a saved profile."""
    return None if (channel or "auto") != "auto" else profile


def resume_channel(run_json: Path, agent: str | None, requested: object) -> str | None:
    """Resolve and validate the channel for a resumed codex run."""
    channel = normalize(requested)
    if agent is not None:
        validate_agent(agent, channel)
    if (agent or "").strip().lower() != "codex":
        if agent is None:
            return channel or "auto"
        return None
    try:
        loaded = json.loads(run_json.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return channel or local_default()
    previous = normalize(loaded.get("codex_channel")) if isinstance(loaded, dict) else None
    return channel or previous or local_default()


def persist_channel(run_json: Path, chosen: str) -> None:
    """Write the resolved channel only after the resumed turn is allowed to start."""
    try:
        data = json.loads(run_json.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if not isinstance(data, dict) or data.get("codex_channel") == chosen:
        return
    data["codex_channel"] = chosen
    try:
        run_json.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass
