"""Account preflight, aswap integration, switching, and quota exhaustion detection."""

import json
import errno
from contextlib import contextmanager
from datetime import datetime, timezone
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Iterator

from compass_local import LocalConfigError, load_local_config

from .model_availability import (
    ModelAccountUnavailable,
    diagnostic_error_text,
    get_unavailable_accounts_for_model,
    is_model_unavailable_error,
    record_model_unavailable as record_model_unavailable,
)
from .run_folders import _write_json_atomic, is_pid_alive

# 2026-11-25 实测一个 Hydrogen 审查约用 5h 额度一半，每个在跑 agy 任务给对应账号的 5h 用量加 40 个百分点以分散并发任务。
RUNNING_AGY_5H_PENALTY_PCT = 40.0


def load_account_tiers() -> dict:
    """Read premium accounts from the local config; missing/bad data is refused."""
    try:
        data = load_local_config()
    except LocalConfigError as exc:
        raise ValueError(str(exc)) from exc
    accounts = data.get("accounts")
    if not isinstance(accounts, dict):
        raise ValueError("local config accounts must be an object")
    premium = accounts.get("premium_accounts")
    if not isinstance(premium, list) or not all(isinstance(a, str) and a.strip() for a in premium):
        raise ValueError("local config accounts.premium_accounts must be a list of non-empty strings")
    return {"premium_accounts": premium}


def premium_account_keys() -> set[str]:
    """Lower-cased identities classified as premium accounts by the existing table."""
    return {a.strip().lower() for a in load_account_tiers()["premium_accounts"]}


def get_aswap_cmd() -> list[str] | None:
    """Return command list to invoke aswap executable or script."""
    if os.environ.get("CODING_COMPASS_TEST") and not os.environ.get("AGY_TASK_ASWAP"):
        return None  # tests never reach the user's real aswap (status, switch or failover)
    aswap_bin = os.environ.get("AGY_TASK_ASWAP", "aswap")
    if aswap_bin.endswith(".py") and Path(aswap_bin).exists():
        return [sys.executable, str(Path(aswap_bin).resolve())]
    found = shutil.which(aswap_bin)
    if found:
        if found.endswith(".py"):
            return [sys.executable, found]
        return [found]
    if Path(aswap_bin).is_file():
        return [str(Path(aswap_bin).resolve())]
    return None


def get_account_settle_delay() -> float:
    env_val = os.environ.get("AGY_TASK_ACCOUNT_SETTLE")
    if env_val is not None:
        try:
            return float(env_val)
        except (ValueError, TypeError):
            pass
    if os.environ.get("CODING_COMPASS_TEST") == "1" or os.environ.get("CODING_COMPASS_FAST") == "1":
        return 0.05
    return 8.0


