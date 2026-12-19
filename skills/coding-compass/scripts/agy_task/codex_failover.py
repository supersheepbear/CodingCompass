"""Compass adapter for the shared codex-pick failover service.

The service owns account picks, leases, quota waits, session resume and the
relay handoff. This module only translates a compass codex command into the
service argv contract, streams each launch plan into the turn processor, and
hands back the real exit code and stderr. When the feature is off the caller
keeps using the existing direct execution path unchanged.
"""

from __future__ import annotations
from dataclasses import dataclass, replace
from collections.abc import Callable, Sequence
from functools import partial
from types import ModuleType
from typing import Protocol
import json
import os
from pathlib import Path
import re
import sys
import time
from .quota_wait import finish_wait, sleep_with_status
from .codex_error_text import exception_details, sanitize_error_message
from . import codex_channel
from .codex_channel import seat_unavailable as _is_seat_unavailable

class _Plan(Protocol):
    login_ref: str | None
    profile: str | None
    provider: str | None
    account_ref: str | None
    conversation_id: str | None


class _Consumer(Protocol):
    account: str | None
    conversation_id: str | None
    quota_detected: bool
    result_data: dict | None
    error_details: dict | None

    def feed_line(self, line: str) -> None: ...

_SERVICE_SCRIPTS = Path(__file__).resolve().parents[3] / "software-development" / "codex-quota-failover" / "scripts"
_DROP_FLAGS = frozenset(("-C", "--cd"))
_VALUE_FLAGS = {"-o": "--output-last-message", "-s": "--sandbox"}
UNAVAILABLE_RESUME_MSG = "原号不可用，请新开一席（spawn）"
BALANCE_INSUFFICIENT_MSG = "该账号配置余额不足"
_UNAVAILABLE_EXTRA = (
    "quota", "rate_limit", "rate limit", "resource_exhausted", "insufficient_quota",
    "429 too many requests", "status: 429", "status 429",
    "http 429", "http/1.1 429", "http/2 429",
    "no rollout found", "rollout not found", "invalid_encrypted_content",
    "profile not found", "provider not found", "model not found",
    "thread not found", "conversation not found", "session not found",
)


def bounded_signal(text: str, signals: Sequence[str]) -> bool:
    """Match a full signal at token boundaries, never inside ids like UUIDs."""
    haystack = str(text or "").lower()
    for signal in signals:
        needle = str(signal or "").strip().lower()
        if needle and re.search(rf"(?<![0-9a-z]){re.escape(needle)}(?![0-9a-z])", haystack):
            return True
    return False


def codex_balance_exhausted(text: object) -> bool:
    """Match the Codex balance 403 while leaving auth and permission 403s alone."""
    value = str(text or '').lower()
    return (
        '403' in value
        and (
            ('预扣费额度失败' in value and '剩余额度' in value)
            or 'insufficient_balance' in value
        )
    )


def codex_balance_in_error_events(stdout: object) -> bool:
    """Match only Codex error events, never tool output or assistant text."""
    try:
        sup = _api().supervise
    except Exception:
        return False
    return any(codex_balance_exhausted(message) for message in sup._event_messages(stdout))


APPROVAL_SIGNALS = (
    "configured to ask a human for approval",
    "immediately rejects approval requests",
)


def codex_approval_error(text: object) -> bool:
    """Match Codex's approval-policy failure text."""
    return bounded_signal(text, APPROVAL_SIGNALS)


def codex_approval_in_error_events(stdout: object) -> bool:
    """Match only Codex error events, never tool output or assistant text."""
    try:
        sup = _api().supervise
    except Exception:
        return False
    return any(codex_approval_error(message) for message in sup._event_messages(stdout))


def print_balance_hint(data: dict) -> None:
    """Print the stored balance hint in status output, if present."""
    message = data.get("quota_message")
    if message:
        print(f"  {message}")


@dataclass(frozen=True)
class TurnOutcome:
    exit_code: int
    timed_out: bool = False
    error: str | None = None
    stderr: str = ""
    account: str | None = None
    profile: str | None = None
    error_details: dict | None = None
    recovered_errors: tuple[dict, ...] = ()


def _api() -> ModuleType:
    folder = str(_SERVICE_SCRIPTS)
    if folder not in sys.path:
        sys.path.insert(0, folder)
    import codex_pick
    return codex_pick


