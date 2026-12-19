"""Headless agy session runner, process supervisor, and quota failover loop."""

from datetime import datetime, timezone
from collections.abc import Callable
from contextlib import nullcontext
import json
import os
from pathlib import Path
import re
import sys

from . import codex_channel, codex_failover
from .accounts import AccountLock, ModelAccountUnavailable, get_aswap_cmd, record_model_unavailable
from .agent_config import is_aswap_enabled, load_agent_config
from .backends import get_backend
from .backends.agy import agy_env, model_for_effort
from .backends.commandcode_guard import worker_process
from .backends.commit import auto_commit_skip_reason, save_start_dirty
from .commands.send_cmd import consume_steer
from .concurrency import workspace_start
from .dispatch_brief import _fallback_target_prompt
from .fallback import (
    _apply_role_fallback,
    handle_model_unavailable,
    handle_quota_exhaustion,
    iter_fallback_models,
)
from .notify import notify_quota_exhausted
from .review_snapshot import open_review_activity
from .run_folders import (
    _copy_file_atomic,
    _read_brief_tail_options,
    _write_json_atomic,
    finish_run,
    get_default_runs_dir,
    get_git_info,
    sync_run_json_turn_start,
    update_run_json_fields,
    update_run_json_turn_end,
)
from .resume_session import _handoff_prompt, _prepare_resume_session
from .spawn_metadata import review_run_facts_reader
from .stream import StreamProcessor
from .run_summary import RunSummary, _write_review_handoff
from .stop import install_host_interrupt_handler
from .turn_output import consume_turn_output, read_turn_stderr
from .account_pin import reject_account_mismatch, account_retry_context, report_turn_error
from .repair_clock import resolve_ticket_phase
from .repair_diff import capture_start_dirty_snapshot, capture_turn_baseline_state
from .repair_metrics import attach_turn_metrics
from line_limit import save_turn_baseline


