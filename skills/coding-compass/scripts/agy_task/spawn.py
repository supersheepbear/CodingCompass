"""Spawn and resume CLI subcommands for headless worker runs."""

import json
import os
import subprocess
import sys
from pathlib import Path

from .agent_config import get_agent_limits, is_aswap_enabled, load_agent_config
from .brief_rules import duplicate_heading_errors
from .budget import ensure_budget
from .backends.commit import auto_commit_skip_reason
from .concurrency import workspace_guard, workspace_conflict, workspace_start
from .decisions import record_decision
from .project_risk import effective_review_risk_for_diff
from .repair_clock import extract_block_name, print_repair_reminders, resolve_ticket_phase
from .repair_diff import capture_turn_baseline_state, resolve_baseline_ref
from .repair_guard import append_repair_reminder
from . import review_snapshot as review_api
from .review_test_hint import duplicate_whole_module_test_warning
from .run_folders import finish_run, get_default_runs_dir
from . import codex_channel
from .resume_brief import (
    early_resume_task_role, load_resume_brief,
    refuse_missing_review_continuation, refuse_strong_review_recheck,
    resume_brief_value, run_resume,
)
from .runner import run_headless_agy
from .spawn_metadata import build_spawn_metadata, review_run_facts_reader
from .spawn_checks import (
    _review_dispatch_error,
    check_spawn_accounts,
    prepare_spawn,
    report_spawn_checks,
)
from .ticket_rule import create_new_ticket_if_requested, enforce_ticket_rule, title_fetcher
from .tickets import (
    TitleError,
    format_run_title,
    resolve_short_title,
    validate_run_title_inputs,
)
open_review_activity = review_api.open_review_activity

_RISK_RANK = {"low": 1, "medium": 2, "high": 3, "structural": 4}


def _check_new_review_seat_count(runs_dir: Path, ticket: str, k: int, m: int, risk: str | None,
                                 activity_id: str | None, replaces_seat: str | None) -> None:
    if k != 1 or replaces_seat:
        return
    activities = review_api._read_activities(Path(runs_dir) / "_review_activities")
    if activity_id is not None:
        requested = review_api._safe_id(activity_id)
        existing = any(item.get("activity_id") == requested for item in activities)
    else:
        existing = bool(review_api._match_activities(activities, ticket, m, risk))
    if existing:
        return
    selected = risk if risk is not None else "high"
    expected = len(review_api._lineup_for(load_agent_config(), selected))
    if m != expected:
        sys.stderr.write(f"Error: 第 1 席应写共 {expected} 席（{selected} 档配置 {expected} 席）\n")
        sys.exit(2)


def _dirty_symlink_hint(cwd: Path, dirty_paths: list[str]) -> str | None:
    try:
        top = subprocess.check_output(
            ["git", "-C", str(cwd), "rev-parse", "--show-toplevel"],
            text=True, stderr=subprocess.DEVNULL, timeout=10,
        ).strip()
    except (OSError, subprocess.SubprocessError):
        return None
    if not top:
        return None
    root = Path(top)
    try:
        rules = (root / ".gitignore").read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    names = {line.strip()[:-1].rsplit("/", 1)[-1] for line in rules
             if line.strip().endswith("/") and not line.strip().startswith(("#", "!"))}
    links = [
        Path(rel).name for rel in dirty_paths
        if Path(rel).name in names and (root / rel).is_symlink()
    ]
    if not links or len(links) != len(dirty_paths):
        return None
    name = links[0]
    return f"软链接不匹配带斜杠的忽略规则：把 .gitignore 里的 `{name}/` 改成 `{name}`，或加进 .git/info/exclude。"


