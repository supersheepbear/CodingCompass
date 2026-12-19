"""Model-availability cache (24h TTL) and startup error detection for agy accounts."""

from collections.abc import Iterator
from contextlib import contextmanager
import errno
import json
import os
from pathlib import Path
import time
import uuid

MODEL_UNAVAILABLE_TTL_SEC = 24 * 3600
MODEL_UNAVAILABLE_MARKERS = (
    "--effort is not supported for model",
    "is not recognized as a known model",
)


class ModelAccountUnavailable(RuntimeError):
    """Raised when all candidate accounts in the tier(s) lack the requested model."""


def diagnostic_error_text(value) -> str:
    """Read diagnostic fields only; never inspect response/assistant text."""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return " ".join(diagnostic_error_text(item) for item in value)
    if isinstance(value, dict):
        return " ".join(
            diagnostic_error_text(value[key])
            for key in ("error", "error_details", "errors", "message", "code", "status", "reason", "details")
            if key in value
        )
    return ""


def is_model_unavailable_error(
    exit_code: int,
    error_msg: str | None = None,
    stderr_text: str | None = None,
    result_payload: dict | None = None,
) -> bool:
    """Detect an agy startup failure caused by an account lacking the requested model."""
    if exit_code == 0:
        return False
    diagnostics = {key: (result_payload or {}).get(key) for key in ("error", "error_details", "errors")}
    sources = (stderr_text or "", diagnostic_error_text(error_msg), diagnostic_error_text(diagnostics))
    signals = " ".join(sources).lower()
    if not signals.strip():
        return False
    return any(marker in signals for marker in MODEL_UNAVAILABLE_MARKERS)


def cache_path_for(runs_dir: Path | None = None) -> Path:
    """Return path to the shared 24h model-unavailability cache file under runs_dir."""
    from .run_folders import get_default_runs_dir

    base = (Path(runs_dir) if runs_dir is not None else get_default_runs_dir()).expanduser().resolve()
    return base / "_cache" / "agy_model_unavailable.json"


@contextmanager
def _cache_mutex(cache_file: Path) -> Iterator[None]:
    cache_file.parent.mkdir(parents=True, exist_ok=True)
    lock_path = cache_file.with_suffix(".lock")
    with lock_path.open("a+b") as stream:
        if os.name == "nt":
            import msvcrt

            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            if os.name == "nt":
                stream.seek(0)
                try:
                    msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError as exc:
                    if exc.errno not in (errno.EACCES, errno.EINVAL):
                        raise


def _entry_recorded_at(entry) -> float | None:
    if isinstance(entry, (int, float)) and not isinstance(entry, bool):
        return float(entry)
    if isinstance(entry, dict):
        val = entry.get("recorded_at")
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            return float(val)
    return None


def _entry_expires_at(entry) -> float | None:
    if isinstance(entry, dict):
        val = entry.get("expires_at")
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            return float(val)
    return None


def _load_active_entries(cache_file: Path, now_ts: float) -> dict[str, dict[str, dict]]:
    if not cache_file.is_file():
        return {}
    try:
        raw = json.loads(cache_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    entries = raw.get("entries") if isinstance(raw, dict) else None
    if not isinstance(entries, dict):
        return {}
    cleaned: dict[str, dict[str, dict]] = {}
    for acct, models_map in entries.items():
        if not isinstance(acct, str) or not isinstance(models_map, dict):
            continue
        acct_norm = acct.strip().lower()
        if not acct_norm or acct_norm == "unknown":
            continue
        active_models: dict[str, dict] = {}
        for model_name, entry in models_map.items():
            if not isinstance(model_name, str) or not model_name.strip():
                continue
            recorded_at = _entry_recorded_at(entry)
            if recorded_at is None:
                continue
            expires_at = _entry_expires_at(entry)
            if expires_at is None and (now_ts - recorded_at) >= MODEL_UNAVAILABLE_TTL_SEC:
                continue
            if expires_at is not None and now_ts >= expires_at:
                continue
            reason = entry.get("reason", "") if isinstance(entry, dict) else ""
            cleaned_entry = {"recorded_at": recorded_at, "reason": str(reason)[:200]}
            if expires_at is not None:
                cleaned_entry["expires_at"] = expires_at
            active_models[model_name.strip().lower()] = cleaned_entry
        if active_models:
            cleaned[acct_norm] = active_models
    return cleaned


def get_unavailable_accounts_for_model(
    model: str | None,
    *,
    runs_dir: Path | None = None,
    now: float | None = None,
) -> set[str]:
    """Return normalized account keys marked unavailable for `model` within 24 hours."""
    if not model or not str(model).strip():
        return set()
    model_norm = str(model).strip().lower()
    now_ts = time.time() if now is None else float(now)
    cache_file = cache_path_for(runs_dir)
    if not cache_file.is_file():
        return set()
    entries = _load_active_entries(cache_file, now_ts)
    return {acct for acct, models_map in entries.items() if model_norm in models_map or "*" in models_map}


def record_model_unavailable(
    account: str | None,
    model: str | None,
    *,
    runs_dir: Path | None = None,
    reason: str = "",
    now: float | None = None,
    expires_at: float | None = None,
) -> bool:
    """Persist `(account, model)` as unavailable with a timestamp (24h TTL unless `expires_at`)."""
    acct_norm = str(account or "").strip().lower()
    model_norm = str(model or "").strip().lower()
    if not acct_norm or acct_norm == "unknown" or not model_norm:
        return False
    now_ts = time.time() if now is None else float(now)
    cache_file = cache_path_for(runs_dir)
    with _cache_mutex(cache_file):
        entries = _load_active_entries(cache_file, now_ts)
        record = {"recorded_at": now_ts, "reason": str(reason or "")[:200]}
        if expires_at is not None:
            record["expires_at"] = float(expires_at)
        entries.setdefault(acct_norm, {})[model_norm] = record
        payload = {"schema": 1, "ttl_seconds": MODEL_UNAVAILABLE_TTL_SEC, "entries": entries}
        pending = cache_file.with_name(f".{cache_file.name}.{uuid.uuid4().hex}.tmp")
        try:
            pending.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
            pending.replace(cache_file)
        finally:
            pending.unlink(missing_ok=True)
    return True
