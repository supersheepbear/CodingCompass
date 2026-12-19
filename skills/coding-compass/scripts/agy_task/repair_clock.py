"""Read-only repair progress reminders derived from ticket run history."""

import json
import re
import sys
from datetime import UTC, datetime
from pathlib import Path

from run_history.tickets import load_ticket_cache

from .agent_config import load_agent_config
from .model_policy import TERMINAL_STATUSES
from .repair_clock_segments import (
    build_ticket_clock,
    collect_note_markers,
    extract_block_name,
    parse_iso_timestamp,
    run_block_label,
    select_clock_view,
)
from .run_folders import is_reserved_runs_entry
from .review_snapshot import load_review_snapshot
from .ship_review_checks import extract_last_verdict

MODERN_REVIEW_KEYS = (
    "review_activity_id",
    "review_config_fingerprint",
    "review_snapshot",
    "review_sequence",
    "model_config_version",
)


def _read(path: Path) -> dict:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise TypeError("expected object")
    return value


def ticket_key(link) -> tuple[str, int] | None:
    """Return a hashable ticket identity only for usable stored links."""
    if not isinstance(link, dict):
        return None
    repo, number = link.get("repo"), link.get("number")
    if isinstance(repo, str) and repo.strip() and type(number) is int and number > 0:
        return repo.lower(), number
    return None


def collect_ticket_clocks(
    runs_dir: Path, now: float | None = None, *, roundtable_keys: set | None = None
) -> tuple[dict, list[str]]:
    """Return clocks and incomplete run ids; never modify run records."""
    events, unavailable_by_key, incomplete = {}, {}, []

    def mark_incomplete(name: str) -> None:
        if name not in incomplete:
            incomplete.append(name)

    try:
        config = load_agent_config()
    except (OSError, ValueError):
        return {}, ["（无法读取模型配置，无法确认正式审查）"]

    now = datetime.now(UTC).timestamp() if now is None else now
    try:
        folders = sorted(runs_dir.iterdir()) if runs_dir.exists() else []
    except OSError:
        return {}, ["（运行目录不可读）"]
    note_markers = collect_note_markers(runs_dir, ticket_key)

    for folder in folders:
        if not folder.is_dir() or is_reserved_runs_entry(folder.name):
            continue
        try:
            run = _read(folder / "run.json")
            links = run.get("ticket_links") or []
            if not isinstance(links, list):
                raise TypeError("invalid ticket links")
            keys = {ticket_key(link) for link in links} - {None}
            if not keys:
                continue
            group = run.get("group")
            review, is_roundtable = group == "review", group == "roundtable"
            if is_roundtable and roundtable_keys is not None:
                roundtable_keys.update(keys)
            if review and run.get("task_role") == "pre_reviewer":
                continue
            if review and any(key in run for key in MODERN_REVIEW_KEYS):
                activity_id = run.get("review_activity_id")
                if not isinstance(activity_id, str) or not activity_id:
                    mark_incomplete(folder.name)
                    continue
                path = runs_dir / "_review_activities" / f"{activity_id}.json"
                try:
                    snapshot = load_review_snapshot(path)
                    activity = _read(path)
                except (OSError, ValueError, TypeError):
                    mark_incomplete(folder.name)
                    continue
                if (
                    run.get("review_config_fingerprint") != snapshot.get("config_fingerprint")
                    or (isinstance(run.get("review_snapshot"), dict)
                        and run["review_snapshot"] != snapshot)
                ):
                    mark_incomplete(folder.name)
                    continue
                run["review_snapshot"] = snapshot
                run["_review_activity"] = activity
            run_block = run_block_label(folder, run)
            run_status = run.get("latest_status") or run.get("status")
            if review and run_status in TERMINAL_STATUSES:
                target = f"{run.get('agent') or run.get('backend') or ''}/{run.get('model') or ''}"
                for key in keys:
                    unavailable_by_key.setdefault(key, set()).add(target)
            turns = folder / "turns"
            result_paths = sorted(turns.glob("[0-9]*/result.json")) if turns.is_dir() else []
            if not result_paths:
                result_paths = [folder / "result.json"]
            for path in result_paths:
                if not path.is_file():
                    if run.get("latest_status") != "RUNNING":
                        mark_incomplete(folder.name)
                    continue
                try:
                    result = _read(path)
                    end = parse_iso_timestamp(result.get("ended_at"))
                    approximate = end is None
                    if end is None:
                        end = path.stat().st_mtime
                except (OSError, ValueError, TypeError):
                    mark_incomplete(folder.name)
                    continue
                if review and result.get("status") in TERMINAL_STATUSES:
                    target = f"{run.get('agent') or run.get('backend') or ''}/{run.get('model') or ''}"
                    for key in keys:
                        unavailable_by_key.setdefault(key, set()).add(target)
                verdict = extract_last_verdict(result.get("response"))
                if review and not verdict:
                    continue
                status_ok = result.get("status") in (None, "SUCCESS")
                start = parse_iso_timestamp(result.get("started_at")) or end
                if is_roundtable:
                    kind = "roundtable"
                elif review:
                    kind = verdict
                elif group in {"smoke", "investigation"}:
                    continue
                else:
                    kind = "repair"
                event = (start, end, kind, approximate, run, status_ok, run_block)
                for key in keys:
                    events.setdefault(key, []).append(event)
        except (OSError, ValueError, TypeError):
            mark_incomplete(folder.name)

    clocks = {}
    for key, records in events.items():
        clock = build_ticket_clock(
            records,
            note_markers.get(key, []),
            now=now,
            unavailable=unavailable_by_key.get(key, set()),
            config=config,
        )
        if clock is not None:
            clocks[key] = clock
    return clocks, incomplete


