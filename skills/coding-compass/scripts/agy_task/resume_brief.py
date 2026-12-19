"""Lightweight confirmation that a resumed worker received its new goal."""

import json
import re
import sys
import unicodedata
from argparse import Namespace
from pathlib import Path

from .brief_rules import extract_brief_sections
from .backends.zcode import reject_resume_cwd
from .detach import load_resume_brief, resume_brief_value

_MARKER = "Resume Goal: "
_KEYWORD_STOPWORDS = frozenset({
    "a", "an", "and", "are", "as", "at", "be", "by", "for", "from", "in",
    "into", "is", "it", "of", "on", "or", "that", "the", "this", "to",
    "via", "with", "new", "brief", "goal",
})
_WORD_RE = re.compile(r"[A-Za-z0-9]+")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]+")
_HEAD_LINE_RE = re.compile(r"(?i)^[ \t]*HEAD\s*:\s*([^\n]+?)[ \t]*$")
_HEAD_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
REVIEW_CONTINUATION_SENTENCE = "上一轮的结论不算数"


def next_turn_number(turns_dir: Path) -> int:
    """Choose the next numeric turn, including runs created before turn folders."""
    turns = [
        int(p.name) for p in turns_dir.glob("*") if p.is_dir() and p.name.isdecimal()
    ]
    return max(turns, default=1) + 1


def _goal(brief: str) -> str | None:
    for name, text in extract_brief_sections(brief):
        if name == "Goal":
            return " ".join(text.partition("\n")[2].split())
    return None


def _normalize_goal(goal: str) -> str:
    return "".join(
        c
        for c in unicodedata.normalize("NFKC", goal)
        if not c.isspace() and not unicodedata.category(c).startswith("P")
    )


def refuse_changed_goal(
    run_dir: Path, brief: str, args: Namespace, run_data: dict, cwd: Path
) -> None:
    """Reject a replacement Goal before changing the resumed run's state."""
    new_goal = _goal(brief)
    if new_goal is None:
        return
    original = next(
        (
            p
            for p in (run_dir / "turns/001/brief.md", run_dir / "brief.md")
            if p.is_file()
        ),
        None,
    )
    if original is None:
        sys.stderr.write(
            "Warning: Original brief unavailable; cannot compare resume Goal\n"
        )
        return
    original_brief = original.read_text(encoding="utf-8")
    old_goal = _goal(original_brief)
    if old_goal is not None and _normalize_goal(old_goal) == _normalize_goal(new_goal):
        return
    sys.stderr.write(
        "Error: Resume Goal differs from original; not dispatched (没有派出). "
        "Start a new run manually if this goal is really needed.\n"
        f"Original Goal: {old_goal}\nNew Goal: {new_goal}\n"
    )
    raise SystemExit(2)


def early_resume_task_role(run_data: dict) -> str | None:
    """Return the saved or group-derived task role without loading the model policy."""
    saved = run_data.get("task_role")
    if isinstance(saved, str) and saved.strip():
        return saved.strip()
    from .model_policy import group_purpose

    return group_purpose(run_data.get("group"))


def refuse_missing_review_continuation(task_role: str | None, brief: str) -> None:
    """Reject a formal reviewer resume that omits the required continuation template."""
    if task_role != "reviewer" or REVIEW_CONTINUATION_SENTENCE in brief:
        return
    sys.stderr.write(
        "Error: 正式审查续审必须粘贴 references/worker-brief-header.md 的续审要求模板"
        "（关键句“上一轮的结论不算数”），没有派出。\n"
    )
    raise SystemExit(2)


def refuse_strong_review_recheck(run_dir: Path, run_data: dict, args=None, *,
                                 role=None, agent=None, model=None) -> None:
    """Refuse a formal strong reviewer resume after two failed turns."""
    if role is None:
        role = early_resume_task_role(run_data)
    if (args and getattr(args, "allow_strong_recheck", False)) or role != "reviewer":
        return
    from .agent_config import load_agent_config
    from .ship_review_checks import _read_review_turns, _review_class
    snapshot = run_data.get("review_snapshot")
    source = snapshot if isinstance(snapshot, dict) else load_agent_config()
    agent = agent or run_data.get("agent") or run_data.get("backend") or ""
    target = f"{agent}/{model or run_data.get('model') or ''}"
    if _review_class(source, target) != "strong":
        return
    concluded = [t for t in _read_review_turns(run_dir, run_data, False) if t.get("status") == "SUCCESS"]
    if len(concluded) >= 2 and all(t.get("explicit_fail") for t in concluded[-2:]):
        sys.stderr.write(
            "Error: 该 Sol 席已连续两轮未通过，按规矩由主管拍板收口；"
            "确要再审加 --allow-strong-recheck 并在 --why 写理由\n"
        )
        raise SystemExit(2)


