"""Model account routing. Call selection under AccountLock before publishing a run."""

import json
import os
import re
import sys
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from . import accounts
from .agent_config import get_agent_limits, load_agent_config, worker_fallback_allowed
from .concurrency import get_running_runs
from .model_policy import fallback_targets, model_traits


class ResumeAccountConflict(str):
    """String-compatible refusal that preserves the saved conversation record."""


class ModelUnavailableRefusal(str):
    """String-compatible refusal when no usable account supports the requested model."""


class SmokeAccountUnavailable(RuntimeError):
    """No safe account for smoke; this is not evidence of a broken binary."""


def pool_diagnostic(pool: list[dict], cap: int, *, busy: bool = False) -> str:
    statuses: dict[str, int] = {}
    usable = 0
    for account in pool:
        status = account.get("usageStatus") or "unknown"
        if not account.get("managed", True):
            status = "unmanaged"
        if status == "ok":
            usable += 1
        else:
            statuses[status] = statuses.get(status, 0) + 1
    if not statuses:
        return f"All accounts have reached the limit of {cap} running runs per account" if busy else ""
    detail = ", ".join(f"{status} x{n}" if n > 1 else status for status, n in sorted(statuses.items()))
    message = (f"{sum(statuses.values())} agy account(s) not usable (status: {detail}); "
               "run `aswap refresh`; if the status stays, sign in with agy for each affected account, "
               "then run `aswap add` to save each one")
    if busy and usable:
        message += f"; {usable} account(s) at the limit of {cap} running runs per account"
    return message


def account_keys(account: dict) -> set[str]:
    return {str(account[k]).strip().lower() for k in
            ("email", "alias", "number", "accountNumber", "account")
            if account.get(k) is not None}


def model_account(model: str | None, config_path: Path | None = None, *, task_role: str | None = None) -> str | None:
    return load_agent_config(config_path)["agents"]["agy"]["models"].get(model, {}).get("account")


def smoke_agy_model(config_path: Path | None = None) -> str:
    """Return the configured agy smoke target model, never a built-in default."""
    config = load_agent_config(config_path)
    target = (config.get("smoke_targets") or {}).get("agy")
    if not isinstance(target, str) or "/" not in target:
        raise ValueError("smoke_targets.agy must name an agy/model target")
    agent, model = target.split("/", 1)
    if agent != "agy" or not model.strip():
        raise ValueError(f"smoke_targets.agy target '{target}' must name the agy tool")
    model_traits(config, target)
    return model


