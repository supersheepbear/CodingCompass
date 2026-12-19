"""`agy-task.py finish` subcommand: release preflight, body repair, full suite, summary."""

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

from ..compass_config import is_milestone_required
from ..receipt import conclusion_status_value
from ..run_folders import get_default_runs_dir
from ..self_check import changed_files_since_base
from ..ship import (
    _derive_pr_title,
    _ship_gates,
    _worker_title_refusal,
    cross_repo_refs,
    find_existing_pr,
    parse_body_file_or_text,
    ship_commit,
)
from ..ship_checks import (
    LARGE_DIFFSTAT_THRESHOLD,
    add_pr_writer_run_argument,
    writer_run_problem,
)
from ..ship_git import get_git_branch_sha, get_git_common_dir, get_git_current_branch, get_git_cmd
from ..wait import check_run_done


NAME = "finish"
MAX_BODY_REPAIRS = 2
SUITE_TIMEOUT_SECONDS = 3600
WRITER_TIMEOUT_SECONDS = 3600
SMOKE_TIMEOUT = "15m"
SMOKE_BRIEF = """## Goal
只读检查当前项目目录，确认 git 历史和顶层文件都能读到。

## Why
发版前用待发布版本的 agy-task 派一次最小任务，确认能正常派发并跑通。

## Current state
Baseline: {head}
目录：{cwd}
只读任务：不修改任何文件，不建分支、不提交、不推送。

## Completion criteria
- `git log --oneline -1` 和 `ls | head -5` 都运行过，输出写进回复。
- 回复带 `## Receipt`，`Conclusion` 写 `completed`。
- Exit paths: n/a，只读任务没有写入。
- Docs synced: n/a，不改文档。

## Validation
breadth: smallest
由主管在派发后查看回执；本任务不跑代码测试。
"""
FIXABLE_BODY_PREFIXES = (
    "PR body 开头应说人话：", "PR body lacks required template section:",
    "PR body section '", "PR body 合并风险 lacks door and blast radius",
)
_SUITE_CONTEXT: tuple[list[str], Path, Path] | None = None
EVIDENCE_PLACEHOLDER_LINE_RE = re.compile(
    r"^(?P<prefix>\s*(?:[-*]\s+)?)(?P<label>(?:完整测试|全测)(?:结果)?)(?P<sep>\s*[：:])?(?P<value>.*)$"
)
SUITE_PLACEHOLDER_MARKERS = ("<全测数字>", "待补", "待主管")
ENTRY_POINT = Path(__file__).resolve().parents[2] / "agy-task.py"
COMPASS_FULL_SUITE = Path("skills/coding-compass/tests/run_full.py")
COMPASS_PREFIX = "skills/coding-compass/"
COMPASS_REMINDER = (
    "提醒：本次待发布改动涉及 skills/coding-compass/；若改了派发脚本、派发前检查、探针或模型配置，合并前在本仓试派一次最小写手任务，只改文字说明不用试派；"
    "需要试派时用 `finish --ship --smoke-cwd <本仓目录>` 自动开 PR 并试派。"
)
DIRTY_REFUSAL = "Refusal: worktree is not clean; commit or remove these changes before the full suite"


def register(subparsers):
    parser = subparsers.add_parser(
        NAME, help="Run release preflight, repair the PR body, run the full suite, report readiness"
    )
    parser.add_argument("--cwd", default=None, help="Working directory (default: current directory)")
    parser.add_argument("--runs-dir", default=None, help="Runs output root directory")
    parser.add_argument("--ticket", action="append", default=[], help="Tracker ticket(s) implemented (repeatable)")
    parser.add_argument("--spec", default=None, help="Spec ticket (defaults to the first --ticket)")
    parser.add_argument("--body-file", required=True, help="Path to the PR body file")
    parser.add_argument("--base", default="main", help="Base branch (default: main)")
    parser.add_argument("--risk", choices=["high", "medium", "low", "structural"], default="high",
                        help="Risk tier for the formal review lineup check (default: high)")
    parser.add_argument("--review", action="append", default=[], required=True,
                        help="Formal review run IDs (repeatable, at least one)")
    add_pr_writer_run_argument(parser)
    parser.add_argument("--ship", action="store_true", default=False,
                        help="After reporting readiness, push the branch and open a PR (never merges)")
    parser.add_argument("--keep-ticket-open", action="store_true", default=False,
                        help="Accept Refs #N for a same-repo ticket and keep its temp folders after merge")
    parser.add_argument("--smoke-cwd", action="append", default=[], metavar="DIR",
                        help="Project directory for a read-only smoke run after --ship (repeatable; requires --ship)")