def prefix_resume_brief(brief: str, new_brief: str) -> str:
    """Prefix the delivered prompt with the new Goal (or the inline brief)."""
    goal = _goal(new_brief)
    if goal is None:
        goal = " ".join(new_brief.split())
    return (
        "Resume instruction: your first reply line MUST restate this new brief's Goal "
        "in the Executing field of the scope lock, before doing any work.\n"
        f"{_MARKER}{json.dumps(goal, ensure_ascii=False)}\n\n{brief}"
    )


def _goal_keywords(goal: str) -> set[str]:
    text = unicodedata.normalize("NFKC", goal)
    keywords = {
        word.casefold()
        for word in _WORD_RE.findall(text)
        if len(word) >= 2 and word.casefold() not in _KEYWORD_STOPWORDS
    }
    for run in _CJK_RE.findall(text):
        if len(run) == 1:
            keywords.add(run)
        else:
            keywords.update(run[i : i + 2] for i in range(0, len(run), 2))
    return keywords


def _mentions_goal(goal: str, response: str) -> bool:
    normalized = " ".join(response.casefold().split())
    if goal.casefold() in normalized:
        return True
    keywords = _goal_keywords(goal)
    if not keywords:
        return False
    compact = "".join(
        c
        for c in unicodedata.normalize("NFKC", response).casefold()
        if not c.isspace() and not unicodedata.category(c).startswith("P")
    )
    matches = sum(1 for keyword in keywords if keyword in compact)
    return matches >= min(2, len(keywords))


def check_resume_goal(brief: str, response: str) -> str | None:
    """Warn on a missing Goal mention; a restated keyword also counts."""
    match = re.search(rf"(?m)^{re.escape(_MARKER)}(.+)$", brief)
    if not match:
        return None
    goal = json.loads(match.group(1))
    if not _mentions_goal(goal, response):
        return "resumed reply does not mention the new brief's Goal; preserve this run and hand off to a new run"
    return None


def _sha_matches(left: str, right: str) -> bool:
    left, right = left.lower(), right.lower()
    return len(left) >= 7 and len(right) >= 7 and (
        left.startswith(right) or right.startswith(left)
    )


def _current_state_head(brief: str) -> tuple[str, str | None]:
    """Return ('ok'|'missing'|'invalid', sha-or-value) from the standalone HEAD: line."""
    section = next(
        (text for name, text in extract_brief_sections(brief) if name == "Current state"),
        None,
    )
    if section is None:
        return "missing", None
    for line in section.partition("\n")[2].splitlines():
        match = _HEAD_LINE_RE.match(line)
        if not match:
            continue
        value = match.group(1).strip()
        if _HEAD_SHA_RE.fullmatch(value):
            return "ok", value.lower()
        return "invalid", value
    return "missing", None


def _resume_commit_finding(brief: str, cwd: Path) -> tuple[str, str | None]:
    from .repair_diff import capture_turn_baseline_state

    state, expected = _current_state_head(brief)
    if state in ("missing", "invalid"):
        return state, expected
    head, _ = capture_turn_baseline_state(cwd)
    if not head:
        return "uncheckable", None
    if _sha_matches(head, expected or ""):
        return "ok", None
    return "mismatch", f"resume brief HEAD: {expected} but {cwd} HEAD is {head}"


def warn_or_refuse_resume_commit(
    brief: str, cwd: Path, group: str | None = None
) -> None:
    finding, detail = _resume_commit_finding(brief, cwd)
    review = (group or "").strip().lower() == "review"
    if finding == "missing":
        if review:
            sys.stderr.write(
                "Warning: resume brief has no standalone HEAD: <sha> line in ## Current state; "
                "suggest adding HEAD: <sha>.\n"
            )
        return
    if finding == "invalid":
        if review:
            sys.stderr.write(
                "Warning: resume brief HEAD: line is not a 7-40 hex commit; suggest HEAD: <sha>.\n"
            )
        return
    if finding != "mismatch":
        return
    if review:
        sys.stderr.write(
            f"Error: {detail}; move the read-only review copy to the pending review commit before resuming.\n"
        )
        raise SystemExit(2)
    sys.stderr.write(f"Warning: {detail}\n")