def select_account(model: str | None, runs_dir: Path | None = None,
                   task_id: str | None = None, recorded: str | None = None,
                   exclude: set[str] | None = None, config_path: Path | None = None,
                   group: str | None = None, windows: bool | None = None,
                   task_role: str | None = None) -> tuple[bool, str]:
    """Return canonical account identity, or a refusal with a task-role fallback hint.

    ``model is None`` is the generic preflight: it keeps the free-pool semantics and
    never derives a model tier. A concrete model must declare account_tier cheap/premium.
    """
    if test_account_bypass():
        return True, "unknown"
    if not accounts.get_aswap_cmd():
        return False, "Cannot select agy account: aswap executable not found; refusing unknown account."
    if model is not None and (not isinstance(model, str) or not model.strip()):
        return False, f"Cannot select agy account: model must be a non-empty model name, got {model!r}."
    config = load_agent_config(config_path)
    cfg = config["agents"]["agy"]
    limits = get_agent_limits("agy", config_path)
    pinned = cfg["models"].get(model, {}).get("account")
    reserved = {info["account"].strip().lower() for info in cfg["models"].values() if info.get("account")}
    model_tier: str | None = None
    premium: set[str] = set()
    if model is not None:
        try:
            model_tier = model_traits(config, f"agy/{model}").get("account_tier")
        except ValueError:
            return False, f"Cannot select agy account: model '{model}' is not a configured agy model."
        if model_tier not in ("cheap", "premium"):
            return False, f"Cannot select agy account: model '{model}' has no account_tier cheap/premium."
    pool = []

    def fallback_hint() -> str:
        if model is None:
            return ""
        role = task_role or ("reviewer" if (group or "").strip().lower() == "review" else "worker")
        if role in ("worker", "worker_hard") and not worker_fallback_allowed(config, "agy", model):
            return ""
        try:
            chain = fallback_targets(config, role, f"agy/{model}")
        except ValueError:
            return ""
        blocked = {str(v).strip().lower() for v in (recorded, pinned) if v}
        for row in pool:
            if account_keys(row) & blocked:
                blocked |= account_keys(row)
        for target in chain:
            agent, next_model = target.split("/", 1)
            if agent == "agy":
                account = config["agents"][agent]["models"][next_model].get("account", "")
                if account.strip().lower() in blocked:
                    continue
            return f" Try --agent {agent} --model {next_model}."
        return ""

    def refuse(reason):
        return False, reason + fallback_hint()

    ok, data, error = accounts.query_aswap_list()
    if not ok:
        return refuse(f"Cannot select agy account: {error}")
    pool = data.get("accounts") or []
    missing = sorted(key for key in reserved if not any(key in account_keys(a) for a in pool))
    if not pinned and missing:
        return refuse("Cannot select free pool: model-pinned account(s) not found: "
                      + ", ".join(missing) + "; cannot safely exclude paid accounts.")
    target = recorded or pinned
    unavailable_for_model = accounts.get_unavailable_accounts_for_model(model, runs_dir=runs_dir)
    if recorded:
        original = next((a for a in pool if str(recorded).strip().lower() in account_keys(a)), None)
        if original and ((pinned and str(pinned).strip().lower() not in account_keys(original))
                         or (not pinned and account_keys(original) & reserved)):
            return False, ResumeAccountConflict(
                f"Cannot resume agy: recorded account '{recorded}' conflicts with model account rules." + fallback_hint())
    if target:
        candidates = [a for a in pool if str(target).strip().lower() in account_keys(a)]
        if not candidates:
            return refuse(f"agy account '{target}' not found (recorded resume account or model account).")
        if not candidates[0].get("managed", True) or candidates[0].get("usageStatus") != "ok":
            status = candidates[0].get("usageStatus") or "unknown"
            if not candidates[0].get("managed", True):
                status = "unmanaged"
            message = f"agy account '{target}' not usable (status: {status})."
            if status == "token_expired":
                message += (f" Run `aswap refresh {target}` only when no other agy worker is running,"
                            " then retry.")
            return refuse(message)
        if account_keys(candidates[0]) & unavailable_for_model:
            return False, ModelUnavailableRefusal(
                f"agy account '{target}' does not support model '{model}'." + fallback_hint())
    else:
        pool = [a for a in pool if not account_keys(a) & reserved]
        candidates = [a for a in pool if a.get("managed", True) and a.get("usageStatus") == "ok"]
        if not candidates:
            return refuse("No usable agy accounts in the free pool (model-pinned accounts excluded). "
                          + pool_diagnostic(pool, limits.get("max_per_account", 3)))
        supported = [a for a in candidates if not (account_keys(a) & unavailable_for_model)]
        if not supported:
            return False, ModelUnavailableRefusal(
                f"No usable agy accounts support model '{model}'." + fallback_hint())
        candidates = supported
    if model_tier is not None:
        try:
            premium = accounts.premium_account_keys()
        except ValueError as exc:
            return refuse(f"Cannot select agy account: {exc}")
        if model_tier == "premium":
            candidates = [a for a in candidates if account_keys(a) & premium]
            if not candidates:
                return refuse(f"No usable premium agy accounts support model '{model}'.")
    runs = [r for r in get_running_runs(runs_dir, exclude_run_id=task_id) if r["agent"] == "agy"]
    if len(runs) >= limits.get("max_parallel", 4):
        return refuse(f"Agent 'agy' has reached its maximum parallel limit ({limits['max_parallel']} running runs).")
    ok, status, error = accounts.query_aswap_status()
    if not ok:
        return refuse(f"Cannot inspect agy running accounts: {error}")
    instances = status.get("runningInstances") or status.get("running_instances") or data.get("runningInstances") or data.get("running_instances") or []
    is_windows = windows if windows is not None else os.name == "nt"
    backend = str(status.get("backend") or "").strip().lower()
    single_login = is_windows or backend == "secret-service"
    platform = "Windows" if is_windows else "secret-service 平台"
    occupied = []
    if single_login:
        occupied = [{str(r.get("account") or "").lower()} for r in runs]
        occupied += [account_keys(i) if isinstance(i, dict) else {str(i).lower()} for i in instances]
        if any(not keys or keys <= {"", "unknown"} for keys in occupied):
            return refuse(f"{platform} 有未核对账号的任务在运行；先结束该任务或确认其账号。")
        if occupied:
            candidates = [a for a in candidates if all(account_keys(a) & keys for keys in occupied)]
            if not candidates:
                return refuse(f"{platform} 一次只能用一个账号；已有 agy 正在使用不同账号。")
    ranked = []
    for acct in candidates:
        keys = account_keys(acct)
        if keys & {str(x).lower() for x in (exclude or set())}:
            continue
        count = max(sum(str(r.get("account") or "").lower() in keys for r in runs),
                    sum(bool((account_keys(i) if isinstance(i, dict) else {str(i).lower()}) & keys) for i in instances))
        cap = cfg.get("pinned_max_per_account", 6) if keys & reserved else limits.get("max_per_account", 3)
        if count < cap:
            ranked.append((count, -accounts._get_account_quota(acct), acct))
    if not ranked:
        cap = cfg.get("pinned_max_per_account", 6) if pinned else limits.get("max_per_account", 3)
        if exclude:
            return refuse("No other free account is usable within the per-account limit.")
        if single_login and occupied:
            return refuse(f"{platform} 一次只能用一个账号，当前账号已满（limit {cap}）；"
                          "请等待名额释放，不切换到其他账号。")
        return refuse(pool_diagnostic(candidates if pinned else pool, cap, busy=True))
    if model_tier == "cheap":
        cheap_ranked = [row for row in ranked if not (account_keys(row[2]) & premium)]
        if cheap_ranked:
            ranked = cheap_ranked
        else:
            ranked = [row for row in ranked if account_keys(row[2]) & premium]
    acct = min(ranked, key=lambda x: x[:2])[2]
    return True, str(acct.get("email") or acct.get("number") or acct["alias"])