def _stopped_turn_result(turn_dir: Path) -> dict | None:
    for name in ("result.json", "stop.json"):
        try:
            data = json.loads((turn_dir / name).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and data.get("status") == "STOPPED":
            return data
    return None


def _finish_seat_handoff(run_json_path: Path, new_turn: int) -> None:
    try:
        run_data = json.loads(run_json_path.read_text(encoding="utf-8"))
        if not isinstance(run_data, dict):
            return
        account = run_data.get("account")
        profile = run_data.get("profile")
        target = account if isinstance(account, str) and account.strip() not in ("", "unknown") else profile
        for handoff in reversed(run_data.get("seat_handoffs") or []):
            if isinstance(handoff, dict) and handoff.get("turn") == new_turn and "to" not in handoff:
                handoff["to"] = target if isinstance(target, str) and target.strip() else "unknown"
                run_json_path.write_text(json.dumps(run_data, indent=2, ensure_ascii=False), encoding="utf-8")
                return
    except (OSError, ValueError, TypeError) as error:
        sys.stderr.write(f"failed to finish seat handoff: {error}\n")


def _record_seat_handoff(run_json_path: Path, from_account: str, reason: str, new_turn: int) -> None:
    try:
        run_data = json.loads(run_json_path.read_text(encoding="utf-8")) if run_json_path.exists() else {}
        if not isinstance(run_data, dict):
            run_data = {}
        run_data.setdefault("seat_handoffs", []).append({
            "at": datetime.now(timezone.utc).isoformat(),
            "from": from_account or "unknown",
            "reason": reason,
            "turn": new_turn,
        })
        run_data["account"] = "unknown"
        for key in ("profile", "selected_login", "conversation_id"):
            run_data.pop(key, None)
        run_json_path.write_text(json.dumps(run_data, indent=2, ensure_ascii=False), encoding="utf-8")
    except Exception as error:
        sys.stderr.write(f"failed to record seat handoff: {error}\n")


def _execute_turn_proc(
    cmd: list[str],
    cwd: Path,
    env: dict,
    processor: StreamProcessor,
    stderr_file: Path,
    timeout_sec: float | None,
    on_started: Callable[[], None] | None = None,
    pid_file: Path | None = None,
    stdin_path: Path | None = None,
) -> tuple[int, bool, str | None, str]:
    if stdin_path is not None and getattr(processor.backend, "name", None) == "codex":
        from .codex_stdin import StdinRunner
        started = on_started if callable(on_started) else None
        result = StdinRunner(cwd, processor, stderr_file, started, pid_file, stdin_path).run(
            cmd, env, timeout=timeout_sec)
        if result.error_details:
            processor.error_details = result.error_details
        return result.exit_code, result.timed_out, result.input_error or result.error_reason, result.stderr.decode('utf-8', 'replace')
    exit_code, timed_out, error_msg, stderr_content = 1, False, None, ""
    guard = getattr(processor.backend, 'guard', None)
    with worker_process(cmd, cwd, env, stderr_file, guard, tree=getattr(processor.backend, "name", None) == "agy", stdin_file=stdin_path) as proc:
        if pid_file:
            try:
                pid_file.write_text(f"{proc.pid}\n", encoding="utf-8")
            except Exception:
                pass
        if on_started and callable(on_started):
            on_started()
        timed_out, error_msg = consume_turn_output(proc, processor, timeout_sec)
    stderr_content, stderr_timed_out = read_turn_stderr(stderr_file)
    timed_out = timed_out or stderr_timed_out
    exit_code = proc.returncode
    if exit_code and not timed_out and Path(cmd[0]).name == "bwrap":
        bwrap_error = next((line for line in stderr_content.splitlines() if line.startswith("bwrap:")), None)
        if bwrap_error:
            error_msg = bwrap_error
            processor.error_details = {"stage": "launch", "message": bwrap_error}
    return exit_code, timed_out, error_msg, stderr_content
def _run_requires_receipt(
    run_data: dict,
    run_dir: Path | None = None,
    run_json_path: Path | None = None,
    current_prompt: str = "",
) -> bool:
    """Read the saved receipt requirement, backfilling old runs from turn 1's brief."""
    if "receipt_required" in run_data:
        return bool(run_data["receipt_required"])
    brief_files = (
        (run_dir / "turns/001/brief.md", run_dir / "brief.md")
        if run_dir is not None
        else ()
    )
    required = None
    for brief_file in brief_files:
        try:
            required = "Reply contract:" in brief_file.read_text(encoding="utf-8")
            break
        except OSError:
            continue
    if required is None:
        return "Reply contract:" in current_prompt
    run_data["receipt_required"] = required
    if run_json_path is not None:
        try:
            saved = json.loads(run_json_path.read_text(encoding="utf-8"))
            if isinstance(saved, dict):
                saved["receipt_required"] = required
                run_json_path.write_text(
                    json.dumps(saved, indent=2, ensure_ascii=False), encoding="utf-8"
                )
        except (OSError, ValueError):
            pass
    return required


def _codex_approval_error_text(processor: object, evidence: str) -> str | None:
    """Return the approval error only from stderr, result error, or error events."""
    if codex_failover.codex_approval_error(evidence):
        return evidence.strip()[:400]
    stream_file = getattr(processor, "stream_file", None)
    if not stream_file or not Path(stream_file).is_file():
        return None
    try:
        stdout = Path(stream_file).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    if not codex_failover.codex_approval_in_error_events(stdout):
        return None
    line = next((item for item in stdout.splitlines() if codex_failover.codex_approval_error(item)), "")
    return line.strip()[:400] or "approval error"


def run_headless_agy(
    task_id: str,
    prompt: str,
    cwd: Path,
    parent_id: str | None = None,
    title: str | None = None,
    timeout_sec: float | None = None,
    json_schema_file: Path | None = None,
    runs_dir: Path | None = None,
    guard: bool = True,
    events_path: Path | None = None,
    resume_cid: str | None = None,
    turn_num: int = 1,
    ticket_links: list[dict] | None = None,
    no_account_check: bool = False,
    agent: str = "agy",
    model: str | None = None,
    effort: str | None = None,
    tier: str | None = None,
    account_lock: AccountLock | None = None,
    profile: str | None = None,
    network: bool = False,
    group: str | None = None,
    task_role: str | None = None,
    review_snapshot: dict | None = None,
    tried_targets: set[str] | None = None,
) -> int:
    runs_dir = (runs_dir or get_default_runs_dir()).expanduser().resolve()
    run_dir = runs_dir / task_id
    run_dir.mkdir(parents=True, exist_ok=True)
    run_json_path = run_dir / "run.json"
    try:
        existing = json.loads(run_json_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        existing = {}
    if not isinstance(existing, dict):
        existing = {}
    if review_snapshot is not None:
        stored = existing.get("review_snapshot")
        if isinstance(stored, dict) and stored.get("config_fingerprint") != review_snapshot.get("config_fingerprint"):
            raise ValueError("review snapshot fingerprint differs from the existing run record")
    writable = auto_commit_skip_reason(
        group if group is not None else existing.get("group"),
        task_role if task_role is not None else existing.get("task_role"),
    ) is None
    backend_obj = get_backend(agent)
    current_account = (profile or "chatgpt") if agent == "codex" else "unknown"
    if agent == "codex" and not profile and resume_cid:
        saved_acct = existing.get("account")
        if isinstance(saved_acct, str) and saved_acct.strip() and saved_acct.strip() not in ("unknown", "chatgpt"):
            current_account = saved_acct.strip()
    skip_agy_account = no_account_check or not is_aswap_enabled()
    if account_lock:
        account_lock.wait_settle()
        account_lock.release()
        if agent != "agy":
            account_lock = None
    elif agent == "agy":  # switch-and-start of the machine-wide login is serialized
        account_lock = AccountLock(runs_dir, task_id)
    installer = None
    current_turn, current_prompt, current_cid = turn_num, prompt, resume_cid
    spawn_offset = existing.get("brief_body_offset") if turn_num == 1 else None
    body_prefix = prompt[:spawn_offset] if type(spawn_offset) is int else None
    last_exit_code, last_status, last_observed_full_suite, wake = 1, "ERROR", 0, None
    result_path = (run_dir / "result.json").resolve()
    restore_host_signals = install_host_interrupt_handler(run_dir)
    model_excluded_accounts: set[str] = set()
    tried_model_targets = tried_targets if tried_targets is not None else set()
    pending_model_switch: dict | None = None
    seat_handoff_done = False
    seat_handoff_turn: int | None = None
    handoff_exclude_accounts: tuple[str, ...] = ()
    handoff_exclude_profiles: tuple[str, ...] = ()

    def _switch_to_fallback(new_agent: str, new_model: str, new_effort: str) -> None:
        nonlocal agent, model, effort, backend_obj, installer, current_cid, current_prompt, current_account, profile, account_lock
        cross_agent = new_agent != agent
        if cross_agent:
            agent = new_agent
            backend_obj = get_backend(agent)
            if installer and hasattr(installer, "cleanup"):
                installer.cleanup()
            installer = backend_obj.setup_guard(cwd, run_dir, guard)
            if account_lock and new_agent != "agy":
                account_lock.wait_settle()
                account_lock.release()
                account_lock = None
        model = new_model
        effort = new_effort
        current_cid = None
        current_prompt = _fallback_target_prompt(
            prompt, agent=agent, model=model, group=group, task_role=task_role,
            options=_read_brief_tail_options(run_json_path), cwd=cwd,
        )
        current_account, profile = "unknown", None
        model_excluded_accounts.clear()

    def _review_auto_handoff(current_agent: str, current_model: str, run_data_obj: dict) -> int | None:
        snapshot = run_data_obj.get("review_snapshot")
        activity = run_data_obj.get("review_activity_id")
        sequence = run_data_obj.get("review_sequence") if isinstance(run_data_obj.get("review_sequence"), dict) else {}
        k, m = sequence.get("k"), sequence.get("m")
        if (
            not isinstance(snapshot, dict)
            or not isinstance(activity, str)
            or type(k) is not int
            or type(m) is not int
            or snapshot.get("formal_reviewer_fixed") is True
            or not ticket_links
        ):
            return None
        ticket = f"{ticket_links[0]['repo']}#{ticket_links[0]['number']}"
        tried = {f"{current_agent}/{current_model}"} | set(tried_model_targets)
        for hop in run_data_obj.get("quota_fallbacks") or []:
            if isinstance(hop, dict):
                if hop.get("from_agent") and hop.get("from_model"):
                    tried.add(f"{hop['from_agent']}/{hop['from_model']}")
                if hop.get("to_agent") and hop.get("to_model"):
                    tried.add(f"{hop['to_agent']}/{hop['to_model']}")
        from .agent_config import load_agent_config

        policy_config = load_agent_config()
        candidates = iter_fallback_models(
            current_agent,
            current_model,
            group="review",
            task_role=run_data_obj.get("task_role") or "reviewer",
        )
        for candidate_agent, candidate_model, candidate_info in candidates:
            target = f"{candidate_agent}/{candidate_model}"
            if target in tried:
                continue
            suffix = re.sub(r"[^a-zA-Z0-9._-]+", "-", target.replace("/", "-"))
            new_id = f"{task_id}-{suffix}"
            while (runs_dir / new_id).exists():
                new_id += "x"
            _write_review_handoff(run_json_path, activity, k, new_id, "pending")

            def write_run(snapshot_arg, decision, *, _new_id=new_id, _agent=candidate_agent, _model=candidate_model):
                data = dict(run_data_obj)
                for key in ("review_turns", "seat_handoffs", "review_handoff", "turns"):
                    data.pop(key, None)
                data.update(
                    {
                        "run_id": _new_id,
                        "latest_status": "RUNNING",
                        "agent": _agent,
                        "backend": _agent,
                        "model": _model,
                        "task_role": run_data_obj.get("task_role") or "reviewer",
                        "review_activity_id": snapshot_arg["activity_id"],
                        "review_config_fingerprint": snapshot_arg["config_fingerprint"],
                        "review_snapshot": snapshot_arg,
                        "review_sequence": {"k": k, "m": m},
                        "model_config_version": 2,
                        "original_seat": decision.original_seat,
                        "quota_fallbacks": list(run_data_obj.get("quota_fallbacks") or []),
                        "cwd": str(cwd),
                    }
                )
                if decision.effective_basis:
                    data["replaces_seat"] = decision.effective_basis
                else:
                    data.pop("replaces_seat", None)
                path = runs_dir / _new_id / "run.json"
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")

            try:
                registration = open_review_activity(
                    runs_dir,
                    config=policy_config,
                    target=target,
                    ticket=ticket,
                    review_sequence=(k, m),
                    run_id=new_id,
                    write_run=write_run,
                    activity_id=activity,
                    risk=snapshot.get("risk"),
                    replaces_seat=None,
                    task_role=run_data_obj.get("task_role") or "reviewer",
                    quota_fallbacks=run_data_obj.get("quota_fallbacks"),
                    operation="register",
                    read_run_facts=review_run_facts_reader(runs_dir),
                )
            except ValueError as error:
                _write_review_handoff(run_json_path, activity, k, new_id, "failed", str(error))
                return None
            if registration.decision.action not in ("OPEN", "REOPEN", "REPLACE", "RECLAIM"):
                _write_review_handoff(
                    run_json_path, activity, k, new_id, "failed",
                    f"action {registration.decision.action}",
                )
                return None
            _write_review_handoff(run_json_path, activity, k, new_id, "bound")
            tried.add(target)
            from .briefs import append_brief_tail, strip_brief_tail_notes

            new_prompt = append_brief_tail(
                strip_brief_tail_notes(prompt),
                agent=candidate_agent,
                model=candidate_model,
                group="review",
                task_role=run_data_obj.get("task_role") or "reviewer",
                source=policy_config,
                cwd=cwd,
            )
            return run_headless_agy(
                task_id=new_id,
                prompt=new_prompt,
                cwd=cwd,
                parent_id=parent_id,
                title=title,
                timeout_sec=timeout_sec,
                json_schema_file=json_schema_file,
                runs_dir=runs_dir,
                guard=guard,
                turn_num=1,
                ticket_links=ticket_links,
                no_account_check=no_account_check,
                agent=candidate_agent,
                model=candidate_model,
                tier=tier,
                effort=candidate_info.get("effort", "high"),
                profile=None,
                network=run_data_obj.get("network", network),
                group="review",
                task_role=run_data_obj.get("task_role") or "reviewer",
                review_snapshot=registration.snapshot,
            )
        return None
    try:
        installer = backend_obj.setup_guard(cwd, run_dir, guard)
        while True:
            wake = None
            if agent == "agy":
                if account_lock is None:
                    account_lock = AccountLock(runs_dir, task_id)
                account_lock.wait_settle()
                if not account_lock._held and not account_lock.acquire():
                    raise TimeoutError(account_lock.last_error)
            if agent == "agy" and not skip_agy_account:
                from .account_pin import ModelUnavailableRefusal, prepare_account
                ok, account = prepare_account(
                    model, runs_dir, task_id, run_json_path, current_cid,
                    selected=current_account if current_account != "unknown" else None,
                    defer_model_failure=True,
                )
                if not ok:
                    if isinstance(account, ModelUnavailableRefusal):
                        tried_model_targets.add(f"{agent}/{model}")
                        saved_run = {}
                        if run_json_path.is_file():
                            try:
                                saved_run = json.loads(run_json_path.read_text(encoding="utf-8"))
                            except Exception:
                                saved_run = {}
                        if "group" not in saved_run and group is not None:
                            saved_run["group"] = group
                        if isinstance(saved_run.get("review_snapshot"), dict):
                            handoff_rc = _review_auto_handoff(agent, model, saved_run)
                            if handoff_rc is not None:
                                return handoff_rc
                            last_status = wake = "ERROR"
                            break
                        action, new_agent, new_model, new_effort, _ = handle_model_unavailable(
                            task_id, run_dir, runs_dir, None, current_turn, agent, model,
                            saved_run, None, no_account_check=skip_agy_account,
                            account_lock=account_lock, current_account=current_account,
                            current_cid=current_cid, run_json_path=run_json_path,
                            allow_account_switch=False, tried_targets=tried_model_targets,
                        )
                        if action == "fallback":
                            _switch_to_fallback(new_agent, new_model, new_effort)
                            continue
                        if turn_num == 1:
                            from .run_folders import record_start_failure
                            if not result_path.exists():
                                record_start_failure(
                                    run_json_path, result_path,
                                    task_id=task_id, agent=agent, model=model, reason=str(account),
                                )
                    else:
                        saved_run = {}
                        if run_json_path.is_file():
                            try:
                                saved_run = json.loads(run_json_path.read_text(encoding="utf-8"))
                            except Exception:
                                saved_run = {}
                        if "group" not in saved_run and group is not None:
                            saved_run["group"] = group
                        if isinstance(saved_run.get("review_snapshot"), dict):
                            handoff_rc = _review_auto_handoff(agent, model, saved_run)
                            if handoff_rc is not None:
                                return handoff_rc
                            last_status = wake = "ERROR"
                            break
                        if saved_run.get("group") == "roundtable":
                            tried_model_targets.add(f"{agent}/{model}")
                            fb_ok, new_agent, new_model, new_effort = _apply_role_fallback(
                                task_id, run_dir, runs_dir, None, current_turn, agent, model,
                                saved_run, None, no_account_check=skip_agy_account,
                                account_lock=account_lock, current_account=current_account,
                                current_cid=current_cid, run_json_path=run_json_path,
                                tried_targets=tried_model_targets,
                            )
                            if fb_ok:
                                _switch_to_fallback(new_agent, new_model, new_effort)
                                continue
                    sys.stderr.write(f"Error: {account}\n")
                    wake = "ERROR"
                    return 2
                current_account = account
            turn_dir = run_dir / "turns" / f"{current_turn:03d}"
            current_prompt, current_cid, opencode_new_session_dir, fresh_session = _prepare_resume_session(
                agent, current_turn, current_prompt, current_cid, run_dir, existing, cwd,
            )
            saved_prompt = current_prompt
            body_offset = None
            if body_prefix is not None and current_prompt.startswith(body_prefix):
                if agent == "codex":
                    from .backends.codex import with_commit_instruction

                    saved_prompt = with_commit_instruction(current_prompt)
                body_offset = len(body_prefix) + len(saved_prompt) - len(current_prompt)
            worktree, branch, _ = get_git_info(cwd)
            with workspace_start(runs_dir, cwd, task_id) if writable else nullcontext():
                turn_dir.mkdir(parents=True, exist_ok=True)
                run_data = sync_run_json_turn_start(
                    run_json_path=run_json_path, task_id=task_id, title=title,
                    current_turn=current_turn, parent_id=parent_id, cwd=cwd,
                    worktree=worktree, branch=branch, current_account=current_account,
                    ticket_links=ticket_links, agent=agent, model=model, effort=effort, group=group,
                    task_role=task_role, brief_body_offset=body_offset,
                )
            if opencode_new_session_dir:
                entry = {"turn": current_turn, "from": opencode_new_session_dir, "to": str(cwd.resolve())}
                sessions = list(run_data.get("resume_new_sessions") or [])
                if entry not in sessions:
                    sessions.append(entry)
                    run_data["resume_new_sessions"] = sessions
                    existing["resume_new_sessions"] = sessions
                    update_run_json_fields(run_json_path, resume_new_sessions=sessions)
            (turn_dir / "brief.md").write_text(saved_prompt, encoding="utf-8")
            baseline_file, (turn_start_sha, start_dirty) = save_turn_baseline(cwd, turn_dir), capture_turn_baseline_state(cwd)
            save_start_dirty(turn_dir, capture_start_dirty_snapshot(cwd))
            processor = StreamProcessor(
                task_id=task_id, run_dir=run_dir,
                title=title, parent_id=parent_id, cwd=cwd,
                output_dir=turn_dir, account=current_account, backend=backend_obj,
            )
            processor.require_receipt = (
                _run_requires_receipt(run_data, run_dir, run_json_path, current_prompt)
                and not os.environ.get("CODING_COMPASS_TEST")
            )
            processor.review_run = (
                str(run_data.get("group") or group or "").strip().lower() == "review"
            )
            if agent == "codex":
                processor.conversation_id = None if fresh_session else current_cid
                processor.fresh_session = fresh_session
            summary = RunSummary(processor, run_data, profile, agent=agent, model=model, effort=effort)
            stderr_file = turn_dir / "stderr.txt"
            env = agy_env() if agent == "agy" else os.environ.copy()
            extra = [p.strip() for p in (os.environ.get("AGY_GUARD_ALLOWED_DIRS") or "").split(os.pathsep) if p.strip()]
            env["AGY_GUARD_ALLOWED_DIRS"] = os.pathsep.join(dict.fromkeys([str(run_dir), str(runs_dir), *extra]))
            env["AGY_TASK_RUN_ID"], env["AGY_TASK_RUNS_DIR"] = task_id, str(runs_dir)
            env.pop("AGY_TASK_LINE_LIMIT_BASELINE", None)
            if baseline_file:
                env["AGY_TASK_LINE_LIMIT_BASELINE"] = str(baseline_file)
            if resolved_group := str(run_data.get("group") or group or "").strip():
                env["AGY_TASK_GROUP"] = resolved_group
            env.update(backend_obj.get_env(cwd, run_dir, runs_dir))
            repair_phase = resolve_ticket_phase(runs_dir, run_data.get("ticket_links") or ticket_links or [])
            try:
                (run_dir / "summary_check.marker").unlink(missing_ok=True)
            except Exception:
                pass
            started_at = datetime.now(timezone.utc).isoformat()
            launch_failed = use_failover = False
            error_details, recovered_errors, stall_reason = None, (), None
            child_started = False
            def mark_started(turn: int = current_turn) -> None:
                nonlocal child_started
                child_started = True
                if account_lock:
                    account_lock.release_after_settle()
            model_unavailable_abort = False
            try:
                use_failover, build_cid, build_profile = codex_failover.build_targets(
                    agent, os.environ, current_cid, profile or run_data.get("profile"), run_data.get("codex_channel"),
                )
                build_cid = None if fresh_session else build_cid
                if agent == "agy":
                    backend_obj.no_account_check = skip_agy_account
                    backend_obj.excluded_accounts = set(model_excluded_accounts)
                effective_network = bool(network) and agent in ("codex", "opencode", "claude")
                if "network" in run_data or effective_network:
                    run_data["network"] = effective_network
                extra = {"profile": build_profile, "network": effective_network, "official": run_data.get("codex_channel") == "official"} if agent == "codex" else ({"network": effective_network} if agent in ("opencode", "claude") else {})
                extra["path_prompt"] = prompt
                if agent == "opencode" and opencode_new_session_dir:
                    build_cid = None
                cmd = backend_obj.build_cmd(
                    prompt=current_prompt, current_cid=build_cid, json_schema_file=json_schema_file,
                    timeout_sec=timeout_sec, model=model, effort=effort, cwd=cwd, run_dir=run_dir, turn_dir=turn_dir, **extra)
                selected_account = getattr(backend_obj, "selected_account", None)
                if isinstance(selected_account, str) and selected_account:
                    current_account = selected_account
                    processor.account = current_account
                    run_data["account"] = current_account
                switched_now = pending_model_switch is not None and current_account != "unknown"
                if switched_now:
                    switches = run_data.get("account_switches", [])
                    switches.append({**pending_model_switch, "to": current_account})
                    run_data["account_switches"] = switches
                    pending_model_switch = None
                if (isinstance(selected_account, str) and selected_account) or switched_now:
                    try:
                        run_json_path.write_text(
                            json.dumps(run_data, indent=2, ensure_ascii=False), encoding="utf-8"
                        )
                    except Exception as e:
                        sys.stderr.write(f"failed to update run.json account: {e}\n")
                outcome = codex_failover.execute_turn(
                    active=use_failover, agent=agent, cmd=cmd, cwd=cwd, env=env,
                    processor=processor, stderr_file=stderr_file, timeout_sec=timeout_sec,
                    on_started=mark_started,
                    pid_file=turn_dir / "pid", resume_cid=current_cid, legacy=_execute_turn_proc,
                    run_json_path=run_json_path, task_id=task_id, runs_dir=runs_dir,
                    stdin_path=turn_dir / "brief.md" if agent == "codex" and cmd[-1] == "-" else getattr(backend_obj, "stdin_path", None),
                    exclude_accounts=handoff_exclude_accounts if seat_handoff_turn == current_turn else (),
                    exclude_profiles=handoff_exclude_profiles if seat_handoff_turn == current_turn else (),
                    single_attempt=seat_handoff_turn == current_turn,
                )
                exit_code, timed_out, error_msg, stderr_content = outcome.exit_code, outcome.timed_out, outcome.error, outcome.stderr
                error_details, recovered_errors = outcome.error_details, outcome.recovered_errors
                stall_reason = getattr(processor, "stall_reason", None)
                launch_failed = bool(error_details and error_details['stage'] in ('launch', 'relay_allocation'))
                if outcome.account:
                    current_account = outcome.account
                if use_failover:
                    summary.profile = outcome.profile
                if agent == "codex" and outcome.exit_code != 0 and not outcome.timed_out:
                    result_error = ""
                    result_data = getattr(processor, "result_data", None)
                    if isinstance(result_data, dict):
                        result_error = str(result_data.get("error") or "")
                    evidence = f"{outcome.error or ''} {outcome.stderr or ''} {result_error}"
                    approval_error = _codex_approval_error_text(processor, evidence)
                    channel = codex_channel.from_run_json(run_json_path)
                    if approval_error and channel == "auto" and not outcome.profile:
                        fallbacks = [{
                            "turn": current_turn,
                            "from": channel,
                            "to": "relay",
                            "reason": "approval_error",
                            "error": approval_error,
                            "ts": datetime.now(timezone.utc).isoformat(),
                        }]
                        run_data["approval_fallbacks"] = fallbacks
                        run_data["codex_channel"] = "relay"
                        update_run_json_fields(
                            run_json_path,
                            approval_fallbacks=fallbacks,
                            codex_channel="relay",
                        )
                        for attr, value in (
                            ("conversation_id", None), ("last_response_text", ""),
                            ("result_data", None), ("error_details", None),
                            ("stall_reason", None), ("quota_detected", False),
                        ):
                            setattr(processor, attr, value)
                        outcome = codex_failover.execute_turn(
                            active=True, agent=agent, cmd=cmd, cwd=cwd, env=env,
                            processor=processor, stderr_file=stderr_file, timeout_sec=timeout_sec,
                            on_started=mark_started, pid_file=turn_dir / "pid",
                            resume_cid=None, legacy=_execute_turn_proc,
                            run_json_path=run_json_path, task_id=task_id, runs_dir=runs_dir,
                            stdin_path=turn_dir / "brief.md",
                            single_attempt=True,
                        )
                        exit_code, timed_out = outcome.exit_code, outcome.timed_out
                        error_msg, stderr_content = outcome.error, outcome.stderr
                        error_details, recovered_errors = outcome.error_details, outcome.recovered_errors
                        stall_reason = getattr(processor, "stall_reason", None)
                        launch_failed = bool(error_details and error_details['stage'] in ('launch', 'relay_allocation'))
                        if outcome.account:
                            current_account = outcome.account
                        summary.profile = outcome.profile
                        if exit_code != 0 and not timed_out:
                            error_msg = approval_error
            except ModelAccountUnavailable as e:
                tried_model_targets.add(f"{agent}/{model}")
                fb_turn = pending_model_switch["turn"] if pending_model_switch else current_turn
                pending_model_switch = None
                model_excluded_accounts.clear()
                fail_payload = {
                    "conversation_id": current_cid,
                    "status": "ERROR",
                    "exit_code": 1,
                    "agent": agent,
                    "model": model,
                    "account": current_account,
                    "response": "",
                    "error": str(e),
                    "error_details": {"stage": "launch", "message": str(e)},
                }
                if isinstance(run_data.get("review_snapshot"), dict):
                    summary.write(fail_payload)
                    update_run_json_turn_end(run_json_path, "ERROR", current_account, current_cid)
                    handoff_rc = _review_auto_handoff(agent, model, run_data)
                    if handoff_rc is not None:
                        return handoff_rc
                    last_status, last_exit_code = "ERROR", 1
                action, new_agent, new_model, new_effort, _ = handle_model_unavailable(
                    task_id, run_dir, runs_dir, turn_dir, fb_turn, agent, model,
                    run_data, fail_payload, no_account_check=skip_agy_account,
                    account_lock=account_lock, current_account=current_account,
                    current_cid=current_cid, run_json_path=run_json_path,
                    allow_account_switch=False, tried_targets=tried_model_targets,
                )
                if action == "fallback":
                    _switch_to_fallback(new_agent, new_model, new_effort)
                    continue
                summary.write(fail_payload)
                sys.stderr.write(f"Error: {e}\n")
                last_status, last_exit_code = "ERROR", 1
                finish_run(run_json_path, "ERROR", current_turn, force=True)
                model_unavailable_abort = True
            except Exception as e:
                launch_failed = not child_started
                exit_code = 1
                timed_out = False
                error_msg = "launch_failed" if launch_failed else "process_execution_failed"
                error_details = codex_failover.exception_details(e, "runtime" if child_started else "launch")
                if error_details.get("message"):
                    sys.stderr.write(f"Error ({error_msg}): {error_details['message']}\n")
                stderr_content = ""
            finally:
                backend_obj.cleanup_round(run_dir, turn_dir, runs_dir)
            if model_unavailable_abort:
                break
            ended_at = datetime.now(timezone.utc).isoformat()
            existing_stopped = _stopped_turn_result(turn_dir)
            if existing_stopped is not None:
                summary.write(existing_stopped)
                wake = existing_stopped.get("status", "STOPPED")
                return 130
            result_payload = processor.finalize(
                exit_code=exit_code, timed_out=timed_out, error=error_msg,
                started_at=started_at, ended_at=ended_at,
                error_details=error_details, recovered_errors=recovered_errors,
            )
            last_observed_full_suite = result_payload.get("full_suite_runs_observed", 0)
            backend_obj.normalize_result(exit_code, stderr_content, result_payload, turn_dir)
            if agent == "codex" and exit_code != 0:
                result_error = str(result_payload.get("error") or "")
                result_data = getattr(processor, "result_data", None)
                if isinstance(result_data, dict):
                    result_error += " " + str(result_data.get("error") or "")
                evidence = f"{error_msg or ''} {stderr_content} {result_error}"
                detected = codex_failover.codex_balance_exhausted(evidence)
                stream_file = getattr(processor, "stream_file", None)
                if not detected and stream_file and Path(stream_file).is_file():
                    try:
                        stdout = Path(stream_file).read_text(encoding="utf-8", errors="replace")
                    except OSError:
                        stdout = ""
                    detected = codex_failover.codex_balance_in_error_events(stdout)
                if detected:
                    result_payload["quota_message"] = codex_failover.BALANCE_INSUFFICIENT_MSG
            mismatch = agent == "agy" and reject_account_mismatch(processor, result_payload, stderr_content, current_account, bypass=skip_agy_account)
            stream_status = result_payload.get("status")
            if not mismatch:
                backend_obj.post_turn(cwd, run_dir, turn_dir, result_payload, task_id, title)
            if not result_payload.get("auto_commit_failed") and stream_status in ("TIMEOUT", "NEEDS_APPROVAL"):
                result_payload["status"] = stream_status
            if agent == "agy" and not no_account_check:
                report_turn_error(result_payload, stderr_content)
            attach_turn_metrics(result_payload, cwd=cwd, turn_dir=turn_dir, stream_path=turn_dir / "stream.ndjson", start_sha=turn_start_sha, dirty_baseline=start_dirty, agent=agent, phase=repair_phase)
            if turn_start_sha:
                result_payload["head_sha"] = turn_start_sha
            if run_data.get("quota_fallbacks"):
                result_payload["fallbacks"] = run_data["quota_fallbacks"]
            if run_data.get("approval_fallbacks"):
                result_payload["approval_fallbacks"] = run_data["approval_fallbacks"]
            if run_data.get("account_switches"):
                result_payload["account_switches"] = run_data["account_switches"]
            if not use_failover and agent == "codex" and current_cid and backend_obj.is_quota_exhausted(
                status=result_payload.get("status", "ERROR"), exit_code=exit_code,
                error_msg=error_msg, stderr_text=stderr_content, result_payload=result_payload,
            ):
                error_msg = result_payload["error"] = codex_failover.UNAVAILABLE_RESUME_MSG
            if stall_reason:
                from .ship_review_checks import extract_last_verdict
                result_data = getattr(processor, "result_data", None)
                data_status = str(result_data.get("status") or "").upper() if isinstance(result_data, dict) else ""
                has_verdict = extract_last_verdict(result_payload.get("response", "")) is not None
                finished = data_status == "SUCCESS" or has_verdict
                data_clean = result_data is None or (
                    isinstance(result_data, dict)
                    and data_status != "ERROR"
                    and not result_data.get("error")
                )
                if finished:
                    sys.stderr.write(f"[{task_id}] {stall_reason}: stalled after finish\n")
                if (
                    result_payload.get("status") == "ERROR"
                    and finished
                    and data_clean
                    and stall_reason in str(result_payload.get("error") or "")
                    and not result_payload.get("auto_commit_failed")
                    and str(result_payload.get("response") or "").strip()
                ):
                    result_payload["status"] = "SUCCESS"
                    result_payload["exit_code"] = 0
                    result_payload["error"] = None
                    exit_code = 0
                elif result_payload.get("status") == "ERROR":
                    existing = str(result_payload.get("error") or "")
                    stream_error = str(result_data.get("error") or "") if isinstance(result_data, dict) else ""
                    original = existing if existing and existing != stall_reason else stream_error
                    diagnosis = f"；原诊断：{original}" if original and original != stall_reason else ""
                    result_payload["exit_code"] = result_payload.get("exit_code") or 1
                    result_payload["error"] = f"{stall_reason}{diagnosis}"
            stopped_result = _stopped_turn_result(turn_dir)
            if stopped_result is not None:
                result_payload = stopped_result
            try:
                _write_json_atomic(turn_dir / "result.json", result_payload)
                _copy_file_atomic(turn_dir / "result.json", run_dir / "result.json")
            except Exception as e:
                sys.stderr.write(f"failed to copy result.json to top level: {e}\n")

            review_turn = None
            if (run_data.get("group") or group or "").strip().lower() == "review":
                from .ship_review_checks import extract_last_verdict
                review_turn = {
                    "turn": current_turn,
                    "head_sha": turn_start_sha or None,
                    "status": result_payload.get("status", "ERROR"),
                    "verdict": extract_last_verdict(result_payload.get("response", "")),
                    "started_at": started_at,
                    "ended_at": ended_at,
                    "agent": agent,
                    "model": model,
                }
            update_run_json_turn_end(run_json_path=run_json_path, status=result_payload.get("status", "ERROR"),
                                     account=current_account, conversation_id=processor.conversation_id,
                                     review_turn=review_turn)
            if seat_handoff_turn == current_turn:
                _finish_seat_handoff(run_json_path, current_turn)
                current_cid = processor.conversation_id or current_cid
            summary.write(result_payload)
            last_exit_code = exit_code
            last_status = wake = result_payload.get("status", "ERROR")
            if stall_reason:
                break
            if agent == "codex" and error_msg == codex_failover.UNAVAILABLE_RESUME_MSG:
                if use_failover and current_cid and not seat_handoff_done:
                    seat_handoff_done = True
                    previous_account = current_account
                    fixed_profile, fixed_account, fixed_login = codex_failover._read_resume_seat(run_json_path)
                    handoff_exclude_profiles = (fixed_profile,) if fixed_profile else ()
                    handoff_exclude_accounts = tuple(
                        item for item in (fixed_account, fixed_login) if item
                    )
                    if not handoff_exclude_accounts and not handoff_exclude_profiles:
                        if profile:
                            handoff_exclude_profiles = (profile,)
                        elif current_account not in ("unknown", "chatgpt"):
                            handoff_exclude_accounts = (current_account,)
                    next_turn = current_turn + 1
                    current_prompt = _handoff_prompt(run_dir, next_turn, prompt, True)
                    _record_seat_handoff(
                        run_json_path, previous_account, codex_failover.UNAVAILABLE_RESUME_MSG, next_turn,
                    )
                    seat_handoff_turn = next_turn
                    current_turn = next_turn
                    current_cid = None
                    current_account, profile = "unknown", None
                    sys.stderr.write(
                        f"Warning: {codex_failover.UNAVAILABLE_RESUME_MSG}; "
                        f"handing off to turn {next_turn} on another account\n"
                    )
                    continue
                sys.stderr.write(f"Error: {codex_failover.UNAVAILABLE_RESUME_MSG}\n")
                last_status = "ERROR"
                break
            if (seat_handoff_done or run_data.get("seat_handoffs")) and last_status not in (
                    "SUCCESS", "BLOCKED", "NEEDS_APPROVAL"):
                result_payload["status"] = "ERROR"
                try:
                    _write_json_atomic(turn_dir / "result.json", result_payload)
                    _copy_file_atomic(turn_dir / "result.json", run_dir / "result.json")
                except Exception as error:
                    sys.stderr.write(f"failed to persist handoff failure: {error}\n")
                update_run_json_turn_end(run_json_path=run_json_path, status="ERROR",
                                         account=current_account,
                                         conversation_id=processor.conversation_id)
                summary.write(result_payload)
                sys.stderr.write(f"Error: {error_msg or 'handoff turn failed'}\n")
                last_status = wake = "ERROR"
                break
            if mismatch:
                last_exit_code = 1
                break
            if result_payload.get("auto_commit_failed"):
                break
            conv_id = processor.conversation_id or current_cid
            if agent == "opencode" and opencode_new_session_dir and processor.conversation_id:
                fields = {"conversation_id": processor.conversation_id, "session_cwd": str(cwd.resolve())}
                run_data.update(fields)
                existing.update(fields)
                update_run_json_fields(run_json_path, **fields)
            model_unavail = (
                agent == "agy"
                and not timed_out
                and not launch_failed
                and not (processor.last_response_text or "").strip()
                and (processor.turn_count or 0) == 0
                and backend_obj.is_model_unavailable(
                    status=last_status, exit_code=last_exit_code, error_msg=error_msg,
                    stderr_text=stderr_content, result_payload=result_payload,
                )
            )
            if model_unavail:
                checked_model = model_for_effort(model, effort) or model
                if current_account and current_account != "unknown":
                    record_model_unavailable(
                        current_account, checked_model, runs_dir=runs_dir,
                        reason=str(result_payload.get("error") or stderr_content),
                    )
                    model_excluded_accounts.add(current_account.strip().lower())
                if not is_aswap_enabled() and get_aswap_cmd():
                    pending_model_switch = {
                        "ts": datetime.now(timezone.utc).isoformat(),
                        "from": current_account,
                        "reason": "model_unavailable",
                        "model": checked_model,
                        "turn": current_turn,
                    }
                    current_turn += 1
                    current_cid, current_prompt = None, prompt
                    current_account = "unknown"
                    continue
                action, new_agent, new_model, new_effort, new_account = handle_model_unavailable(
                    task_id, run_dir, runs_dir, turn_dir, current_turn, agent, model,
                    run_data, result_payload, no_account_check=skip_agy_account,
                    account_lock=account_lock, current_account=current_account,
                    current_cid=conv_id, run_json_path=run_json_path,
                    tried_accounts=model_excluded_accounts, tried_targets=tried_model_targets,
                    allow_account_switch=not skip_agy_account, effective_model=checked_model,
                )
                if action == "retry_account":
                    current_turn += 1
                    current_cid, current_prompt = None, prompt
                    current_account = new_account
                    continue
                if action == "fallback":
                    tried_model_targets.add(f"{agent}/{model}")
                    _switch_to_fallback(new_agent, new_model, new_effort)
                    current_turn += 1
                    continue
                if isinstance(run_data.get("review_snapshot"), dict):
                    handoff_rc = _review_auto_handoff(agent, model, run_data)
                    if handoff_rc is not None:
                        return handoff_rc
                last_status = "ERROR"
                break
            exhausted = backend_obj.is_quota_exhausted(
                status=last_status, exit_code=last_exit_code, error_msg=error_msg,
                stderr_text=stderr_content, result_payload=result_payload,
            )

            if agent == "agy":
                from .account_pin import confirmed_quota
                exhausted = not timed_out and not launch_failed and confirmed_quota(
                    last_exit_code, current_account, exhausted or getattr(processor, "aswap_quota_exhausted", False),
                    check_status=not skip_agy_account)
            if (not exhausted and not timed_out and not launch_failed and last_status == "ERROR"
                    and (run_data.get("group") or group) == "roundtable"
                    and f"{agent}/{model}" in (load_agent_config()["roles"].get("strong_models") or [])):
                tried_model_targets.add(f"{agent}/{model}")
                fb_ok, new_agent, new_model, new_effort = _apply_role_fallback(
                    task_id, run_dir, runs_dir, turn_dir, current_turn, agent, model, run_data, result_payload,
                    no_account_check=skip_agy_account, account_lock=account_lock, current_account=current_account,
                    current_cid=conv_id, run_json_path=run_json_path, tried_targets=tried_model_targets,
                    fallback_reason="服务出错", reason_code="service_error", notify_title="服务出错",
                )
                if fb_ok:
                    _switch_to_fallback(new_agent, new_model, new_effort)
                    current_turn += 1
                    continue
                break
            high_risk_writer = (run_data.get("task_role") or task_role) == "worker_high_risk"
            if exhausted and (
                not use_failover or (run_data.get("group") or group) == "roundtable"
                or high_risk_writer
            ):
                retry_turn, new_agent, new_model, new_effort = handle_quota_exhaustion(
                    task_id=task_id,
                    run_dir=run_dir,
                    runs_dir=runs_dir,
                    turn_dir=turn_dir,
                    current_turn=current_turn,
                    current_agent=agent,
                    current_model=model,
                    run_data=run_data,
                    result_payload=result_payload,
                    backend_obj=backend_obj,
                    tried_targets=tried_model_targets,
                    no_account_check=skip_agy_account,
                    account_lock=account_lock,
                    current_account=current_account,
                    current_cid=conv_id,
                    run_json_path=run_json_path,
                )
                if retry_turn:
                    cross_agent = new_agent != agent
                    changed_model = new_model != model
                    if cross_agent or (agent == "agy" and changed_model):
                        _switch_to_fallback(new_agent, new_model, new_effort)
                        current_turn += 1
                    else:
                        model = new_model
                        effort = new_effort if changed_model else (new_effort or effort)
                        if new_agent == "agy":
                            leaving = str(current_account or "").strip().lower()
                            if leaving and leaving != "unknown":
                                model_excluded_accounts.add(leaving)
                            current_turn += 1
                            current_cid, current_prompt = account_retry_context(
                                conv_id, "继续完成未完成的任务，先检查已有进度，避免重复执行。", prompt, current_account, run_data.get("account"))
                            current_account = run_data.get("account", current_account)
                        elif new_agent == "opencode":
                            current_turn += 1
                            current_cid, current_prompt = None, prompt
                    continue
                if isinstance(run_data.get("review_snapshot"), dict):
                    handoff_rc = _review_auto_handoff(agent, model, run_data)
                    if handoff_rc is not None:
                        return handoff_rc
                last_status = "ERROR"
                break
            steer = consume_steer(run_dir, run_dir / "turns" / f"{current_turn + 1:03d}")
            if steer:
                current_turn += 1
                current_cid, current_prompt = conv_id, steer
                continue
            tier_val = tier or run_data.get("tier") or "标准"
            task_started = bool(processor.last_response_text)
            if (tier_val == "轻" and not launch_failed and task_started
                    and last_status not in ("SUCCESS", "BLOCKED", "NEEDS_APPROVAL", "TIMEOUT")
                    and not run_data.get("tier_retried")):
                from .brief_rules import handle_tier_retry
                retry_ok, retry_prompt = handle_tier_retry(
                    task_id=task_id, run_dir=run_dir, runs_dir=runs_dir,
                    turn_dir=turn_dir, current_turn=current_turn, run_data=run_data,
                    result_payload=result_payload, run_json_path=run_json_path, conv_id=conv_id,
                )
                if retry_ok:
                    effort = "high"
                    current_turn += 1
                    current_cid = conv_id
                    current_prompt = retry_prompt if conv_id else prompt
                    continue
            break
    except TimeoutError as error:
        prestart = turn_num > 1 and current_turn == turn_num and '账号锁' in str(error)
        wake, last_status = (None, last_status) if prestart else ("ERROR", "ERROR")
        sys.stderr.write(f'续跑被拒：账号锁超时：{error}\n' if prestart else f'启动失败：{error}\n')
        if wake is not None:
            p = {'status': 'ERROR', 'exit_code': 1, 'error': str(error)}
            _write_json_atomic(result_path, p, indent=None)
    finally:
        try:
            try:
                if account_lock:
                    try:
                        account_lock.wait_settle()
                    finally:
                        account_lock.release()
            finally:
                if installer and hasattr(installer, "cleanup"):
                    installer.cleanup()
        finally:
            try:
                from .run_end_cleanup import stop_run_processes
                stop_run_processes(task_id, runs_dir=runs_dir)
            except Exception as error:
                sys.stderr.write(f"Warning: turn-end cleanup failed: {error}\n")
            restore_host_signals()
            finish_run(run_json_path, wake, current_turn, force=True)
    print(f"[{task_id}] status: {last_status}, result: {result_path}")
    if last_observed_full_suite > 1:
        print(f"Warning: observed {last_observed_full_suite} full-suite test runs in turn (expected at most 1)")
    if last_status == "BLOCKED":
        return 6
    return 0 if (last_status == "SUCCESS" and last_exit_code == 0) else 1