def resolve_resume_task_role(
    run_data: dict,
    agent_name: str,
    model_name: str,
    *,
    group: str | None = None,
    source: dict | None = None,
) -> str | None:
    """Resolve a new run's saved purpose, or infer an old run's purpose for the brief tail."""
    from .agent_config import load_agent_config
    from .model_policy import infer_legacy_task_role, resolve_task_role
    saved_role = run_data.get("task_role")
    policy_source = source or load_agent_config()
    target = f"{agent_name}/{model_name}"
    if saved_role is None:
        return infer_legacy_task_role(policy_source, target, group=group)
    normalized = (group or "").strip().lower()
    entry_role = None
    if normalized == "review":
        entry_role = "reviewer" if run_data.get("review_sequence") else "pre_reviewer"
    return resolve_task_role(
        policy_source,
        target,
        group=group,
        entry_role=entry_role,
        saved=saved_role,
    )


def _append_review_diff_stats(text: str, cwd: Path) -> str:
    """Append only the baseline diff statistics for a continuation review brief."""
    if "## 本票改动统计" in text:
        return text
    from .repair_diff import compute_diff_numstat, format_diff_summary, resolve_baseline_ref
    from .repair_guard import load_repair_enforcement_config

    base_ref, label = resolve_baseline_ref(cwd, text)
    diff = compute_diff_numstat(cwd, base_ref, load_repair_enforcement_config(cwd)["path_prefixes"])
    header = "## 审查附加要求\n" if "## 审查附加要求" not in text else ""
    if diff is None:
        return text.rstrip() + "\n\n" + header + "续接只保留必要差异统计。\n" if header else text
    extra = (
        f"{header}## 本票改动统计（对照 {label} `{base_ref[:10]}`）\n"
        f"{format_diff_summary(diff)}"
    )
    return text.rstrip() + "\n\n" + extra + "\n"


def _append_previous_result_path(text: str, run_dir: Path) -> str:
    """Name the previous round's receipt file without pasting its contents."""
    from .resume_session import previous_result_path

    path = previous_result_path(run_dir).as_posix()
    if path in text:
        return text
    return text.rstrip() + f"\n\n## 上一轮回执文件\n文件：{path}\n"


def build_resume_brief(
    args: Namespace,
    run_dir: Path,
    run_data: dict,
    cwd: Path,
    runs_dir: Path | None,
    agent_name: str,
    model_name: str,
) -> str:
    """Load, validate, and decorate the resume brief for a continued turn."""
    from .brief_rules import duplicate_heading_errors
    from .briefs import append_progress_note
    from .briefs import append_brief_tail, append_project_review_rules, apply_brief_header
    from .repair_guard import append_repair_reminder
    from .run_folders import get_default_runs_dir
    from .spawn_checks import replace_temp_placeholder, report_spawn_checks
    brief_str = load_resume_brief(resume_brief_value(args))
    brief_str = apply_brief_header(
        brief_str, getattr(args, "brief_header", None), getattr(args, "var", None)
    )
    report_spawn_checks(duplicate_heading_errors(brief_str), [])
    warn_or_refuse_resume_commit(brief_str, cwd, run_data.get("group"))
    refuse_changed_goal(run_dir, brief_str, args, run_data, cwd)
    new_brief = brief_str
    res_runs, res_group = runs_dir or get_default_runs_dir(), run_data.get("group")
    snapshot_source = run_data.get("review_snapshot")
    if not isinstance(snapshot_source, dict):
        snapshot_source = None
    review_errors: list[str] = []
    is_review = (res_group or "").strip().lower() == "review"
    if is_review:
        try:
            brief_str = _append_review_diff_stats(brief_str, cwd)
            brief_str = _append_previous_result_path(brief_str, run_dir)
            brief_str = append_project_review_rules(brief_str, cwd)
        except ValueError as exc:
            review_errors.append(str(exc))
    brief_str = append_repair_reminder(
        brief_str,
        res_runs,
        run_data.get("ticket_links") or [],
        res_group,
        cwd,
        block=run_data.get("block"),
    )
    task_role = resolve_resume_task_role(
        run_data, agent_name, model_name, group=res_group, source=snapshot_source
    )
    refuse_missing_review_continuation(task_role, new_brief)
    brief_str = append_brief_tail(
        brief_str,
        agent=agent_name,
        model=model_name,
        group=res_group,
        task_role=task_role,
        source=snapshot_source,
        reply_contract=not getattr(args, "no_reply_contract", False),
        review_continuation=is_review,
        deepseek_note=not getattr(args, "no_deepseek_note", False),
        human_speak_note=not getattr(args, "no_human_speak_note", False),
        cwd=cwd,
    )
    temp_dir = run_data.get("temp_dir")
    if agent_name != "pi" and isinstance(temp_dir, str) and temp_dir.strip():
        brief_str = replace_temp_placeholder(brief_str, Path(temp_dir.strip()))
    brief_str = append_progress_note(brief_str, temp_dir)
    brief_str = prefix_resume_brief(brief_str, new_brief)
    if review_errors:
        report_spawn_checks(review_errors, [])
    return brief_str