def run(args):
    try:
        rc = _finish(args)
    except KeyboardInterrupt:
        sys.stderr.write("Refusal: finish interrupted\n")
        rc = 130
    except (OSError, ValueError) as exc:
        sys.stderr.write(f"Refusal: finish stopped: {exc}\n")
        rc = 1
    sys.exit(rc)


def _finish(args) -> int:
    if args.smoke_cwd and not args.ship:
        sys.stderr.write("Refusal: --smoke-cwd requires --ship\n")
        return 2
    cwd = Path(args.cwd).expanduser().resolve() if args.cwd else Path.cwd().resolve()
    runs_dir = Path(args.runs_dir).expanduser().resolve() if args.runs_dir else get_default_runs_dir()
    body_file = Path(args.body_file).expanduser().resolve()
    if not body_file.is_file():
        print(f"Refusal: --body-file not found: {body_file}")
        return 1
    tickets = list(args.ticket)
    spec = args.spec or (tickets[0] if tickets else None)
    head = _head_sha(cwd)

    def probe():
        return _preflight(cwd, body_file, spec, tickets, args.review, args.base, args.risk, runs_dir,
                          args.keep_ticket_open)

    blockers = probe()
    repairs = 0
    while True:
        body_blocks, missing_suite, other = _classify(blockers)
        if other:
            return _refuse("Refusal: finish stopped on non-body blocker(s)", other)
        if not body_blocks:
            break
        if repairs >= MAX_BODY_REPAIRS:
            return _refuse(f"Refusal: PR body still fails after {repairs} repair(s)", body_blocks)
        if not args.pr_writer_run:
            return _refuse("Refusal: PR body needs repair but --pr-writer-run was not given", body_blocks)
        problem = writer_run_problem(args.pr_writer_run, tickets, runs_dir)
        if problem:
            print(f"Refusal: --pr-writer-run {problem}")
            return 1
        rc = _resume_writer(args.pr_writer_run, body_file, body_blocks, cwd, runs_dir)
        if rc != 0:
            print(f"Refusal: PR body writer resume exited {rc}")
            return rc
        repairs += 1
        if (rc := _assert_head(head, cwd)) is not None:
            return rc
        if dirty := _dirty_worktree(cwd):
            return _refuse_dirty(dirty)
        blockers = probe()

    if missing_suite:
        if (rc := _assert_head(head, cwd)) is not None:
            return rc
        if dirty := _dirty_worktree(cwd):
            return _refuse_dirty(dirty)
        _mark_suite_board(tickets, "queued", cwd, runs_dir)
        old_suite_tickets = os.environ.get("AGY_TASK_SUITE_TICKETS")
        os.environ["AGY_TASK_SUITE_TICKETS"] = "\n".join(tickets)
        try:
            rc = _run_full_suite(cwd, tickets, runs_dir)
        finally:
            if old_suite_tickets is None:
                os.environ.pop("AGY_TASK_SUITE_TICKETS", None)
            else:
                os.environ["AGY_TASK_SUITE_TICKETS"] = old_suite_tickets
            _mark_suite_board(tickets, "", cwd, runs_dir)
        if rc != 0:
            reports = get_git_common_dir(cwd) / "compass" / "full-suite"
            print(f"Refusal: full suite failed (exit {rc}); reports under {reports}")
            return rc
        if (current := _head_sha(cwd)) != head:
            _remove_suite_record(cwd, [head, current])
            print(f"Refusal: HEAD changed during the full suite (was {head}, now {current}); "
                  "the full-suite record is not trustworthy. Rerun finish on the final commit")
            return 1
        if dirty := _dirty_worktree(cwd):
            _remove_suite_record(cwd, [head, _head_sha(cwd)])
            print("Refusal: worktree changed during the full suite; "
                  "the full-suite record is not trustworthy. Commit or revert, then rerun finish")
            print(dirty)
            return 1
        _write_suite_board(cwd, tickets, head)
        blockers = probe()

    if blockers:
        return _refuse("Refusal: finish still has blocker(s)", blockers)

    if (rc := _assert_head(head, cwd)) is not None:
        return rc
    record = get_git_common_dir(cwd) / "compass" / "full-suite" / f"{head}.json"
    lines = [
        "Finish: ready to release",
        f"HEAD: {head}",
        f"Full suite record: {record}",
        f"PR body: {body_file}",
        "可以发布",
    ]
    if _compass_changed(cwd, args.base, head):
        lines.append(COMPASS_REMINDER)
    print("\n".join(lines))
    if not args.ship:
        return 0
    return _ship_and_smoke(args, cwd, body_file, tickets, spec, runs_dir, head)


