"""Shared post-turn commit policy for worker backends."""

import json
import re
import subprocess
from pathlib import Path

_CONVENTIONAL = re.compile(
    r"^(feat|fix|docs|refactor|test|chore|perf|style)(\([^)]*\))?!?: .{3,}"
)
START_DIRTY_FILENAME = "start_dirty.json"
# Groups whose workers must not change the repo: no auto-commit, and Claude seats get a read-only worktree.
READ_ONLY_GROUPS = frozenset({"review", "roundtable", "investigation"})
READ_ONLY_TASK_ROLES = frozenset({
    "reviewer", "pre_reviewer", "architecture_reviewer", "roundtable", "investigation",
    "repair_diagnose", "repair_synthesis", "pr_writer",
})
RUNNER_GUARD_PATHS: tuple[str, ...] = (
    ".agents/hooks.json",
    ".agents/guard_refcount.json",
    ".agents/.guard_refcount.lock",
    ".commandcode/settings.local.json",
)
_C_ESCAPES = {
    "a": b"\a",
    "b": b"\b",
    "f": b"\f",
    "n": b"\n",
    "r": b"\r",
    "t": b"\t",
    "v": b"\v",
    "\\": b"\\",
    '"': b'"',
}


def _norm_repo_path(path: str) -> str:
    norm = path.replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    return norm.lstrip("/")


def _unquote_git_path(raw: str) -> str:
    """Decode git porcelain C-style quoted paths (including UTF-8 octal escapes)."""
    s = raw.strip()
    if not (len(s) >= 2 and s[0] == '"' and s[-1] == '"'):
        return _norm_repo_path(s)
    inner = s[1:-1]
    out = bytearray()
    i = 0
    while i < len(inner):
        ch = inner[i]
        if ch == "\\" and i + 1 < len(inner):
            nxt = inner[i + 1]
            if nxt in _C_ESCAPES:
                out.extend(_C_ESCAPES[nxt])
                i += 2
                continue
            if i + 3 < len(inner) and all(c in "01234567" for c in inner[i + 1 : i + 4]):
                out.append(int(inner[i + 1 : i + 4], 8))
                i += 4
                continue
        out.extend(ch.encode("utf-8"))
        i += 1
    return _norm_repo_path(out.decode("utf-8", errors="replace"))


def parse_porcelain_entries(stdout: str) -> list[tuple[str, str, list[str]]]:
    """Parse `git status --porcelain` lines into (index_code, worktree_code, repo_paths)."""
    entries: list[tuple[str, str, list[str]]] = []
    for line in (stdout or "").splitlines():
        if len(line) < 4:
            continue
        x, y, raw_path = line[0], line[1], line[3:]
        if (x in ("R", "C") or y in ("R", "C")) and " -> " in raw_path:
            old_p, new_p = raw_path.split(" -> ", 1)
            paths = [_unquote_git_path(old_p), _unquote_git_path(new_p)]
        else:
            paths = [_unquote_git_path(raw_path)]
        paths = [p for p in paths if p]
        if paths:
            entries.append((x, y, paths))
    return entries


def _clear_start_dirty(turn_dir: Path) -> None:
    try:
        (turn_dir / START_DIRTY_FILENAME).unlink(missing_ok=True)
    except OSError:
        pass


def save_start_dirty(turn_dir: Path, snapshot: list[str] | dict) -> None:
    """Persist pre-existing dirty snapshot at turn start, or remove stale file when clean."""
    if not snapshot:
        _clear_start_dirty(turn_dir)
        return
    if isinstance(snapshot, dict):
        paths = sorted({_norm_repo_path(str(p)) for p in (snapshot.get("paths") or ()) if str(p).strip()})
        if not paths:
            _clear_start_dirty(turn_dir)
            return
        payload: object = {
            "version": int(snapshot.get("version") or 2),
            "paths": paths,
            "untracked": sorted({_norm_repo_path(str(p)) for p in (snapshot.get("untracked") or ()) if str(p).strip()}),
            "tracked": {
                _norm_repo_path(str(k)): v
                for k, v in (snapshot.get("tracked") or {}).items()
                if str(k).strip() and isinstance(v, dict)
            },
        }
    else:
        paths = sorted({_norm_repo_path(p) for p in snapshot if p})
        if not paths:
            _clear_start_dirty(turn_dir)
            return
        payload = paths
    try:
        (turn_dir / START_DIRTY_FILENAME).write_text(
            json.dumps(payload, ensure_ascii=False),
            encoding="utf-8",
        )
    except OSError:
        pass


