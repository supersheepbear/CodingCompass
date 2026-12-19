"""Same-SHA evidence records for probes, smoke, and the final release test."""

import json
import os
from pathlib import Path
import re

from .models import ValidationResult


def _safe_slug(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "-", str(text)).strip("-") or "cmd"


def evidence_path(records_dir: Path, sha: str, kind: str) -> Path:
    return Path(records_dir) / f"{sha}-{_safe_slug(kind)}.json"


def load_evidence(records_dir: Path, sha: str, kind: str) -> dict | None:
    path = evidence_path(records_dir, sha, kind)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if str(data.get("sha", "")).lower() != str(sha).lower():
        return None
    return data


def evidence_allows(records_dir: Path, sha: str, kind: str) -> bool:
    data = load_evidence(records_dir, sha, kind)
    return bool(data and data.get("status") == "PASS")


def _write_record(records_dir: Path, result: ValidationResult) -> Path:
    records_dir = Path(records_dir)
    records_dir.mkdir(parents=True, exist_ok=True)
    path = evidence_path(records_dir, result.sha, result.kind)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(result.as_dict(), indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)
    return path


def find_record_for_sha(records_dir: Path, sha: str) -> list[dict]:
    """Return every evidence record matching the full SHA (for report paths)."""
    records = []
    directory = Path(records_dir)
    if not directory.is_dir():
        return records
    for path in sorted(directory.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if str(data.get("sha", "")).lower() == str(sha).lower():
            data["record"] = str(path)
            records.append(data)
    return records