def _ship_and_smoke(args, cwd, body_file, tickets, spec, runs_dir, head) -> int:
    if dirty := _dirty_worktree(cwd):
        return _refuse_dirty(dirty)
    if (rc := _fill_suite_placeholder(cwd, body_file, head)) is not None:
        return rc
    rc, message = _ship_pr(args, cwd, body_file, tickets, spec, runs_dir)
    if rc != 0:
        print(f"Refusal: 开 PR 失败（ship 退出 {rc}）:\n{message.strip()}")
        return rc or 1
    print(message.strip())
    pr_url = _first_url(message) or message.strip()
    if not args.smoke_cwd:
        print(f"已开 PR（未试派）：{pr_url}")
        return 0
    problem = _run_smokes(args.smoke_cwd, runs_dir, head, cwd)
    if problem:
        print(f"Refusal: {problem}")
        return 1
    print(f"已开 PR 并试派通过：{pr_url}")
    return 0


def _ship_pr(args, cwd, body_file, tickets, spec, runs_dir) -> tuple[int, str]:
    body = parse_body_file_or_text(None, str(body_file))
    return ship_commit(
        repo_path=cwd, body=body, spec=spec, tickets=tickets, reviews=list(args.review),
        base_branch=args.base, runs_dir=runs_dir, risk=args.risk,
        keep_ticket_open=args.keep_ticket_open,
        pr_writer_run=args.pr_writer_run,
    )


def _first_url(message: str) -> str | None:
    match = re.search(r"https?://[^\s）)]+", message)
    return match.group(0).rstrip(".,;") if match else None


def _release_script(cwd: Path) -> Path:
    """Use the script in the release worktree so smoke matches the shipped code."""
    candidate = Path(cwd) / "skills/coding-compass/scripts/agy-task.py"
    return candidate if candidate.is_file() else ENTRY_POINT


def _run_smokes(smoke_cwds, runs_dir: Path, head: str, cwd: Path) -> str | None:
    """Spawn one read-only run per directory, wait for all, then check every receipt."""
    if not smoke_cwds:
        return None
    script = _release_script(cwd)
    run_ids, briefs = [], []
    try:
        for index, raw in enumerate(smoke_cwds, 1):
            smoke_cwd = Path(raw).expanduser().resolve()
            run_id = _smoke_run_id(head, index)
            brief = _write_smoke_brief(smoke_cwd, head)
            briefs.append(brief)
            rc = _spawn_smoke(run_id, brief, smoke_cwd, runs_dir, script)
            if rc != 0:
                return f"试派失败：第 {index} 个（{run_id}）spawn 退出 {rc}"
            run_ids.append(run_id)
        rc = _wait_smokes(run_ids, runs_dir, script)
        if rc != 0:
            reason = "等待超时" if rc == 2 else f"等待失败（wait 退出 {rc}）"
            return f"{reason}：{', '.join(run_ids)}"
        for index, run_id in enumerate(run_ids, 1):
            problem = _smoke_result_problem(run_id, runs_dir)
            if problem:
                return f"试派未通过：第 {index} 个（{run_id}）{problem}"
        return None
    finally:
        for brief in briefs:
            brief.unlink(missing_ok=True)