def run_resume(args, *, run_headless_agy, get_agent_limits, record_decision):
    from .agent_config import is_aswap_enabled, load_agent_config, resolve_agent_model
    from .backends.commit import auto_commit_skip_reason
    from .concurrency import workspace_guard
    from .repair_clock import print_repair_reminders
    from .review_snapshot import open_review_activity
    from .run_folders import finish_resume, get_default_runs_dir, is_reserved_runs_entry
    from .spawn_metadata import review_run_facts_reader
    from .tickets import parse_timeout
    why = getattr(args, "why", None)
    if not why or not str(why).strip():
        sys.stderr.write("Error: --why is required and cannot be empty\n")
        sys.exit(2)
    if args.id and is_reserved_runs_entry(args.id):
        sys.stderr.write(
            f"Error: Run '{args.id}' is a reserved runs-dir entry, not a worker run.\n"
        )
        sys.exit(1)

    runs_dir = (
        (Path(args.runs_dir) if args.runs_dir else get_default_runs_dir())
        .expanduser()
        .resolve()
    )
    run_dir = runs_dir / args.id
    run_json = run_dir / "run.json"
    result_file = run_dir / "result.json"
    conversation_id = None
    cwd = None
    tickets_list = []
    parent_session_id = None
    run_data = {}
    agent_name = None
    model_name = None
    if run_json.exists():
        try:
            run_data = json.loads(run_json.read_text(encoding="utf-8"))
            agent_name = run_data.get("agent") or run_data.get("backend")
            model_name = run_data.get("model")
            conversation_id = run_data.get("conversation_id")
            parent_session_id = run_data.get("parent_session_id")
            tickets_list = [
                f"{t['repo']}#{t['number']}"
                for t in run_data.get("ticket_links", [])
                if isinstance(t, dict) and "repo" in t and "number" in t
            ]
            if not args.cwd and run_data.get("cwd"):
                cwd = Path(run_data["cwd"]).resolve()
        except (OSError, ValueError, TypeError) as e:
            sys.stderr.write(f"Failed to read {run_json}: {e}\n")

    print_repair_reminders(
        runs_dir, run_data.get("ticket_links") or [], group=run_data.get("group"),
        task_role=run_data.get("task_role"), dispatch=True, spec=run_data.get("spec"),
        titles=run_data.get("title") or "", block=run_data.get("block"),
    )
    try:
        agent_name, model_name, model_info = resolve_agent_model(
            agent_name=agent_name,
            model_name=model_name,
        )
    except ValueError as e:
        sys.stderr.write(f"Error: {e}\n")
        sys.exit(2)
    try:
        task_role = resolve_resume_task_role(
            run_data, agent_name, model_name, group=run_data.get("group")
        )
    except ValueError as exc:
        sys.stderr.write(f"Error: {exc}\n")
        sys.exit(2)
    refuse_strong_review_recheck(run_dir, run_data, args, role=task_role, agent=agent_name, model=model_name)
    # An explicit null is a saved account/backend boundary, not missing legacy data.
    if "conversation_id" not in run_data and result_file.exists():
        try:
            prev_result = json.loads(result_file.read_text(encoding="utf-8"))
            result_agent = prev_result.get("agent") or prev_result.get("backend")
            account = run_data.get("account")
            if (result_agent == agent_name and account and account != "unknown"
                    and prev_result.get("account") == account):
                conversation_id = prev_result.get("conversation_id")
        except (OSError, ValueError) as e:
            sys.stderr.write(f"Failed to read {result_file}: {e}\n")

    if not conversation_id:
        sys.stderr.write(f"Cannot resume: conversation_id not found in {run_dir}\n")
        sys.exit(1)

    if cwd is None:
        cwd = Path(args.cwd).resolve() if args.cwd else Path.cwd()
    reject_resume_cwd(run_data, cwd)
    if not cwd.exists():
        sys.stderr.write(
            f"Error: worker folder {cwd} no longer exists (integrate removes merged worktrees; "
            "use `integrate --keep` when the worker needs another turn, or pass --cwd)\n"
        )
        sys.exit(1)

    writable = auto_commit_skip_reason(run_data.get("group"), task_role) is None
    if conflict := workspace_guard(runs_dir, cwd, args.id, writable=writable, agent=agent_name):
        sys.stderr.write(f"Error: {conflict}\n")
        sys.exit(2)

    turns_dir = run_dir / "turns"
    turn_num = next_turn_number(turns_dir)

    limits = get_agent_limits(agent_name)
    max_turns = limits.get("max_turns")
    if max_turns is not None and turn_num > max_turns:
        sys.stderr.write(
            f"Error: Run '{args.id}' reached maximum turn limit ({max_turns}) for agent '{agent_name}'.\n"
        )
        sys.exit(2)

    from .repair_clock import resolve_ticket_phase

    repair_round = writable and resolve_ticket_phase(
        runs_dir, run_data.get("ticket_links") or [], block=run_data.get("block"),
    ) == "repair"
    brief_str = build_resume_brief(
        args, run_dir, run_data, cwd, runs_dir, agent_name, model_name
    )
    from .dispatch_brief import prepare_dispatch_brief

    brief_str = prepare_dispatch_brief(
        brief_str,
        cwd=cwd,
        runs_dir=runs_dir,
        temp_dir=run_data.get("temp_dir"),
        repair_round=repair_round,
    )
    timeout_sec = parse_timeout(args.timeout)
    skip_resume_check = getattr(args, "no_account_check", False) or not is_aswap_enabled()
    if agent_name == "agy" and not skip_resume_check:
        from .account_pin import ModelUnavailableRefusal, prepare_account
        ok, reason = prepare_account(model_name, runs_dir, args.id, run_json, conversation_id, read_only=True)
        if not ok:
            from .fallback import find_qualifying_fallback_model
            if not (
                isinstance(reason, ModelUnavailableRefusal)
                and find_qualifying_fallback_model(
                    "agy", model_name, group=run_data.get("group"), task_role=task_role
                )
                is not None
            ):
                sys.stderr.write(f"Error: {reason}\n")
                sys.exit(2)
    resume_profile = run_data.get("profile")
    if agent_name == "codex" and not resume_profile:
        from .codex_failover import resolve_resume_profile
        resume_profile = resolve_resume_profile(run_dir, run_data, conversation_id)

    review_snapshot = run_data.get("review_snapshot")
    if isinstance(review_snapshot, dict) and run_data.get("review_activity_id"):
        sequence = run_data.get("review_sequence") if isinstance(run_data.get("review_sequence"), dict) else {}
        k, m = sequence.get("k"), sequence.get("m")
        if type(k) is not int or type(m) is not int:
            sys.stderr.write("Error: review run is missing its sequence\n")
            sys.exit(2)
        try:
            registration = open_review_activity(
                runs_dir,
                config=load_agent_config(),
                target=f"{agent_name}/{model_name}",
                ticket=(tickets_list[0] if tickets_list else ""),
                review_sequence=(k, m),
                run_id=args.id,
                write_run=lambda snapshot, decision: None,
                activity_id=run_data.get("review_activity_id"),
                risk=run_data.get("review_risk") or review_snapshot.get("risk"),
                replaces_seat=run_data.get("replaces_seat"),
                task_role=task_role,
                quota_fallbacks=run_data.get("quota_fallbacks"),
                operation="resume",
                read_run_facts=review_run_facts_reader(runs_dir),
            )
        except ValueError as exc:
            sys.stderr.write(f"Error: {exc}\n")
            sys.exit(2)
        if registration.decision.action != "RESUME":
            sys.stderr.write(
                f"Error: review run cannot resume ({registration.decision.action})\n"
            )
            sys.exit(2)
        review_snapshot = registration.snapshot
    else:
        review_snapshot = None

    # The runner rechecks under AccountLock before it publishes the new turn.
    (run_dir / "approval_request.json").unlink(missing_ok=True)
    record_decision(
        runs_dir=runs_dir,
        kind="resume",
        why=str(why).strip(),
        run_id=args.id,
        tickets=tickets_list,
        session_id=parent_session_id,
        parent_arg=getattr(args, "parent", None),
    )
    from .board_bridge import update_resume
    update_resume(run_data, cwd, model_name, turn_num, runs_dir)
    rc = run_headless_agy(
        task_id=args.id,
        prompt=brief_str,
        cwd=cwd,
        timeout_sec=timeout_sec,
        runs_dir=runs_dir,
        guard=args.guard,
        resume_cid=conversation_id,
        turn_num=turn_num,
        no_account_check=skip_resume_check,
        agent=agent_name,
        model=model_name,
        tier=run_data.get("tier") or "标准",
        effort=run_data.get("effort", model_info.get("effort")),
        profile=resume_profile,
        network=run_data.get("network", False),
        group=run_data.get("group"),
        task_role=task_role,
        review_snapshot=review_snapshot,
    )
    sys.exit(finish_resume(run_json, rc, turn_num))