def enabled(env: dict[str, str] | None = None) -> bool:
    environment = dict(os.environ if env is None else env)
    try:
        return _api().load_settings(environment)[1]
    except (ImportError, OSError, ValueError):
        return False


def build_targets(agent: str, env: dict[str, str], current_cid: str | None,
                  profile: str | None, channel: str | None = None) -> tuple[bool, str | None, str | None]:
    """Return (use_failover, conversation_id, profile) for backend build_cmd."""
    if agent == "codex":
        if (channel or "auto") == "relay":
            return True, current_cid, profile
        profile = codex_channel.effective_profile(channel, profile)
        if enabled(env):
            return (True, current_cid, profile) if (current_cid and profile) else (True, None, None)
    return False, current_cid, profile


def _is_profile(value: object) -> str | None:
    cleaned = value.strip() if isinstance(value, str) else ""
    return cleaned if cleaned and cleaned not in ("unknown", "chatgpt") and not cleaned.startswith("acct_") else None


def resolve_resume_profile(run_dir: Path, run_data: dict, conversation_id: str | None) -> str | None:
    """Resolve the previous turn's codex profile from run.json or prior completed turns."""
    prof = _is_profile(run_data.get("profile")) or (
        _is_profile(run_data.get("account")) if run_data.get("provider") != "openai" else None
    )
    if prof or run_data.get("latest_status") != "ERROR":
        return prof
    turns_dir = Path(run_dir) / "turns"
    if turns_dir.is_dir():
        for turn in sorted((d for d in turns_dir.iterdir() if d.is_dir() and d.name.isdigit()), reverse=True):
            try:
                res = json.loads((turn / "result.json").read_text(encoding="utf-8"))
            except (OSError, ValueError, TypeError):
                continue
            if isinstance(res, dict) and res.get("status") in ("SUCCESS", "BLOCKED"):
                if not (conversation_id and res.get("conversation_id") and res.get("conversation_id") != conversation_id):
                    return _is_profile(res.get("account"))
                break
    return None


