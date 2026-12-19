"""Ship verification and PR creation/editing, with explicit opt-in merge."""

from pathlib import Path
import shlex
import subprocess
import sys
import tempfile

from .compass_config import is_milestone_required
from .run_folders import get_default_runs_dir
from .ship_cleanup import cleanup_after_merge
from .ship_git import (
    _repo_flag,
    check_branch_freshness,
    ensure_delete_branch_on_merge,
    find_existing_pr,
    get_commit_subject,
    get_gh_cmd,
    get_git_branch_sha,
    get_git_cmd,
    get_git_common_dir,
    get_git_current_branch,
    reset_origin_fallback_warnings,
)
from .project_risk import effective_review_risk
from .retro_counter import record_merged
from .self_check import check_self_check_records
from .ship_body_head import check_pr_body_head, has_head_line, rewrite_head_lines
from .ship_checks import (
    LARGE_DIFFSTAT_THRESHOLD,
    check_expiring_verify_tools,
    check_full_suite_record,
    check_pr_body,
    check_python_package,
    check_retro_reminder,
    check_reviews,
    check_ticket_milestones,
    check_test_growth,
    extract_ticket_number,
    is_change_large,
    spec_closed_in_body,
    ticket_repo,
    writer_run_problem,
)
from .ship_review_checks import check_minimum_review
from .tickets import parse_ticket

_WORKER_TITLE_PREFIXES = ("w-", "Merge ")


def _announce_head_rewrites(body: str, rewrites: list[str], dry_run: bool) -> None:
    if rewrites:
        prefix = "Dry run: 正文 HEAD 行将自动替换" if dry_run else "正文 HEAD 行已自动替换"
        print(f"{prefix}：{'; '.join(rewrites)}", file=sys.stderr)
    elif not has_head_line(body):
        print("正文里没有 HEAD 行，不自动添加，继续发布。", file=sys.stderr)


def _first_ticket_title(
    tickets: list[str], target_repo: str | None, runs_dir: Path
) -> str:
    """Return the first ticket's GitHub issue title, or '' when unavailable."""
    if not tickets:
        return ""
    ticket = tickets[0]
    number = extract_ticket_number(ticket)
    owner_repo = ticket_repo(ticket) or target_repo
    if not number or not owner_repo:
        return ""
    from .ticket_rule import fetch_issue_title
    return fetch_issue_title(owner_repo, int(number), runs_dir=runs_dir)


def _derive_pr_title(
    repo: Path,
    commit_sha: str,
    head_branch: str,
    tickets: list[str],
    target_repo: str | None,
    runs_dir: Path,
) -> str:
    """Use the first ticket title, falling back to the commit subject or branch."""
    ticket_title = _first_ticket_title(tickets, target_repo, runs_dir)
    if ticket_title:
        return ticket_title
    return get_commit_subject(repo, commit_sha) or head_branch


def _worker_title_refusal(
    title: str, fix_hint: str = "请用 --title 指定人要看的标题。"
) -> str | None:
    """Return a refusal when an auto-derived title looks like a worker commit line."""
    if not title.startswith(_WORKER_TITLE_PREFIXES):
        return None
    return (
        f"Refusal: 自动得到的 PR 标题 '{title}' 以 'w-' 或 'Merge ' 开头，"
        f"像 worker 的提交说明；{fix_hint}"
    )


def parse_body_file_or_text(body_arg: str | None, body_file_arg: str | None = None) -> str:
    """Extract PR body from either file path or inline text."""
    if body_file_arg:
        p = Path(body_file_arg)
        if p.is_file():
            return p.read_text(encoding="utf-8", errors="replace")
    if body_arg:
        p = Path(body_arg)
        if p.is_file():
            try:
                return p.read_text(encoding="utf-8", errors="replace")
            except Exception:
                pass
        return str(body_arg)
    return ""


def cross_repo_refs(spec: str | None, tickets: list[str], target_repo: str | None) -> list[dict]:
    """Return parsed ticket refs that point at a repository other than the checkout."""
    if not target_repo:
        return []
    refs = []
    for raw in ([spec] if spec else []) + list(tickets):
        parsed = parse_ticket(str(raw))
        if parsed and parsed["repo"].casefold() != target_repo.casefold():
            refs.append(parsed)
    return refs


def _cross_repo_labels(refs: list[dict]) -> list[str]:
    return [f"Refs {r['repo']}#{r['number']}" for r in refs]


def _posix_quote(value: str) -> str:
    """Quote one argument for a POSIX shell (bash/sh)."""
    return shlex.quote(str(value))