def load_start_dirty_snapshot(turn_dir: Path | None) -> tuple[tuple[str, ...], dict[str, dict]]:
    """Load pre-existing dirty paths and tracked-file fingerprints recorded at turn start."""
    if not turn_dir:
        return (), {}
    path = Path(turn_dir) / START_DIRTY_FILENAME
    if not path.is_file():
        return (), {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return (), {}
    if isinstance(raw, list):
        return tuple(_norm_repo_path(str(item)) for item in raw if isinstance(item, str) and item.strip()), {}
    if isinstance(raw, dict):
        raw_paths = raw.get("paths")
        if not isinstance(raw_paths, list):
            return (), {}
        paths = tuple(_norm_repo_path(str(item)) for item in raw_paths if isinstance(item, str) and item.strip())
        tracked_raw = raw.get("tracked")
        tracked = (
            {
                _norm_repo_path(str(k)): v
                for k, v in tracked_raw.items()
                if isinstance(k, str) and k.strip() and isinstance(v, dict)
            }
            if isinstance(tracked_raw, dict)
            else {}
        )
        return paths, tracked
    return (), {}


def format_skipped_preexisting_warning(files: list[str]) -> str:
    """Format an actionable warning for pre-existing dirty tracked files modified again in a turn."""
    joined = ", ".join(files)
    return (
        f"Warning: 未自动提交本轮再次改动的既有脏文件：{joined}"
        "（原因：本轮开始前已有未提交改动，为避免混入既有改动而排除；"
        "处理：请主管核对 git diff 后手动提交或拆分）。"
    )


def extract_commit_message(response_text: str, fallback: str) -> str:
    """Use Receipt's Commit: line only when it is conventional message, else fallback."""
    for line in (response_text or "").splitlines():
        line_clean = line.strip().lstrip("-*# ").strip()
        if line_clean.lower().startswith("commit:"):
            val = re.sub(
                r"^[0-9a-fA-F]{7,40}\s+", "", line_clean[7:].strip().strip("`")
            )
            return val if _CONVENTIONAL.match(val) else fallback
    return fallback


_LIST_MARKER = re.compile(r"^[ \t]*(?:[-*+]|•|\d+[.、])\s*")
_READ_ONLY_LINE = re.compile(r"(?i)^(read[- ]?only|只读)")
_ALLOWED_WRITE_LABEL = re.compile(
    r"(?i)(allowed\s+(?:write|writes|path|paths)|允许(?:写入|改动|修改)?|只允许(?:改动|修改)?)"
)


_PLAUSIBLE_PATH = re.compile(r"^(?:/)?(?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+$")


def _plausible_path(token: str) -> bool:
    base = token.rstrip("/")
    return (
        not token.startswith("-")
        and bool(_PLAUSIBLE_PATH.fullmatch(base))
        and any(char.isalpha() for char in token)
    )


def _brief_file_candidates(line: str) -> list[str]:
    text = re.sub(r"`([^`]+)`", r" \1 ", line)
    text = _ALLOWED_WRITE_LABEL.sub("", text, count=1)
    for token in re.split(r"[：:—–。，,；;、（）()【】「」\s]+", text):
        if _plausible_path(token):
            return [token]
    return []


def _repo_relative_path(candidate: str, cwd: Path | None) -> str:
    if cwd is not None and Path(candidate).is_absolute():
        try:
            return Path(candidate).resolve().relative_to(cwd.resolve()).as_posix()
        except ValueError:
            parts = Path(candidate).parts
            for index in range(1, len(parts)):
                relative = Path(*parts[index:])
                if (cwd / relative).exists():
                    return relative.as_posix()
    return _norm_repo_path(candidate)


def brief_scope_patterns(turn_dir: Path | None, cwd: Path | None = None) -> tuple[str, ...] | None:
    """Return listed Files paths, or None when the brief has no usable ## Files section."""
    if turn_dir is None:
        return None
    try:
        brief = (Path(turn_dir) / "brief.md").read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return None
    from ..brief_rules import extract_brief_sections

    for name, section in extract_brief_sections(brief):
        if name.strip().lower() != "files":
            continue
        patterns: list[str] = []
        for line in section.partition("\n")[2].splitlines():
            stripped = _LIST_MARKER.sub("", line).strip()
            if not stripped or _READ_ONLY_LINE.search(stripped):
                continue
            for candidate in _brief_file_candidates(stripped):
                normalized = _repo_relative_path(
                    candidate.strip("`'\"()[]{}<>，。；：、,;:"), cwd
                )
                if normalized and normalized not in patterns:
                    patterns.append(normalized)
        return tuple(patterns) or None
    return None


def paths_within_brief_scope(paths: list[str], patterns: tuple[str, ...]) -> bool:
    """Return True when every changed path is a listed path or lies under a listed directory."""
    return all(any(_brief_pattern_matches(_norm_repo_path(path), pattern)
                   for pattern in patterns) for path in paths)


def _brief_pattern_matches(path: str, pattern: str) -> bool:
    pattern = _norm_repo_path(pattern).rstrip("/")
    if path == pattern or path.startswith(pattern + "/"):
        return True
    return "/" in pattern and not pattern.startswith("/") and path.endswith("/" + pattern)


def auto_commit(
    cwd: Path,
    run_dir: Path,
    turn_dir: Path,
    result_payload: dict,
    task_id: str,
    title: str | None,
    exclude: tuple[str, ...] = (),
) -> None:
    """提交写作轮次的改动，并打印一次结果；失败交由调用方报告。"""
    try:
        reason = _auto_commit(cwd, run_dir, turn_dir, result_payload, task_id, title, exclude)
    except (OSError, ValueError, subprocess.SubprocessError, RuntimeError) as exc:
        if isinstance(exc, subprocess.CalledProcessError):
            detail = (exc.stderr or exc.stdout or str(exc)).strip()
            reason = f"git {exc.cmd[1]} failed: {detail}"
        else:
            reason = f"auto-commit failed: {exc}"
        result_payload["status"] = "ERROR"
        result_payload["error"] = reason
        result_payload["auto_commit_failed"] = True
    outcome = (
        f"none ({' '.join(reason.split())})"
        if reason
        else result_payload["auto_commit"]
    )
    warn = result_payload.get("auto_commit_warning")
    print(f"auto-commit: {outcome}; {warn}" if warn else f"auto-commit: {outcome}", flush=True)


def _git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=check,
    )


