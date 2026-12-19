"""One-line warning when a second review seat runs another whole-module test set."""

import json
import re
import shlex
from pathlib import Path

_WHOLE_SET_WARNING = (
    "同一场正式审查里已有席位在跑改动模块的整组测试；"
    "整组测试只安排一席，这一席请改跑定向测试或反例探针"
)
_VALUE_FLAGS = frozenset({
    "-k", "-m", "-p", "-c", "-n", "-o", "-W", "-r",
    "--deselect", "--ignore", "--ignore-glob", "--rootdir", "--confcutdir",
    "--junitxml", "--junit-prefix", "--maxfail", "--tb", "--show-capture",
    "--timeout", "--cov", "--cov-report", "--log-level", "--log-cli-level",
    "--log-file", "--basetemp", "--import-mode", "--override-ini",
    "--durations", "--durations-min",
})
_COMMAND_STOP = re.compile(r"[`\n;]|&&|\|\|")


def _pytest_segments(text: str) -> list[str]:
    """Return the argument tails of pytest invocations in a brief."""
    return [segment for match in re.finditer(r"(?<![\w.-])pytest\b", text, re.I)
            for segment in [_COMMAND_STOP.split(text[match.end():], maxsplit=1)[0]]]


def _whole_module_targets(segment: str) -> list[str]:
    """Return positional pytest targets that point at a directory/module."""
    try:
        tokens = shlex.split(segment, posix=True)
    except ValueError:
        return []
    targets: list[str] = []
    skip_next = False
    for token in tokens:
        if skip_next:
            skip_next = False
            continue
        if token.startswith("-"):
            skip_next = token in _VALUE_FLAGS
            continue
        value = token.split("=", 1)[0]
        if not value or "://" in value or "::" in value:
            continue
        if Path(value).suffix or Path(value).name == "conftest.py":
            continue
        targets.append(value.rstrip("/"))
    return targets


def whole_module_test_targets(text: str) -> list[str]:
    """Return whole-module test targets mentioned in a brief, if any."""
    targets: list[str] = []
    for segment in _pytest_segments(text):
        for target in _whole_module_targets(segment):
            if target not in targets:
                targets.append(target)
    return targets


def _read_seat_brief(run_dir: Path) -> str:
    turns = (
        sorted(
            (path for path in (run_dir / "turns").glob("[0-9][0-9][0-9]") if path.is_dir()),
            key=lambda path: path.name,
        )
        if (run_dir / "turns").is_dir()
        else []
    )
    for turn in reversed(turns):
        brief = turn / "brief.md"
        if brief.is_file():
            try:
                return brief.read_text(encoding="utf-8")
            except OSError:
                continue
    brief = run_dir / "brief.md"
    if brief.is_file():
        try:
            return brief.read_text(encoding="utf-8")
        except OSError:
            return ""
    return ""


def _load_activity(
    runs_dir: Path,
    activity_id: str | None,
    ticket: str | None,
    review_m: int | None,
    risk: str | None,
) -> dict | None:
    """Load the one activity named by id, or the one matching ticket and sequence."""
    root = Path(runs_dir) / "_review_activities"
    if activity_id is not None:
        path = root / f"{activity_id}.json"
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return None
        return data if isinstance(data, dict) else None
    if not ticket or review_m is None:
        return None
    matches: list[dict] = []
    try:
        paths = sorted(root.glob("*.json"))
    except OSError:
        return None
    for path in paths:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            continue
        if not isinstance(data, dict):
            continue
        sequence = data.get("review_sequence") or {}
        if data.get("ticket") != ticket or sequence.get("m") != review_m:
            continue
        if risk is not None and data.get("risk") != risk:
            continue
        matches.append(data)
    return matches[0] if len(matches) == 1 else None


def duplicate_whole_module_test_warning(
    runs_dir: Path,
    activity_id: str | None = None,
    current_run_id: str = "",
    prompt: str = "",
    *,
    ticket: str | None = None,
    review_m: int | None = None,
    risk: str | None = None,
) -> str | None:
    """Warn when another seat of this activity already runs a whole-module test set."""
    if not whole_module_test_targets(prompt):
        return None
    activity = _load_activity(Path(runs_dir), activity_id, ticket, review_m, risk)
    slots = activity.get("slot_runs") if isinstance(activity, dict) else None
    if not isinstance(slots, dict):
        return None
    for slot in slots.values():
        run_id = slot.get("run_id") if isinstance(slot, dict) else None
        if not isinstance(run_id, str) or not run_id or run_id == current_run_id:
            continue
        if whole_module_test_targets(_read_seat_brief(Path(runs_dir) / run_id)):
            return _WHOLE_SET_WARNING
    return None
