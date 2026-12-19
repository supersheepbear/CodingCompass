"""Read-only GitHub queries and label cleanup for the progress board."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

from agy_task.ship_git import get_gh_cmd
from agy_task.ticket_actions import post_closed_summary
from board_storage import BoardError

GH_TIMEOUT = 15
GH_WORKERS = 6


def gh_result(repo: str, number: int) -> dict[str, Any]:
    command = get_gh_cmd() + [
        "issue",
        "view",
        str(number),
        "-R",
        repo,
        "--json",
        "state,closedAt,milestone,title,body",
    ]
    try:
        result = subprocess.run(
            command, capture_output=True, text=True, timeout=GH_TIMEOUT, check=False
        )
    except subprocess.TimeoutExpired as exc:
        return {"ok": False, "reason": str(exc)}
    except OSError as exc:
        return {"ok": False, "reason": str(exc)}
    if result.returncode != 0:
        message = (result.stderr or result.stdout).strip()
        return {"ok": False, "reason": message or f"gh 退出码 {result.returncode}"}
    try:
        payload = json.loads(result.stdout)
    except ValueError:
        return {"ok": False, "reason": "gh 输出不是有效 JSON"}
    if not isinstance(payload, dict):
        return {"ok": False, "reason": "gh 输出不是对象"}
    state = str(payload.get("state", "")).upper()
    milestone = payload.get("milestone")
    title = str(milestone.get("title") or "").strip() if isinstance(milestone, dict) else ""
    body = payload.get("body")
    return {"ok": True, "state": state, "closedAt": payload.get("closedAt"),
            "milestone": title, "title": str(payload.get("title") or ""),
            "body": body, "body_ok": isinstance(body, str)}


def repo_has_milestones(repo: str) -> tuple[bool | None, str | None]:
    """Return whether the repository has any milestone, or a reason when gh fails."""
    command = get_gh_cmd() + ["api", f"repos/{repo}/milestones?state=all"]
    try:
        result = subprocess.run(
            command, capture_output=True, text=True, timeout=GH_TIMEOUT, check=False
        )
    except subprocess.TimeoutExpired as exc:
        return None, str(exc)
    except OSError as exc:
        return None, str(exc)
    if result.returncode != 0:
        message = (result.stderr or result.stdout).strip()
        return None, message or f"gh 退出码 {result.returncode}"
    try:
        payload = json.loads(result.stdout)
    except ValueError:
        return None, "gh 输出不是有效 JSON"
    if not isinstance(payload, list):
        return None, "gh 输出不是里程碑列表"
    return bool(payload), None


MILESTONE_NUMBER_RE = re.compile(r"\d+(?:\.\d+)*[A-Za-z]?")
_REPO_MILESTONE_CACHE: dict[str, bool | None] = {}


def milestone_label(title: str) -> str:
    clean = title.strip()
    match = MILESTONE_NUMBER_RE.search(clean)
    return match.group(0) if match else clean


def _milestone_fallback(
    repo: str, warnings: list[str], cache: dict[str, bool | None] | None = None
) -> str | None:
    cache = _REPO_MILESTONE_CACHE if cache is None else cache
    if repo not in cache:
        has, reason = repo_has_milestones(repo)
        if reason:
            warnings.append(f"读取 {repo} 的里程碑列表失败：{reason}")
            cache[repo] = None
        else:
            cache[repo] = has
    has = cache[repo]
    if has is None:
        return None
    return "未分" if has else repo.rsplit("/", 1)[-1]


def resolve_issue_milestone(
    repo: str,
    result: dict[str, Any],
    original: Any,
    warnings: list[str],
    cache: dict[str, bool | None] | None = None,
) -> Any:
    if not result.get("ok"):
        warnings.append(f"读取 {repo} 工单里程碑失败：{result.get('reason', '未知原因')}")
        return original
    title = str(result.get("milestone") or "").strip()
    if title:
        return milestone_label(title)
    fallback = _milestone_fallback(repo, warnings, cache)
    return fallback if fallback is not None else original


def prefetch_repo_milestones(
    tasks: list[tuple[str, str, int, str]],
    results: dict[str, dict[str, Any]],
    warnings: list[str],
) -> None:
    repos = {
        repo
        for row_id, repo, _number, _ticket in tasks
        if results.get(row_id, {}).get("ok")
        and results[row_id].get("state") != "CLOSED"
        and not str(results[row_id].get("milestone") or "").strip()
    }
    for repo in sorted(repos):
        _milestone_fallback(repo, warnings)


def query_parallel(tasks: list[tuple[str, str, int, str]]) -> dict[str, dict[str, Any]]:
    results: dict[str, dict[str, Any]] = {}
    if not tasks:
        return results
    with ThreadPoolExecutor(max_workers=min(GH_WORKERS, len(tasks))) as pool:
        futures = {
            pool.submit(gh_result, repo, number): row_id
            for row_id, repo, number, _ticket in tasks
        }
        for future, row_id in futures.items():
            results[row_id] = future.result()
    return results


def remove_label(repo: str, number: int, warnings: list[str] | None = None) -> str | None:
    command = get_gh_cmd() + [
        "issue",
        "edit",
        str(number),
        "-R",
        repo,
        "--remove-label",
        "进行中",
    ]
    try:
        result = subprocess.run(
            command, capture_output=True, text=True, timeout=GH_TIMEOUT, check=False
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        reason = str(exc)
    else:
        reason = None
        if result.returncode != 0:
            reason = (result.stderr or result.stdout).strip() or f"gh 退出码 {result.returncode}"
    if warnings is not None:
        post_closed_summary(repo, number, {}, warnings)
    return reason


# --- Issue identity, row normalization and summary parsing ---
TITLE_LIMIT = 40
SUMMARY_LIMIT = 120
PLACEHOLDERS = frozenset({"无单", "无", "待定", "pending", "none", "n/a", "na", "—", "-"})
_SENTENCE_END = re.compile(r"[。！？!?]|\.(?=\s|$)")
_INLINE_MARK = re.compile(r"(\*\*|__|~~|`|\*|_)")
_LINK_MARK = re.compile(r"!?\[([^\]]*)\]\([^)]*\)")
_TAG_MARK = re.compile(r"<[^>]+>")
GITHUB_RE = re.compile(
    r"^https?://(?:www\.)?github\.com/([^/]+)/([^/]+)/(issues|pull)/(\d+)(?:[/?#].*)?$", re.I
)
TICKET_RE = re.compile(r"^([^#\s]*#)(\d+)$")
HTTP_RE = re.compile(r"^https?://", re.I)


def _is_http(value: Any) -> bool:
    return isinstance(value, str) and bool(HTTP_RE.match(value.strip()))


def _github_ref(value: Any) -> tuple[str, int, str, str] | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    match = GITHUB_RE.match(text)
    if not match:
        return None
    owner, repo, kind, number = match.group(1), match.group(2), match.group(3), match.group(4)
    return f"{owner}/{repo}", int(number), kind.lower(), text


def _clip_title(value: Any) -> Any:
    return value.strip()[:TITLE_LIMIT] if isinstance(value, str) else value


def _collapse(value: str) -> str:
    return " ".join(value.split())


def _strip_inline(value: str) -> str:
    text = value.strip()
    text = re.sub(r"^(?:>\s*)+", "", text)
    text = re.sub(r"^(?:[-*+]|[0-9]+[.)])\s+", "", text)
    text = re.sub(r"<!--.*?-->", "", text)
    text = _LINK_MARK.sub(lambda match: match.group(1), text)
    text = _TAG_MARK.sub("", text)
    text = _INLINE_MARK.sub("", text)
    return _collapse(text)


def extract_issue_summary(body: Any) -> str:
    """Take one sentence from the first prose block of a GitHub issue body."""
    if not isinstance(body, str) or not body.strip():
        return ""
    lines = body.splitlines()
    fence = ""
    in_comment = False
    index = 0
    text = ""
    while index < len(lines):
        stripped = lines[index].strip()
        index += 1
        if fence:
            if stripped.startswith(fence):
                fence = ""
            continue
        if in_comment:
            if "-->" in stripped:
                in_comment = False
            continue
        if not stripped:
            continue
        if stripped.startswith("<!--"):
            if "-->" not in stripped:
                in_comment = True
            continue
        if stripped.startswith("```") or stripped.startswith("~~~"):
            fence = stripped[:3]
            continue
        if stripped.startswith("#"):
            continue
        if re.fullmatch(r"(-{3,}|={3,}|\*{3,}|_{3,})", stripped):
            continue
        block = [lines[index - 1]]
        while index < len(lines) and lines[index].strip():
            block.append(lines[index])
            index += 1
        text = _collapse(" ".join(_strip_inline(line) for line in block))
        break
    if not text:
        return ""
    match = _SENTENCE_END.search(text)
    if match:
        text = text[: match.end()]
    if len(text) > SUMMARY_LIMIT:
        text = text[: SUMMARY_LIMIT - 1] + "…"
    return text


def _summary_patch(value: Any) -> str | None:
    """Return a cleaned override, or None when the override should be cleared."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise BoardError("summary 必须是字符串或 null")
    text = _collapse(value)
    if not text:
        return None
    if len(text) > SUMMARY_LIMIT:
        raise BoardError(f"summary 超过 {SUMMARY_LIMIT} 字上限")
    return text


