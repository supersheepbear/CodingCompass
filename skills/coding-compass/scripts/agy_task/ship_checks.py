"""Ship validation checks: full-suite record, PR body structure, and review gates."""

import json
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tomllib

from .compass_config import load_verify_dir
from .decisions import record_decision
from .repair_clock import collect_ticket_clocks
from .ship_body_head import (
    extract_ticket_number,
    missing_ref_problem,
    strip_code_markup,
    ticket_ref_pattern,
    ticket_repo,
)
from .ship_git import get_gh_cmd, get_git_cmd, get_git_common_dir, resolve_base_ref
from .ship_review_checks import check_reviews, extract_last_verdict  # noqa: F401
from .tickets import parse_ticket
from human_speak_check import check_body

LARGE_DIFFSTAT_THRESHOLD = 300
RETRO_ROUND_THRESHOLD = 3
_RETRO_SECTION_RE = re.compile(r"^(?:收尾复盘|复盘|Retro(?:spective)?)(?:\s*[\(（].*)?\s*$", re.IGNORECASE)
PACKAGE_CHECK = (
    Path(__file__).resolve().parents[3] / "python-package-development" / "scripts" / "check_package.py"
)
TEST_GROWTH_FLOOR = 150
TEST_GROWTH_RATIO = 1.5

REQUIRED_RECORD_FIELDS = [
    "commit", "ran", "failures", "errors", "skipped",
    "allowed_skips", "ok", "finished_at", "duration_s",
]

REQUIRED_PR_SECTIONS = [
    {"name": "大白话", "pattern": r"^(?:大白话|Plain(?:\s+Language)?)(?:\s*\(.*\))?\s*$", "require_content": True},
    {"name": "概要", "pattern": r"^(?:概要|Summary)", "require_content": False},
    {"name": "证据", "pattern": r"^(?:证据|Evidence)", "require_content": True},
    {"name": "合并风险", "pattern": r"^(?:合并风险|Merge Danger)", "require_content": True, "require_door_and_radius": True},
]


def add_pr_writer_run_argument(parser) -> None:
    """Register the shared --pr-writer-run flag for finish and ship."""
    parser.add_argument(
        "--pr-writer-run",
        default=None,
        help="Run ID of the PR body writer; must be a pr_writer run linked to --ticket",
    )


def writer_run_problem(run_id: str, tickets: list[str], runs_dir: Path) -> str | None:
    """Reject a writer run that is not a pr_writer or does not link this run's tickets."""
    run_json = Path(runs_dir) / run_id / "run.json"
    try:
        data = json.loads(run_json.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return f"run {run_id} has no readable run record at {run_json}"
    if not isinstance(data, dict) or data.get("task_role") != "pr_writer":
        role = data.get("task_role") if isinstance(data, dict) else None
        return f"run {run_id} has task_role {role!r}, not 'pr_writer' ({run_json})"
    links = data.get("ticket_links") if isinstance(data.get("ticket_links"), list) else []
    for raw in tickets:
        number, repo = extract_ticket_number(str(raw)), ticket_repo(str(raw))
        if not number:
            return f"invalid --ticket {raw!r}"
        found = any(
            str(link.get("number")) == number
            and (not repo or str(link.get("repo") or "").casefold() == repo.casefold())
            for link in links if isinstance(link, dict)
        )
        if not found:
            return f"run {run_id} does not link --ticket {raw} ({run_json})"
    return None


def fetch_issue_milestone(repo: str, number: int) -> tuple[str, str | None]:
    """Return the issue milestone title, or an error when gh cannot confirm it."""
    cmd = get_gh_cmd() + ["issue", "view", str(number), "-R", repo, "--json", "milestone"]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                             errors="replace", check=False)
    except OSError as exc:
        return "", f"无法读取 {repo}#{number} 的里程碑：{exc}"
    if res.returncode != 0:
        detail = (res.stderr or res.stdout).strip() or f"exit {res.returncode}"
        return "", f"无法读取 {repo}#{number} 的里程碑：{detail}"
    try:
        data = json.loads(res.stdout or "{}")
    except ValueError as exc:
        return "", f"无法读取 {repo}#{number} 的里程碑：{exc}"
    milestone = data.get("milestone") if isinstance(data, dict) else None
    if isinstance(milestone, dict):
        return str(milestone.get("title") or "").strip(), None
    return "", None


