"""Generic project-configured self-check receipts and ship gate verification."""

import json
import re
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path

from .compass_config import load_compass_config_value, normalize_rel_path as _normalize_rel
from .heavy_job import DEFAULT_WAIT_MINUTES, HeavyLease, _lease_environment, run_child
from .repair_guard import RepairPhaseRefusal, enforce_heavy_repair_gate
from .ship_git import (
    get_git_branch_sha,
    get_git_cmd,
    get_git_common_dir,
    resolve_base_ref,
    write_commit_receipt,
)

NAME_PATTERN = re.compile(r"^[A-Za-z0-9._-]+$")
REQUIRED_RECEIPT_FIELDS = (
    "commit", "name", "ok", "exit_code", "command", "finished_at", "duration_s",
)


def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    pat = _normalize_rel(pattern)
    if pat.endswith("/"):
        pat += "**"
    out, i, n = ["^"], 0, len(pat)
    while i < n:
        ch = pat[i]
        if ch == "*":
            if i + 1 < n and pat[i + 1] == "*":
                i += 2
                if i < n and pat[i] == "/":
                    out.append("(?:.*/)?")
                    i += 1
                else:
                    out.append(".*")
                continue
            out.append("[^/]*")
        elif ch == "?":
            out.append("[^/]")
        else:
            out.append(re.escape(ch))
        i += 1
    out.append("$")
    return re.compile("".join(out))


def match_changed_paths(paths: list[str], patterns: list[str]) -> list[str]:
    """Return deduplicated paths matching any declared glob or directory pattern."""
    regexes = [_glob_to_regex(p) for p in patterns if isinstance(p, str) and p.strip()]
    matched, seen = [], set()
    for raw in paths:
        norm = _normalize_rel(raw)
        if norm and norm not in seen and any(rx.match(norm) for rx in regexes):
            seen.add(norm)
            matched.append(norm)
    return matched


def load_self_check_rules(repo_path: Path) -> tuple[list[dict], str | None]:
    """Load optional self_checks rules from pyproject.toml or .coding-compass.toml."""
    raw_rules, source, err = load_compass_config_value(repo_path, "self_checks")
    if err:
        return [], err
    if raw_rules is None:
        return [], None
    if not isinstance(raw_rules, list):
        return [], f"Refusal: Invalid self_checks in {source}: expected a list of rule tables"

    rules, seen = [], set()
    for idx, entry in enumerate(raw_rules):
        if not isinstance(entry, dict):
            return [], f"Refusal: Invalid self_checks[{idx}] in {source}: expected a table"
        name = entry.get("name")
        if not isinstance(name, str) or not NAME_PATTERN.fullmatch(name):
            return [], f"Refusal: Invalid self_checks[{idx}].name '{name}' in {source}: must match ^[A-Za-z0-9._-]+$"
        if name in seen:
            return [], f"Refusal: Duplicate self_checks name '{name}' in {source}"
        seen.add(name)
        paths = entry.get("paths")
        if not isinstance(paths, list) or not paths or any(not isinstance(p, str) or not p.strip() for p in paths):
            return [], f"Refusal: Invalid self_checks[{idx}].paths for '{name}' in {source}: expected non-empty string list"
        cmd = entry.get("command")
        if cmd is not None and (not isinstance(cmd, str) or not cmd.strip()):
            return [], f"Refusal: Invalid self_checks[{idx}].command for '{name}' in {source}: must be a non-empty string"
        rules.append({"name": name, "paths": [p.strip() for p in paths], "command": cmd.strip() if cmd else None})
    return rules, None