DRY_RUN_REPORT_ORDER = {
    "milestones": 0,
    "full-suite record": 0,
    "self-check": 0,
    "expiring tools": 0,
    "large change": 1,
    "reviews": 1,
    "test growth": 2,
    "python package": 3,
    "PR body": 4,
    "cross-repo refs": 5,
}
DRY_RUN_OK = "Dry run: no blockers"


def _ship_gates(
    repo: Path,
    body: str,
    spec: str | None,
    tickets: list[str],
    target_repo: str | None,
    reviews: list[str],
    is_large: bool,
    allow_test_growth: str | None,
    threshold: int,
    base_branch: str,
    commit_sha: str,
    runs_dir: Path,
    risk: str = "high",
    milestone_check: bool = False,
    keep_ticket_open: bool = False,
    merge: bool = False,
):
    """Yield (gate name, ok, message) in execution order; callers may stop early."""
    if milestone_check:
        yield "milestones", *check_ticket_milestones(tickets, target_repo)
    yield "full-suite record", *check_full_suite_record(repo, commit_sha)
    yield "self-check", *check_self_check_records(repo, base_branch, commit_sha)
    closed_refs = list(tickets)
    if spec and spec_closed_in_body(body, spec):
        closed_refs.append(spec)
    yield "expiring tools", *check_expiring_verify_tools(repo, closed_refs, commit_sha, target_repo)
    yield "python package", *check_python_package(repo)
    yield "PR body", *check_pr_body(body, spec, tickets, target_repo, keep_ticket_open)
    yield "PR body HEAD", *check_pr_body_head(body, commit_sha)
    large, err_diff = is_change_large(
        repo, base_branch, commit_sha, explicit_large=is_large, threshold=threshold
    )
    if err_diff:
        yield "large change", False, err_diff
    else:
        effective_risk, high_risk_hit, risk_err = effective_review_risk(repo, base_branch, commit_sha, risk)
        if risk_err:
            yield "reviews", False, risk_err
        elif merge and not reviews:
            yield "reviews", False, (
                f"Refusal: Review requires 逐个传齐全部正式审查记录：--merge 且风险为 {effective_risk} 时"
                "必须显式传 --review（重复传 --review <run-id>），不能省略。"
            )
        elif large or reviews or high_risk_hit:
            yield "reviews", *check_reviews(
                runs_dir, reviews, risk=effective_risk, commit_sha=commit_sha, repo_path=repo,
                base_branch=base_branch, high_risk_hit=high_risk_hit,
            )
        else:
            ticket_ids = {
                (owner_repo.casefold(), int(number))
                for ticket in tickets
                if (owner_repo := ticket_repo(ticket) or target_repo)
                and (number := extract_ticket_number(ticket))
            }
            yield "reviews", *check_minimum_review(runs_dir, ticket_ids, commit_sha)
    yield "test growth", *check_test_growth(repo, base_branch, commit_sha, allow_test_growth)