def _smoke_run_id(head: str, index: int) -> str:
    return f"finish-smoke-{head[:8]}-{index}-{os.urandom(2).hex()}"


def _write_smoke_brief(smoke_cwd: Path, head: str) -> Path:
    with tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", suffix=".md", delete=False, prefix="finish-smoke-"
    ) as stream:
        stream.write(SMOKE_BRIEF.format(cwd=smoke_cwd, head=head))
        return Path(stream.name)


def _spawn_smoke(run_id: str, brief: Path, smoke_cwd: Path, runs_dir: Path,
                 script: Path) -> int:
    argv = [
        sys.executable, str(script), "spawn", "--id", run_id, "--brief", str(brief),
        "--cwd", str(smoke_cwd), "--group", "investigation", "--detach",
        "--why", "finish: read-only release smoke", "--runs-dir", str(runs_dir),
    ]
    return _run_command(argv, smoke_cwd, SUITE_TIMEOUT_SECONDS)


def _wait_smokes(run_ids: list[str], runs_dir: Path, script: Path) -> int:
    argv = [
        sys.executable, str(script), "wait", "--id", *run_ids, "--timeout", SMOKE_TIMEOUT,
        "--no-watch", "--runs-dir", str(runs_dir),
    ]
    return _run_command(argv, runs_dir, SUITE_TIMEOUT_SECONDS)


def _smoke_result_problem(run_id: str, runs_dir: Path) -> str | None:
    done, status, result = check_run_done(Path(runs_dir) / run_id)
    if not done or result is None:
        return "找不到本轮 result.json"
    try:
        data = json.loads(result.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return f"读不了本轮 result.json（{result}）"
    if status != "SUCCESS":
        return f"终态为 {status}"
    receipt = data.get("receipt") if isinstance(data, dict) else None
    if not isinstance(receipt, dict) or not receipt.get("conclusion"):
        return "回执缺少 Conclusion"
    value = conclusion_status_value(
        str(receipt["conclusion"]), receipt.get("conclusion_label") == "结论"
    )
    if value.strip().lower() != "completed":
        return f"回执 Conclusion 为 {value}"
    return None


def _compass_changed(cwd: Path, base: str, head: str) -> bool:
    paths, _err = changed_files_since_base(cwd, base, head)
    return any(path.startswith(COMPASS_PREFIX) for path in paths)


def _head_sha(cwd: Path) -> str:
    branch = get_git_current_branch(cwd)
    if not branch:
        raise ValueError("detached HEAD; check out the release branch first")
    return get_git_branch_sha(cwd, branch)


def _dirty_worktree(cwd: Path) -> str:
    res = subprocess.run(get_git_cmd() + ["-C", str(cwd), "status", "--porcelain"],
                         capture_output=True, text=True, encoding="utf-8", errors="replace")
    if res.returncode != 0:
        raise ValueError(f"failed to inspect worktree status: {res.stderr.strip()}")
    return res.stdout.strip()


def _refuse_dirty(dirty: str) -> int:
    return _refuse(DIRTY_REFUSAL, [("worktree", dirty)])


def _assert_head(head: str, cwd: Path) -> int | None:
    current = _head_sha(cwd)
    if current == head:
        return None
    print(f"Refusal: HEAD changed during finish (was {head}, now {current}); rerun finish on one commit")
    return 1


def _preflight(cwd, body_file, spec, tickets, reviews, base, risk, runs_dir,
               keep_ticket_open=False) -> list[tuple[str, str]]:
    from git_remotes import resolve_git_github_repo

    body = parse_body_file_or_text(None, str(body_file))
    sha, target_repo = _head_sha(cwd), resolve_git_github_repo(cwd)
    gates = _ship_gates(
        cwd, body, spec, tickets, target_repo, list(reviews), False, None,
        LARGE_DIFFSTAT_THRESHOLD, base, sha, runs_dir, risk=risk,
        milestone_check=is_milestone_required(cwd), keep_ticket_open=keep_ticket_open,
    )
    blockers = [(gate, message) for gate, ok, message in gates if not ok]
    head_branch = get_git_current_branch(cwd)
    auto_title = _derive_pr_title(cwd, sha, head_branch, tickets, target_repo, runs_dir)
    title_refusal = _worker_title_refusal(
        auto_title, "请给工单设标题，或用 --new-ticket 建单。"
    )
    if title_refusal:
        existing_pr, _pr_repo, pr_error = find_existing_pr(
            cwd, head_branch, "origin", strict=True
        )
        if pr_error:
            print(f"Warning: 查已有 PR 失败，跳过标题检查：{pr_error}", file=sys.stderr)
        elif not existing_pr:
            blockers.append(("title", title_refusal))
    for ref in cross_repo_refs(spec, tickets, target_repo):
        blockers.append(("cross-repo refs", f"Refusal: Refs {ref['repo']}#{ref['number']} point(s) "
                         f"at another repository than {target_repo}"))
    return blockers


def _classify(blockers: list[tuple[str, str]]) -> tuple[list, bool, list]:
    body_blocks, other, missing_suite = [], [], False
    for gate, message in blockers:
        if gate == "full-suite record" and "No full-suite record found" in message:
            missing_suite = True
        elif gate == "PR body" and _is_body_fixable(message):
            body_blocks.append((gate, message))
        else:
            other.append((gate, message))
    return body_blocks, missing_suite, other


def _is_body_fixable(message: str) -> bool:
    problems = [line[2:] for line in message.splitlines() if line.startswith("- ")]
    return bool(problems) and all(problem.startswith(FIXABLE_BODY_PREFIXES) for problem in problems)


def _refuse(title: str, blockers: list[tuple[str, str]]) -> int:
    print(f"{title}: {len(blockers)}")
    for gate, message in blockers:
        print(f"[{gate}] {message.strip()}")
    return 1


def _resume_writer(run_id: str, body_file: Path, body_blocks: list, cwd: Path, runs_dir: Path) -> int:
    errors = "\n".join(message for _gate, message in body_blocks)
    brief = (f"请只修 PR 正文，解决下面机械检查原文列出的问题；不要改代码或其他文件。\n"
             f"正文文件：{body_file}\nHEAD：{_head_sha(cwd)}\n\n"
             f"检查原文：\n{errors}\n\n改完用一两句话说明改了哪里。\n")
    with tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", suffix=".md", delete=False, prefix="finish-brief-"
    ) as stream:
        stream.write(brief)
        brief_path = stream.name
    try:
        argv = [sys.executable, str(ENTRY_POINT), "resume", "--id", run_id, "--brief", brief_path,
                "--why", "finish: repair PR body", "--runs-dir", str(runs_dir), "--timeout", "60m",
                "--foreground"]
        return _run_command(argv, cwd, WRITER_TIMEOUT_SECONDS)
    finally:
        Path(brief_path).unlink(missing_ok=True)