def activate_account(target: str, *, windows: bool | None = None) -> tuple[bool, str]:
    if target == "unknown" or not (windows if windows is not None else os.name == "nt"):
        return True, target
    ok, data, error = accounts.query_aswap_status()
    if not ok:
        return False, error
    if str(data.get("email", "")).lower() == target.lower() and data.get("managed"):
        return True, target
    ok, actual = accounts.perform_aswap_switch(target)
    if not ok or actual.lower() != target.lower():
        return False, f"aswap switch did not activate requested account '{target}' (actual: {actual})"
    return True, actual


def test_account_bypass() -> bool:
    return bool(accounts.os.environ.get("CODING_COMPASS_TEST") and not accounts.os.environ.get("AGY_TASK_ASWAP"))


def wrap_command(cmd: list[str], run_dir: Path, launcher_len: int, *, bypass: bool = False) -> list[str]:
    if bypass or test_account_bypass():
        return cmd
    aswap = accounts.get_aswap_cmd()
    if not aswap:
        raise RuntimeError("Cannot launch agy: aswap executable not found; refusing unknown account.")
    path = run_dir / "run.json"
    data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    target = data.get("account")
    if not target or target == "unknown":
        raise RuntimeError("Cannot launch agy: recorded account is missing.")
    if os.name == "nt":
        return cmd
    # run --no-failover refuses both quota and signin/verify rerouting BEFORE agy runs.
    # aswap supplies the launcher; -- must contain only agy's own arguments.
    return aswap + ["run", target, "--no-failover", "--"] + cmd[launcher_len:]


