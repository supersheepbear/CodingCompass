"""Validation rules and tier mappings for worker briefs."""

import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .decisions import record_decision

VAGUE_PHRASES = [
    "looks good",
    "look good",
    "looks fine",
    "look fine",
    "looks ok",
    "look ok",
    "works well",
    "work well",
    "works fine",
    "work fine",
    "works good",
    "work good",
    "看起来不错",
    "看起来挺好",
    "看起来正常",
    "感觉不错",
    "工作正常",
    "运行正常",
]

UNRESOLVED_MARKERS = [
    "TBD",
    "待定",
    "未决定",
]

TIER_MAP = {
    "轻": {"size": "small", "effort": "medium", "budget_sec": 600},
    "标准": {"size": "medium", "effort": "high", "budget_sec": 1200},
    "高级": {"size": "large", "effort": "high", "budget_sec": 1800},
}


def extract_brief_sections(brief: str) -> list[tuple[str, str]]:
    """Return section names and text after normalizing line endings."""
    brief = brief.replace("\r\n", "\n").replace("\r", "\n")
    matches = list(re.finditer(r"(?m)^[ \t]*##[ \t]+([^\n]+)(?:\n|\Z)", brief))
    sections = []
    for index, match in enumerate(matches):
        name = re.sub(r"[ \t]+#+[ \t]*$", "", match.group(1)).strip()
        end = matches[index + 1].start() if index + 1 < len(matches) else len(brief)
        sections.append((name, brief[match.start() : end]))
    return sections


def duplicate_heading_errors(brief: str) -> list[str]:
    """Reject each repeated constrained heading once in the rendered prompt."""
    constrained = {
        "Goal",
        "Why",
        "Current state",
        "Files",
        "Completion criteria",
        "Validation",
        "Interface contract",
    }
    names = [name for name, _ in extract_brief_sections(brief)]
    return [
        f"Duplicate constrained heading: ## {name}"
        for name in dict.fromkeys(names)
        if name in constrained and names.count(name) > 1
    ]


def validate_brief_rules(brief_text: str) -> list[str]:
    """Validate brief content beyond basic headings. Returns list of error strings."""
    errors = duplicate_heading_errors(brief_text)
    sections = dict(extract_brief_sections(brief_text))

    # 1. Baseline commit SHA in ## Current state
    if "Current state" in sections:
        curr_content = sections["Current state"].partition("\n")[2]
        if not re.search(r"\b[0-9a-fA-F]{7,40}\b", curr_content):
            errors.append(
                "Current state must contain a baseline commit SHA (7-40 hex characters)"
            )

    # 2. Vague criteria check in ## Completion criteria
    if "Completion criteria" in sections:
        crit_content = sections["Completion criteria"].partition("\n")[2]
        for phrase in VAGUE_PHRASES:
            if phrase.isascii():
                pattern = rf"(?i)\b{re.escape(phrase)}\b"
            else:
                pattern = re.escape(phrase)
            if re.search(pattern, crit_content):
                errors.append(
                    f"Completion criteria must be decidable from evidence (prohibited: '{phrase}')"
                )
                break

    # 3. Unresolved items check across all sections of brief
    for marker in UNRESOLVED_MARKERS:
        pattern = (
            rf"(?i)\b{re.escape(marker)}\b" if marker.isascii() else re.escape(marker)
        )
        match = re.search(pattern, brief_text)
        if match:
            line_no = brief_text.count("\n", 0, match.start()) + 1
            line_text = brief_text.splitlines()[line_no - 1].strip()
            errors.append(
                f"Brief cannot contain unresolved items (found: '{marker}')"
                f" at line {line_no}: {line_text}"
                "（若是引述，换个说法即可）"
            )
            break

    # 4. Invalid Tier directive check
    tier_match = re.search(r"(?m)^\s*Tier\s*:\s*(.+)$", brief_text)
    if tier_match:
        tier_val = tier_match.group(1).strip()
        if tier_val not in TIER_MAP:
            errors.append(
                f"Invalid tier '{tier_val}'. Must be one of: {', '.join(TIER_MAP.keys())}"
            )

    # 5. Validation section: reject breadth: full directive, require breadth: smallest
    if "Validation" in sections:
        val_content = sections["Validation"].partition("\n")[2]
        has_full_directive = bool(
            re.search(r"(?im)^\s*breadth\s*:\s*full\b", val_content)
        )
        has_smallest = bool(re.search(r"(?i)\bbreadth\s*:\s*smallest\b", val_content))
        if has_full_directive:
            errors.append(
                "Validation section cannot specify 'breadth: full' (the supervisor runs the full suite)"
            )
        elif not has_smallest:
            errors.append("Validation section must specify 'breadth: smallest'")

    return errors


def parse_tier(
    brief_text: str | None = None,
    tier_arg: str | None = None,
    size_arg: str | None = None,
) -> str:
    """Extract brief tier (轻, 标准, 高级). Defaults to '标准', or '轻' when size is small."""
    if tier_arg and str(tier_arg).strip():
        val = str(tier_arg).strip()
        if val in TIER_MAP:
            return val
        raise ValueError(
            f"Invalid tier '{val}'. Must be one of: {', '.join(TIER_MAP.keys())}"
        )

    if brief_text:
        m = re.search(r"(?m)^\s*Tier\s*:\s*(.+)$", brief_text)
        if m:
            val = m.group(1).strip()
            if val in TIER_MAP:
                return val

    if size_arg and str(size_arg).strip().lower() == "small":
        return "轻"

    return "标准"


def map_tier(tier: str) -> dict[str, Any]:
    """Map tier (轻, 标准, 高级) to size, effort, and budget_sec."""
    if tier not in TIER_MAP:
        raise ValueError(
            f"Unknown tier '{tier}'. Expected one of: {', '.join(TIER_MAP.keys())}"
        )
    return dict(TIER_MAP[tier])


def handle_tier_retry(
    task_id: str,
    run_dir: Path,
    runs_dir: Path,
    turn_dir: Path,
    current_turn: int,
    run_data: dict,
    result_payload: dict,
    run_json_path: Path | None,
    conv_id: str | None,
) -> tuple[bool, str]:
    """Handle automatic retry for 轻 tier runs ending in failure.

    Resumes once at effort high. Records retry in run.json while preserving conversation_id.
    """
    if run_data.get("tier_retried"):
        return False, ""

    if run_json_path and Path(run_json_path).is_file():
        try:
            disk_data = json.loads(Path(run_json_path).read_text(encoding="utf-8"))
            run_data.update(disk_data)
        except Exception:
            pass

    if conv_id and not run_data.get("conversation_id"):
        run_data["conversation_id"] = conv_id

    run_data["tier_retried"] = True
    run_data["effort"] = "high"
    retries = run_data.get("tier_retries", [])
    retries.append(
        {
            "turn": current_turn,
            "from_effort": "medium",
            "to_effort": "high",
            "ts": datetime.now(UTC).isoformat(),
            "status": result_payload.get("status", "FAILED"),
        }
    )
    run_data["tier_retries"] = retries

    if run_json_path:
        try:
            run_json_path.write_text(
                json.dumps(run_data, indent=2, ensure_ascii=False), encoding="utf-8"
            )
        except Exception:
            pass

    record_decision(
        runs_dir=runs_dir,
        kind="note",
        why=f"轻 tier failure retry: turn {current_turn} failed; retrying once at high effort",
        run_id=task_id,
    )

    continuation_prompt = "继续完成未完成的任务，先检查已有进度，避免重复执行。"
    return True, continuation_prompt