def changed_files_since_base(repo_path: Path, base_branch: str, commit_sha: str) -> tuple[list[str], str | None]:
    """List git-relative paths changed between base_branch and commit_sha."""
    base_ref = resolve_base_ref(repo_path, base_branch, prefer_origin=True)
    if not base_ref:
        return [], f"Refusal: Cannot resolve base branch '{base_branch}' (or origin/{base_branch}) for self-check gate"
    git = get_git_cmd()
    res = subprocess.run(
        git + ["-C", str(repo_path), "diff", "--name-only", "-z", f"{base_ref}...{commit_sha}"],
        check=False, capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    if res.returncode != 0:
        res = subprocess.run(
            git + ["-C", str(repo_path), "diff", "--name-only", "-z", base_ref, commit_sha],
            check=False, capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
    if res.returncode != 0:
        return [], f"Refusal: Failed to list changed files against base '{base_ref}' for self-check gate"
    return [_normalize_rel(p) for p in res.stdout.split("\0") if p], None


def dirty_paths_matching(repo_path: Path, patterns: list[str]) -> tuple[list[str], str | None]:
    """Return uncommitted or untracked paths matching patterns."""
    res = subprocess.run(
        get_git_cmd() + ["-C", str(repo_path), "status", "--porcelain", "-z", "--untracked-files=all"],
        check=False, capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    if res.returncode != 0:
        return [], f"Refusal: Failed to inspect working tree status: {(res.stderr or res.stdout).strip()}"
    tokens, dirty, i = res.stdout.split("\0"), [], 0
    while i < len(tokens):
        entry = tokens[i]
        i += 1
        if len(entry) < 4:
            continue
        if entry[3:]:
            dirty.append(entry[3:])
        if ("R" in entry[:2] or "C" in entry[:2]) and i < len(tokens):
            if tokens[i]:
                dirty.append(tokens[i])
            i += 1
    return match_changed_paths(dirty, patterns), None


def receipt_path(repo_path: Path, commit_sha: str, name: str) -> Path:
    """Return canonical receipt path under <git-common-dir>/compass/self-check/<sha>/<name>.json."""
    return get_git_common_dir(repo_path) / "compass" / "self-check" / commit_sha / f"{name}.json"


def verify_self_check_receipt(
    repo_path: Path, commit_sha: str, name: str, *, expected_command: str | None = None,
) -> tuple[bool, str]:
    """Verify a commit-scoped self-check receipt JSON file."""
    try:
        path = receipt_path(repo_path, commit_sha, name)
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        return False, f"failed to resolve git common directory: {exc}"
    if not path.is_file():
        return False, f"missing receipt for commit {commit_sha} ({path})"
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return False, f"invalid JSON in self-check receipt {path}: {exc}"
    if not isinstance(record, dict):
        return False, f"self-check receipt {path} is not a JSON object"
    missing = [f for f in REQUIRED_RECEIPT_FIELDS if f not in record]
    if missing:
        return False, f"self-check receipt missing required field(s): {', '.join(missing)}"
    if str(record.get("commit")) != str(commit_sha):
        return False, f"receipt commit '{record.get('commit')}' does not match target commit '{commit_sha}'"
    if str(record.get("name")) != str(name):
        return False, f"receipt name '{record.get('name')}' does not match rule '{name}'"
    if expected_command is not None and record.get("command") != expected_command:
        return False, f"receipt command '{record.get('command')}' does not match configured command '{expected_command}'"
    if record.get("ok") is not True or record.get("exit_code") != 0:
        return False, f"receipt indicates self-check did not pass (ok={record.get('ok')}, exit_code={record.get('exit_code')})"
    return True, ""


def _sample_paths(paths: list[str], limit: int = 5) -> str:
    shown = ", ".join(paths[:limit])
    return f"{shown} (+{len(paths) - limit} more)" if len(paths) > limit else shown


def check_self_check_records(repo_path: Path, base_branch: str, commit_sha: str) -> tuple[bool, str]:
    """Verify commit-scoped self-check receipts for any changed project-declared paths."""
    rules, err = load_self_check_rules(repo_path)
    if err:
        return False, err
    if not rules:
        return True, ""
    changed, diff_err = changed_files_since_base(repo_path, base_branch, commit_sha)
    if diff_err:
        return False, diff_err

    problems = []
    for rule in rules:
        matched = match_changed_paths(changed, rule["paths"])
        if not matched:
            continue
        ok, reason = verify_self_check_receipt(
            repo_path, commit_sha, rule["name"], expected_command=rule.get("command"),
        )
        if not ok:
            hint = f"agy-task.py self-check --cwd {repo_path} --name {rule['name']}"
            if not rule.get("command"):
                hint += ' --cmd "<self-check command>"'
            problems.append(
                f"self-check '{rule['name']}' required for changed path(s) [{_sample_paths(matched)}]: "
                f"{reason}. Run: {hint}"
            )
    if not problems:
        return True, ""
    if len(problems) == 1:
        return False, f"Refusal: {problems[0]}"
    return False, "Refusal: Self-check gate failed:\n" + "\n".join(f"- {p}" for p in problems)


def run_and_record_self_check(
    repo_path: Path,
    *,
    name: str,
    command: str | None = None,
    base_branch: str = "main",
    use_heavy_lease: bool = False,
    wait_minutes: float = DEFAULT_WAIT_MINUTES,
    allow_in_repair: bool = False,
    runs_dir: Path | None = None,
    ticket: str | None = None,
) -> tuple[int, str]:
    """Execute a self-check command and atomically write a commit-scoped receipt on exit 0."""
    if not isinstance(name, str) or not NAME_PATTERN.fullmatch(name):
        return 1, f"Refusal: Invalid self-check --name '{name}'; must match ^[A-Za-z0-9._-]+$"
    repo = Path(repo_path).expanduser().resolve()
    try:
        commit_sha = get_git_branch_sha(repo, "HEAD")
        record = receipt_path(repo, commit_sha, name)
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        return 1, f"Refusal: Failed to resolve HEAD or git common dir: {exc}"

    rules, cfg_err = load_self_check_rules(repo)
    if cfg_err:
        record.unlink(missing_ok=True)
        return 1, cfg_err

    rule = next((r for r in rules if r["name"] == name), None)
    explicit_cmd = command.strip() if isinstance(command, str) and command.strip() else None
    if rule is not None and rule.get("command") and explicit_cmd is not None:
        return 1, (
            f"Refusal: self-check '{name}' already defines command in project config; "
            "--cmd override is not allowed (omit --cmd to run the configured command)"
        )
    effective_cmd = explicit_cmd or (rule["command"] if rule else None)
    if not effective_cmd:
        record.unlink(missing_ok=True)
        known = ", ".join(r["name"] for r in rules) or "none"
        return 1, f"Refusal: No command provided for self-check '{name}' (configured rules: {known}); pass --cmd or configure command"

    if rule is not None:
        dirty, dirty_err = dirty_paths_matching(repo, rule["paths"])
        if dirty_err:
            return 1, dirty_err
        if dirty:
            return 1, f"Refusal: Uncommitted changes in self-check '{name}' path(s) [{_sample_paths(dirty)}]; commit or clean them before recording receipt for {commit_sha}"

    matched_paths: list[str] = []
    if rule is not None:
        changed, diff_err = changed_files_since_base(repo, base_branch, commit_sha)
        if not diff_err:
            matched_paths = match_changed_paths(changed, rule["paths"])

    record.parent.mkdir(parents=True, exist_ok=True)
    record.unlink(missing_ok=True)
    started = time.monotonic()
    try:
        if use_heavy_lease:
            enforce_heavy_repair_gate(
                entry="self-check", cwd=repo, command=effective_cmd,
                allow_in_repair=allow_in_repair, runs_dir=runs_dir, ticket=ticket,
            )
            with HeavyLease("smoke", timeout=wait_minutes * 60.0, command=effective_cmd, cwd=repo) as lease, _lease_environment(lease):
                returncode = run_child(effective_cmd, cwd=repo, shell=True)
        else:
            returncode = subprocess.run(effective_cmd, check=False, cwd=str(repo), shell=True).returncode
    except KeyboardInterrupt:
        return 130, "Refusal: self-check interrupted; no receipt written"
    except (RepairPhaseRefusal, TimeoutError):
        raise
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        return 1, f"Refusal: self-check failed to launch: {exc}"

    if rule is not None:
        dirty_after, dirty_err = dirty_paths_matching(repo, rule["paths"])
        if dirty_err:
            return 1, dirty_err
        if dirty_after:
            return 1, f"Refusal: Self-check path(s) [{_sample_paths(dirty_after)}] became dirty during run; no receipt written"
    if returncode != 0:
        return returncode, f"Refusal: self-check '{name}' failed (exit={returncode}); no receipt written"

    payload = {
        "commit": commit_sha, "name": name, "ok": True, "exit_code": 0,
        "command": effective_cmd, "matched_paths": matched_paths,
        "finished_at": datetime.now(UTC).isoformat(),
        "duration_s": round(time.monotonic() - started, 3), "executor": "host",
    }
    try:
        write_commit_receipt(repo, commit_sha, record, payload)
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        return 1, f"Refusal: self-check receipt was not written: {exc}"
    return 0, f"Self-check receipt written to: {record}"