def prepare_account(model, runs_dir, task_id, run_json_path, current_cid, *, read_only=False, selected=None, defer_model_failure=False):
    """Validate a saved conversation account before activating it; never silently reroute."""
    saved = json.loads(run_json_path.read_text(encoding="utf-8")) if run_json_path.exists() else {}
    recorded = saved.get("account") if current_cid else selected
    if recorded == "unknown":
        recorded = None
    if current_cid and not recorded and not test_account_bypass():
        ok, target = False, ("Cannot resume agy: recorded account is missing or unknown. "
                             "Use --no-account-check to resume with the current login, or start a new run.")
    else:
        ok, target = select_account(model, runs_dir, task_id, recorded=recorded, group=saved.get("group"),
                                    task_role=saved.get("task_role"))
        if ok and not read_only:
            ok, target = activate_account(target)
    if not ok and not read_only and not isinstance(target, ResumeAccountConflict) and not (
            defer_model_failure and isinstance(target, ModelUnavailableRefusal)):
        from .run_folders import record_start_failure
        result_path = run_json_path.parent / "result.json"
        if not result_path.exists():
            record_start_failure(run_json_path, result_path,
                                 task_id=task_id, agent="agy", model=model, reason=str(target),
                                 account=saved.get("account", "unknown"), conversation_id=current_cid)
    return ok, target


def save_route(path: Path, data: dict) -> None:
    """Publish complete fallback metadata and verify it before allowing a retry."""
    pending = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        pending.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        pending.replace(path)
        if json.loads(path.read_text(encoding="utf-8")) != data:
            raise OSError("account route verification failed")
    finally:
        pending.unlink(missing_ok=True)


def failover_quota_account(
    task_id: str,
    run_dir: Path,
    runs_dir: Path,
    current_turn: int,
    current_model: str,
    run_data: dict,
    current_account: str,
    result_payload: dict,
    *,
    turn_dir: Path | None = None,
    account_lock=None,
    run_json_path: Path | None = None,
) -> str | None:
    evidence_parts = []
    payload = result_payload if isinstance(result_payload, dict) else {}
    if payload.get("error"):
        evidence_parts.append(str(payload["error"]))
    details = payload.get("error_details")
    if isinstance(details, dict):
        for key in ("message", "stderr_tail"):
            if details.get(key):
                evidence_parts.append(str(details[key]))
    if turn_dir is not None:
        try:
            stderr_path = Path(turn_dir) / "stderr.txt"
            if stderr_path.is_file():
                evidence_parts.append(stderr_path.read_text(encoding="utf-8", errors="replace")[-20000:])
        except OSError:
            pass
    evidence = "\n".join(evidence_parts)
    if account_lock:
        account_lock.wait_settle()
    if account_lock and not account_lock._held and not account_lock.acquire():
        return None
    if current_account and current_account != "unknown":
        accounts.record_account_quota_exhausted(current_account, evidence, runs_dir=runs_dir)
    switches = run_data.get("account_switches", [])
    excluded = {item.get("from", "") for item in switches if isinstance(item, dict)}
    excluded.add(current_account)
    try:
        new_account = accounts.pick_best_account(
            current_model, runs_dir=runs_dir, exclude_run_id=task_id, exclude=excluded,
        )
    except (RuntimeError, ValueError):
        return None
    if not new_account or new_account.lower() == str(current_account or "").strip().lower():
        return None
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
            return None
    return new_account


def legacy_preflight(read_only: bool = False, runs_dir: Path | None = None, current_task_id: str | None = None) -> tuple[bool, str]:
    """Generic checks use the free pool and the same configured limits as model routing."""
    if test_account_bypass():
        return True, "unknown"
    if read_only:
        ok, data, error = accounts.query_aswap_status()
        return (bool(data.get("managed")), data.get("email") or "unknown") if ok else (False, error)
    ok, target = select_account(None, runs_dir, current_task_id or os.environ.get("AGY_TASK_RUN_ID"))
    if ok:
        ok, target = activate_account(target)
    if not ok:
        sys.stderr.write(f"Error: {target}\n")
        return False, "unknown"
    return True, target