def ship_commit(
    repo_path: Path,
    body: str,
    spec: str | None = None,
    tickets: list[str] | None = None,
    reviews: list[str] | None = None,
    is_large: bool = False,
    allow_test_growth: str | None = None,
    threshold: int = LARGE_DIFFSTAT_THRESHOLD,
    base_branch: str = "main",
    head_branch: str | None = None,
    remote: str = "origin",
    title: str | None = None,
    merge_strategy: str = "merge",
    runs_dir: Path | None = None,
    merge: bool = False,
    no_cleanup: bool = False,
    keep_ticket_open: bool = False,
    dry_run: bool = False,
    fix_body_head: bool = False,
    risk: str = "high",
    skip_retro: str | None = None,
    pr_writer_run: str | None = None,
) -> tuple[int, str]:
    """Verify gates, push and create/edit a PR; merge only when explicitly requested.

    With dry_run, evaluate every gate, run read-only repo check, report all blockers,
    and never push or mutate PR/repo settings.
    """
    if dry_run and merge:
        return 1, "Refusal: --dry-run cannot be combined with --merge"
    if skip_retro is not None and not str(skip_retro).strip():
        return 1, "Refusal: --skip-retro requires a non-empty reason"

    reset_origin_fallback_warnings()
    repo = repo_path.resolve()
    tickets = tickets or []
    if spec is None and tickets:
        spec = tickets[0]
    reviews = reviews or []
    runs_dir = runs_dir or get_default_runs_dir()
    if pr_writer_run:
        problem = writer_run_problem(pr_writer_run, tickets, runs_dir)
        if problem:
            return 1, f"Refusal: --pr-writer-run {problem}"

    from git_remotes import resolve_git_github_repo
    target_repo = resolve_git_github_repo(repo)

    if not head_branch:
        try:
            head_branch = get_git_current_branch(repo)
        except Exception as e:
            return 1, f"Refusal: Failed to get current branch: {e}"

    if not head_branch:
        return 1, "Refusal: Cannot ship detached HEAD without explicit head_branch"

    try:
        commit_sha = get_git_branch_sha(repo, head_branch)
    except Exception as e:
        return 1, f"Refusal: Failed to resolve branch tip SHA for '{head_branch}': {e}"

    head_rewrites: list[str] = []
    if fix_body_head:
        body, head_rewrites = rewrite_head_lines(body, commit_sha)

    milestone_required = False
    if merge or dry_run:
        try:
            milestone_required = is_milestone_required(repo)
        except ValueError as exc:
            return 1, str(exc)

    gates = _ship_gates(
        repo, body, spec, tickets, target_repo, reviews, is_large,
        allow_test_growth, threshold, base_branch, commit_sha, runs_dir, risk=risk,
        milestone_check=milestone_required, keep_ticket_open=keep_ticket_open, merge=merge,
    )
    if dry_run:
        if warn := ensure_delete_branch_on_merge(target_repo, dry_run=True):
            print(warn, file=sys.stderr)
        check_retro_reminder(
            body, tickets, target_repo, reviews, runs_dir,
            skip_retro=skip_retro, dry_run=True,
        )
        check_branch_freshness(
            repo, remote, base_branch, head_branch, commit_sha, require_merge=False,
        )
        blockers = [(gate, message) for gate, ok, message in gates if not ok]
        _announce_head_rewrites(body, head_rewrites, dry_run=True)
        title_refusal = None
        if not title:
            title = _derive_pr_title(
                repo, commit_sha, head_branch, tickets, target_repo, runs_dir
            )
            title_refusal = _worker_title_refusal(title)
        if title_refusal:
            existing_pr, _pr_repo, pr_error = find_existing_pr(
                repo, head_branch, remote, strict=True
            )
            if pr_error:
                print(
                    f"Warning: 查已有 PR 失败，跳过标题检查：{pr_error}",
                    file=sys.stderr,
                )
            elif not existing_pr:
                blockers.append(("title", title_refusal))
        cross_labels = _cross_repo_labels(cross_repo_refs(spec, tickets, target_repo))
        if cross_labels:
            blockers.append((
                "cross-repo refs",
                f"Refusal: {', '.join(cross_labels)} point(s) at another repository than "
                f"{target_repo}; ship would refuse to create the PR automatically",
            ))
        if not blockers:
            return 0, DRY_RUN_OK
        blockers.sort(key=lambda item: DRY_RUN_REPORT_ORDER.get(item[0], 1))
        lines = [f"Dry run: {len(blockers)} blocker(s)"]
        lines.extend(f"[{gate}] {message.strip()}" for gate, message in blockers)
        return 1, "\n".join(lines)

    for _gate, ok, message in gates:
        if not ok:
            return 1, message

    _announce_head_rewrites(body, head_rewrites, dry_run=False)

    freshness_refusal = check_branch_freshness(
        repo, remote, base_branch, head_branch, commit_sha, require_merge=merge,
    )
    if freshness_refusal:
        return 1, freshness_refusal

    existing_pr = None
    pr_repo = None
    title_refusal = None
    if merge:
        existing_pr, pr_repo, pr_error = find_existing_pr(repo, head_branch, remote, strict=True)
        if pr_error:
            print(
                f"Warning: 查已有 PR 失败，为免重复建 PR 已停止：{pr_error}",
                file=sys.stderr,
            )
            return 1, f"Refusal: 查已有 PR 失败，为免重复建 PR 已停止：{pr_error}"
        pr_base = (existing_pr or {}).get("baseRefName")
        if existing_pr and pr_base != base_branch:
            shown = pr_base or "未知"
            return 1, (
                f"Refusal: 已有 PR 的目标分支是 '{shown}'，与本次 --base "
                f"'{base_branch}' 不一致，拒绝合并。"
            )
    if not title:
        title = _derive_pr_title(
            repo, commit_sha, head_branch, tickets, target_repo, runs_dir
        )
        title_refusal = _worker_title_refusal(title)
        if title_refusal and not existing_pr:
            existing_pr, pr_repo, pr_error = find_existing_pr(
                repo, head_branch, remote, strict=True
            )
            if pr_error:
                print(
                    f"Warning: 查已有 PR 失败，跳过标题检查：{pr_error}",
                    file=sys.stderr,
                )
                existing_pr, pr_repo = None, None
            elif not existing_pr:
                return 1, title_refusal

    check_retro_reminder(
        body, tickets, target_repo, reviews, runs_dir,
        skip_retro=skip_retro, dry_run=False,
    )

    git_cmd = get_git_cmd()
    gh_cmd = get_gh_cmd()

    push_res = subprocess.run(
        git_cmd + ["-C", str(repo), "push", remote, head_branch],
        capture_output=True,
        text=True,
    )
    if push_res.returncode != 0:
        return 1, f"Refusal: git push failed: {push_res.stderr.strip() or push_res.stdout.strip()}"

    if warn := ensure_delete_branch_on_merge(target_repo, gh_cmd=gh_cmd):
        print(warn, file=sys.stderr)

    cross_refs = cross_repo_refs(spec, tickets, target_repo)
    if cross_refs:
        labels = _cross_repo_labels(cross_refs)
        body_path = get_git_common_dir(repo) / "compass" / "pr-bodies" / f"{commit_sha}.md"
        body_path.parent.mkdir(parents=True, exist_ok=True)
        body_text = body.rstrip()
        missing = [label for label in labels if label.casefold() not in body.casefold()]
        if missing:
            body_text += "\n\n" + "\n".join(missing)
        body_path.write_text(body_text + "\n", encoding="utf-8")
        command = " ".join(
            _posix_quote(part)
            for part in (
                "gh", "pr", "create",
                "--repo", target_repo,
                "--head", head_branch,
                "--base", base_branch,
                "--title", title,
                "--body-file", str(body_path),
            )
        )
        return 1, (
            f"Refusal: {', '.join(labels)} point(s) at another repository than {target_repo}; "
            f"ship will not drop the link. Branch {head_branch} is pushed; create the PR manually "
            f"in a POSIX shell (bash/sh):\n{command}"
        )

    if existing_pr is None:
        existing_pr, pr_repo, pr_error = find_existing_pr(repo, head_branch, remote)
        if pr_error:
            print(
                f"Warning: 查已有 PR 失败，为免重复建 PR 已停止：{pr_error}",
                file=sys.stderr,
            )
            return 1, f"Refusal: 查已有 PR 失败，为免重复建 PR 已停止：{pr_error}"
        if existing_pr is None and title_refusal:
            return 1, title_refusal

    with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".md", delete=False) as stream:
        stream.write(body)
        body_file = stream.name
    try:
        if existing_pr:
            pr_url = existing_pr["url"]
            pr_number = str(existing_pr["number"])
            edit_cmd = gh_cmd + [
                "pr", "edit", pr_number, "--body-file", body_file,
                *_repo_flag(pr_repo),
            ]
            edit_res = subprocess.run(edit_cmd, cwd=str(repo), capture_output=True, text=True)
            if edit_res.returncode != 0:
                return 1, f"Refusal: gh pr edit failed: {edit_res.stderr.strip() or edit_res.stdout.strip()}"
        else:
            create_cmd = gh_cmd + [
                "pr", "create",
                "--head", head_branch,
                "--base", base_branch,
                "--title", title,
                "--body-file", body_file,
                *_repo_flag(pr_repo),
            ]
            create_res = subprocess.run(create_cmd, cwd=str(repo), capture_output=True, text=True)
            if create_res.returncode != 0:
                return 1, f"Refusal: gh pr create failed: {create_res.stderr.strip() or create_res.stdout.strip()}"
            pr_url = create_res.stdout.strip()
            pr_number = pr_url.rstrip("/").rsplit("/", 1)[-1]
    finally:
        Path(body_file).unlink(missing_ok=True)

    _board_ship_result(target_repo, tickets, pr_number, pr_url, repo)
    if not merge:
        return 0, f"Ship succeeded: {pr_url} — 按合并许可规则处理（见 gates.md）。"

    try:
        current_tip = get_git_branch_sha(repo, head_branch)
    except Exception as e:
        return 1, f"Refusal: Failed to verify branch tip before merge: {e}"

    if current_tip != commit_sha:
        return 1, f"Refusal: Branch '{head_branch}' moved before merge (was {commit_sha}, now {current_tip})"

    merge_flag = f"--{merge_strategy}" if merge_strategy in ("merge", "squash", "rebase") else "--merge"
    merge_cmd = gh_cmd + [
        "pr", "merge", pr_number, merge_flag,
        "--match-head-commit", commit_sha, *_repo_flag(pr_repo),
    ]
    merge_res = subprocess.run(merge_cmd, cwd=str(repo), capture_output=True, text=True)
    if merge_res.returncode != 0:
        return 1, f"Refusal: gh pr merge failed: {merge_res.stderr.strip() or merge_res.stdout.strip()}"

    from git_remotes import resolve_git_github_repo
    from .run_summary import sync_repo_warning
    sync_repo_warning(resolve_git_github_repo(repo), runs_dir)
    if not keep_ticket_open:
        _board_ship_merged(target_repo, tickets, runs_dir, repo)
    try:
        from .ticket_actions import merge_target_repo, post_ruling_comments
        merge_repo = merge_target_repo(pr_url, pr_repo)
        refs = _board_ticket_refs(tickets, merge_repo)
        post_ruling_comments(refs, runs_dir, pr_number, merge_repo)
    except Exception as exc:
        print(f"Warning: 贴裁定评论失败：{exc}", file=sys.stderr)
    try:
        record_merged(runs_dir, tickets, repo_hint=target_repo, pr_url=pr_url)
    except (OSError, TypeError, ValueError) as exc:
        print(f"Warning: 复盘计数写入失败：{exc}", file=sys.stderr)

    cleanup_line = ""
    if not no_cleanup:
        try:
            cleanup_line = cleanup_after_merge(
                repo,
                base_branch=base_branch,
                head_branch=head_branch,
                remote=remote,
                tickets=tickets,
                runs_dir=runs_dir,
                head_sha=commit_sha,
                keep_ticket_temp=keep_ticket_open,
            )
        except Exception as e:
            cleanup_line = f"Cleanup skipped: {' '.join(str(e).split())}"

    message = f"Ship succeeded for commit {commit_sha} ({head_branch})"
    if milestone_required:
        message += "。如果这张单改变了阶段状态，就更新路线图那一行的状态句；子单进度写到总单里"
    if cleanup_line:
        message += f". {cleanup_line}"
    return 0, message