def check_ticket_milestones(tickets: list[str], target_repo: str | None) -> tuple[bool, str]:
    """Refuse when any --ticket lacks a milestone in a project that requires one."""
    missing, errors = [], []
    for raw in tickets:
        number = extract_ticket_number(str(raw))
        repo = ticket_repo(str(raw)) or target_repo
        if not number:
            continue
        if not repo:
            errors.append(f"无法确定 {raw} 的仓库")
            continue
        title, err = fetch_issue_milestone(repo, int(number))
        if err:
            errors.append(err)
        elif not title:
            missing.append(f"{repo}#{number}")
    if missing:
        return False, "Refusal: 这些 --ticket 没有里程碑，先补上再合并：\n- " + "\n- ".join(missing)
    if errors:
        return False, "Refusal: 无法核对 --ticket 的里程碑：\n- " + "\n- ".join(errors)
    return True, ""


COMPASS_FULL_SUITE = Path("skills/coding-compass/tests/run_full.py")
AGY_TASK_ENTRY = Path(__file__).resolve().parents[1] / "agy-task.py"


def _full_suite_command(repo_path: Path, commit_sha: str, common_dir: Path) -> str:
    worktree = repo_path.resolve()
    log_dir = common_dir / "compass" / "full-suite"
    log_path = log_dir / f"{commit_sha}.log"
    if (worktree / COMPASS_FULL_SUITE).is_file():
        argv = ["python3", str(COMPASS_FULL_SUITE)]
    else:
        argv = ["python3", str(AGY_TASK_ENTRY), "full-suite", "--cwd", str(worktree)]
    command = " ".join(shlex.quote(part) for part in argv)
    return (
        f"cd {shlex.quote(str(worktree))} && "
        f"mkdir -p {shlex.quote(str(log_dir))} && "
        f"(nohup {command} > {shlex.quote(str(log_path))} 2>&1 &)"
    )


def check_full_suite_record(repo_path: Path, commit_sha: str) -> tuple[bool, str]:
    """Refusal (1): Verify full-suite test record for commit."""
    try:
        common_dir = get_git_common_dir(repo_path)
    except Exception as e:
        return False, f"Refusal: Failed to resolve git common directory: {e}"

    record_path = common_dir / "compass" / "full-suite" / f"{commit_sha}.json"
    if not record_path.is_file():
        hint = _full_suite_command(repo_path, commit_sha, common_dir)
        return False, (
            f"Refusal: No full-suite record found for commit {commit_sha}\n"
            f"Run the full suite in the background:\n{hint}"
        )

    try:
        record = json.loads(record_path.read_text(encoding="utf-8"))
    except Exception as e:
        return False, f"Refusal: Invalid JSON in full-suite record: {e}"

    if not isinstance(record, dict):
        return False, f"Refusal: Full-suite record for commit {commit_sha} is not a valid JSON object"

    missing = [f for f in REQUIRED_RECORD_FIELDS if f not in record]
    if missing:
        return False, f"Refusal: Full-suite record for commit {commit_sha} missing required field(s): {', '.join(missing)}"

    if str(record.get("commit")) != str(commit_sha):
        return False, f"Refusal: Full-suite record commit '{record.get('commit')}' does not match target commit '{commit_sha}'"

    failures = record.get("failures", 0)
    errors = record.get("errors", 0)
    if failures > 0 or errors > 0:
        return False, f"Refusal: Full-suite record for commit {commit_sha} has {failures} failure(s) and {errors} error(s)"

    if not record.get("ok", False):
        return False, f"Refusal: Full-suite record for commit {commit_sha} indicates suite was not ok"

    skipped = record.get("skipped", 0)
    allowed_skips = record.get("allowed_skips", [])

    if isinstance(skipped, int):
        skipped_tests = record.get("skipped_tests")
        if isinstance(skipped_tests, list):
            unallowed = [s for s in skipped_tests if s not in allowed_skips]
            if unallowed:
                return False, f"Refusal: Full-suite record for commit {commit_sha} has skipped tests not named in allowed_skips: {unallowed}"
        elif skipped != 0 and (not allowed_skips or len(allowed_skips) < skipped):
            return False, f"Refusal: Full-suite record for commit {commit_sha} has {skipped} skipped tests not named in allowed_skips"
    elif isinstance(skipped, (list, tuple, set)):
        unallowed = [s for s in skipped if s not in allowed_skips]
        if unallowed:
            return False, f"Refusal: Full-suite record for commit {commit_sha} has skipped tests not named in allowed_skips: {unallowed}"

    return True, ""


