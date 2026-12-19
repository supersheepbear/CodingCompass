"""Small-change reuse check for the ship review gate."""

from datetime import datetime
from pathlib import Path

from .ship_git import run_git

SMALL_CHANGE_MAX_LINES = 300
SMALL_CHANGE_MAX_SUBPACKAGES = 3
_TEST_OR_TOOL_DIRS = {"tests", "test", "benchmarks"}
_DOC_DIRS = {"docs"}


def _is_ancestor(repo_path: Path | None, anc_sha: str, desc_sha: str) -> bool | None:
    res = run_git(repo_path, "merge-base", "--is-ancestor", anc_sha, desc_sha) if anc_sha and desc_sha else None
    if res is None or res.returncode not in (0, 1):
        return None
    return res.returncode == 0


def review_time(value) -> float | None:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return parsed.timestamp() if parsed.tzinfo else None
    except (TypeError, ValueError, AttributeError):
        return None


def fail_at_or_after(fail_turn: dict, pass_turn: dict) -> bool:
    """True when the FAIL ended at or after the PASS; missing explicit end times block reuse."""
    fail_end = review_time(fail_turn.get("ended_at"))
    pass_end = review_time(pass_turn.get("ended_at"))
    if fail_end is None or pass_end is None:
        return True
    return fail_end >= pass_end


def fail_on_or_after(fail_turn: dict, pass_turn: dict, old_sha: str) -> bool:
    """True when the FAIL shares the PASS commit or ended at/after the PASS."""
    return _sha_matches(fail_turn.get("head_sha"), old_sha) or fail_at_or_after(fail_turn, pass_turn)


def seats_with_fail_at_or_after(by_seat: dict, pass_turn: dict, old_sha: str) -> set:
    """Seats whose FAIL is on the PASS commit or ended at/after the PASS."""
    return {seat for seat, runs in by_seat.items()
            if any(fail_on_or_after(t, pass_turn, old_sha)
                   for s in runs for t in s["turns"] if t["explicit_fail"])}


def is_test_only_small_change(repo_path: Path | None, old_sha: str, head_sha: str) -> bool:
    """Check via git that old_sha..head_sha touched only test directories within the line cap."""
    if _is_ancestor(repo_path, old_sha, head_sha) is not True:
        return False
    ns = run_git(repo_path, "diff", "--name-status", "-z", "--no-renames", old_sha, head_sha)
    if ns is None or ns.returncode != 0:
        return False
    tokens = [tok for tok in ns.stdout.split("\0") if tok != ""]
    if not tokens or len(tokens) % 2 != 0:
        return False
    for i in range(0, len(tokens), 2):
        path = Path(tokens[i + 1])
        if not (path.name.startswith("test_") and path.name.endswith(".py")):
            return False
        if not any(part in _TEST_OR_TOOL_DIRS for part in path.parts[:-1]):
            return False
    num = run_git(repo_path, "diff", "--numstat", "-z", "--no-renames", old_sha, head_sha)
    if num is None or num.returncode != 0:
        return False
    total_lines = 0
    for record in num.stdout.split("\0"):
        if not record:
            continue
        parts = record.split("\t", 2)
        if len(parts) < 3 or not parts[0].isdigit() or not parts[1].isdigit():
            return False
        total_lines += int(parts[0]) + int(parts[1])
        if total_lines > SMALL_CHANGE_MAX_LINES:
            return False
    return True


def _same_baseline(left: str | None, right: str | None) -> bool:
    left, right = (left or "").strip().lower(), (right or "").strip().lower()
    if not left or not right:
        return False
    return left == right or (len(left) >= 7 and right.startswith(left)) or (
        len(right) >= 7 and left.startswith(right))


def _sha_matches(recorded: str | None, commit_sha: str | None) -> bool:
    rec = (recorded or "").strip().lower()
    if not rec:
        return False
    if not commit_sha:
        return True
    cur = commit_sha.strip().lower()
    return rec == cur or (len(rec) >= 7 and cur.startswith(rec)) or (len(cur) >= 7 and rec.startswith(cur))


def _passed_at(session: dict, old_sha: str, baseline: str | None) -> bool:
    turns = [turn for turn in session["turns"] if _sha_matches(turn["head_sha"], old_sha)]
    if not turns:
        return False
    last = max(turns, key=lambda turn: (turn["timestamp"], turn["tie_rank"]))
    return last["passed"] and _same_baseline(last.get("baseline"), baseline)


def _old_full_pass(groups, by_seat, old_sha: str, baseline: str | None) -> bool:
    for key, (_seat, need) in groups.items():
        passed = sum(1 for session in by_seat[key] if _passed_at(session, old_sha, baseline))
        if passed < need:
            return False
    return True


def is_test_only_reuse(
    session: dict, old_sha: str, head_sha: str, repo_path: Path | None,
    head_executor_baselines: list[str | None], groups, by_seat,
    is_after_fail,
) -> bool:
    """Check whether an old full-pass session can be reused after a test-only delta."""
    if not head_executor_baselines or not is_after_fail(session["latest"], session["last_fail_end"]):
        return False
    baseline = session["latest"].get("baseline")
    if not any(_same_baseline(baseline, b) for b in head_executor_baselines):
        return False
    if not _old_full_pass(groups, by_seat, old_sha, baseline):
        return False
    return is_test_only_small_change(repo_path, old_sha, head_sha)


def is_small_change(repo_path: Path | None, old_sha: str, head_sha: str) -> bool:
    """Mechanically check via git whether old_sha..head_sha qualifies as a small change."""
    if _is_ancestor(repo_path, old_sha, head_sha) is not True:
        return False
    ns = run_git(repo_path, "diff", "--name-status", "-z", "--no-renames", old_sha, head_sha)
    if ns is None or ns.returncode != 0:
        return False
    tokens = [tok for tok in ns.stdout.split("\0") if tok != ""]
    if len(tokens) % 2 != 0:
        return False
    production_directories: set[str] = set()
    for i in range(0, len(tokens), 2):
        path = tokens[i + 1]
        directories = Path(path).parts[:-1]
        is_test_or_tool = any(part in _TEST_OR_TOOL_DIRS for part in directories)
        is_document = any(part in _DOC_DIRS for part in directories)
        if tokens[i].startswith("A") and not is_test_or_tool:
            return False
        if not is_test_or_tool and not is_document:
            production_directories.add(Path(path).parent.as_posix())
    if len(production_directories) > SMALL_CHANGE_MAX_SUBPACKAGES:
        return False

    num = run_git(repo_path, "diff", "--numstat", "-z", "--no-renames", old_sha, head_sha)
    if num is None or num.returncode != 0:
        return False
    total_lines = 0
    for record in num.stdout.split("\0"):
        if not record:
            continue
        parts = record.split("\t", 2)
        if len(parts) < 3 or not parts[0].isdigit() or not parts[1].isdigit():
            return False
        total_lines += int(parts[0]) + int(parts[1])
        if total_lines > SMALL_CHANGE_MAX_LINES:
            return False
    return True