def _ticket_repo_hint(tickets) -> str | None:
    for ticket in tickets or []:
        parsed = parse_ticket(str(ticket))
        if parsed:
            return parsed["repo"]
    return None


def _board_ticket_refs(tickets, target_repo: str | None) -> list[dict]:
    """Normalize '#N' and 'owner/repo#N' tickets for board automatic actions."""
    refs = []
    for ticket in tickets or []:
        parsed = parse_ticket(str(ticket))
        number = parsed["number"] if parsed else extract_ticket_number(str(ticket))
        repo = parsed["repo"] if parsed else target_repo
        if repo and number:
            refs.append({"repo": repo, "number": int(number)})
    return refs


def _board_ship_result(target_repo, tickets, pr_number, pr_url, cwd) -> None:
    target_repo = target_repo or _ticket_repo_hint(tickets)
    refs = _board_ticket_refs(tickets, target_repo)
    if not refs:
        return
    try:
        from .board_bridge import update_row

        update_row(refs, {"pr": str(pr_number), "pr_url": str(pr_url),
                          "stage": "合并", "stage_key": "合并"},
                   cwd=cwd, repo=refs[0]["repo"])
    except Exception as exc:
        sys.stderr.write(f"Warning: 进度板自动动作失败：{exc}\n")


def _board_ship_merged(target_repo, tickets, runs_dir, cwd) -> None:
    target_repo = target_repo or _ticket_repo_hint(tickets)
    refs = _board_ticket_refs(tickets, target_repo)
    if not refs:
        return
    try:
        from .board_bridge import is_bridge_enabled, read_row, remove_row

        if not is_bridge_enabled(cwd, refs[0]["repo"]):
            return
        from .ticket_actions import post_closed_summary, remove_state_label

        for repo_name, number in ((ref["repo"], ref["number"]) for ref in refs):
            row = read_row([{"repo": repo_name, "number": number}], repo=repo_name) or {}
            remove_row([{"repo": repo_name, "number": number}], cwd=cwd, repo=repo_name)
            for label in ("进行中", "等你拍板"):
                reason = remove_state_label(repo_name, number, label)
                if reason and "not found" not in reason.casefold():
                    sys.stderr.write(f"Warning: 摘“{label}”标签失败：{reason}\n")
            post_closed_summary(repo_name, number, row, runs_dir=runs_dir)
    except Exception as exc:
        sys.stderr.write(f"Warning: 进度板自动动作失败：{exc}\n")