def check_python_package(repo_path: Path) -> tuple[bool, str]:
    """Refusal (6): run python-package-development checks for opted-in repos."""
    pyproject = repo_path / "pyproject.toml"
    if not pyproject.is_file():
        return True, ""
    try:
        data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, tomllib.TOMLDecodeError) as exc:
        return False, f"Refusal: Failed to read {pyproject.name} for python-package-development: {exc}"
    tool = data.get("tool")
    if tool is None:
        return True, ""
    if not isinstance(tool, dict):
        return False, f"Refusal: Invalid {pyproject.name}: [tool] must be a table"
    if "python-package-development" not in tool:
        return True, ""
    if not isinstance(tool["python-package-development"], dict):
        return False, f"Refusal: Invalid {pyproject.name}: [tool.python-package-development] must be a table"
    if not PACKAGE_CHECK.is_file():
        return False, f"Refusal: python-package-development checks enabled but checker is missing: {PACKAGE_CHECK}"

    try:
        res = subprocess.run(
            [sys.executable, str(PACKAGE_CHECK), "--root", str(repo_path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except OSError as exc:
        return False, f"Refusal: Failed to start python-package-development checker {PACKAGE_CHECK}: {exc}"
    if res.returncode == 0:
        return True, ""
    detail = (res.stdout or res.stderr).strip()
    return False, f"Refusal: python-package-development checks failed:\n{detail}"


def check_expiring_verify_tools(
    repo_path: Path,
    tickets: list[str],
    commit_sha: str,
    target_repo: str | None = None,
) -> tuple[bool, str]:
    """Refuse ship when commit_sha tree still contains verify_dir/expiring/<N>-* for any closed ticket."""
    if not tickets:
        return True, ""
    verify_rel, err = load_verify_dir(repo_path, commit_sha=commit_sha)
    if err:
        return False, err
    if verify_rel is None:
        return True, ""

    expiring_prefix = f"{verify_rel.as_posix()}/expiring"
    res = subprocess.run(
        get_git_cmd() + [
            "-C", str(repo_path), "ls-tree", "-d", "-z", "--name-only", commit_sha, f"{expiring_prefix}/",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if res.returncode != 0:
        detail = (res.stderr or res.stdout).strip()
        return False, f"Refusal: Failed to inspect '{expiring_prefix}/' in commit {commit_sha}: {detail}"

    tree_dirs = [p for p in res.stdout.split("\0") if p]
    if not tree_dirs:
        return True, ""

    leftover_paths: list[str] = []
    seen: set[str] = set()
    for raw in tickets:
        t_num = extract_ticket_number(str(raw))
        t_repo = ticket_repo(str(raw))
        if not t_num:
            continue
        if t_repo and target_repo and t_repo.casefold() != target_repo.casefold():
            continue
        prefix = f"{t_num}-"
        for rel_path in sorted(tree_dirs):
            folder_name = rel_path.rsplit("/", 1)[-1]
            if folder_name.startswith(prefix) and rel_path not in seen:
                seen.add(rel_path)
                leftover_paths.append(rel_path)

    if not leftover_paths:
        return True, ""
    joined = ", ".join(leftover_paths)
    return False, (
        f"Refusal: Expiring verification tool folder(s) for closed ticket(s) still present in commit {commit_sha}; "
        f"delete and commit before shipping: {joined}"
    )


def parse_sections(body: str) -> list[tuple[str, str]]:
    """Parse markdown body into list of (heading_title, section_content)."""
    sections = []
    current_title = None
    current_content = []
    in_code_block = False

    for line in body.splitlines():
        if line.strip().startswith("```"):
            in_code_block = not in_code_block
            if current_title is not None:
                current_content.append(line)
            continue
        if not in_code_block:
            m = re.match(r"^##\s+(.+)$", line)
            if m:
                if current_title is not None:
                    sections.append((current_title, "\n".join(current_content)))
                current_title = m.group(1).strip()
                current_content = []
                continue
        if current_title is not None:
            current_content.append(line)

    if current_title is not None:
        sections.append((current_title, "\n".join(current_content)))
    return sections


PR_TEMPLATE_PATH = "references/gates.md"


def spec_closed_in_body(body: str, spec: str | None) -> bool:
    """Return True if spec is closed in PR body via Closes, Fixes, or Resolves."""
    if not spec or not str(spec).strip():
        return False
    pat = ticket_ref_pattern(str(spec), "Closes|Fixes|Resolves")
    return bool(pat and pat.search(strip_code_markup(body or "")))


def _pr_body_problems(
    body: str,
    spec: str | None,
    tickets: list[str],
    target_repo: str | None = None, keep_ticket_open: bool = False,
) -> list[str]:
    body_text = body or ""
    ref_text = strip_code_markup(body_text)
    problems = [f"PR body 开头应说人话：{item}" for item in check_body(body_text)]
    if not body_text.strip():
        problems.append("PR body is empty")
    home = str(Path.home().resolve())
    if home and home != "/" and home in body_text:
        problems.append(f"PR body contains local home path {home}; remove local paths or use repo-relative paths")
    sections = parse_sections(body_text)
    for req in REQUIRED_PR_SECTIONS:
        found_content = None
        for title, content in sections:
            if re.search(req["pattern"], title, re.IGNORECASE):
                found_content = content
                break
        if found_content is None:
            problems.append(f"PR body lacks required template section: {req['name']}")
            continue

        if req.get("require_content") and not found_content.strip():
            problems.append(f"PR body section '{req['name']}' has empty content")
            continue

        if req.get("require_door_and_radius"):
            has_door = bool(re.search(r"(?:单向|双向|one-way|two-way|door\b)", found_content, re.IGNORECASE))
            has_radius = bool(re.search(r"(?:影响范围|blast\s*radius)", found_content, re.IGNORECASE))
            if not (has_door and has_radius):
                problems.append("PR body 合并风险 lacks door and blast radius")

    if not spec or not str(spec).strip():
        problems.append("--spec is required")
    else:
        spec_num = extract_ticket_number(spec)
        if not spec_num:
            problems.append(f"Invalid --spec format '{spec}'")
        # A batch PR in the middle of a spec says "Refs #spec"; the last batch says "Closes #spec".
        elif problem := missing_ref_problem(
            body_text, ref_text, ticket_ref_pattern(spec, "Closes|Refs"),
            f"PR body lacks Closes #{spec_num} (or Refs #{spec_num} for a mid-spec batch) for spec",
        ):
            problems.append(problem)
    if not tickets:
        problems.append("At least one --ticket is required")
    else:
        for t in tickets:
            t_num = extract_ticket_number(t)
            t_repo = ticket_repo(t)
            if not t_num:
                problems.append(f"Invalid --ticket format '{t}'")
            elif t_repo and target_repo and t_repo.casefold() != target_repo.casefold():
                if problem := missing_ref_problem(
                    body_text, ref_text, ticket_ref_pattern(t, "Closes|Refs", require_repo=True),
                    f"PR body lacks Refs {t_repo}#{t_num} for cross-repo ticket",
                ):
                    problems.append(problem)
            else:
                refs = "Closes|Refs" if keep_ticket_open else "Closes"
                label = f"{refs.replace('|', ' or ')} #{t_num}"
                if problem := missing_ref_problem(
                    body_text, ref_text, ticket_ref_pattern(t, refs), f"PR body lacks {label} for ticket",
                ):
                    problems.append(problem)
                closing = rf"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\b\s*:?\s*(?:[\w.-]+/[\w.-]+)?#{t_num}\b"
                if keep_ticket_open and re.search(closing, ref_text, re.IGNORECASE):
                    problems.append(f"PR body closes #{t_num}; use Refs #{t_num} for a non-final card")
    return problems


def check_pr_body(
    body: str,
    spec: str | None,
    tickets: list[str],
    target_repo: str | None = None, keep_ticket_open: bool = False,
) -> tuple[bool, str]:
    """Refusals (2) and (4): Verify PR body structure, merge danger, and ticket links."""
    problems = _pr_body_problems(body, spec, tickets, target_repo, keep_ticket_open)
    if not problems:
        return True, ""
    lines = [f"Refusal: PR body has {len(problems)} problem(s); template: {PR_TEMPLATE_PATH}"]
    lines.extend(f"- {problem}" for problem in problems)
    return False, "\n".join(lines)


def is_change_large(
    repo_path: Path,
    base_branch: str,
    commit_sha: str,
    explicit_large: bool,
    threshold: int,
) -> tuple[bool, str | None]:
    """Determine whether the diff is large (via flag or diffstat)."""
    if explicit_large:
        return True, None

    base_ref = resolve_base_ref(repo_path, base_branch, prefer_origin=True)
    if not base_ref:
        return False, f"Refusal: Cannot resolve base branch '{base_branch}' (or origin/{base_branch}) to compute diff"

    cmd = get_git_cmd() + ["-C", str(repo_path), "diff", "--shortstat", f"{base_ref}...{commit_sha}"]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        cmd = get_git_cmd() + ["-C", str(repo_path), "diff", "--shortstat", base_ref, commit_sha]
        res = subprocess.run(cmd, capture_output=True, text=True)

    if res.returncode != 0:
        return False, f"Refusal: Failed to compute diffstat against base '{base_ref}'"

    out = res.stdout.strip()
    ins = re.search(r"(\d+)\s+insertion", out)
    dels = re.search(r"(\d+)\s+deletion", out)
    total = (int(ins.group(1)) if ins else 0) + (int(dels.group(1)) if dels else 0)
    return total >= threshold, None


def _added_line_counts(numstat: str) -> tuple[int, int]:
    """Return (added test lines, added non-test .py lines) from NUL-separated numstat output."""
    test_lines = source_lines = 0
    for record in numstat.split("\0"):
        parts = record.split("\t", 2)
        if len(parts) < 3 or not parts[0].isdigit():
            continue
        path = parts[2]
        if not path.endswith(".py"):
            continue
        added = int(parts[0])
        name = path.rsplit("/", 1)[-1]
        if path.startswith("tests/") or "/tests/" in path or name.startswith("test_"):
            test_lines += added
        else:
            source_lines += added
    return test_lines, source_lines


def find_test_growth_problem(test_lines: int, source_lines: int, allow_reason: str | None = None) -> str | None:
    """Advisory reminder when added tests far outgrow added non-test Python source."""
    if allow_reason:
        return None
    if test_lines > TEST_GROWTH_FLOOR and test_lines > TEST_GROWTH_RATIO * source_lines:
        return (
            f"Reminder: PR adds {test_lines} test lines for {source_lines} source .py lines "
            f"(advisory threshold: >{TEST_GROWTH_FLOOR} test lines and >{TEST_GROWTH_RATIO}x source). "
            "Check for redundant tests during review (non-blocking)."
        )
    return None


def check_test_growth(
    repo_path: Path,
    base_branch: str,
    commit_sha: str,
    allow_reason: str | None = None,
) -> tuple[bool, str]:
    """Advisory check comparing added test lines against added source lines (never blocks)."""
    if allow_reason:
        return True, ""

    base_ref = resolve_base_ref(repo_path, base_branch, prefer_origin=True)
    if not base_ref:
        return False, f"Refusal: Cannot resolve base branch '{base_branch}' (or origin/{base_branch}) to compute test growth"

    cmd = get_git_cmd() + [
        "-C", str(repo_path), "diff", "--numstat", "-z", "--no-renames", f"{base_ref}...{commit_sha}",
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8")
    if res.returncode != 0:
        return False, f"Refusal: Failed to compute numstat against base '{base_ref}'"

    reminder = find_test_growth_problem(*_added_line_counts(res.stdout), allow_reason)
    if reminder:
        print(reminder, file=sys.stderr)
    return True, reminder or ""


def _review_runs_retro_stats(runs_dir: Path, reviews: list[str]) -> tuple[bool, int]:
    """Inspect explicit --review run folders for bounces (FAIL/BLOCK) and turn counts."""
    bounced, max_turns = False, 0
    for r_id in dict.fromkeys(reviews or []):
        r_dir = runs_dir / r_id
        turns_dir = r_dir / "turns"
        result_paths = sorted(turns_dir.glob("[0-9]*/result.json")) if turns_dir.is_dir() else []
        if not result_paths and (r_dir / "result.json").is_file():
            result_paths = [r_dir / "result.json"]
        max_turns = max(max_turns, len(result_paths))
        for res_path in result_paths:
            try:
                data = json.loads(res_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(data, dict) and extract_last_verdict(data.get("response")) in {"FAIL", "BLOCK"}:
                bounced = True
    return bounced, max_turns


def check_retro_reminder(
    body: str,
    tickets: list[str],
    target_repo: str | None,
    reviews: list[str],
    runs_dir: Path,
    skip_retro: str | None = None,
    *,
    dry_run: bool = False,
) -> tuple[bool, str]:
    """Warn (never block) when a PR had >3 rounds or any review bounce; allow --skip-retro."""
    resolved_keys, ticket_labels = [], []
    for raw in tickets or []:
        parsed = parse_ticket(str(raw))
        if parsed:
            resolved_keys.append((parsed["repo"].lower(), parsed["number"]))
            ticket_labels.append(f"{parsed['repo']}#{parsed['number']}")
        elif target_repo and (num := extract_ticket_number(str(raw))):
            resolved_keys.append((target_repo.lower(), int(num)))
            ticket_labels.append(f"{target_repo}#{num}")

    if skip_retro is not None:
        reason = str(skip_retro).strip()
        if not reason:
            return False, "Refusal: --skip-retro requires a non-empty reason"
        print(f"Retro skipped: {reason}", file=sys.stderr)
        if not dry_run:
            try:
                record_decision(runs_dir=runs_dir, kind="skip_retro", why=reason, tickets=ticket_labels)
            except OSError as exc:
                print(f"Warning: could not record --skip-retro reason: {exc}", file=sys.stderr)
        return True, ""

    if any(_RETRO_SECTION_RE.search(t) and c.strip() for t, c in parse_sections(body or "")):
        return True, ""

    bounced, max_rounds, details = False, 0, []
    if resolved_keys and runs_dir.is_dir():
        clocks, _ = collect_ticket_clocks(runs_dir)
        for repo, num in dict.fromkeys(resolved_keys):
            if not (clock := clocks.get((repo, num))):
                continue
            bounced = True
            rounds = max(int(clock.get("rounds") or 0), int(clock.get("total_rounds") or 0))
            max_rounds = max(max_rounds, rounds)
            details.append(f"{repo}#{num}（{rounds} 轮 / 有打回）" if rounds > RETRO_ROUND_THRESHOLD else f"{repo}#{num}（有审查打回）")

    rev_bounced, rev_turns = _review_runs_retro_stats(runs_dir, reviews)
    bounced = bounced or rev_bounced
    max_rounds = max(max_rounds, rev_turns)
    if not details and (rev_bounced or rev_turns > RETRO_ROUND_THRESHOLD):
        details = ([f"审查 {rev_turns} 轮"] if rev_turns > RETRO_ROUND_THRESHOLD else []) + (["有审查打回"] if rev_bounced else [])

    if not bounced and max_rounds <= RETRO_ROUND_THRESHOLD:
        return True, ""

    detail_text = "、".join(details) if details else f"超过 {RETRO_ROUND_THRESHOLD} 轮或有打回"
    warning = (
        f"Warning: 本 PR 触发复盘提醒（{detail_text}）：按 references/gates.md#收尾复盘 请补充复盘评论"
        '（或在正文加 ## 复盘）；确认无需复盘可加 --skip-retro "<理由>" 跳过并记录理由（本提醒不阻断发布）。'
    )
    print(warning, file=sys.stderr)
    return True, warning