def _read_resume_seat(run_json_path: Path | None, cmd: Sequence[str] = ()) -> tuple[str | None, str | None, str | None]:
    """Return (fixed_profile, fixed_account_ref, fixed_login_ref) from previous turn metadata."""
    prefix = _binary_prefix(cmd)
    if len(cmd) > len(prefix) + 1 and cmd[len(prefix)] == "-p" and _is_profile(cmd[len(prefix) + 1]):
        return _is_profile(cmd[len(prefix) + 1]), None, None
    if not run_json_path:
        return None, None, None
    try:
        data = json.loads(Path(run_json_path).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None, None, None
    if not isinstance(data, dict):
        return None, None, None
    prof = _is_profile(data.get("profile")) or (
        _is_profile(data.get("account")) if data.get("provider") != "openai" else None
    )
    if prof:
        return prof, None, None
    acct = data.get("account")
    acct_ref = acct.strip() if isinstance(acct, str) and acct.strip().startswith("acct_") else None
    login = data.get("selected_login")
    login_ref = login.strip() if isinstance(login, str) and login.strip() else None
    if data.get("provider") == "openai" or acct_ref or login_ref:
        return None, acct_ref, login_ref
    return None, None, None


def execute_turn(*, active: bool, agent: str, cmd: list[str], cwd: Path,
                 env: dict[str, str], processor: _Consumer, stderr_file: Path,
                 timeout_sec: float | None, on_started: Callable[[], None] | None,
                 pid_file: Path | None, resume_cid: str | None,
                 legacy: Callable[..., tuple[int, bool, str | None, str]],
                 run_json_path: Path | None = None, task_id: str | None = None,
                 runs_dir: Path | None = None, stdin_path: Path | None = None,
                 exclude_accounts: Sequence[str] = (),
                 exclude_profiles: Sequence[str] = (),
                 single_attempt: bool = False) -> TurnOutcome:
    """Run the turn through the service when active, else through legacy."""
    if agent == "codex" and cmd and cmd[-1] == "-" and stdin_path is None:
        return TurnOutcome(127, error="Codex stdin launch requires the archived brief",
                           stderr="Codex stdin launch requires the archived brief",
                           error_details={"stage": "launch"})
    started = False
    began = time.monotonic()
    deadline = None if timeout_sec is None else began + timeout_sec
    def mark_started() -> None:
        nonlocal started
        first = not started
        started = True
        finish_wait(run_json_path)
        if first and on_started:
            on_started()
    def fallback() -> TurnOutcome:
        remaining = None if deadline is None else max(0.0, deadline - time.monotonic())
        if remaining is not None and remaining <= 0:
            return TurnOutcome(124, True, "task_timeout")
        try:
            result = TurnOutcome(*legacy(
                cmd=cmd, cwd=cwd, env=env, processor=processor, stderr_file=stderr_file,
                timeout_sec=remaining, on_started=mark_started, pid_file=pid_file,
                **({"stdin_path": stdin_path} if stdin_path is not None else {})))
            details = getattr(processor, "error_details", None)
            if details is None and result.exit_code and not result.timed_out:
                details = {"stage": "launch" if not started else "runtime" if result.error else "child_exit"}
            return replace(result, error_details=details)
        except Exception as error:
            details = getattr(processor, "error_details", None) or exception_details(error, "runtime" if started else "launch")
            return TurnOutcome(1, error="process_execution_failed", error_details=details)
    channel = codex_channel.from_run_json(run_json_path)
    if agent == "codex" and channel == "official" and not enabled(env):
        return TurnOutcome(2, error="official_channel_requires_failover", stderr="official_channel_requires_failover", error_details={"stage": "launch"})
    if not active or agent != "codex":
        return fallback()
    fixed_profile, fixed_account, fixed_login = _read_resume_seat(run_json_path, cmd) if resume_cid else (None, None, None)
    relay_reservation = None
    if resume_cid and fixed_profile and channel == "relay":
        relay_reservation = codex_channel.reserve_existing_relay(
            fixed_profile, runs_dir or Path(stderr_file).parent, task_id)
        if relay_reservation is None:
            fixed_profile = None
    if resume_cid and fixed_profile and channel in ("auto", "relay"):
        try:
            processor.account = fixed_profile
            _record_meta(run_json_path, fixed_profile, fixed_profile, "custom", resume_cid)
            result = fallback()
            try:
                _api()
                from codex_pick import config as _cp_cfg, relay_health as _cp_health
                data_dir = _cp_cfg.codex_home(env) / "failover"
                sf = getattr(processor, "stream_file", None)
                out_text = Path(sf).read_text(encoding="utf-8", errors="replace") if sf and Path(sf).is_file() else ""
                _cp_health.record_outcome(
                    data_dir, profile=fixed_profile, exit_code=result.exit_code,
                    timed_out=result.timed_out, error_reason=result.error,
                    stderr=result.stderr, stdout=out_text, duration_s=time.monotonic() - began,
                )
            except Exception:
                pass
            if not _is_seat_unavailable(result.error, result.stderr, processor, result.exit_code, result.timed_out):
                return replace(result, account=fixed_profile, profile=fixed_profile)
            if channel == "auto":
                return replace(result, account=fixed_profile, profile=fixed_profile, error=UNAVAILABLE_RESUME_MSG, stderr=f"{result.stderr.rstrip()}\n{UNAVAILABLE_RESUME_MSG}" if result.stderr.strip() else UNAVAILABLE_RESUME_MSG)
        finally:
            finish_wait(run_json_path)
            if relay_reservation is not None:
                relay_reservation.release()
    remaining_timeout = None if deadline is None else max(0.0, deadline - time.monotonic())
    pinned = bool(resume_cid and (fixed_account or fixed_login) and channel != "relay")
    try:
        outcome = _run_service(cmd, cwd, env, processor, stderr_file, remaining_timeout,
                               mark_started, pid_file,
                               None if getattr(processor, "fresh_session", False) else resume_cid,
                               run_json_path, task_id, runs_dir, stdin_path,
                               fixed_account=fixed_account if pinned else None,
                               fixed_login=fixed_login if pinned else None,
                               exclude_accounts=exclude_accounts, exclude_profiles=exclude_profiles,
                               single_attempt=single_attempt)
        if channel == "official" and outcome.error in codex_channel.RELAY_ALLOCATION_ERRORS:
            return replace(outcome, error="official_channel_unavailable",
                           stderr="official_channel_unavailable")
        return outcome
    except Exception as error:
        details = getattr(processor, "error_details", None) or exception_details(error, "runtime" if started else "launch")
        if channel == "official":
            return TurnOutcome(2, error="official_channel_service_failed", stderr="official_channel_service_failed", error_details=details)
        if stdin_path is not None and resume_cid:
            message = "failover_resume_transport_failed"
            return TurnOutcome(127, error=message, stderr=message, error_details=details)
        if pinned:
            return TurnOutcome(127, error=UNAVAILABLE_RESUME_MSG, stderr=UNAVAILABLE_RESUME_MSG,
                               account=fixed_account or fixed_login, error_details=details)
        if started:
            return TurnOutcome(127, error='failover_runtime_failed', stderr='failover_runtime_failed', error_details=details)
        from .concurrency import RelayReservation
        reservation = RelayReservation(runs_dir or Path(stderr_file).parent, task_id)
        try:
            try:
                profile = reservation.pick()
            except Exception as error:
                reason = 'relay_lock_busy' if getattr(error, 'relay_lock_busy', False) else 'relay_allocation_failed'
                return TurnOutcome(127, error=reason, stderr=reason, error_details=details)
            if profile is None:
                return TurnOutcome(127, error='relay_capacity_full', stderr='relay_capacity_full', error_details=details)
            prefix = _binary_prefix(cmd)
            cmd = prefix + ['-p', profile] + cmd[len(prefix):]
            processor.account = profile
            _record_meta(run_json_path, profile, profile, 'custom', resume_cid)
            result = fallback()
            return replace(result, recovered_errors=(details,))
        finally:
            reservation.release()
    finally:
        finish_wait(run_json_path)


def _binary_prefix(cmd: Sequence[str]) -> list[str]:
    from .backends.codex import _locate_codex_cmd
    prefix = _locate_codex_cmd()
    if list(cmd)[:len(prefix)] == prefix:
        return list(prefix)
    return list(cmd)[:1]


def _normalize(items: Sequence[str]) -> tuple[str, ...]:
    kept = []
    roots = []
    index = 0
    while index < len(items):
        item = items[index]
        if item in _DROP_FLAGS:
            index += 2
            continue
        if item.startswith("--cd="):
            index += 1
            continue
        if item == "--add-dir" and index + 1 < len(items):
            roots.append(items[index + 1])
            index += 2
            continue
        if item in ("-s", "--sandbox") and index + 1 < len(items):
            kept.extend(["-c", "sandbox_mode=" + json.dumps(items[index + 1])])
            index += 2
            continue
        if item in _VALUE_FLAGS and index + 1 < len(items):
            kept.extend([_VALUE_FLAGS[item], items[index + 1]])
            index += 2
            continue
        kept.append(item)
        index += 1
    if roots:
        value = "sandbox_workspace_write.writable_roots=" + json.dumps(roots)
        at = 1 if kept and kept[0] == "exec" else 0
        kept[at:at] = ["-c", value]
    return tuple(kept)


def _service_argv(cmd: Sequence[str]) -> tuple[str, ...]:
    prefix = _binary_prefix(cmd)
    items = list(cmd)
    if items[:len(prefix)] == prefix:
        items = items[len(prefix):]
    else:
        items = items[1:]
    return _normalize(items)


def _sleep(seconds: float, cancel: Callable[[], bool] | None = None) -> bool:
    end = time.monotonic() + max(0.0, float(seconds))
    while time.monotonic() < end:
        if cancel is not None and cancel():
            return False
        time.sleep(min(0.2, max(0.0, end - time.monotonic())))
    return True


class _NullProcessor:
    conversation_id: str | None = None
    account: str | None = None
    quota_detected = False
    result_data: dict | None = None
    error_details: dict | None = None
    def feed_line(self, line: str) -> None:
        pass


def _record_meta(path: Path | None, account: str | None, profile: str | None,
                 provider: str | None, conversation: str | None,
                 selected_login: str | None = None) -> None:
    if not path:
        return
    try:
        target = Path(path)
        data = json.loads(target.read_text(encoding="utf-8"))
        for key, value in (("account", account), ("profile", profile), ("provider", provider)):
            if value:
                data[key] = value
            else:
                data.pop(key, None)
        if conversation:
            data["conversation_id"] = conversation
        if selected_login:
            data['selected_login'] = selected_login
        target.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def smoke(cmd: list[str], cwd: Path | None = None, env: dict[str, str] | None = None,
          timeout_sec: float = 60.0) -> int:
    """Run a preflight command through the service; returns its exit code."""
    import tempfile
    environment = dict(os.environ if env is None else env)
    handle, path = tempfile.mkstemp(prefix="codex-failover-", suffix=".log")
    os.close(handle)
    try:
        outcome = _run_service(list(cmd), Path(cwd or os.getcwd()), environment, _NullProcessor(),
                               path, timeout_sec, None, None, None, None, None, None)
        return outcome.exit_code
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def _run_service(cmd: list[str], cwd: Path, env: dict[str, str], processor: _Consumer,
                 stderr_file: Path, timeout_sec: float | None,
                 on_started: Callable[[], None] | None, pid_file: Path | None,
                 resume_cid: str | None, run_json_path: Path | None = None,
                 task_id: str | None = None, runs_dir: Path | None = None,
                 stdin_path: Path | None = None,
                 fixed_account: str | None = None,
                 fixed_login: str | None = None,
                 exclude_accounts: Sequence[str] = (),
                 exclude_profiles: Sequence[str] = (),
                 single_attempt: bool = False) -> TurnOutcome:
    api = _api()
    channel = codex_channel.from_run_json(run_json_path)
    attempt_started = False
    def start() -> None:
        nonlocal attempt_started
        attempt_started = True
        if on_started:
            on_started()
    account = profile = provider = None
    recovered_errors: list[dict] = []
    handoff_plans = 0
    def planned(plan: _Plan) -> None:
        nonlocal account, profile, provider, attempt_started, handoff_plans
        handoff_plans += 1
        attempt_started = False
        previous = getattr(processor, 'error_details', None)
        if previous:
            recovered_errors.append(previous)
            processor.error_details = None
        profile, provider = plan.profile, plan.provider
        account = profile or plan.account_ref
        processor.quota_detected = False
        processor.result_data = None
        processor.account = account or 'unknown'
        _record_meta(run_json_path, account, profile, provider, plan.conversation_id, plan.login_ref)
    if stdin_path is not None:
        from .codex_stdin import StdinRunner
        executor = StdinRunner(cwd, processor, stderr_file, start, pid_file, stdin_path)
    else:
        executor = api.StreamingRunner(cwd, processor, stderr_file, start, pid_file)
    prefix = _binary_prefix(cmd)
    from .concurrency import RelayReservation
    reservation = RelayReservation(runs_dir or Path(stderr_file).parent, task_id)
    excluded_profiles = tuple(str(item) for item in exclude_profiles if isinstance(item, str) and item)
    if single_attempt or excluded_profiles:
        def profile_picker(exclude=()):
            if single_attempt and handoff_plans:
                return None
            return reservation.pick(exclude=tuple(dict.fromkeys([*excluded_profiles, *exclude])))
    else:
        profile_picker = reservation.pick
    quota_sleep = partial(sleep_with_status, run_json_path, sleeper=_sleep)
    service = api.create_service(
        env, runner=executor, command_builder=lambda argv: prefix + list(argv),
        timeout=timeout_sec, sleeper=quota_sleep, on_plan=planned, profile_picker=profile_picker,
        start_at_relay=channel == "relay")
    service.single_attempt = bool(single_attempt)
    if single_attempt:
        service.max_attempts = 1
    if channel == "official":
        service.config = replace(service.config, fallback_profiles=())
        service.profile_picker = lambda: None
    if exclude_accounts or exclude_profiles:
        disabled = tuple(dict.fromkeys([
            *(str(item).strip().lower() for item in exclude_accounts if isinstance(item, str) and item.strip()),
            *service.config.disabled_accounts,
        ]))
        excluded_profiles = {str(item) for item in exclude_profiles if isinstance(item, str) and item}
        service.config = replace(
            service.config,
            disabled_accounts=disabled,
            fallback_profiles=tuple(
                name for name in service.config.fallback_profiles if name not in excluded_profiles
            ),
        )
    if stdin_path is not None and service.runner is not executor:
        raise ValueError("failover service does not support the supplied stdin runner")
    if run_json_path:
        try:
            saved = json.loads(Path(run_json_path).read_text(encoding='utf-8')).get('selected_login')
            if isinstance(saved, str):
                service.selected_login = saved
        except (OSError, ValueError):
            pass
    pinned = bool((fixed_account or fixed_login) and channel != "relay")
    if pinned:
        service.single_attempt = True
        service.max_attempts = 1
        service.config = replace(service.config, wait_minutes=0, fallback_profiles=())
        service.profile_picker = lambda: None
        if fixed_login:
            service.selected_login = fixed_login
        orig_plan = service.scheduler.plan
        from codex_pick.contracts import fallback_plan
        def _pinned_plan(req):
            matched = tuple(i for i in (req.quota or ())
                            if (getattr(i, "account_ref", None) == fixed_account if fixed_account
                                else fixed_login and getattr(i, "login_ref", None) == fixed_login))
            return orig_plan(replace(req, quota=matched)) if matched else fallback_plan(req, "pinned_account_unavailable")
        service.scheduler.plan = _pinned_plan
    try:
        argv = tuple(api.launch._clean(list(_service_argv(cmd)))[0]) if channel == "relay" else _service_argv(cmd)
        if stdin_path is not None:
            # Planning needs the actual task for continuation and handoff summaries.
            # Only StdinRunner receives these in-memory prompts; children get '-'.
            argv = (*argv[:-1], stdin_path.read_bytes().decode('utf-8'))
        run = service.run(argv, mode='exec', env=env,
                          session=api.SessionState(conversation_id=resume_cid),
                          **({'cancel': lambda: bool(executor.last and executor.last.input_error)}
                             if stdin_path is not None else {}))
    finally:
        reservation.release()
    if stdin_path is not None and executor.last is None and run.exit_code == 0:
        raise ValueError("failover service returned success without executing the supplied stdin runner")
    if pinned and executor.last is None and run.exit_code != 0:
        recovered_errors.extend(getattr(run, 'recovered_errors', ()))
        return TurnOutcome(1, False, UNAVAILABLE_RESUME_MSG, UNAVAILABLE_RESUME_MSG,
                           fixed_account or fixed_login, None,
                           {"stage": "launch", "message": UNAVAILABLE_RESUME_MSG}, tuple(recovered_errors))
    if getattr(run, 'error_reason', None) in ('relay_capacity_full', 'relay_lock_busy', 'relay_allocation_failed'):
        recovered_errors.extend(getattr(run, 'recovered_errors', ()))
        return TurnOutcome(127, False, run.error_reason, '', account, None,
                           {'stage': 'relay_allocation'}, tuple(recovered_errors))
    _record_meta(run_json_path, account, profile, provider, run.conversation_id)
    stderr = executor.last.stderr.decode('utf-8', 'replace') if executor.last else ''
    recovered_errors.extend(getattr(run, 'recovered_errors', ()))
    details = getattr(processor, 'error_details', None) or getattr(executor.last, 'error_details', None)
    if details and run.exit_code == 0:
        recovered_errors.append(details)
        details = None
    if details is None and run.exit_code and not run.timed_out:
        details = {'stage': 'launch' if not attempt_started else 'runtime' if executor.last and
                   (executor.last.error_reason or getattr(executor.last, 'input_error', None)) else 'child_exit'}
    input_error = getattr(executor.last, 'input_error', None)
    if input_error and input_error.startswith('stdin_transport_failed:'):
        input_error, stderr = 'stdin_transport_failed', ''
    if details and details['stage'] == 'launch' and input_error is None:
        input_error, stderr = 'process_execution_failed', ''
    error_reason = (input_error or executor.last.error_reason) if executor.last else None
    if pinned and executor.last is not None and _is_seat_unavailable(
            error_reason, stderr, processor, run.exit_code, run.timed_out, stdout=executor.last.stdout):
        err = f"{stderr.rstrip()}\n{UNAVAILABLE_RESUME_MSG}" if stderr.strip() else UNAVAILABLE_RESUME_MSG
        return TurnOutcome(1 if run.exit_code == 127 else run.exit_code, False,
                           UNAVAILABLE_RESUME_MSG, err, account or fixed_account, profile, details, tuple(recovered_errors))
    return TurnOutcome(run.exit_code, run.timed_out,
                       'task_timeout' if run.timed_out else error_reason,
                       stderr, account, profile, details, tuple(recovered_errors))
