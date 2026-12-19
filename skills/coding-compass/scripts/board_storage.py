"""Controlled JSON reads, atomic writes, and shared row reads for the progress board."""

import json
import os
from datetime import datetime
from pathlib import Path
import sys
import tempfile
from typing import Any

import compass_local


class BoardError(ValueError):
    """A controlled board error that should exit with status 1."""


STATUSES = ("进行中", "等你拍板", "排队")


def board_context(home: Path | None = None) -> tuple[Path | None, dict[str, str], str | None]:
    """Return (board root, ticket repositories, error); error is None when disabled."""
    try:
        config = compass_local.load_local_config(home)
    except compass_local.LocalConfigError as exc:
        return None, {}, f"本机进度板配置不可用：{exc}"
    section = config.get("board")
    if not isinstance(section, dict):
        return None, {}, None
    directory = section.get("directory")
    if not isinstance(directory, str) or not directory.strip():
        return None, {}, None
    base_home = Path(home) if home is not None else Path.home()
    try:
        root = compass_local.local_path(directory, base_home)
    except compass_local.LocalConfigError as exc:
        return None, {}, f"进度板目录不可用：{exc}"
    raw = section.get("ticket_repositories", {})
    repositories = {
        str(prefix): str(repo).strip()
        for prefix, repo in (raw.items() if isinstance(raw, dict) else ())
        if isinstance(repo, str) and repo.strip()
    }
    return root, repositories, None


def read_rows(
    home: Path | None = None, *, session_id: str | None = None, warn=None
) -> tuple[str, list[dict[str, Any]]]:
    """Read persisted rows, optionally limited to one supervisor session."""
    root, _repositories, error = board_context(home)
    if error is not None:
        return "error", []
    if root is None:
        return "unavailable", []
    notify = warn or (lambda message: sys.stderr.write(f"Warning: {message}\n"))
    rows: list[dict[str, Any]] = []
    for path in sorted((root / "data" / "rows").glob("*.json")):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            continue
        except (OSError, ValueError) as exc:
            notify(f"读进度板行 {path.name} 失败：{exc}")
            return "error", []
        if not isinstance(payload, dict):
            return "error", []
        if session_id is not None:
            if payload.get("owner_session") != session_id:
                continue
            payload = {**payload, "row_id": path.stem}
        rows.append(payload)
    return "ok", rows


def parse_due(value: Any) -> datetime | None:
    """Parse an ISO due time only when it carries an explicit timezone."""
    text = str(value or "").strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def load_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise BoardError(f"无法读取 {path.name}") from exc
    except ValueError as exc:
        raise BoardError(f"{path.name} 不是有效 JSON") from exc


def atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        written = load_json(path)
        if written != payload:
            raise BoardError(f"{path.name} 写入后校验不一致")
    except OSError as exc:
        raise BoardError(f"写入 {path.name} 失败：{exc}") from exc
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
