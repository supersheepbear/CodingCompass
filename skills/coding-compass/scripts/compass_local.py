"""Read the local compass configuration shared by runtime consumers."""

from __future__ import annotations

import json
import sys
from pathlib import Path

_snapshot_notices: set[Path] = set()


class LocalConfigError(ValueError):
    """The selected local configuration is present but unusable."""


def _home_path(home: Path | None) -> Path:
    return Path(home) if home is not None else Path.home()


def _config_paths(home: Path) -> tuple[Path, Path, Path]:
    config_dir = home / ".config" / "compass"
    return (
        config_dir / "local.json",
        config_dir / "legacy-local.json",
        home / ".local" / "lib" / "compass" / "local-required",
    )


def load_local_config(home: Path | None = None) -> dict:
    """Return the selected local document, an empty dict when none exists.

    The main file wins as a whole; only a completely absent main file falls
    back to the installation snapshot. A present but broken document raises
    LocalConfigError instead of pretending no configuration exists.
    """
    home_path = _home_path(home)
    main, legacy, marker = _config_paths(home_path)
    if main.is_file():
        selected, name = main, "local.json"
    elif legacy.is_file():
        selected, name = legacy, "legacy-local.json"
    elif marker.is_file():
        raise LocalConfigError(
            "installed local configuration is missing: local.json and legacy-local.json are absent"
        )
    else:
        return {}
    try:
        text = selected.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise LocalConfigError(f"cannot read {name}") from exc
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise LocalConfigError(f"invalid JSON in {name}") from exc
    if not isinstance(data, dict):
        raise LocalConfigError(f"{name} root must be an object")
    version = data.get("schema_version")
    if type(version) is not int or version != 1:
        raise LocalConfigError(f"{name} schema_version must be integer 1")
    # Report each HOME once per process without caching configuration contents.
    if selected == legacy and legacy not in _snapshot_notices:
        print("compass: 仍在快照模式，正在使用 legacy-local.json；请恢复 local.json 主配置。",
              file=sys.stderr)
        _snapshot_notices.add(legacy)
    return data


def local_path(value: str, home: Path) -> Path:
    """Expand an absolute or ``~/`` path against the given home only."""
    home_path = _home_path(home)
    if not isinstance(value, str) or not value.strip():
        raise LocalConfigError("local path must be a non-empty string")
    text = value.strip()
    if text.startswith("~/"):
        return home_path / text[2:]
    path = Path(text)
    if path.is_absolute():
        return path
    raise LocalConfigError("local path must be absolute or start with ~/")

def session_plan_dir(session_id: str, *, home: Path | None = None) -> Path:
    """Return the fixed per-session plan folder."""
    return _home_path(home) / ".agent-runs" / "_plans" / str(session_id)