def resolve_ticket_phase(
    runs_dir: Path,
    ticket_links: list,
    *,
    clocks: dict | None = None,
    block: str | None = None,
) -> str | None:
    """Return 'repair', 'post-pass', or None (no FAIL history in active segment) for linked tickets."""
    if not ticket_links:
        return None
    if clocks is None:
        clocks, _ = collect_ticket_clocks(runs_dir)
    phases = [
        view["phase"]
        for link in ticket_links
        if (key := ticket_key(link)) in clocks
        for view, _ in [select_clock_view(clocks[key], block)]
        if view.get("phase")
    ]
    if "repair" in phases:
        return "repair"
    return "post-pass" if "post-pass" in phases else None


def cached_issue_title(runs_dir: Path, repo: str, number: int) -> str:
    """Read titles already on disk; reminders must never query gh."""
    cache = load_ticket_cache(repo, runs_dir=runs_dir) or {}
    titles = cache.get("issue_titles")
    if isinstance(titles, dict) and isinstance(titles.get(str(number)), str):
        return titles[str(number)]
    for ticket in cache.get("tickets") or []:
        if isinstance(ticket, dict) and ticket.get("number") == number:
            return ticket.get("title") if isinstance(ticket.get("title"), str) else ""
    return ""


def _has_any_review_fail(runs_dir: Path, key: tuple[str, int]) -> bool:
    """Return True when any review turn for the ticket, pre-review included, ended FAIL."""
    try:
        folders = sorted(runs_dir.iterdir()) if runs_dir.exists() else []
    except OSError:
        return False
    for folder in folders:
        if not folder.is_dir() or is_reserved_runs_entry(folder.name):
            continue
        try:
            run = _read(folder / "run.json")
            links = run.get("ticket_links") or []
            if run.get("group") != "review" or not isinstance(links, list):
                continue
            if key not in {ticket_key(link) for link in links}:
                continue
        except (OSError, ValueError, TypeError):
            continue
        turns = folder / "turns"
        paths = sorted(turns.glob("[0-9]*/result.json")) if turns.is_dir() else []
        if not paths:
            paths = [folder / "result.json"]
        for path in paths:
            if not path.is_file():
                continue
            try:
                result = _read(path)
            except (OSError, ValueError, TypeError):
                continue
            verdict = result.get("verdict") or extract_last_verdict(result.get("response"))
            if isinstance(verdict, str) and verdict.strip().upper() == "FAIL":
                return True
    return False


def _incomplete_names(incomplete) -> str:
    """List at most five run ids so the reminder names what is broken."""
    if not isinstance(incomplete, (list, tuple, set)):
        return ""
    names = [str(name) for name in incomplete][:5]
    if not names:
        return ""
    suffix = f"（{', '.join(names)}"
    return (suffix + f"，共 {len(incomplete)} 个）") if len(incomplete) > len(names) else (suffix + "）")