def _mark_suite_board(
    tickets: list[str], state: str, cwd: Path, runs_dir: Path,
    pid: int | None = None,
) -> None:
    if not tickets:
        return
    try:
        from ..board_bridge import mark_full_suite
        from ..tickets import parse_ticket
        for ticket in tickets:
            parsed = parse_ticket(str(ticket))
            mark_full_suite(
                ticket, state, cwd=cwd,
                repo=parsed["repo"] if parsed else None,
                runs_dir=runs_dir,
                pid=pid,
            )
    except Exception as exc:
        sys.stderr.write(f"Warning: 进度板自动动作失败：{exc}\n")


def _remove_suite_record(cwd: Path, commits: list[str]) -> None:
    folder = get_git_common_dir(cwd) / "compass" / "full-suite"
    for sha in dict.fromkeys(commits):
        (folder / f"{sha}.json").unlink(missing_ok=True)


def _run_full_suite(
    cwd: Path, tickets: list[str] | None = None,
    runs_dir: Path | None = None,
) -> int:
    global _SUITE_CONTEXT
    suite = Path(cwd) / COMPASS_FULL_SUITE
    if not suite.is_file():
        return _run_command([
            sys.executable, str(ENTRY_POINT), "full-suite", "--cwd", str(cwd)
        ], cwd, SUITE_TIMEOUT_SECONDS)
    argv = [sys.executable, str(suite)]
    _SUITE_CONTEXT = (
        tickets or [],
        cwd,
        runs_dir or get_default_runs_dir(),
    )
    try:
        return _run_command(argv, cwd, SUITE_TIMEOUT_SECONDS)
    finally:
        _SUITE_CONTEXT = None