def _check_opening_review_risk(cwd: Path, prompt: str, requested: str | None, run_id: str) -> None:
    """Refuse a first review seat opened below the risk its pending diff actually needs."""
    if run_id.startswith("batch-"):
        return
    risk = (requested or "high").strip().lower()
    if risk not in _RISK_RANK:
        return
    base_ref, label = resolve_baseline_ref(cwd, prompt)
    main_base = label in {"回退基线 merge-base(origin/main)", "回退基线 merge-base(main)"}
    if not base_ref or not (label.startswith("Baseline ") or main_base):
        return
    head_ref, _dirty = capture_turn_baseline_state(cwd)
    if not head_ref:
        return
    effective, hit, err = effective_review_risk_for_diff(cwd, base_ref, head_ref, risk)
    if err:
        sys.stderr.write(f"Error: Cannot compute review risk: {err}\n")
        sys.exit(2)
    if _RISK_RANK[risk] < _RISK_RANK[effective]:
        sys.stderr.write(
            f"Error: --review-risk {risk} is lower than the effective risk {effective} "
            f"for this diff (high-risk file: {hit})\n"
        )
        sys.exit(2)


def _review_write_run(args, run_json: Path, base_data: dict, snapshot: dict, decision, k: int, m: int, task_role: str):
    """Write the initial review run record; registration verifies it afterwards."""
    from .detach import write_spawn_state

    data = dict(base_data)
    data.update(
        {
            "run_id": args.id,
            "latest_status": "RUNNING",
            "agent": data.get("agent"),
            "backend": data.get("agent"),
            "task_role": task_role,
            "review_activity_id": snapshot["activity_id"],
            "review_config_fingerprint": snapshot["config_fingerprint"],
            "review_snapshot": snapshot,
            "review_sequence": {"k": k, "m": m},
            "model_config_version": 2,
            "original_seat": decision.original_seat,
        }
    )
    if decision.effective_basis:
        data["replaces_seat"] = decision.effective_basis
    else:
        data.pop("replaces_seat", None)
    data.setdefault("quota_fallbacks", [])
    write_spawn_state(args, run_json, data)



def _board_first_dispatch(args, cwd, ticket_links, model_name, run_title, run_group, task_role, review_sequence=None, runs_dir=None):
    """Best-effort board row, label and claim comment for a first dispatch."""
    if not ticket_links:
        return
    try:
        from .board_bridge import (
            active_workers,
            is_bridge_enabled,
            owner_session_fields,
            parent_session_id,
            read_row,
            read_only_run,
            stage_changing_run,
            update_row,
            updates_existing_run,
            worker_role,
        )
        from .compass_config import ISSUE_WORKFLOW_STATE_LABELS, load_issue_workflow_settings
        from .ticket_actions import claim_comment, remove_state_label, set_state_label

        repo, number = ticket_links[0]["repo"], ticket_links[0]["number"]
        if not is_bridge_enabled(cwd, repo):
            return
        role = worker_role(run_group, task_role)
        readonly = read_only_run(run_group, task_role)
        row = read_row(ticket_links, repo=repo)
        if readonly and (row is None or not updates_existing_run(run_group, task_role)):
            return
        try:
            labels = load_issue_workflow_settings(cwd).get("state_labels", {})
        except (OSError, ValueError):
            labels = ISSUE_WORKFLOW_STATE_LABELS
        first = row is None
        fields: dict[str, object] = {
            "active_workers": active_workers(row, args.id, role, model_name, start=True),
        }
        if str((row or {}).get("result") or "").upper() in ("ERROR", "TIMEOUT"):
            fields["result"] = ""
        fields.update(owner_session_fields(parent_session_id(args.id)))
        if stage_changing_run(run_group, task_role, review_sequence):
            if role == "reviewer":
                fields.update({"stage": "审查", "stage_key": "审查"})
            else:
                fields.update({"stage": "写代码", "stage_key": "写代码", "round": 1})
        if not readonly:
            fields["status"] = "进行中"
        if model_name and role != "pr_writer":
            fields["model"] = model_name
        if not str((row or {}).get("title") or "").strip():
            new_ticket_title = str(getattr(args, "new_ticket", "") or "").strip()
            if new_ticket_title:
                fields["title"] = new_ticket_title[:40]
        update_row(ticket_links, fields, cwd=cwd, repo=repo, runs_dir=runs_dir)
        if first:
            for label, func in ((labels.get("needs_decision", "等你拍板"), remove_state_label),
                                (labels.get("in_progress", "进行中"), set_state_label)):
                reason = func(repo, number, label)
                if reason:
                    sys.stderr.write(f"Warning: 更新“{label}”标签失败：{reason}\n")
            reason = claim_comment(repo, number, args.id, os.environ.get("CLAUDE_CODE_SESSION_ID"))
            if reason:
                sys.stderr.write(f"Warning: 留认领评论失败：{reason}\n")
    except Exception as exc:
        sys.stderr.write(f"Warning: 进度板自动动作失败：{exc}\n")