def _clean_stored_summary(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    text = _collapse(value)
    if not text or len(text) > SUMMARY_LIMIT:
        return None
    return text


def _ticket_text(row: dict[str, Any]) -> str:
    value = row.get("ticket")
    if value is None or str(value).strip() == "":
        value = row.get("issue")
    return "" if value is None else str(value).strip()


def _resolve_ticket(text: str, repositories: dict[str, str]) -> tuple[str, int, str]:
    if text.isdigit():
        repo = repositories.get("#")
        if not repo:
            raise BoardError("数字工单号需要先配置默认的 # 仓库映射")
        return repo, int(text), "#"
    match = TICKET_RE.match(text)
    if not match:
        raise BoardError(f"无法识别的工单号：{text}")
    prefix, number = match.group(1), int(match.group(2))
    repo = repositories.get(prefix)
    if not repo:
        raise BoardError(f"工单前缀没有仓库映射：{prefix}")
    return repo, number, prefix


def _explicit_ref(
    row: dict[str, Any], *, skip_url: bool = False, strict: bool = True
) -> tuple[str, int, str, str] | None:
    refs = []
    fields = ("issue", "ticket") if skip_url else ("url", "issue", "ticket")
    for field in fields:
        value = row.get(field)
        if _is_http(value):
            ref = _github_ref(value)
            if ref:
                refs.append(ref)
    if not refs:
        return None
    first = refs[0]
    if strict:
        for ref in refs[1:]:
            if (ref[0], ref[1]) != (first[0], first[1]):
                raise BoardError("显式完整链接之间指向不同的仓库或工单号")
    return first


def _display_url(row: dict[str, Any], *, skip_url: bool = False) -> str:
    fields = ("issue", "ticket") if skip_url else ("url", "issue", "ticket")
    for field in fields:
        value = row.get(field)
        if _is_http(value):
            return str(value).strip()
    return ""


def _ticket_url(row: dict[str, Any], repositories: dict[str, str]) -> str | None:
    ticket = _ticket_text(row)
    if not ticket:
        return None
    if _is_http(ticket):
        ref = _github_ref(ticket)
        if not ref:
            return None
        base = "pull" if ref[2] == "pull" else "issues"
        return f"https://github.com/{ref[0]}/{base}/{ref[1]}"
    try:
        repo, number, _prefix = _resolve_ticket(ticket, repositories)
    except BoardError:
        return None
    return f"https://github.com/{repo}/issues/{number}"


def _auto_pr_url(row: dict[str, Any], repositories: dict[str, str]) -> str | None:
    pr = row.get("pr")
    if pr is None or _is_http(pr):
        return None
    match = re.search(r"\d+", str(pr))
    ticket = _ticket_text(row)
    if not match or not ticket:
        return None
    if _is_http(ticket):
        ref = _github_ref(ticket)
        repo = ref[0] if ref else None
    else:
        try:
            repo, _number, _prefix = _resolve_ticket(ticket, repositories)
        except BoardError:
            return None
    return f"https://github.com/{repo}/pull/{match.group(0)}" if repo else None


def _normalize_row(
    row: dict[str, Any],
    repositories: dict[str, str],
    previous: dict[str, Any] | None = None,
    *,
    check_consistency: bool = True,
) -> tuple[dict[str, Any], tuple[str, int, str] | None]:
    out = dict(row)
    if "title" in out:
        out["title"] = _clip_title(out["title"])
    current_url = row.get("url")
    auto_url = _ticket_url(previous, repositories) if previous is not None else None
    url_is_auto = bool(
        _is_http(current_url) and auto_url and str(current_url).strip() == auto_url
    )
    auto_pr = _auto_pr_url(previous, repositories) if previous is not None else None
    current_pr_url = row.get("pr_url")
    pr_is_auto = bool(
        _is_http(current_pr_url) and auto_pr and str(current_pr_url).strip() == auto_pr
    )
    user_pr_url = (
        str(current_pr_url).strip()
        if _is_http(current_pr_url) and not pr_is_auto
        else ""
    )
    explicit = _explicit_ref(
        row, skip_url=url_is_auto, strict=check_consistency
    )
    display_url = _display_url(row, skip_url=url_is_auto)
    ticket = _ticket_text(row)
    if ticket and ticket in PLACEHOLDERS:
        raise BoardError(f"工单号不能是占位词：{ticket}")
    shorthand: tuple[str, int, str] | None = None
    if ticket and not _is_http(ticket):
        shorthand = _resolve_ticket(ticket, repositories)
    if explicit:
        repo, number, kind, url = explicit
        if check_consistency and shorthand and (shorthand[0], shorthand[1]) != (repo, number):
            raise BoardError("显式完整链接与可解析简称指向不同的仓库或工单号")
        ref = (repo, number, kind)
        display_url = display_url or url
    elif shorthand:
        repo, number, prefix = shorthand
        ref = (repo, number, "issue")
    else:
        ref = None
    if _is_http(current_url) and not url_is_auto:
        out["url"] = str(current_url).strip()
    elif display_url:
        out["url"] = display_url
    elif ref:
        base = "pull" if ref[2] == "pull" else "issues"
        out["url"] = f"https://github.com/{ref[0]}/{base}/{ref[1]}"
    elif current_url is not None and str(current_url).strip() and not _is_http(current_url):
        out["url"] = str(current_url).strip()
    else:
        out.pop("url", None)
    if user_pr_url:
        out["pr_url"] = user_pr_url
    else:
        pr = row.get("pr")
        if _is_http(pr):
            out["pr_url"] = str(pr).strip()
        elif pr is not None and str(pr).strip():
            match = re.search(r"\d+", str(pr))
            if match and ref:
                out["pr_url"] = f"https://github.com/{ref[0]}/pull/{match.group(0)}"
            else:
                out.pop("pr_url", None)
        else:
            out.pop("pr_url", None)
    return out, ref


def _link_repo(row: dict[str, Any], repositories: dict[str, str]) -> str | None:
    for field in ("url", "issue", "ticket"):
        value = row.get(field)
        if _is_http(value):
            ref = _github_ref(value)
            if ref:
                return ref[0]
    ticket = _ticket_text(row)
    if ticket and not _is_http(ticket):
        try:
            return _resolve_ticket(ticket, repositories)[0]
        except BoardError:
            return None
    return None


def _lenient_links(row: dict[str, Any], repositories: dict[str, str]) -> dict[str, Any]:
    out = dict(row)
    if not _is_http(out.get("url")):
        url = _display_url(row)
        if url:
            out["url"] = url
    if not _is_http(out.get("pr_url")):
        pr = out.get("pr")
        if _is_http(pr):
            out["pr_url"] = str(pr).strip()
        elif pr is not None and str(pr).strip():
            match = re.search(r"\d+", str(pr))
            repo = _link_repo(row, repositories)
            if match and repo:
                out["pr_url"] = f"https://github.com/{repo}/pull/{match.group(0)}"
    return out


def _sync_identity(
    row: dict[str, Any], repositories: dict[str, str]
) -> tuple[str, int] | None:
    ticket = _ticket_text(row)
    if ticket and not _is_http(ticket) and ticket not in PLACEHOLDERS:
        try:
            repo, number, _prefix = _resolve_ticket(ticket, repositories)
            return repo, number
        except BoardError:
            pass
    for field in ("url", "issue", "ticket"):
        value = row.get(field)
        if _is_http(value):
            ref = _github_ref(value)
            if ref and ref[2] in ("issue", "issues"):
                return ref[0], ref[1]
    return None
