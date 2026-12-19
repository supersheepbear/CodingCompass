"""Quota fallback for worker backends."""

from datetime import datetime, timezone
from collections.abc import Iterator
import json
from pathlib import Path
import subprocess
import sys
from typing import Any

from .accounts import quota_cooldown_hours as _quota_cooldown_hours
from .agent_config import is_aswap_enabled, load_agent_config, worker_fallback_allowed
from .decisions import record_decision
from .model_policy import fallback_targets, group_purpose, model_traits
from .notify import notify_if_enabled, notify_quota_exhausted
from .run_folders import _copy_file_atomic, _write_json_atomic, update_run_json_turn_end


def _task_role_for(group: str | None, task_role: str | None) -> str:
    if task_role:
        return task_role
    return group_purpose(group) or "worker"


def iter_fallback_models(
    current_agent: str,
    current_model: str,
    config_path: Path | None = None,
    group: str | None = None,
    *,
    task_role: str | None = None,
) -> Iterator[tuple[str, str, dict]]:
    """Walk one snapshot of the ordered chain for this dispatch purpose."""
    cfg = load_agent_config(config_path)
    if group == "review" and cfg.get("repair_policy", {}).get("formal_reviewer_fixed", False):
        return
    role = _task_role_for(group, task_role)
    current = f"{current_agent}/{current_model}"
    if role in ("worker", "worker_hard") and not worker_fallback_allowed(
        cfg, current_agent, current_model
    ):
        return
    try:
        targets = fallback_targets(cfg, role, current)
    except ValueError:
        return
    raw_chain = (cfg.get("task_fallbacks") or {}).get(role)
    if role == "roundtable":
        try:
            current_class = model_traits(cfg, current).get("review_class")
        except ValueError:
            return
        targets = [
            target
            for target in targets
            if model_traits(cfg, target).get("review_class") == current_class
        ]
    elif isinstance(raw_chain, list) and current in raw_chain:
        position = raw_chain.index(current)
        targets = [
            target
            for target in targets
            if target in raw_chain and raw_chain.index(target) > position
        ]
    seen = {current}
    for target in targets:
        if target in seen:
            continue
        seen.add(target)
        agent, model = target.split("/", 1)
        yield agent, model, cfg["agents"][agent]["models"][model]


def find_qualifying_fallback_model(
    current_agent: str,
    current_model: str,
    config_path: Path | None = None,
    group: str | None = None,
    *,
    task_role: str | None = None,
) -> tuple[str, str, dict] | None:
    """Return the next distinct target; callers walking a chain should use the iterator."""
    return next(
        iter_fallback_models(
            current_agent, current_model, config_path, group, task_role=task_role
        ),
        None,
    )


def _notify_quota(task_id: str, runs_dir: Path) -> None:
    notify_quota_exhausted(task_id, runs_dir=runs_dir)
    runner_mod = sys.modules.get("agy_task.runner")
    if runner_mod and hasattr(runner_mod, "notify_quota_exhausted"):
        if runner_mod.notify_quota_exhausted is not notify_quota_exhausted:
            runner_mod.notify_quota_exhausted(task_id, runs_dir=runs_dir)