def confirmed_quota(exit_code: int, account: str, reported: bool, *, check_status: bool = True) -> bool:
    """Require this turn's quota output or a limited/exhausted status for its actual account."""
    if exit_code == 0:
        return False
    if reported:
        return True
    if not check_status or account == "unknown" or not accounts.get_aswap_cmd():
        return False
    try:
        ok, data, _ = accounts.query_aswap_list(timeout=10.0)
    except Exception:
        return False  # Failed probes are not evidence of quota exhaustion.
    return bool(ok and isinstance(data, dict) and any(isinstance(a, dict) and account.lower() in account_keys(a)
                           and a.get("usageStatus") in ("limited", "exhausted")
                           for a in (data.get("accounts") or [])))


def reject_account_mismatch(processor, payload, stderr: str, expected: str, *, bypass=False) -> bool:
    """Defensively reject legacy/custom wrappers that still report an unexpected slot.

    run --no-failover enforces identity before execution and emits no slot marker;
    absence is normal. This check is not the protection against executing on a wrong account.
    """
    if bypass or os.name == "nt" or test_account_bypass():
        return False
    reported = re.findall(r"^aswap: running on account\s+(\d+)\s+\(([^\r\n]*)\)", stderr, re.M)
    if not reported:
        return False  # run --no-failover has no running marker, including successful runs.
    ok, data, _ = accounts.query_aswap_list()
    selected = next((a for a in data.get("accounts", []) if expected.lower() in account_keys(a)), None) if ok else None
    numbers = {str(selected[k]) for k in ("number", "accountNumber", "account") if selected.get(k) is not None} if selected else set()
    labels = account_keys(selected) | {f"account-{n}" for n in numbers} if selected else set()
    if selected and all(number in numbers and label.strip().lower() in labels for number, label in reported):
        return False
    processor.conversation_id = None  # Never resume the conversation created in an unexpected slot.
    payload.update(status="ERROR", exit_code=1, conversation_id=None,
                   error="aswap_account_mismatch", account=expected,
                   error_details={"stage": "runtime", "message":
                                  f"aswap used an unexpected account; requested {expected}; reported {reported}."})
    return True


def report_turn_error(payload: dict, stderr: str) -> None:
    """Expose Linux aswap failures without replacing structured error diagnostics."""
    if os.name == "nt" or payload.get("status") != "ERROR":
        return
    tail = "\n".join(stderr.strip().splitlines()[-10:])[-4000:]
    if tail:
        if not payload.get("error"):
            payload["error"] = tail
        details = payload.setdefault("error_details", {})
        details["stderr_tail"] = tail
    details = payload.get("error_details") or {}
    message = details.get("message") or payload.get("error") or ""
    diagnostic = "\n".join(part for part in (str(message), tail) if part)
    if message == tail:
        diagnostic = tail
    if diagnostic:
        sys.stderr.write(f"Error: {diagnostic}\n")


def account_retry_context(cid, prompt, original, previous, selected):
    """Separate Linux slots have separate conversation stores; replay the full brief safely."""
    if os.name != "nt" and selected != previous:
        return None, ("账号已更换，原对话不共享。先检查工作区已有进度，再完成以下原始任务；"
                      "不要重复执行已经完成的操作或产生重复的外部效果。\n\n" + original)
    return cid, prompt


@contextmanager
def smoke_account(cmd: list[str], launcher_len: int, runs_dir: Path, *, model: str | None = None):
    """Route the configured smoke target through the tier-aware selector under the start lock."""
    if model is None:
        model = smoke_agy_model()
    lock = accounts.AccountLock(runs_dir, "preflight-smoke")
    if not lock.acquire(timeout=10.0):
        raise SmokeAccountUnavailable(lock.last_error)
    try:
        ok, target = select_account(model, runs_dir)
        if ok:
            ok, target = activate_account(target)
        if not ok:
            raise SmokeAccountUnavailable(target)
        if os.name != "nt" and target != "unknown":
            # Same pre-execution identity guarantee as wrap_command, including signin failures.
            cmd = accounts.get_aswap_cmd() + ["run", target, "--no-failover", "--"] + cmd[launcher_len:]
        yield cmd
    finally:
        lock.release()