def _run_command(argv: list[str], cwd: Path, timeout: int) -> int:
    print("Run: " + subprocess.list2cmdline(argv), flush=True)
    context = _SUITE_CONTEXT
    if context is not None:
        tickets, board_cwd, board_runs = context
        process = subprocess.Popen(argv, cwd=str(cwd))
        _mark_suite_board(tickets, "running", board_cwd, board_runs, pid=process.pid)
        try:
            try:
                return process.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
                print(f"Refusal: command timed out after {timeout} seconds")
                return 124
        finally:
            _mark_suite_board(tickets, "", board_cwd, board_runs)
    try:
        return subprocess.run(argv, cwd=str(cwd), timeout=timeout).returncode
    except subprocess.TimeoutExpired:
        print(f"Refusal: command timed out after {timeout} seconds")
        return 124


def _is_placeholder_evidence_line(line: str) -> bool:
    """Whether a line is a full-suite evidence line carrying a placeholder."""
    match = EVIDENCE_PLACEHOLDER_LINE_RE.match(line)
    return bool(match and any(marker in line for marker in SUITE_PLACEHOLDER_MARKERS))


def _fill_placeholder_line(line: str, replacement: str) -> str:
    """Replace a placeholder evidence line's value, leaving other lines alone."""
    if not (match := EVIDENCE_PLACEHOLDER_LINE_RE.match(line)):
        return line
    if not _is_placeholder_evidence_line(line):
        return line
    if match.group("sep"):
        return f"{match.group('prefix')}{match.group('label')}{match.group('sep')}{replacement}"
    return f"{match.group('prefix')}完整测试：{replacement}"


def _rewrite_placeholder_lines(text: str, replacement: str) -> str:
    """Rewrite placeholder evidence lines while preserving each line ending."""
    result = []
    for line in text.splitlines(keepends=True):
        body = line.rstrip("\r\n")
        ending = line[len(body):]
        result.append(_fill_placeholder_line(body, replacement) + ending)
    return "".join(result)


def _fill_suite_placeholder(cwd: Path, body_file: Path, head: str) -> int | None:
    """Replace the explicit full-suite placeholder with this run's real counts."""
    try:
        text = body_file.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        print(f"Refusal: cannot read PR body {body_file}: {exc}")
        return 1
    if not any(_is_placeholder_evidence_line(line) for line in text.splitlines()):
        return None
    record = get_git_common_dir(cwd) / "compass" / "full-suite" / f"{head}.json"
    try:
        data = json.loads(record.read_text(encoding="utf-8"))
        ran, failures, errors, skipped = (
            data[key] for key in ("ran", "failures", "errors", "skipped")
        )
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"Refusal: cannot read full-suite counts from {record}: {exc}")
        return 1
    if isinstance(skipped, list):
        skipped = len(skipped)
    elif not isinstance(skipped, int):
        skipped = 0
    passed = ran - failures - errors - skipped
    replacement = f"{passed} 个测试全过（跳过 {skipped} 个），提交 {head[:8]}"
    text = _rewrite_placeholder_lines(text, replacement)
    try:
        body_file.write_text(text, encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        print(f"Refusal: cannot write PR body {body_file}: {exc}")
        return 1
    return None


def _write_suite_board(cwd: Path, tickets: list[str], head: str) -> None:
    """Write the fresh suite counts and SHA for each finished ticket."""
    record = get_git_common_dir(cwd) / "compass" / "full-suite" / f"{head}.json"
    try:
        data = json.loads(record.read_text(encoding="utf-8"))
        passed = data["ran"] - data["failures"] - data["errors"] - data["skipped"]
        from ..board_bridge import update_row

        for ticket in tickets:
            update_row(ticket, {"tests_passed": passed, "tests_sha": head,
                                "stage": "完整测试", "stage_key": "完整测试",
                                "result": f"完整测试通过 {passed}/{data['ran']}"}, cwd=cwd)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        sys.stderr.write(f"Warning: 进度板自动动作失败：{exc}\n")