def _try_opencode_key_switch(
    task_id: str, run_dir: Path, runs_dir: Path, turn_dir: Path | None,
    current_turn: int, run_data: dict, result_payload: dict, run_json_path: Path | None,
) -> tuple[bool, str]:
    """Mark failed OpenCode key and check if another is available; return (retry, reason)."""
    from .backends.opencode import _classify_error_text, _locate_odkey_cmd

    odkey_cmd = _locate_odkey_cmd()
    label_file = Path(run_dir) / "opencode-key-label.txt"
    try:
        label = label_file.read_text(encoding="utf-8").strip() if label_file.is_file() else ""
    except OSError:
        label = ""
    if not odkey_cmd or not label:
        return False, ""

    stderr_tail = ""
    if turn_dir:
        try:
            with (Path(turn_dir) / "stderr.txt").open("rb") as sf:
                sf.seek(max(0, sf.seek(0, 2) - 20000))
                stderr_tail = sf.read().decode("utf-8", errors="replace")
        except OSError:
            pass
    kind = _classify_error_text(f"{stderr_tail} {result_payload.get('error') or ''}")
    mark_reason = {
        "busy": "busy", "auth error": "invalid",
        "quota exhausted": "quota", "rate limit exceeded": "quota",
    }.get(kind or "")
    if not mark_reason:
        return False, ""

    mark_args = odkey_cmd + ["mark", label, "--reason", mark_reason]
    if mark_reason == "quota":
        hours = _quota_cooldown_hours(
            f"{stderr_tail} {result_payload.get('error') or ''}",
            datetime.now(timezone.utc).timestamp(),
        )
        if hours:
            mark_args += ["--hours", str(hours)]
    try:
        mark = subprocess.run(mark_args,
                              capture_output=True, text=True, timeout=10, check=False)
    except Exception:
        return False, ""
    if mark.returncode != 0 or mark_reason == "busy":
        return False, ""

    try:
        pick = subprocess.run(odkey_cmd + ["pick", "--json", "--peek"],
                              capture_output=True, text=True, timeout=10, check=False)
    except Exception:
        return False, ""
    if pick.returncode != 0:
        return False, ("全部密钥冷却" if pick.returncode == 3 else "")
    try:
        next_label = json.loads(pick.stdout).get("label")
    except Exception:
        return False, ""
    if not isinstance(next_label, str) or not next_label or next_label == label:
        return False, "全部密钥冷却"

    switches = run_data.get("opencode_key_switches", [])
    switches.append({
        "turn": current_turn, "from_label": label, "reason": mark_reason,
        "ts": datetime.now(timezone.utc).isoformat(),
    })
    run_data["opencode_key_switches"] = switches
    run_data["conversation_id"] = None
    if run_json_path:
        try:
            try:
                disk_data = json.loads(run_json_path.read_text(encoding="utf-8"))
            except Exception:
                disk_data = dict(run_data)
            disk_data["opencode_key_switches"] = switches
            disk_data["conversation_id"] = None
            run_json_path.write_text(json.dumps(disk_data, indent=2, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass
    record_decision(
        runs_dir=runs_dir, kind="note", run_id=task_id,
        why=f"opencode key {label} cooled ({mark_reason}); retrying next key",
    )
    if turn_dir:
        note = "额度用完，已换下一把钥匙重跑，运行仍在继续"
        result_payload["quota_key_switched"] = True
        error = str(result_payload.get("error") or "").strip()
        if note not in error:
            result_payload["error"] = f"{error}；{note}" if error else note
        try:
            _write_json_atomic(Path(turn_dir) / "result.json", result_payload)
            _copy_file_atomic(Path(turn_dir) / "result.json", Path(run_dir) / "result.json")
        except Exception:
            pass
    return True, ""


def _apply_role_fallback(
    task_id: str,
    run_dir: Path,
    runs_dir: Path,
    turn_dir: Path | None,
    current_turn: int,
    current_agent: str,
    current_model: str,
    run_data: dict,
    result_payload: dict | None,
    no_account_check: bool = False,
    account_lock: Any = None,
    current_account: str = "unknown",
    current_cid: str | None = None,
    run_json_path: Path | None = None,
    config_path: Path | None = None,
    *,
    fallback_reason: str = "额度用完",
    reason_code: str = "quota_exhausted",
    notify_title: str = "额度用完",
    exclude_current_account: bool = True,
    tried_targets: set[str] | None = None,
) -> tuple[bool, str, str, str]:
    """Walk roles fallback chain, persist transition to run.json, and return (ok, agent, model, effort)."""
    from .account_pin import select_account, save_route

    aswap_enabled = is_aswap_enabled(config_path)
    fallbacks = run_data.get("quota_fallbacks", [])
    if run_data.get("group") == "review" and run_data.get("review_snapshot"):
        return False, current_agent, current_model, ""
    candidates = iter_fallback_models(
        current_agent,
        current_model,
        config_path=config_path,
        group=run_data.get("group"),
        task_role=run_data.get("task_role"),
    )
    if account_lock:
        account_lock.wait_settle()
        if not account_lock._held and not account_lock.acquire():
            return False, current_agent, current_model, ""

    already_tried = tried_targets if tried_targets is not None else set()
    already_tried.add(f"{current_agent}/{current_model}")
    for hop in fallbacks:
        if isinstance(hop, dict):
            if hop.get("from_agent") and hop.get("from_model"):
                already_tried.add(f"{hop['from_agent']}/{hop['from_model']}")
            if hop.get("to_agent") and hop.get("to_model"):
                already_tried.add(f"{hop['to_agent']}/{hop['to_model']}")

    def next_candidate():
        for cand in candidates:
            target = f"{cand[0]}/{cand[1]}"
            if target in already_tried:
                continue
            already_tried.add(target)
            return cand
        return None

    qualifying = next_candidate()
    while qualifying and qualifying[0] == "agy" and not no_account_check and aswap_enabled:
        excl = (
            {current_account}
            if exclude_current_account and current_agent == "agy" and current_account and current_account != "unknown"
            else set()
        )
        ok, reason = select_account(
            qualifying[1], runs_dir, task_id,
            exclude=excl, config_path=config_path, group=run_data.get("group"),
        )
        if ok:
            break
        sys.stderr.write(f"Skipping unavailable fallback agy/{qualifying[1]}: {reason}\n")
        qualifying = next_candidate()

    if not qualifying:
        prefix = "Quota fallback" if reason_code == "quota_exhausted" else "Model fallback"
        reason = f"{prefix} chain exhausted for run '{task_id}'."
        sys.stderr.write(reason + "\n")
        if result_payload is not None:
            result_payload.setdefault("error_details", {})["fallback_reason"] = reason
            if reason_code == "quota_exhausted" and turn_dir is not None:
                _mark_quota_error(task_id, run_dir, runs_dir, turn_dir, run_json_path, current_account, current_cid, result_payload)
            else:
                _mark_fallback_error(run_dir, turn_dir, run_json_path, current_account, current_cid, result_payload)
        return False, current_agent, current_model, ""

    new_agent, new_model, new_info = qualifying
    new_effort = new_info.get("effort", "high")

    fallback_note = f"{fallback_reason}，已换成 {new_model}"
    why_kind = "quota fallback" if reason_code == "quota_exhausted" else "model fallback"
    record_decision(
        runs_dir=runs_dir,
        kind="note",
        why=f"{why_kind} from {current_model} to {new_model}: {fallback_note}",
        run_id=task_id,
    )
    notify_if_enabled(notify_title, fallback_note, runs_dir=runs_dir)

    entry = {
        "turn": current_turn,
        "from_agent": current_agent,
        "from_model": current_model,
        "to_agent": new_agent,
        "to_model": new_model,
        "ts": datetime.now(timezone.utc).isoformat(),
    }
    if reason_code != "quota_exhausted":
        entry["reason"] = reason_code
    fallbacks.append(entry)
    run_data["quota_fallbacks"] = fallbacks
    run_data["agent"] = new_agent
    run_data["backend"] = new_agent
    run_data["model"] = new_model
    run_data["effort"] = new_effort
    if new_agent != current_agent or (current_agent == "agy" and new_model != current_model):
        run_data["conversation_id"] = None
        run_data.pop("profile", None)
        run_data["account"] = "unknown"
    if run_json_path:
        try:
            if current_agent == "agy":
                save_route(run_json_path, run_data)
            else:
                run_json_path.write_text(json.dumps(run_data, indent=2, ensure_ascii=False), encoding="utf-8")
        except Exception as error:
            if current_agent == "agy":
                sys.stderr.write(f"Cannot save model fallback: {error}\n")
                return False, current_agent, current_model, ""

    return True, new_agent, new_model, new_effort


def handle_model_unavailable(
    task_id: str,
    run_dir: Path,
    runs_dir: Path,
    turn_dir: Path | None,
    current_turn: int,
    current_agent: str,
    current_model: str,
    run_data: dict,
    result_payload: dict | None,
    *,
    no_account_check: bool = False,
    account_lock: Any = None,
    current_account: str = "unknown",
    current_cid: str | None = None,
    run_json_path: Path | None = None,
    config_path: Path | None = None,
    tried_accounts: set[str] | None = None,
    tried_targets: set[str] | None = None,
    allow_account_switch: bool = True,
    effective_model: str | None = None,
) -> tuple[str, str, str, str, str]:
    """Handle agy model-unavailable startup failure: switch account or fall back via roles.

    Returns (action, new_agent, new_model, new_effort, new_account) where action is
    'retry_account', 'fallback', or 'give_up'.
    """
    from .account_pin import activate_account, model_account, save_route, select_account

    aswap_enabled = is_aswap_enabled(config_path)
    pinned = current_agent == "agy" and bool(model_account(current_model, config_path))
    if allow_account_switch and current_agent == "agy" and not no_account_check and aswap_enabled and not pinned:
        if account_lock:
            account_lock.wait_settle()
        if account_lock and not account_lock._held and not account_lock.acquire():
            return "give_up", current_agent, current_model, "", current_account
        excluded = set(tried_accounts or set())
        if current_account and current_account != "unknown":
            excluded.add(current_account)
        sw_ok, new_account = select_account(
            current_model, runs_dir, task_id, exclude=excluded,
            config_path=config_path, group=run_data.get("group"),
        )
        if sw_ok and new_account != "unknown":
            sw_ok, new_account = activate_account(new_account)
        else:
            sw_ok = False
        if sw_ok:
            switches = run_data.get("account_switches", [])
            switches.append({
                "ts": datetime.now(timezone.utc).isoformat(),
                "from": current_account,
                "to": new_account,
                "reason": "model_unavailable",
                "model": effective_model or current_model,
                "turn": current_turn,
            })
            run_data["account_switches"] = switches
            run_data["account"] = new_account
            if current_cid is not None or run_data.get("conversation_id"):
                run_data["conversation_id"] = None
            if run_json_path:
                try:
                    save_route(run_json_path, run_data)
                except Exception as error:
                    sys.stderr.write(f"Cannot save account switch: {error}\n")
                    return "give_up", current_agent, current_model, "", current_account
            return "retry_account", current_agent, current_model, "", new_account

    fb_ok, new_agent, new_model, new_effort = _apply_role_fallback(
        task_id=task_id,
        run_dir=run_dir,
        runs_dir=runs_dir,
        turn_dir=turn_dir,
        current_turn=current_turn,
        current_agent=current_agent,
        current_model=current_model,
        run_data=run_data,
        result_payload=result_payload,
        no_account_check=no_account_check,
        account_lock=account_lock,
        current_account=current_account,
        current_cid=current_cid,
        run_json_path=run_json_path,
        config_path=config_path,
        fallback_reason="模型不可用",
        reason_code="model_unavailable",
        notify_title="模型不可用",
        exclude_current_account=False,
        tried_targets=tried_targets,
    )
    if fb_ok:
        return "fallback", new_agent, new_model, new_effort, "unknown"
    return "give_up", current_agent, current_model, "", current_account


def _mark_fallback_error(
    run_dir: Path,
    turn_dir: Path | None,
    run_json_path: Path | None,
    current_account: str,
    current_cid: str | None,
    result_payload: dict,
) -> None:
    result_payload["status"] = "ERROR"
    if turn_dir is not None:
        try:
            _write_json_atomic(turn_dir / "result.json", result_payload)
            _copy_file_atomic(turn_dir / "result.json", run_dir / "result.json")
        except Exception:
            pass
    if run_json_path:
        update_run_json_turn_end(
            run_json_path=run_json_path,
            status="ERROR",
            account=current_account,
            conversation_id=current_cid,
        )


def handle_quota_exhaustion(
    task_id: str,
    run_dir: Path,
    runs_dir: Path,
    turn_dir: Path,
    current_turn: int,
    current_agent: str,
    current_model: str,
    run_data: dict,
    result_payload: dict,
    backend_obj: Any,
    no_account_check: bool = False,
    account_lock: Any = None,
    current_account: str = "unknown",
    current_cid: str | None = None,
    run_json_path: Path | None = None,
    config_path: Path | None = None,
    tried_targets: set[str] | None = None,
) -> tuple[bool, str, str, str]:
    """Handle confirmed quota exhaustion via aswap switch or model fallback.

    The runner must confirm quota evidence before calling; ordinary errors keep their original result.
    Returns (retry_turn, new_agent, new_model, new_effort).
    """
    from .account_pin import (
        model_account, select_account, activate_account, save_route, failover_quota_account,
    )
    aswap_enabled = is_aswap_enabled(config_path)
    pinned = current_agent == "agy" and bool(model_account(current_model, config_path))
    is_roundtable = run_data.get("group") == "roundtable"
    if backend_obj.handles_account_preflight() and not no_account_check and aswap_enabled and not pinned:
        switches = run_data.get("account_switches", [])
        if len(switches) >= 2:
            sys.stderr.write(f"Account switch limit (2) reached for run '{task_id}'. Cannot switch further.\n")
            if not is_roundtable:
                _notify_quota(task_id, runs_dir)
                return False, current_agent, current_model, ""
        elif not current_cid and sys.platform == "win32":
            sys.stderr.write(f"Cannot failover account for run '{task_id}': conversation_id unknown.\n")
            if not is_roundtable:
                return False, current_agent, current_model, ""
        else:
            if account_lock:
                account_lock.wait_settle()
            if account_lock and not account_lock._held and not account_lock.acquire():
                return False, current_agent, current_model, ""
            excluded = {current_account} | {item.get("from", "") for item in switches}
            sw_ok, new_account = select_account(current_model, runs_dir, task_id, exclude=excluded,
                                                 config_path=config_path, group=run_data.get("group"))
            if sw_ok and new_account != "unknown":
                sw_ok, new_account = activate_account(new_account)
            else:
                sw_ok = False
            if sw_ok:
                switches.append({
                    "ts": datetime.now(timezone.utc).isoformat(),
                    "from": current_account,
                    "to": new_account,
                    "reason": "quota_exhausted",
                    "turn": current_turn,
                })
                run_data["account_switches"] = switches
                run_data["account"] = new_account
                if sys.platform != "win32" and new_account != current_account:
                    run_data["conversation_id"] = None
                if run_json_path:
                    try:
                        save_route(run_json_path, run_data)
                    except Exception as error:
                        sys.stderr.write(f"Cannot save account failover: {error}\n")
                        return False, current_agent, current_model, ""
                return True, current_agent, current_model, ""
            sys.stderr.write(f"Account switch failed during quota failover for run '{task_id}'.\n")
            if not is_roundtable:
                _notify_quota(task_id, runs_dir)
                return False, current_agent, current_model, ""

    if current_agent == "agy" and not aswap_enabled and not pinned:
        if failover_quota_account(
            task_id, run_dir, runs_dir, current_turn, current_model, run_data,
            current_account, result_payload, turn_dir=turn_dir,
            account_lock=account_lock, run_json_path=run_json_path,
        ):
            return True, current_agent, current_model, ""

    fallback_reason = "额度用完"
    if current_agent == "opencode":
        switched, opencode_reason = _try_opencode_key_switch(
            task_id, run_dir, runs_dir, turn_dir, current_turn, run_data, result_payload, run_json_path,
        )
        if switched:
            return True, current_agent, current_model, ""
        if opencode_reason:
            fallback_reason = opencode_reason

    # Backends without an account pool use the ordered role fallback chain.
    return _apply_role_fallback(
        task_id=task_id,
        run_dir=run_dir,
        runs_dir=runs_dir,
        turn_dir=turn_dir,
        current_turn=current_turn,
        current_agent=current_agent,
        current_model=current_model,
        run_data=run_data,
        result_payload=result_payload,
        no_account_check=no_account_check,
        account_lock=account_lock,
        current_account=current_account,
        current_cid=current_cid,
        run_json_path=run_json_path,
        config_path=config_path,
        fallback_reason=fallback_reason,
        reason_code="quota_exhausted",
        notify_title="额度用完",
        exclude_current_account=True,
        tried_targets=tried_targets,
    )


def _mark_quota_error(
    task_id: str,
    run_dir: Path,
    runs_dir: Path,
    turn_dir: Path,
    run_json_path: Path | None,
    current_account: str,
    current_cid: str | None,
    result_payload: dict,
):
    result_payload["status"] = "ERROR"
    result_payload["error"] = "quota"
    try:
        _write_json_atomic(turn_dir / "result.json", result_payload)
        _copy_file_atomic(turn_dir / "result.json", run_dir / "result.json")
    except Exception:
        pass

    if run_json_path:
        update_run_json_turn_end(
            run_json_path=run_json_path,
            status="ERROR",
            account=current_account,
            conversation_id=current_cid,
        )
    _notify_quota(task_id, runs_dir)
