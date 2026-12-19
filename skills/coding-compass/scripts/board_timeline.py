"""Persist board stage timelines and derive stage/stall state for board.py."""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

from agy_task.run_folders import get_default_runs_dir

STAGE_NAMES = ("计划", "写代码", "审查", "完整测试", "开 PR", "合并")
STALL_HOURS = 5
_STAGE_HINTS = {
    0: ("计划", "设计", "方案", "spec", "plan"),
    1: ("写代码", "实现", "编码", "改代码", "code"),
    2: ("审查", "review", "复审", "预审"),
    3: ("完整测试", "全测", "测试", "test", "suite"),
    4: ("开 pr", "开pr", "pull request", "建 pr", "pr"),
    5: ("合并", "merge"),
}


def timeline_dir() -> Path:
    return get_default_runs_dir() / "_panel" / "board_timelines"


def _safe(text: str) -> str:
    cleaned = re.sub(r"[^0-9A-Za-z._-]+", "_", text).strip("_")
    return cleaned[:80] or "row"


def timeline_path(identity: tuple[str, int] | None, row_id: str) -> Path:
    if identity is not None:
        repo, number = identity
        parts = repo.split("/", 1)
        owner = _safe(parts[0].lower())
        name = _safe((parts[1] if len(parts) > 1 else "").lower())
        return timeline_dir() / f"{owner}__{name}__{number}.json"
    return timeline_dir() / f"row__{_safe(row_id)}.json"


def _read_items(path: Path, *, strict: bool) -> list[dict[str, Any]]:
    if not path.is_file():
        if strict and path.exists():
            raise OSError(f"无法读取时间线 {path.name}")
        return []
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        if strict:
            raise OSError(f"无法读取时间线 {path.name}") from exc
        return []
    if not isinstance(payload, list):
        if strict:
            raise OSError(f"时间线不是数组 {path.name}")
        return []
    return [item for item in payload if isinstance(item, dict)]


def load_timeline(
    identity: tuple[str, int] | None, row_id: str
) -> list[dict[str, Any]]:
    return _read_items(timeline_path(identity, row_id), strict=False)


def append_timeline(
    identity: tuple[str, int] | None, row_id: str, entry: dict[str, Any]
) -> Path:
    path = timeline_path(identity, row_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    items = _read_items(path, strict=True)
    items.append(entry)
    handle, temporary = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            json.dump(items, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return path


def _stage_text(row: dict[str, Any]) -> str:
    return str(row.get("stage") or "").strip().lower()


def stage_index(row: dict[str, Any]) -> int:
    explicit = str(row.get("stage_key") or "").strip()
    if explicit in STAGE_NAMES:
        return STAGE_NAMES.index(explicit)
    text = _stage_text(row)
    if not text:
        return 0
    for index in (5, 4, 3, 2, 1, 0):
        for hint in _STAGE_HINTS[index]:
            if hint in text:
                return index
    return 0


def stage_state(row: dict[str, Any]) -> list[dict[str, str]]:
    current = stage_index(row)
    result = []
    for index, name in enumerate(STAGE_NAMES):
        if index < current:
            state = "done"
        elif index == current:
            state = "now"
        else:
            state = "todo"
        result.append({"name": name, "state": state})
    return result


def _parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def stalled(row: dict[str, Any], now: datetime | None = None) -> bool:
    if str(row.get("live_status") or row.get("status") or "") not in ("进行中", "待命"):
        return False
    moment = now or datetime.now(UTC)
    reference = row.get("last_activity_at") or row.get("updated")
    parsed = _parse_time(reference)
    if parsed is None:
        return False
    return (moment - parsed).total_seconds() >= STALL_HOURS * 3600


def change_entry(
    before: dict[str, Any] | None,
    after: dict[str, Any],
    at: str,
) -> dict[str, Any] | None:
    old_status = str((before or {}).get("status") or "")
    new_status = str(after.get("status") or "")
    old_stage = str((before or {}).get("stage") or "")
    new_stage = str(after.get("stage") or "")
    if before is not None and old_status == new_status and old_stage == new_stage:
        return None
    parts = []
    if before is None:
        parts.append(f"建行：{new_status or '—'}")
    elif old_status != new_status:
        parts.append(f"状态：{old_status or '—'} → {new_status or '—'}")
    if old_stage != new_stage:
        parts.append(f"阶段：{old_stage or '—'} → {new_stage or '—'}")
    return {
        "at": at,
        "status": new_status,
        "stage": new_stage,
        "text": "；".join(parts),
    }