def auto_commit_skip_reason(group: str | None, task_role: str | None) -> str | None:
    """Classify a run as read-only for both auto-commit and workspace sharing."""
    if isinstance(group, str) and group.strip().lower() in READ_ONLY_GROUPS:
        return f"group {group}"
    if isinstance(task_role, str) and task_role in READ_ONLY_TASK_ROLES:
        return f"task_role {task_role}"
    return None


def _auto_commit(
    cwd: Path,
    run_dir: Path,
    turn_dir: Path | None,
    result_payload: dict,
    task_id: str,
    title: str | None,
    exclude: tuple[str, ...],
) -> str | None:
    try:
        run_data = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "no run record"
    if reason := auto_commit_skip_reason(run_data.get("group"), run_data.get("task_role")):
        return reason

    partial_reply = (
        result_payload.get("status") == "PARTIAL"
        or "partial reply: missing Receipt Conclusion" in str(result_payload.get("error") or "")
    )
    if partial_reply:
        result_payload["receipt_incomplete"] = True
        result_payload["receipt_incomplete_note"] = "回执不全"

    status = _git(cwd, "status", "--porcelain", "-uall", check=False)
    if status.returncode and "not a git repository" in status.stderr:
        return "not a git repository"
    status.check_returncode()
    if not status.stdout.strip():
        return "no changes"

    start_paths, tracked_baseline = load_start_dirty_snapshot(turn_dir)
    excluded_set = {_norm_repo_path(p) for p in exclude} | set(start_paths)
    paths_to_add: list[str] = []
    seen_add: set[str] = set()
    commit_paths: list[str] = []
    seen_commit: set[str] = set()
    staged_excluded: list[str] = []
    current_dirty_paths: set[str] = set()

    def _add_unique(target: list[str], seen: set[str], value: str) -> None:
        if value not in seen:
            seen.add(value)
            target.append(value)

    for x, y, paths in parse_porcelain_entries(status.stdout):
        current_dirty_paths.update(paths)
        is_rename_or_copy = (x in ("R", "C") or y in ("R", "C")) and len(paths) == 2
        if is_rename_or_copy:
            old_p, new_p = paths
            if old_p in excluded_set and new_p in excluded_set:
                if x not in (" ", "?"):
                    staged_excluded.extend((old_p, new_p))
                continue
            if old_p not in excluded_set:
                _add_unique(commit_paths, seen_commit, old_p)
                if x not in ("R", "C"):
                    _add_unique(paths_to_add, seen_add, old_p)
            elif x not in (" ", "?"):
                staged_excluded.append(old_p)
            if new_p not in excluded_set:
                _add_unique(commit_paths, seen_commit, new_p)
                _add_unique(paths_to_add, seen_add, new_p)
            elif x not in (" ", "?"):
                staged_excluded.append(new_p)
            continue

        for p in paths:
            if p in excluded_set:
                if x not in (" ", "?"):
                    staged_excluded.append(p)
                continue
            _add_unique(commit_paths, seen_commit, p)
            # Already staged deletions (`D `) have no file on disk or in index for `git add`.
            if not (x == "D" and y == " "):
                _add_unique(paths_to_add, seen_add, p)

    still_dirty_tracked = sorted(p for p in tracked_baseline if p in current_dirty_paths)
    if still_dirty_tracked:
        from ..repair_diff import fingerprint_repo_paths

        now_fps = fingerprint_repo_paths(cwd, still_dirty_tracked)
        modified_again = [
            p
            for p in still_dirty_tracked
            if p in now_fps
            and (
                now_fps[p].get("wt_sha256") != tracked_baseline[p].get("wt_sha256")
                or now_fps[p].get("index_sha") != tracked_baseline[p].get("index_sha")
            )
        ]
        if modified_again:
            result_payload["auto_commit_skipped_preexisting_modified"] = modified_again
            result_payload["auto_commit_warning"] = format_skipped_preexisting_warning(modified_again)

    if not commit_paths:
        return "no changes after exclusions"

    if partial_reply:
        scope = brief_scope_patterns(turn_dir, cwd)
        if scope is None or not paths_within_brief_scope(commit_paths, scope):
            return "partial receipt without an exact brief Files scope"

    if paths_to_add:
        add_specs = [f":(literal,top){p}" for p in paths_to_add]
        _git(cwd, "add", "-A", "--", *add_specs)

    from line_limit import check_staged

    oversized = check_staged(cwd)
    if oversized:
        print(
            f"Warning: line-limit exceeded: {oversized}; committing anyway",
            end="; ",
            flush=True,
        )

    summary = result_payload.get("summary")
    if not isinstance(summary, dict):
        summary = {}
    did = (summary.get("did") or "").strip()
    fallback_msg = f"{task_id}: {(did or title or task_id)[:100]}"
    resp_text = result_payload.get("response") or ""
    commit_msg = extract_commit_message(resp_text, fallback_msg)
    if partial_reply and "回执不全" not in commit_msg:
        commit_msg = f"{commit_msg}（回执不全）"

    if staged_excluded:
        commit_specs = [f":(literal,top){p}" for p in commit_paths]
        _git(cwd, "commit", "--only", "-m", commit_msg, "--", *commit_specs)
    else:
        _git(cwd, "commit", "-m", commit_msg)
    result_payload["auto_commit"] = _git(cwd, "rev-parse", "HEAD").stdout.strip()
    return None
