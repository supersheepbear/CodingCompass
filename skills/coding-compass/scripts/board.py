#!/usr/bin/env python3
"""Maintain the progress board under the local directory from local.json."""

from __future__ import annotations

import fcntl
import json
import os
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))
from board_gh import (
    _clean_stored_summary,
    _clip_title,
    _is_http,
    _lenient_links,
    _link_repo,
    _normalize_row,
    _summary_patch,
    _sync_identity,
    _ticket_text,
    extract_issue_summary,
    prefetch_repo_milestones,
    query_parallel,
    remove_label,
    resolve_issue_milestone,
)
from board_storage import BoardError, STATUSES, atomic_write_json as _atomic_write_json, load_json as _load_json, parse_due as _parse_due
from board_timeline import (
    STAGE_NAMES,
    append_timeline,
    change_entry,
    load_timeline,
    stage_index,
    stage_state,
    stalled,
)
from board_runs import (
    full_suite_state as _full_suite_state,
    live_status as _live_status,
    owner_session_name as _owner_session_name,
    review_state as _review_state,
    apply_writer_result as _apply_writer_result,
    decide_next_text as _decide_next_text,
    default_next_step as _default_next_step,
    latest_writer_results as _latest_writer_results,
    run_end_times as _run_end_times,
    run_owner_sessions as _run_owner_sessions,
    running_run_ids as _running_run_ids,
    running_ticket_workers as _running_ticket_workers,
    running_workers as _running_workers,
    session_names as _session_names,
    waiting_reason as _waiting_reason,
)
from compass_local import LocalConfigError, load_local_config, local_path

SYNC_STATUSES = STATUSES
ET = ZoneInfo("America/New_York")
USAGE = "usage: board.py set <id> <json> [--due <ISO>] | remove <id> | note <text> | build | sync"

def _now_et() -> str:
    return datetime.now(ET).isoformat(timespec="seconds")

def _to_et(value: Any) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(ET).isoformat(timespec="seconds")


def _repository_map(section: dict[str, Any]) -> dict[str, str]:
    raw = section.get("ticket_repositories", {})
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise BoardError("board.ticket_repositories 必须是对象")
    repositories: dict[str, str] = {}
    for prefix, repo in raw.items():
        if not isinstance(prefix, str) or not prefix.endswith("#"):
            raise BoardError("工单前缀必须以 # 结尾")
        if not isinstance(repo, str) or "/" not in repo.strip():
            raise BoardError(f"工单前缀 {prefix} 的仓库必须是 owner/repo")
        repositories[prefix] = repo.strip()
    return repositories


def _board_settings(home: Path) -> tuple[Path, dict[str, str]] | None:
    try:
        config = load_local_config(home)
    except LocalConfigError as exc:
        raise BoardError(str(exc)) from exc
    section = config.get("board")
    if section is None:
        return None
    if not isinstance(section, dict):
        raise BoardError("board 配置必须是对象")
    directory = section.get("directory")
    if not isinstance(directory, str) or not directory.strip():
        raise BoardError("board.directory 必须是非空路径")
    try:
        root = local_path(directory, home)
    except LocalConfigError as exc:
        raise BoardError(str(exc)) from exc
    url = section.get("url")
    if url is not None and not isinstance(url, str):
        raise BoardError("board.url 必须是字符串")
    return root, _repository_map(section)


def _ensure_directories(root: Path) -> None:
    (root / "data" / "rows").mkdir(parents=True, exist_ok=True)
    (root / "data" / "meta").mkdir(parents=True, exist_ok=True)


BOARD_LOCK_TIMEOUT_SEC = 2.0


def _lock_timeout() -> float:
    try:
        value = float(os.environ.get("AGY_TASK_BOARD_LOCK_TIMEOUT_SEC", BOARD_LOCK_TIMEOUT_SEC))
    except ValueError:
        return BOARD_LOCK_TIMEOUT_SEC
    return value if value > 0 else BOARD_LOCK_TIMEOUT_SEC


@contextmanager
def _lock(root: Path) -> Iterator[None]:
    _ensure_directories(root)
    lock_path = root / "data" / ".board.lock"
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o644)
    deadline = time.monotonic() + _lock_timeout()
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise BoardError("进度板正被占用，跳过本次写入")
                time.sleep(0.05)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _row_path(root: Path, row_id: str) -> Path:
    return root / "data" / "rows" / f"{row_id}.json"