def print_repair_reminders(
    runs_dir: Path,
    ticket_links: list,
    *,
    brief: str = "",
    group=None,
    task_role=None,
    dispatch: bool = False,
    spec=None,
    titles: str = "",
    clocks=None,
    incomplete=None,
    stream=None,
    block: str | None = None,
    roundtable: bool = False,
) -> None:
    """Print advisory clock/timing text without changing command exit behavior."""
    stream = stream or sys.stderr
    spec = spec if isinstance(spec, dict) else {}
    roundtable_keys = None
    if clocks is None:
        roundtable_keys = set()
        clocks, incomplete = collect_ticket_clocks(runs_dir, roundtable_keys=roundtable_keys)
    if roundtable and roundtable_keys is not None and (group or "").strip().lower() == "worker":
        for link in ticket_links:
            if (key := ticket_key(link)) is not None and key not in roundtable_keys:
                print(
                    f"提醒：工单 {key[0]}#{key[1]} 还没开过联网圆桌，派写手前先确认要不要先开两轮。",
                    file=stream,
                )
    if dispatch and ticket_links:
        from .board_bridge import read_only_run
        if not read_only_run(group, task_role):
            for link in ticket_links:
                if (key := ticket_key(link)) and _has_any_review_fail(runs_dir, key):
                    print("提醒：若这次修的和上轮被打回的是同一处，按收口规则先写判定矩阵再派修。", file=stream)
                    break
    relevant = [(key, clocks[key]) for link in ticket_links if (key := ticket_key(link)) in clocks]
    if not relevant:
        if incomplete:
            print(f"提醒：部分运行记录缺失或损坏{_incomplete_names(incomplete)}，无法确认历史 FAIL，请核对历史记录。", file=stream)
        return
    policy_warning = None
    try:
        policy = load_agent_config().get("repair_policy", {})
    except (OSError, ValueError):
        policy_warning = "提醒：无法读取修复上限，暂按 8 轮 / 3 小时显示。"
        policy = {}
    rounds_cap, hours_cap = policy.get("hard_cap_rounds", 8), policy.get("hard_cap_hours", 3)
    rounds_extended = policy.get("extended_cap_rounds", rounds_cap)
    hours_extended = policy.get("extended_cap_hours", hours_cap)
    requested_block = block or extract_block_name(brief) or extract_block_name(titles)

    for (repo, number), clock in relevant:
        view, is_fresh_block = select_clock_view(clock, requested_block)
        rounds, hours, wait_hours = view["rounds"], view["hours"], float(view.get("wait_hours") or 0.0)
        scope_parts = ([f"块 {view['block']}"] if view.get("block") else []) + (
            [f"圆桌后第 {view.get('segment_index') or 2} 段"] if view.get("after_roundtable") else []
        )
        scope = f" [{' · '.join(scope_parts)}]" if scope_parts else ""
        notes = []
        if is_fresh_block or not view.get("has_fail", True):
            notes.append("本段尚无 FAIL")
        if wait_hours >= 0.005:
            notes.append(f"等待 {wait_hours:.2f} 小时")
        if (len(clock.get("segments") or []) > 1 or is_fresh_block or not view.get("has_fail", True)) and "total_rounds" in clock:
            tot = f"总累计 {clock['total_rounds']} 轮 / {clock['total_hours']:.2f} 小时"
            if (tot_wait := float(clock.get("total_wait_hours") or 0.0)) >= 0.005:
                tot += f"，等待 {tot_wait:.2f} 小时"
            notes.append(tot)
        suffix = f"（{'；'.join(notes)}）" if notes else ""
        if view.get("approximate"):
            suffix += "（旧记录时间近似）"
        if view.get("estimated_rounds"):
            suffix += "（部分修复记录缺失，轮数按复查批次估算）"
        if rounds >= rounds_extended or hours >= hours_extended:
            suffix += f"（已达延长上限 {rounds_extended} 轮 / {hours_extended} 小时）"
        elif rounds >= rounds_cap or hours >= hours_cap:
            suffix += f"（已达常规上限，可延长至 {rounds_extended} 轮 / {hours_extended} 小时）"
        print(f"{repo}#{number}{scope} 修复时钟: {rounds}/{rounds_cap} 轮, {hours:.2f}/{hours_cap} 小时{suffix}", file=stream)
        if rounds >= rounds_extended or hours >= hours_extended:
            print("警告：修复已达延长上限：如果还在修，仍在收敛就由主管拍板继续，并参考开源做法；不收敛就开大圆桌。已经通过的不用理会。", file=stream)
        elif rounds >= rounds_cap or hours >= hours_cap:
            print("警告：修复已达常规上限；只有确认仍在收敛（旧发现保持修复，新发现只是新的组合或边界，判定表在增长）才可延长，并在计划 Decisions 记录证据。", file=stream)
        elif rounds >= rounds_cap * 2 / 3 or hours >= hours_cap * 2 / 3:
            print("警告：修复已用到上限的三分之二，请现在检查剩余时间和未解决问题。", file=stream)
    if policy_warning:
        print(policy_warning, file=stream)
    if group == "review":
        text = f"{brief}\n{titles}\n{spec.get('title', '')}"
        for (repo, number), _ in relevant:
            text += "\n" + cached_issue_title(runs_dir, repo, number)
        if spec.get("repo") and spec.get("number") and not spec.get("title"):
            text += "\n" + cached_issue_title(runs_dir, spec["repo"], spec["number"])
        if re.search(r"\b(?:speed|perf|performance)\b|提速|性能|加速", text, re.IGNORECASE):
            print("提醒：提速工单每轮修复后，先在空闲主机重测一个代表用例并记录耗时，再复查；本提醒不拦截运行。", file=stream)
    if incomplete:
        print(f"提醒：部分运行记录缺失或损坏{_incomplete_names(incomplete)}，修复时钟可能少算，请核对历史记录。", file=stream)