def cmd_resume(args):
    """Keep resume patchable through this module's imports."""
    if getattr(args, "_detach_host", None):
        from .detach import run_resume_host
        sys.exit(run_resume_host(Path(args._detach_host)))
    if getattr(args, "detach", False):
        brief_text = load_resume_brief(resume_brief_value(args))
        runs_root = Path(args.runs_dir).expanduser().resolve() if args.runs_dir else get_default_runs_dir()
        try:
            data = json.loads((runs_root / args.id / "run.json").read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            data = {}
        refuse_missing_review_continuation(
            early_resume_task_role(data), brief_text
        )
        refuse_strong_review_recheck(runs_root / args.id, data, args)
        print_repair_reminders(
            runs_root, data.get("ticket_links") or [], group=data.get("group"),
            task_role=data.get("task_role"), dispatch=True, spec=data.get("spec"),
            titles=data.get("title") or "", block=data.get("block"),
        )
        from .detach import launch_resume_detached
        sys.exit(launch_resume_detached(args))
    runs_root = Path(args.runs_dir).expanduser().resolve() if args.runs_dir else get_default_runs_dir()
    run_json = runs_root / args.id / "run.json"
    data = {}
    agent = None
    try:
        data = json.loads(run_json.read_text(encoding="utf-8"))
        agent = data.get("agent") or data.get("backend") if isinstance(data, dict) else None
    except (OSError, ValueError, TypeError):
        pass
    try:
        resolved = codex_channel.resume_channel(
            run_json, agent, getattr(args, "codex_channel", None)
        )
    except ValueError as exc:
        sys.stderr.write(f"Error: {exc}\n")
        sys.exit(2)
    previous = (data.get("codex_channel") or "auto") if agent == "codex" else None

    def run_resume_headless(**kwargs):
        if agent == "codex" and resolved and resolved != previous:
            codex_channel.persist_channel(run_json, resolved)
        if getattr(args, "timeout", None) is None:
            sys.stderr.write("Warning: --timeout not set; add a time limit so a stuck turn can be retried or moved to another channel.\n")
        return run_headless_agy(**kwargs)

    return run_resume(
        args,
        run_headless_agy=run_resume_headless,
        get_agent_limits=get_agent_limits,
        record_decision=record_decision,
    )


def cmd_spawn(args):
    from .detach import (
        apply_allow_dirs,
        claim_spawn_if_needed,
        dispatch_spawn,
        release_spawn_run,
        write_spawn_state,
    )

    apply_allow_dirs(args)
    if getattr(args, "_detach_host", None):
        # The host is started with only id/brief/cwd/why; the launcher already validated the rest
        # and wrote them to the request file, so rebuild them before any argv-level check runs.
        dispatch_spawn(args)

    try:
        run_group, review_seq = validate_run_title_inputs(
            getattr(args, "group", None),
            getattr(args, "title", None),
            getattr(args, "new_ticket", None),
            getattr(args, "review", None),
            nested=bool(os.environ.get("AGY_TASK_RUN_ID")),
            replaces_seat=getattr(args, "replaces_seat", None),
        )
    except TitleError as exc:
        sys.stderr.write(f"Error: {exc}\n")
        sys.exit(2)
    try:
        prepared = prepare_spawn(args)
    except ValueError as exc:
        sys.stderr.write(f"Error: {exc}\n")
        sys.exit(2)
    prompt, cwd = prepared.prompt, prepared.cwd
    agent_name = prepared.agent
    model_name = prepared.model
    model_info = prepared.model_info
    timeout_sec, json_schema = prepared.timeout, prepared.schema
    task_role = prepared.task_role
    try:
        codex_channel_name = codex_channel.normalize(getattr(args, "codex_channel", None))
        if codex_channel_name is None and (agent_name or "").strip().lower() == "codex":
            codex_channel_name = codex_channel.local_default()
        codex_channel.validate_agent(agent_name, codex_channel_name)
    except ValueError as exc:
        sys.stderr.write(f"Error: {exc}\n")
        sys.exit(2)
    channel_error = codex_channel.preflight_error(agent_name, codex_channel_name)
    if channel_error:
        sys.stderr.write(f"Error: {channel_error}\n")
        sys.exit(2)
    writable = auto_commit_skip_reason(run_group, task_role) is None
    errors, warnings = prepared.errors, prepared.warnings
    skip_account_check = getattr(args, "no_account_check", False) or not is_aswap_enabled()
    why = getattr(args, "why", None)
    runs_dir = Path(args.runs_dir).resolve() if args.runs_dir else None
    if not model_name:
        report_spawn_checks(errors, warnings)
    if agent_name == "agy" and not skip_account_check:
        account_errors, account_warnings = check_spawn_accounts(
            agent_name, run_group, model_name, task_role=task_role
        )
        errors.extend(account_errors)
        warnings.extend(account_warnings)
    if errors and writable:
        conflict = workspace_guard(runs_dir or get_default_runs_dir(), cwd, args.id, writable=writable, agent=agent_name)
        if conflict:
            errors.append(conflict)
    report_spawn_checks(errors, warnings)
    if timeout_sec is None:
        sys.stderr.write("Warning: --timeout not set; add a time limit so a stuck turn can be retried or moved to another channel.\n")
    review_error = _review_dispatch_error(
        (getattr(args, "task_role", None) or "").strip() or None,
        run_group,
        bool(getattr(args, "review", None)),
    )
    if review_error and (getattr(args, "ticket", None) or getattr(args, "new_ticket", None)):
        report_spawn_checks([review_error], [])
    ticket_links, spec_data = enforce_ticket_rule(args, runs_dir=runs_dir)
    if review_error:
        report_spawn_checks([review_error], [])
    resolved_runs = runs_dir or get_default_runs_dir()
    spawn_block = getattr(args, "block", None)
    repair_round = writable and resolve_ticket_phase(
        resolved_runs, ticket_links, block=spawn_block or extract_block_name(prompt),
    ) == "repair"
    print_repair_reminders(resolved_runs, ticket_links, brief=prompt, group=run_group, task_role=task_role, dispatch=True, spec=spec_data, titles=getattr(args, "title", None) or "", block=spawn_block, roundtable=True)
    body_offset = prepared.brief_body_offset or 0
    prompt = prompt[:body_offset] + append_repair_reminder(
        prompt[body_offset:], resolved_runs, ticket_links, run_group, cwd, block=spawn_block,
    )
    report_spawn_checks(duplicate_heading_errors(prompt), [])

    try:
        title_short = resolve_short_title(args, ticket_links, title_fetcher(runs_dir))
    except TitleError as exc:
        sys.stderr.write(f"Error: {exc}\n")
        sys.exit(2)

    target_runs_dir = (runs_dir or get_default_runs_dir()).expanduser().resolve()
    if run_group == "review" and review_seq and ticket_links and task_role in ("reviewer", "architecture_reviewer"):
        try:
            _check_new_review_seat_count(
                target_runs_dir, f"{ticket_links[0]['repo']}#{ticket_links[0]['number']}", review_seq[0], review_seq[1],
                getattr(args, "review_risk", None), getattr(args, "review_activity", None),
                getattr(args, "replaces_seat", None),
            )
        except ValueError as exc:
            sys.stderr.write(f"Error: {exc}\n")
            sys.exit(2)
    parent_id = getattr(args, "parent", None)
    if parent_id and not (target_runs_dir / str(parent_id) / "run.json").is_file():
        sys.stderr.write(f"Error: --parent requires an existing run id ('{parent_id}/run.json' not found)\n")
        sys.exit(2)
    if (
        (run_group or "").strip().lower() == "review"
        and (task_role or "reviewer") == "reviewer"
        and not getattr(args, "_host_claim", False)
    ):
        ticket_label = (
            f"{ticket_links[0]['repo']}#{ticket_links[0]['number']}" if ticket_links else None
        )
        warning = duplicate_whole_module_test_warning(
            target_runs_dir,
            getattr(args, "review_activity", None),
            args.id,
            prompt,
            ticket=ticket_label,
            review_m=review_seq[1] if review_seq else None,
            risk=getattr(args, "review_risk", None),
        )
        if warning:
            sys.stderr.write(f"Warning: {warning}\n")
    dispatch_spawn(args)

    pending_run_json = None
    try:
        claim_spawn_if_needed(args, target_runs_dir)
        conflict = workspace_guard(target_runs_dir, cwd, args.id, writable=writable, agent=agent_name)
        from .concurrency import check_spawn_concurrency
        conc_ok, conc_err = check_spawn_concurrency(
            agent_name=agent_name,
            runs_dir=target_runs_dir,
            no_account_check=skip_account_check,
            current_task_id=args.id, group=run_group, model=model_name, task_role=task_role,
        )
        if not conc_ok:
            sys.stderr.write(f"Error: {conc_err}\n")
        if conflict:
            sys.stderr.write(f"Error: {conflict}\n")
        if not conc_ok or conflict:
            sys.exit(2)
        profile = conc_err if agent_name == "codex" and conc_err else None

        from .dispatch_brief import prepare_dispatch_brief
        from .spawn_checks import (
            ensure_temp_root,
            extract_assigned_temp_dir,
            materialize_temp_dir,
        )
        try:
            ensure_temp_root(prompt, agent_name)
        except OSError as exc:
            sys.stderr.write(f"Error: Cannot create worker temp directory: {exc}\n")
            sys.exit(2)

        target_run_dir = target_runs_dir / args.id
        target_run_json = target_run_dir / "run.json"
        if writable:
            with workspace_start(target_runs_dir, cwd, args.id):
                target_run_dir.mkdir(parents=True, exist_ok=True)
                pending_run_json = target_run_json
                write_spawn_state(args, target_run_json, {
                    "cwd": str(cwd), "group": run_group, "task_role": task_role,
                    "latest_status": "RUNNING", "agent": agent_name, "model": model_name,
                })
        # After every check that can refuse (F8): only now create a --new-ticket issue.
        create_new_ticket_if_requested(args, spec_data, ticket_links)
        try:
            prefix = materialize_temp_dir(
                prompt[:body_offset], agent_name, args.id, ticket_links=ticket_links,
            )
            body = materialize_temp_dir(
                prompt[body_offset:], agent_name, args.id, ticket_links=ticket_links,
            )
        except OSError as exc:
            sys.stderr.write(f"Error: Cannot create worker temp directory: {exc}\n")
            sys.exit(2)
        prompt = prefix + prepare_dispatch_brief(
            body,
            cwd=cwd,
            runs_dir=target_runs_dir,
            temp_dir=extract_assigned_temp_dir(prefix + body, agent_name),
            repair_round=repair_round,
        )
        ticket_number = ticket_links[0]["number"] if ticket_links else None
        try:
            run_title = format_run_title(run_group, title_short, ticket_number, review_seq)
        except TitleError as exc:
            sys.stderr.write(f"Error: {exc}\n")
            sys.exit(2)

        ticket_strs = [f"{t['repo']}#{t['number']}" for t in ticket_links]
        record_decision(
            runs_dir=runs_dir,
            kind="spawn",
            why=str(why).strip(),
            run_id=args.id,
            tickets=ticket_strs,
            parent_arg=getattr(args, "parent", None),
        )

        target_run_dir.mkdir(parents=True, exist_ok=True)
        init_run_data = build_spawn_metadata(
            args, prompt, model_info, run_group=run_group, run_title=run_title,
            spec_data=spec_data, agent_name=agent_name, model_name=model_name,
            profile=profile, cwd=cwd, ticket_links=ticket_links, task_role=task_role,
            reply_contract=prepared.reply_contract, codex_channel=codex_channel_name,
            brief_body_offset=len(prefix) if prepared.brief_body_offset is not None else None,
            read_dirs=prepared.read_dirs,
        )
        tier, effort = init_run_data["tier"], init_run_data["effort"]
        budget_sec, network = init_run_data["budget_sec"], init_run_data["network"]
        if (
            run_group == "review"
            and task_role in ("reviewer", "architecture_reviewer")
            and (review_seq or (1, 1))[0] == 1
        ):
            _check_opening_review_risk(cwd, prompt, getattr(args, "review_risk", None), args.id)
        _board_first_dispatch(
            args, cwd, ticket_links, model_name, run_title, run_group, task_role,
            review_seq, target_runs_dir,
        )
        review_snapshot = None
        if run_group == "review" and task_role not in ("reviewer", "architecture_reviewer"):
            if not ticket_strs:
                sys.stderr.write("Error: review runs require --ticket owner/repo#N\n")
                sys.exit(2)
            write_spawn_state(args, target_run_json, init_run_data)
        elif run_group == "review":
            k, m = review_seq or (1, 1)
            if not ticket_strs:
                sys.stderr.write("Error: review runs require --ticket owner/repo#N\n")
                sys.exit(2)
            try:
                registration = open_review_activity(
                    target_runs_dir,
                    config=load_agent_config(),
                    target=f"{agent_name}/{model_name}",
                    ticket=ticket_strs[0],
                    review_sequence=(k, m),
                    run_id=args.id,
                    write_run=lambda snapshot, decision: _review_write_run(
                        args, target_run_json, init_run_data, snapshot, decision, k, m,
                        task_role or "reviewer",
                    ),
                    activity_id=getattr(args, "review_activity", None),
                    risk=getattr(args, "review_risk", None),
                    replaces_seat=getattr(args, "replaces_seat", None),
                    task_role=task_role or "reviewer",
                    quota_fallbacks=[],
                    operation="register",
                    read_run_facts=review_run_facts_reader(target_runs_dir),
                )
            except ValueError as exc:
                sys.stderr.write(f"Error: {exc}\n")
                sys.exit(2)
            review_snapshot = registration.snapshot
            action = registration.decision.action
            if action not in ("OPEN", "REOPEN", "REPLACE", "RECLAIM"):
                print(f"[{args.id}] review activity: {action}; nothing to start")
                sys.exit(0)
            from .board_bridge import update_row
            update_row(
                ticket_links,
                {
                    "review_active_activity": review_snapshot.get("activity_id"),
                    "review_activity_total": m,
                },
                cwd=cwd,
                repo=ticket_links[0]["repo"],
                runs_dir=target_runs_dir,
            )
        else:
            if writable:
                init_run_data["latest_status"] = "RUNNING"
            write_spawn_state(args, target_run_json, init_run_data)
            pending_run_json = None
        try:
            from .board_bridge import refresh_run_board
            refresh_run_board(target_run_json)
        except Exception as exc:
            sys.stderr.write(f"Warning: 进度板自动动作失败：{exc}\n")
        rc = run_headless_agy(
            task_id=args.id,
            prompt=prompt,
            cwd=cwd,
            parent_id=args.parent,
            title=run_title,
            timeout_sec=timeout_sec,
            json_schema_file=json_schema,
            runs_dir=runs_dir,
            guard=args.guard,
            turn_num=1,
            ticket_links=ticket_links,
            no_account_check=skip_account_check,
            agent=agent_name,
            model=model_name,
            tier=tier,
            effort=effort,
            profile=profile,
            network=network,
            group=run_group or None,
            task_role=task_role,
            review_snapshot=review_snapshot,
        )
        if target_run_json.is_file():
            try:
                data = json.loads(target_run_json.read_text(encoding="utf-8"))
                if data.get("latest_status") == "RUNNING" or (rc != 0 and "latest_status" not in data):
                    finish_run(target_run_json, "ERROR" if rc else "SUCCESS", 1)
            except (OSError, ValueError) as exc:
                sys.stderr.write(f"Warning: Cannot update failed run status: {exc}\n")
        ensure_budget(target_run_json, budget_sec)
        sys.exit(rc)
    finally:
        try:
            if pending_run_json is not None:
                pending_run_json.unlink(missing_ok=True)
        finally:
            release_spawn_run(args, target_runs_dir)