class AccountLock:
    """File lock in runs_dir / '_locks' / 'account.lock' to serialize account switch-and-start."""

    def __init__(self, runs_dir: Path, task_id: str):
        self.lock_dir = Path(runs_dir) / "_locks"
        self.lock_file = self.lock_dir / "account.lock"
        self.task_id = task_id
        self._held = False
        self._token = uuid.uuid4().hex
        self.last_error = ''
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    @contextmanager
    def _changes(self, *, blocking: bool = True) -> Iterator[bool]:
        """Serialize metadata creation, stale reclamation and owner-only deletion."""
        self.lock_dir.mkdir(parents=True, exist_ok=True)
        with (self.lock_dir / 'account.mutex').open('a+b') as stream:
            if os.name == 'nt':
                import msvcrt
                # Windows permits locking past EOF; no placeholder write is needed.
                stream.seek(0)
            try:
                if os.name == 'nt':
                    msvcrt.locking(stream.fileno(), msvcrt.LK_LOCK if blocking else msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(stream.fileno(), fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
            except OSError as error:
                if blocking or error.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    raise
                yield False
                return
            try:
                yield True
            finally:
                if os.name == 'nt':
                    stream.seek(0)
                    msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)

    def acquire(self, timeout: float = 600.0) -> bool:
        start, report = time.monotonic(), 0.0
        while True:
            with self._changes(blocking=False) as changing:
                try:
                    modified_at = self.lock_file.stat().st_mtime
                    data = json.loads(self.lock_file.read_text(encoding='utf-8'))
                    if not isinstance(data, dict) or type(data.get('pid')) is not int or data['pid'] <= 0:
                        raise ValueError('invalid account lock record')
                except FileNotFoundError:
                    data = None
                except ValueError:
                    data = {'task_id': '未知', 'pid': 0}
                    if changing and time.time() - modified_at >= 3:
                        self.lock_file.unlink()
                        data = None
                if changing and data is not None and data.get('pid') and not is_pid_alive(int(data['pid'])):
                    self.lock_file.unlink()
                    data = None
                if changing and data is None:
                    pending = self.lock_dir / f'account-{uuid.uuid4().hex}.tmp'
                    try:
                        with pending.open('x', encoding='utf-8') as stream:
                            json.dump({'pid': os.getpid(), 'task_id': self.task_id,
                                       'acquired_at': time.time(), 'token': self._token}, stream)
                            stream.flush()
                            os.fsync(stream.fileno())
                        # Publish complete bytes without replacing another owner's record.
                        os.link(pending, self.lock_file)
                    except FileExistsError:
                        pass
                    else:
                        self._held = True
                        self._stop_event.clear()
                        return True
                    finally:
                        pending.unlink(missing_ok=True)
            waited = time.monotonic() - start
            data = data or {'task_id': '未知', 'pid': '未知'}
            self.last_error = (f"等待账号锁 {self.lock_file}；持有者任务 {data.get('task_id', '未知')}，"
                               f"pid {data.get('pid', '未知')}；已等待 {waited:.1f} 秒")
            if waited >= report:
                print(self.last_error, file=sys.stderr, flush=True)
                report = waited + 30
            if waited >= timeout:
                self.last_error += '；等待超时'
                print(self.last_error, file=sys.stderr, flush=True)
                return False
            time.sleep(min(0.05, timeout - waited))

    def release(self):
        self._stop_event.set()
        if self._held:
            try:
                with self._changes():
                    data = json.loads(self.lock_file.read_text(encoding='utf-8'))
                    if data.get('token') == self._token:
                        self.lock_file.unlink()
            except (OSError, ValueError):
                pass
            self._held = False

    def release_after_settle(self):
        settle_delay = get_account_settle_delay()

        def _wait_and_release():
            self._stop_event.wait(settle_delay)
            self.release()

        self._thread = threading.Thread(target=_wait_and_release, daemon=True)
        self._thread.start()

    def wait_settle(self):
        if self._thread and self._thread.is_alive():
            self._thread.join()


def query_aswap_json(subcmd: str, *, timeout: float | None = None) -> tuple[bool, dict, str]:
    """Run `aswap <subcmd> --json` and parse the result."""
    cmd = get_aswap_cmd()
    if not cmd:
        aswap_bin = os.environ.get("AGY_TASK_ASWAP", "aswap")
        return False, {}, f"aswap executable '{aswap_bin}' not found"

    try:
        res = subprocess.run(
            cmd + [subcmd, "--json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        raise
    except Exception as e:
        return False, {}, f"failed to run aswap {subcmd}: {e}"

    if res.returncode != 0:
        err = (res.stderr or "").strip() if res.stderr else f"exit code {res.returncode}"
        return False, {}, f"aswap {subcmd} exited with code {res.returncode}: {err}"

    if not res.stdout or not res.stdout.strip():
        return False, {}, f"empty output from aswap {subcmd}"

    try:
        data = json.loads(res.stdout)
        return True, data, ""
    except Exception as e:
        return False, {}, f"invalid JSON from aswap {subcmd}: {e}"


def query_aswap_status(*, timeout: float | None = None) -> tuple[bool, dict, str]:
    """Run `aswap status --json` and parse the result."""
    return query_aswap_json("status", timeout=timeout)


def query_aswap_list(*, timeout: float | None = None) -> tuple[bool, dict, str]:
    """Run `aswap list --json` and parse the result."""
    return query_aswap_json("list", timeout=timeout)


def perform_aswap_switch(target: str | int | None = None) -> tuple[bool, str]:
    """Execute `aswap switch [target]` or `aswap switch --strategy best --pool gemini`, verify managed: true, and return (success, new_email)."""
    cmd = get_aswap_cmd()
    if not cmd:
        sys.stderr.write("Error: aswap executable not found for switch\n")
        return False, "unknown"

    args = ["switch", str(target)] if target else ["switch", "--strategy", "best", "--pool", "gemini"]
    switch_res = subprocess.run(
        cmd + args,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if switch_res.returncode != 0:
        sys.stderr.write(f"Error: aswap switch failed (code {switch_res.returncode}): {switch_res.stderr}\n")
        return False, "unknown"

    ok, data, err = query_aswap_status()
    if not ok:
        sys.stderr.write(f"Error: aswap status failed after switch: {err}\n")
        return False, "unknown"

    email = data.get("email") or "unknown"
    if not data.get("managed"):
        sys.stderr.write("Error: Account is still unmanaged after aswap switch\n")
        return False, email

    return True, email


GEMINI_USED_SKIP_PCT = 98.0
CHEAP_GEMINI_5H_SKIP_PCT = 80.0
_RESET_IN_RE = re.compile(r"resets?\s+in\s+~?\s*((?:\d+(?:\.\d+)?\s*[a-z]+\s*)+)", re.IGNORECASE)
_RESET_AT_RE = re.compile(r"resets?\s+at\s+([0-9T:+\-.Z]+)", re.IGNORECASE)
_RESET_UNIT_SECONDS = {"s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0}


def parse_quota_reset_deadline(text: str | None, now: float | None = None) -> float | None:
    """Return the provider-reported quota reset timestamp from an error message."""
    if not text:
        return None
    now_ts = time.time() if now is None else float(now)
    at = _RESET_AT_RE.search(text)
    if at:
        try:
            reset = datetime.fromisoformat(at.group(1).replace("Z", "+00:00"))
        except ValueError:
            reset = None
        if reset is not None:
            if reset.tzinfo is None:
                reset = reset.replace(tzinfo=timezone.utc)
            return reset.timestamp()
    match = _RESET_IN_RE.search(text)
    if not match:
        return None
    seconds = 0.0
    for amount, unit in re.findall(r"(\d+(?:\.\d+)?)\s*([a-z]+)", match.group(1).lower()):
        seconds += float(amount) * _RESET_UNIT_SECONDS.get(unit[0], 0.0)
    return now_ts + seconds if seconds > 0 else None


def quota_cooldown_hours(text: str, now: float | None = None) -> int | None:
    now_ts = time.time() if now is None else float(now)
    deadline = parse_quota_reset_deadline(text, now_ts)
    if deadline is None:
        return None
    return max(1, math.ceil((deadline - now_ts) / 3600))


def record_account_quota_exhausted(
    account: str | None,
    evidence: str,
    *,
    runs_dir: Path | None = None,
    now: float | None = None,
) -> bool:
    deadline = parse_quota_reset_deadline(evidence, now)
    now_ts = time.time() if now is None else float(now)
    if deadline is None or deadline <= now_ts:
        return False
    return record_model_unavailable(
        account, "*", runs_dir=runs_dir, reason="quota exhausted", now=now_ts, expires_at=deadline,
    )


def _is_run_process_alive(run_dir: Path, data: dict) -> bool:
    """Return True if a RUNNING run still has a live turn worker or host process."""
    from .quota_wait import host_process_state
    try:
        turn_count = int(data.get("turn_count", 1))
    except (TypeError, ValueError):
        turn_count = 1
    turns_dir = run_dir / "turns"
    turn_dir = None
    if turns_dir.is_dir():
        cand = turns_dir / f"{turn_count:03d}"
        if cand.is_dir():
            turn_dir = cand
        else:
            digit_dirs = sorted(d for d in turns_dir.iterdir() if d.is_dir() and d.name.isdigit())
            if digit_dirs:
                turn_dir = digit_dirs[-1]
    pid_file = (turn_dir / "pid") if turn_dir else (run_dir / "pid")
    if pid_file.is_file():
        try:
            return is_pid_alive(int(pid_file.read_text(encoding="utf-8").strip()))
        except (ValueError, OSError):
            return False
    state = host_process_state(data)
    if state == "alive":
        return True
    if state == "exited":
        return False
    host_pid = data.get("host_pid")
    if isinstance(host_pid, int) and not isinstance(host_pid, bool) and host_pid > 0:
        return is_pid_alive(host_pid)
    return False


def _running_agy_accounts(runs_dir: Path | None, exclude_run_id: str | None = None) -> list[str]:
    """Return normalized account identifiers for live RUNNING agy tasks in runs_dir."""
    if runs_dir is None:
        return []
    from .concurrency import get_running_runs
    accounts_in_use: list[str] = []
    for run in get_running_runs(runs_dir, exclude_run_id=exclude_run_id):
        if run.get("agent") != "agy":
            continue
        data = run.get("data") or {}
        if data.get("latest_status") != "RUNNING":
            continue
        acct = str(run.get("account") or "").strip().lower()
        if not acct or acct == "unknown":
            continue
        if _is_run_process_alive(run["dir"], data):
            accounts_in_use.append(acct)
    return accounts_in_use


def pick_best_account(
    model: str | None = None,
    runs_dir: Path | None = None,
    exclude_run_id: str | None = None,
    exclude: set[str] | None = None,
) -> str | None:
    """Before agy starts: make the best account of the model's tier the default login.

    The model's account_tier comes from the shared model attributes. Premium models use only
    premium accounts. Cheap models prefer non-premium accounts and fall back to premium
    accounts when no non-premium account is usable. Accounts with real Gemini 5h or 7d usage
    >= 98% are skipped, and non-premium accounts with real Gemini 5h usage >= 80% are also
    skipped. Accounts marked unavailable for `model` within 24h or in `exclude` are skipped.
    Each live RUNNING agy task adds RUNNING_AGY_5H_PENALTY_PCT to its account's ranking score
    only (never to the skip caps). aswap's own `--strategy best` skips the current account, so
    rank `aswap list --json` here instead.
    """
    if not get_aswap_cmd():
        return None
    if not model:
        raise ValueError("pick-best requires an explicit model")
    from .account_pin import account_keys
    from .agent_config import load_agent_config
    from .model_policy import model_traits
    tier = model_traits(load_agent_config(), f"agy/{model}").get("account_tier")
    if tier not in ("cheap", "premium"):
        raise ValueError(f"model '{model}' has no account_tier cheap/premium")
    premium = tier == "premium"
    premium_keys = premium_account_keys()
    ok, data, err = query_aswap_list(timeout=90)
    if not ok:
        raise RuntimeError(f"pick-best: cannot list agy accounts: {err}")
    accounts_list = data.get("accounts") or []
    running_accounts = _running_agy_accounts(runs_dir, exclude_run_id=exclude_run_id)
    excluded_keys = {str(x).strip().lower() for x in (exclude or set()) if x}
    blocked_for_model = get_unavailable_accounts_for_model(model, runs_dir=runs_dir) | excluded_keys
    skipped_for_model = False

    def try_tier(want_premium: bool, *, fallback: bool = False) -> str | None:
        nonlocal skipped_for_model
        scored = []
        for a in accounts_list:
            keys = account_keys(a)
            if bool(keys & premium_keys) != want_premium:
                continue
            if a.get("disabled") or a.get("quarantined") or a.get("limitedUntil") or not a.get("usage"):
                continue
            if keys & blocked_for_model:
                skipped_for_model = True
                continue
            gemini_used = {
                k: float(w.get("usedPct") or 0.0)
                for k, w in a["usage"].items()
                if k.startswith("gemini-") and isinstance(w, dict)
            }
            if not gemini_used:
                continue
            real_5h = gemini_used.get("gemini-5h", 0.0)
            real_peak = max(gemini_used.values())
            if real_peak >= GEMINI_USED_SKIP_PCT:
                continue
            if not want_premium and real_5h >= CHEAP_GEMINI_5H_SKIP_PCT:
                continue
            in_use = sum(1 for acct in running_accounts if acct in keys)
            rank_score = max(real_5h + in_use * RUNNING_AGY_5H_PENALTY_PCT, real_peak)
            label = a.get("email") or a.get("alias") or str(a["number"])
            scored.append((rank_score, real_peak, not a.get("active"), a["number"], label))  # tie keeps the current login
        for _rank_score, used_pct, needs_switch, number, label in sorted(scored):
            if not needs_switch:
                if fallback:
                    sys.stderr.write(
                        f"pick-best: no usable cheap account for {model}; "
                        f"using premium account {label} ({used_pct:.0f}% used)\n"
                    )
                sys.stderr.write(f"pick-best: using {label}\n")
                return label
            ok_sw, who = perform_aswap_switch(number)
            if ok_sw:
                chosen = who if who and who != "unknown" else label
                if fallback:
                    sys.stderr.write(
                        f"pick-best: no usable cheap account for {model}; "
                        f"switched to premium account {chosen} ({used_pct:.0f}% used)\n"
                    )
                else:
                    sys.stderr.write(f"pick-best: switched to {chosen} ({used_pct:.0f}% used)\n")
                sys.stderr.write(f"pick-best: using {chosen}\n")
                return chosen
        return None

    chosen = try_tier(premium)
    if chosen is not None:
        return chosen
    if not premium:
        chosen = try_tier(True, fallback=True)
        if chosen is not None:
            return chosen
    tier_desc = "premium" if premium else "cheap or premium"
    if skipped_for_model:
        raise ModelAccountUnavailable(
            f"pick-best: no usable {tier_desc} agy account supports model {model}; "
            "check `aswap list --all`"
        )
    raise RuntimeError(f"pick-best: no usable {tier_desc} agy account for model {model}; "
                       "check `aswap list --all`")


def _get_account_quota(acct: dict) -> float:
    for key in ("quota", "quota_remaining", "remaining", "quota_score", "score", "quota_percent", "percent"):
        val = acct.get(key)
        if val is not None:
            try:
                return float(val)
            except (ValueError, TypeError):
                pass
    usage = acct.get("usage")  # real `aswap list --json`: {"<window>": {"usedPct": n}}
    if isinstance(usage, dict) and usage:
        used = [w.get("usedPct") or 0.0 for w in usage.values() if isinstance(w, dict)]
        return 100.0 - max(used, default=0.0)
    return 0.0


def check_account_preflight(read_only: bool = False, runs_dir: Path | None = None, current_task_id: str | None = None) -> tuple[bool, str]:
    """Compatibility entry for generic CLI/round account preflight."""
    from .account_pin import legacy_preflight
    return legacy_preflight(read_only, runs_dir, current_task_id)


def normalize_turn_success(
    exit_code: int,
    stderr_content: str | None,
    result_payload: dict,
    turn_dir: Path | None = None,
) -> str:
    """Ignore result event's error when exit code is 0 and stderr has no error."""
    if exit_code == 0 and result_payload.get("status") == "ERROR":  # only undo a stale error; keep NEEDS_APPROVAL etc.
        stderr_lower = (stderr_content or "").lower()
        has_err = any(kw in stderr_lower for kw in ("agy_error", "resource_exhausted", "quota", "exhausted", "error:"))
        if not has_err:
            result_payload["status"] = "SUCCESS"
            result_payload["error"] = None
            if turn_dir:
                try:
                    _write_json_atomic(turn_dir / "result.json", result_payload)
                except Exception:
                    pass
    return result_payload.get("status", "SUCCESS" if exit_code == 0 else "ERROR")


def is_model_unavailable(
    status: str,
    exit_code: int,
    error_msg: str | None = None,
    stderr_text: str | None = None,
    result_payload: dict | None = None,
) -> bool:
    """Detect an agy startup failure caused by an account lacking the requested model."""
    return is_model_unavailable_error(
        exit_code=exit_code,
        error_msg=error_msg,
        stderr_text=stderr_text,
        result_payload=result_payload,
    )


def is_quota_exhausted(
    status: str,
    exit_code: int,
    error_msg: str | None = None,
    stderr_text: str | None = None,
    result_payload: dict | None = None,
) -> bool:
    """Detect a confirmed quota exhaustion failure.

    Requires a non-zero exit and explicit quota exhaustion in this turn's
    stderr or explicit structured error fields. A failed quota probe is not exhaustion; successful
    exits never trigger fallback, even with stale result event errors.
    """
    if exit_code == 0:
        return False

    diagnostics = {key: (result_payload or {}).get(key) for key in ("error", "error_details", "errors")}
    sources = (stderr_text or "", diagnostic_error_text(error_msg), diagnostic_error_text(diagnostics))
    signals = " ".join(sources).lower()
    if not signals.strip():
        return False

    exhaustion_keywords = ("resource_exhausted", "quota exceeded", "exceeded quota", "quota reached",
                           "quota exhausted", "hit its quota", "hit the quota")
    return any(text.strip().lower() == "quota" for text in sources) or any(kw in signals for kw in exhaustion_keywords)