def _validate_row_id(row_id: str) -> None:
    if not row_id or "/" in row_id or "\\" in row_id or row_id.startswith("."):
        raise BoardError("id 只能是单个文件名，不能含 /、\\ 或以 . 开头")


def _load_rows(root: Path) -> dict[str, dict[str, Any]]:
    rows_dir = root / "data" / "rows"
    if not rows_dir.is_dir():
        return {}
    rows: dict[str, dict[str, Any]] = {}
    for path in sorted(rows_dir.glob("*.json")):
        data = _load_json(path)
        if not isinstance(data, dict):
            raise BoardError(f"data/rows/{path.name} 必须是对象")
        rows[path.stem] = data
    return rows


def _load_note(root: Path) -> str:
    note_path = root / "data" / "meta" / "note.json"
    if not note_path.is_file():
        return ""
    data = _load_json(note_path)
    if not isinstance(data, dict):
        raise BoardError("data/meta/note.json 必须是对象")
    return str(data.get("text", ""))


def _add_project_fields(
    item: dict[str, Any], row_id: str, repositories: dict[str, str]
) -> None:
    item["row_id"] = row_id
    repo = _link_repo(item, repositories)
    if repo:
        item["project"] = repo
    identity = _sync_identity(item, repositories)
    if identity:
        item["issue_number"] = identity[1]
        ticket = _ticket_text(item)
        item["issue_label"] = ticket if ticket and not _is_http(ticket) else f"#{identity[1]}"


def _aggregate(
    rows: dict[str, dict[str, Any]], note: str, repositories: dict[str, str]
) -> dict[str, Any]:
    normalized = []
    now = datetime.now(timezone.utc)
    running_ids = _running_run_ids()
    session_names = _session_names(Path.home())
    identities = {
        identity
        for row in rows.values()
        if (identity := _sync_identity(row, repositories)) is not None
    }
    custom_runs = {
        Path(str(row["runs_dir"]))
        for row in rows.values()
        if isinstance(row.get("runs_dir"), str) and row.get("runs_dir")
    }
    identity_keys = {(repo.casefold(), number) for repo, number in identities}
    review_run_ids: set[str] = set()
    for row in rows.values():
        entries = row.get("review_verdicts")
        for entry in entries if isinstance(entries, list) else []:
            if isinstance(entry, dict) and entry.get("run"):
                review_run_ids.add(str(entry["run"]))
        for worker in row.get("active_workers") or []:
            if isinstance(worker, dict) and worker.get("id"):
                review_run_ids.add(str(worker["id"]))
    run_ends = _run_end_times(review_run_ids, custom_runs)
    owner_sessions = _run_owner_sessions(identity_keys, custom_runs)
    ticket_workers = _running_ticket_workers(identity_keys, custom_runs)
    writer_results = _latest_writer_results(identity_keys, custom_runs)
    for row_id, row in rows.items():
        identity = _sync_identity(row, repositories)
        try:
            item, _ref = _normalize_row(row, repositories)
        except BoardError:
            item = _lenient_links(row, repositories)
        item["timeline"] = load_timeline(identity, row_id)
        item["ticket_ok"] = identity is not None
        item["stage_bar"] = stage_state(item)
        derived = None
        if identity is not None:
            derived = writer_results.get((identity[0].casefold(), identity[1]))
        _apply_writer_result(item, derived)
        decided = _decide_next_text(item, derived, run_ends)
        if decided is not None:
            item["decided_next_text"] = decided
            item["next_step"] = decided
        elif not str(item.get("next_step") or "").strip() and not str(
            item.get("action") or ""
        ).strip():
            item["next_step"] = _default_next_step(item)
        for field in ("summary", "issue_summary"):
            cleaned = _clean_stored_summary(item.get(field))
            if cleaned is None:
                item.pop(field, None)
            else:
                item[field] = cleaned
        _add_project_fields(item, row_id, repositories)
        if identity is not None and not str(item.get("owner_session") or "").strip():
            fallback = owner_sessions.get((identity[0].casefold(), identity[1]))
            if fallback:
                item["owner_session"] = fallback
        extra_workers = (
            ticket_workers.get((identity[0].casefold(), identity[1]), [])
            if identity is not None else []
        )
        if (
            not _full_suite_state(item)
            and (
                str(item.get("full_suite_state") or "")
                or item.get("full_suite_running") is True
            )
        ):
            item["full_suite_state"] = ""
            item["full_suite_running"] = False
            item["full_suite_pid"] = 0
        item["running_workers"] = _running_workers(item, running_ids, extra_workers)
        item["live_status"] = _live_status(item, running_ids, extra_workers)
        item["waiting_reason"] = _waiting_reason(item, item["live_status"])
        item["review_pending"] = _review_state(item)[0]
        owner = _owner_session_name(item, session_names)
        if owner:
            item["owner_session_name"] = owner
        item.setdefault("last_activity_at", item.get("updated", ""))
        item["stalled"] = stalled(item, now)
        normalized.append(item)
    normalized.sort(key=lambda item: str(item.get("updated", "")), reverse=True)
    return {
        "rows": normalized,
        "note": note,
        "mode": "github" if repositories else "legacy",
        "repo": repositories.get("#") or next(iter(sorted(repositories.values())), ""),
    }


