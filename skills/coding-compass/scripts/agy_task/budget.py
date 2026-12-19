"""Worker time budgets: default per size, and keeping run.json's budget_sec across turn syncs."""

import json
from pathlib import Path

from .tickets import parse_timeout

DEFAULT_BUDGET_SEC = {"small": 600, "medium": 1200, "large": 1800}
FALLBACK_BUDGET_SEC = 1200


def resolve_budget(budget: str | None, size: str | None) -> int:
    if budget:
        try:
            return int(parse_timeout(budget))
        except Exception:
            pass
    return DEFAULT_BUDGET_SEC.get(str(size or "").lower().strip(), FALLBACK_BUDGET_SEC)


def ensure_budget(run_json: Path, budget_sec: int | None) -> None:
    if budget_sec is None or not Path(run_json).is_file():
        return
    try:
        data = json.loads(Path(run_json).read_text(encoding="utf-8"))
        if data.get("budget_sec") is None:
            data["budget_sec"] = budget_sec
            Path(run_json).write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def extend_budget(run_dir: Path, extend_str: str) -> float:
    """Extend current budget of run by extend_str (e.g. '10m', '600s'). Returns new budget_sec."""
    ext_sec = parse_timeout(extend_str)
    if ext_sec is None or ext_sec <= 0:
        return 0.0
    rj = Path(run_dir) / "run.json"
    curr_budget = float(FALLBACK_BUDGET_SEC)
    data = {}
    if rj.is_file():
        try:
            data = json.loads(rj.read_text(encoding="utf-8"))
            if data.get("budget_sec") is not None:
                curr_budget = float(data["budget_sec"])
        except Exception:
            pass
    new_budget = curr_budget + ext_sec
    data["budget_sec"] = new_budget
    try:
        rj.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass
    return new_budget