def _relative(root: Path, path: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return str(path)


def _set_candidate(
    existing: dict[str, Any], patch: dict[str, Any], repositories: dict[str, str]
) -> tuple[dict[str, Any], tuple[str, int] | None, str]:
    if not isinstance(existing, dict):
        raise BoardError("set 的目标行必须是对象")
    merged = dict(existing)
    merged.update(patch)
    status = str(merged.get("status", ""))
    if status not in STATUSES:
        raise BoardError("status 只能是：" + "、".join(STATUSES))
    merged.setdefault("ticket", "")
    check_links = bool({"ticket", "url"} & set(patch))
    normalized, _ref = _normalize_row(
        merged, repositories, previous=existing, check_consistency=check_links
    )
    return normalized, _sync_identity(normalized, repositories), status


def _cmd_set(
    root: Path, repositories: dict[str, str], row_id: str, patch_text: str, due: str | None = None
) -> None:
    _validate_row_id(row_id)
    try:
        patch = json.loads(patch_text)
    except ValueError as exc:
        raise BoardError("set 的第二个参数必须是 JSON 对象") from exc
    if not isinstance(patch, dict):
        raise BoardError("set 的第二个参数必须是 JSON 对象")
    patch = dict(patch)
    patch.pop("milestone", None)
    patch.pop("issue_summary", None)
    if due is not None:
        patch["due"] = due
    if "due" in patch and patch["due"] is not None:
        parsed = _parse_due(patch["due"])
        if parsed is None:
            raise BoardError("--due 需要带时区的 ISO 时间")
        patch["due"] = parsed.isoformat()
    if "stage" in patch:
        patch["stage_key"] = STAGE_NAMES[stage_index({"stage": patch["stage"]})]
    summary_clear = False
    if "summary" in patch:
        cleaned = _summary_patch(patch["summary"])
        if cleaned is None:
            summary_clear = True
            patch.pop("summary")
        else:
            patch["summary"] = cleaned
    row_path = _row_path(root, row_id)
    with _lock(root):
        existing = _load_json(row_path) if row_path.is_file() else {}
        normalized, timeline_identity, status = _set_candidate(existing, patch, repositories)
        if summary_clear:
            normalized.pop("summary", None)
        if timeline_identity is None:
            raise BoardError("活行必须带上已配置前缀的工单号或完整 issue 链接")
        now = _now_et()
        if "next_step" in patch and str(patch.get("next_step") or "").strip():
            normalized["next_step_at"] = now
        normalized["updated"] = now
        normalized["last_activity_at"] = now
        if status == "进行中" and not normalized.get("started_at"):
            normalized["started_at"] = now
        entry = change_entry(existing or None, normalized, now)
        if entry is not None:
            append_timeline(timeline_identity, row_id, entry)
        _atomic_write_json(row_path, normalized)
        rows = _load_rows(root)
        rows[row_id] = normalized
        board = _aggregate(rows, _load_note(root), repositories)
        _atomic_write_json(root / "data" / "board.json", board)
        print(
            f"updated {_relative(root, row_path)} and rebuilt data/board.json ({len(board['rows'])} rows)"
        )


def _cmd_note(root: Path, repositories: dict[str, str], text: str) -> None:
    note_path = root / "data" / "meta" / "note.json"
    with _lock(root):
        _atomic_write_json(note_path, {"text": text})
        board = _aggregate(_load_rows(root), text, repositories)
        _atomic_write_json(root / "data" / "board.json", board)
        print(
            f"updated {_relative(root, note_path)} and rebuilt data/board.json ({len(board['rows'])} rows)"
        )


def _cmd_build(root: Path, repositories: dict[str, str]) -> None:
    with _lock(root):
        board = _aggregate(_load_rows(root), _load_note(root), repositories)
        _atomic_write_json(root / "data" / "board.json", board)
        print(f"built data/board.json ({len(board['rows'])} rows)")


def _sync_tasks(
    rows: dict[str, dict[str, Any]], repositories: dict[str, str]
) -> tuple[list[tuple[str, str, int, str]], list[tuple[str, str, str]]]:
    tasks: list[tuple[str, str, int, str]] = []
    skipped: list[tuple[str, str, str]] = []
    for row_id, row in rows.items():
        if str(row.get("status", "")) not in SYNC_STATUSES:
            continue
        ticket = _ticket_text(row)
        identity = _sync_identity(row, repositories)
        if identity is None:
            skipped.append((row_id, ticket or "—", "没有已配置前缀的工单号或完整 issue 链接，无法同步"))
            continue
        tasks.append((row_id, identity[0], identity[1], ticket or f"#{identity[1]}"))
    return tasks, skipped


def _duplicate_report(rows: dict[str, dict[str, Any]], repositories: dict[str, str]) -> list[str]:
    groups: dict[tuple[str, int], list[str]] = {}
    for row_id, row in rows.items():
        try:
            _normalized, ref = _normalize_row(row, repositories)
        except BoardError:
            continue
        if ref is None:
            continue
        groups.setdefault((ref[0], ref[1]), []).append(f"{row_id}[{row.get('status', '')}]")
    lines: list[str] = []
    for (repo, number), members in sorted(groups.items()):
        if len(members) > 1:
            lines.append(f"  - {repo}#{number}: " + "、".join(members))
    return lines


def _cmd_remove(root: Path, repositories: dict[str, str], row_id: str) -> None:
    _validate_row_id(row_id)
    with _lock(root):
        path = _row_path(root, row_id)
        if not path.is_file():
            raise BoardError(f"没有这一行：{row_id}")
        path.unlink()
        board = _aggregate(_load_rows(root), _load_note(root), repositories)
        _atomic_write_json(root / "data" / "board.json", board)
        print(
            f"removed {_relative(root, path)} and rebuilt data/board.json ({len(board['rows'])} rows)"
        )


def _cmd_sync(root: Path, repositories: dict[str, str]) -> None:
    with _lock(root):
        snapshot = _load_rows(root)
    tasks, skipped = _sync_tasks(snapshot, repositories)
    results = query_parallel(tasks)
    closed: list[tuple[str, str, str, int]] = []
    warnings: list[str] = []
    prefetch_repo_milestones(tasks, results, warnings)
    with _lock(root):
        rows = _load_rows(root)
        for row_id, repo, number, ticket in tasks:
            current = rows.get(row_id)
            if current is None:
                skipped.append((row_id, ticket, "行文件在等待 gh 时被删除，跳过"))
                continue
            current_identity = _sync_identity(current, repositories)
            if current_identity is None or current_identity != (repo, number):
                skipped.append((row_id, ticket, "行在等待 gh 时工单号已变，跳过"))
                continue
            if str(current.get("status", "")) not in SYNC_STATUSES:
                skipped.append((row_id, ticket, "行在等待 gh 时状态已变，跳过"))
                continue
            result = results.get(row_id, {"ok": False, "reason": "没有 gh 结果"})
            if not result.get("ok"):
                skipped.append((row_id, ticket, str(result.get("reason", "gh 调用失败"))))
                continue
            if result.get("state") != "CLOSED":
                changed = False
                resolved = resolve_issue_milestone(
                    repo, result, current.get("milestone"), warnings
                )
                if resolved is not None and resolved != current.get("milestone"):
                    current["milestone"] = resolved
                    changed = True
                title = _clip_title(result.get("title"))
                if title and title != current.get("title"):
                    current["title"] = title
                    changed = True
                if result.get("body_ok"):
                    new_summary = extract_issue_summary(result.get("body"))
                    old_summary = _clean_stored_summary(current.get("issue_summary"))
                    if new_summary != old_summary:
                        if new_summary:
                            current["issue_summary"] = new_summary
                        else:
                            current.pop("issue_summary", None)
                        changed = True
                else:
                    warnings.append(f"同步 {row_id} 缺少有效工单正文，保留原摘要")
                if changed:
                    if not current.get("last_activity_at") and current.get("updated"):
                        current["last_activity_at"] = current["updated"]
                    current["updated"] = _now_et()
                    try:
                        _atomic_write_json(_row_path(root, row_id), current)
                    except BoardError as exc:
                        warnings.append(f"写工单元数据失败 {row_id}：{exc}")
                        continue
                    rows[row_id] = current
                continue
            updated = _to_et(result.get("closedAt")) or _now_et()
            try:
                append_timeline((repo, number), row_id, {
                    "at": updated,
                    "status": "已关闭",
                    "stage": str(current.get("stage") or ""),
                    "text": "GitHub 工单已关闭，删行",
                })
            except OSError as exc:
                warnings.append(f"写时间线失败 {row_id}：{exc}")
            try:
                _row_path(root, row_id).unlink()
            except OSError as exc:
                skipped.append((row_id, ticket, f"删行失败：{exc}"))
                continue
            del rows[row_id]
            closed.append((row_id, ticket, repo, number))
        board = _aggregate(rows, _load_note(root), repositories)
        try:
            _atomic_write_json(root / "data" / "board.json", board)
        except BoardError as exc:
            warnings.append(f"写板失败：{exc}")
        duplicates = _duplicate_report(rows, repositories)
    for row_id, _ticket, repo, number in closed:
        reason = remove_label(repo, number, warnings)
        if reason:
            warnings.append(f"摘“进行中”标签失败 {row_id}：{reason}")
    lines: list[str] = []
    if closed:
        lines.append(f"已关闭并删除 {len(closed)} 行：")
        for row_id, ticket, _repo, _number in closed:
            lines.append(f"  - {row_id} ({ticket})")
    if skipped:
        lines.append(f"跳过 {len(skipped)} 行：")
        for row_id, ticket, reason in skipped:
            lines.append(f"  - {row_id} ({ticket}): {reason}")
    if warnings:
        lines.append("WARNING：")
        lines.extend(f"  - {warning}" for warning in warnings)
    if duplicates:
        lines.append(f"重复工单号清单（共 {len(duplicates)} 组）：")
        lines.extend(duplicates)
    if lines:
        print("\n".join(lines))


def _parse(argv: list[str]) -> tuple[str, list[str], str | None]:
    if not argv:
        raise BoardError(USAGE)
    command, arguments, due = argv[0], argv[1:], None
    if command == "set":
        if len(arguments) == 4 and arguments[2] == "--due":
            due = arguments[3]
            arguments = arguments[:2]
        elif len(arguments) != 2:
            raise BoardError(USAGE)
    elif command == "remove":
        if len(arguments) != 1:
            raise BoardError(USAGE)
    elif command == "note":
        if len(arguments) != 1:
            raise BoardError(USAGE)
    elif command in ("build", "sync"):
        if arguments:
            raise BoardError(USAGE)
    elif command in ("-h", "--help"):
        return "help", [], None
    else:
        raise BoardError(f"未知命令：{command}\n{USAGE}")
    return command, arguments, due


def main(argv: list[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    try:
        command, rest, due = _parse(arguments)
        if command == "help":
            print(USAGE)
            return 0
        settings = _board_settings(Path.home())
        if settings is None:
            print("进度板未配置（缺少 board.directory），跳过。")
            return 0
        root, repositories = settings
        if command == "set":
            _cmd_set(root, repositories, rest[0], rest[1], due)
        elif command == "remove":
            _cmd_remove(root, repositories, rest[0])
        elif command == "note":
            _cmd_note(root, repositories, rest[0])
        elif command == "build":
            _cmd_build(root, repositories)
        else:
            _cmd_sync(root, repositories)
        return 0
    except KeyboardInterrupt:
        return 130
    except BoardError as exc:
        sys.stderr.write(f"Error: {exc}\n")
        return 1
    except OSError as exc:
        sys.stderr.write(f"Error: {exc}\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
