"""Concurrency tracking and limits enforcement for agy-task."""

import hashlib
import json
import os
from pathlib import Path
import sys
import uuid
from contextlib import contextmanager

from .agent_config import get_agent_limits, is_aswap_enabled, spawn_fallback_hint
from .backends.commit import auto_commit_skip_reason
from .run_folders import check_and_mark_interrupted, get_default_runs_dir, is_reserved_runs_entry
from .wait import check_run_done
import platform_ops

RELAY_LOCK_TIMEOUT_SECONDS = 10.0


def _active_relay_cooldowns() -> dict[str, float]:
    """Relay API profiles are never disabled or skipped via persistent cooldown."""
    return {}


def _pick_round_robin_profile(
    candidates: list[str],
    order: list[str],
    cursor_dir: Path,
    weights: dict[str, int] | None = None,
) -> str:
    """Pick the next least-busy profile using smooth weighted round-robin (or unweighted when all 1)."""
    cursor_path = cursor_dir / "relay_cursor.json"
    data: dict = {}
    try:
        loaded = json.loads(cursor_path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            data = loaded
    except (OSError, ValueError):
        data = {}

    wmap = weights or {}
    cw_raw = data.get("current_weights")
    cw = {
        k: int(v) for k, v in cw_raw.items()
        if isinstance(k, str) and not isinstance(v, bool) and isinstance(v, int)
    } if isinstance(cw_raw, dict) else {}

    if any(wmap.get(name, 1) > 1 for name in candidates):
        total = sum(max(1, int(wmap.get(name, 1))) for name in candidates)
        for name in candidates:
            cw[name] = cw.get(name, 0) + max(1, int(wmap.get(name, 1)))
        chosen = max(candidates, key=lambda name: cw[name])
        cw[chosen] -= total
        payload: dict = {"last_profile": chosen, "current_weights": cw}
    else:
        last = data.get("last_profile") if isinstance(data.get("last_profile"), str) else None
        cand_set = set(candidates)
        if last in order:
            start = (order.index(last) + 1) % len(order)
            rotated = order[start:] + order[:start]
            chosen = next((name for name in rotated if name in cand_set), candidates[0])
        else:
            chosen = candidates[0]
        payload = {"last_profile": chosen}
        if cw:
            payload["current_weights"] = cw

    tmp = cursor_dir / f".relay_cursor.{uuid.uuid4().hex}.tmp"
    try:
        cursor_dir.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(payload), encoding="utf-8")
        os.replace(tmp, cursor_path)
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
    return chosen


class RelayLockBusy(RuntimeError):
    """Relay allocation lock is temporarily held by another task."""
    relay_lock_busy = True


class RelayReservation:
    """Reserve a configured relay slot across compass processes."""
    def __init__(self, runs_dir: Path, task_id: str | None):
        self.runs_dir, self.task_id = Path(runs_dir), task_id
        self.marker: Path | None = None
        self.profile: str | None = None

    def pick(self, exclude=()) -> str | None:
        excluded = {str(item) for item in exclude or () if isinstance(item, str) and item}
        if self.marker is not None:
            if self.profile not in excluded:
                return self.profile
            self.release()
        from .accounts import AccountLock
        from .agent_config import get_agent_limits
        from .run_folders import is_pid_alive
        lock = AccountLock(self.runs_dir / '_relay', self.task_id or 'relay')
        if not lock.acquire(timeout=RELAY_LOCK_TIMEOUT_SECONDS):
            raise RelayLockBusy('relay reservation lock is busy')
        try:
            limits = get_agent_limits('codex')
            names = limits.get('profiles') or []
            cap = limits.get('max_per_profile') or 2
            counts = dict.fromkeys(names, 0)
            runs = get_running_runs(self.runs_dir, exclude_run_id=self.task_id)
            running_profiles = set()
            for run in runs:
                name = run['data'].get('profile')
                if run['agent'] == 'codex' and name in counts:
                    counts[name] += 1
                    running_profiles.add((run['run_id'], name))
            folder = self.runs_dir / '_relay' / 'slots'
            folder.mkdir(parents=True, exist_ok=True)
            for path in folder.glob('*.json'):
                try:
                    data = json.loads(path.read_text(encoding='utf-8'))
                except FileNotFoundError:
                    continue
                if not is_pid_alive(data['pid']):
                    path.unlink(missing_ok=True)
                elif (data['run_id'], data['profile']) not in running_profiles and data['profile'] in counts:
                    counts[data['profile']] += 1
            available = [name for name in names if counts[name] < cap and name not in excluded]
            if not available:
                return None
            cooldowns = _active_relay_cooldowns()
            healthy = [name for name in available if name not in cooldowns]
            pool = healthy if healthy else available
            min_count = min(counts[name] for name in pool)
            candidates = [name for name in pool if counts[name] == min_count]
            self.profile = _pick_round_robin_profile(
                candidates, list(names), self.runs_dir / '_relay', weights=limits.get('profile_weights')
            )
            self.marker = folder / (uuid.uuid4().hex + '.json')
            self.marker.write_text(json.dumps({'pid': os.getpid(),
                'run_id': self.task_id, 'profile': self.profile}), encoding='utf-8')
            return self.profile
        finally:
            lock.release()

    def release(self) -> None:
        if self.marker is not None:
            self.marker.unlink(missing_ok=True)
            self.marker = None
            self.profile = None


def get_running_runs(runs_dir: Path | None = None, exclude_run_id: str | None = None) -> list[dict]:
    """Scan runs_dir and return list of currently running runs.

    A run is running if its folder exists, has RUNNING or WAITING_QUOTA status,
    does NOT have a result in its latest turn (or top level if no turns),
    and is not marked terminal/interrupted.
    """
    r_dir = (runs_dir or get_default_runs_dir()).expanduser().resolve()
    if not r_dir.exists():
        return []

    running = []
    for child in r_dir.iterdir():
        if not child.is_dir() or is_reserved_runs_entry(child.name):
            continue
        if exclude_run_id and child.name == exclude_run_id:
            continue

        run_json = child / "run.json"
        if not run_json.is_file():
            continue
        try:
            data = json.loads(run_json.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(data, dict):
            continue

        status = data.get("latest_status")
        if status not in {"RUNNING", "WAITING_QUOTA"}:
            continue

        # Decide completed status from the latest turn rather than top-level result.json
        turns_dir = child / "turns"
        turn_dirs = sorted([d for d in turns_dir.iterdir() if d.is_dir() and d.name.isdigit()]) if turns_dir.is_dir() else []
        if turn_dirs:
            if (turn_dirs[-1] / "result.json").is_file():
                continue
        else:
            if (child / "result.json").is_file():
                continue

        if check_and_mark_interrupted(child):
            continue

        agent = data.get("agent") or data.get("backend") or "agy"
        running.append({
            "run_id": child.name,
            "agent": agent,
            "account": data.get("account"),
            "data": data,
            "dir": child,
        })

    return running


def workspace_conflict(runs_dir: Path, cwd: Path, run_id: str, *, writer: bool = False) -> str | None:
    for run_json in runs_dir.glob("*/run.json"):
        run_dir = run_json.parent
        if run_dir.name == run_id or is_reserved_runs_entry(run_dir.name):
            continue
        try:
            data = json.loads(run_json.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        if auto_commit_skip_reason(data.get("group"), data.get("task_role")):
            opencode = str(data.get("agent") or "").strip().lower() == "opencode"
            if not (writer and opencode):
                continue
        saved_cwd = data.get("cwd")
        if not isinstance(saved_cwd, str) or not saved_cwd:
            continue
        try:
            same_workspace = Path(saved_cwd).expanduser().resolve() == cwd
        except (OSError, RuntimeError, ValueError):
            continue
        if same_workspace and not check_run_done(run_dir)[0]:
            return (f"Run '{run_dir.name}' is already writing in {cwd}. "
                    "Use another working directory or wait for it to finish.")
    return None


def workspace_guard(
    runs_dir: Path, cwd: Path, run_id: str, *, writable: bool, agent: str | None,
) -> str | None:
    """Return the shared-directory conflict for writable or OpenCode read-only runs."""
    if not writable and str(agent or "").strip().lower() != "opencode":
        return None
    return workspace_conflict(runs_dir, cwd, run_id, writer=writable)


@contextmanager
def workspace_start(runs_dir: Path, cwd: Path, run_id: str):
    """Serialize the conflict check and publication of the running turn."""
    key = hashlib.sha256(os.fsencode(os.path.normcase(str(cwd.resolve())))).hexdigest()
    lock_path = runs_dir / "_locks" / f"workspace-{key}.lock"
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with lock_path.open("a+b") as lock:
            platform_ops.lock_file(lock, blocking=True)
            if conflict := workspace_conflict(runs_dir, cwd, run_id, writer=True):
                sys.stderr.write(f"Error: {conflict}\n")
                sys.exit(2)
            yield
    except OSError as exc:
        sys.stderr.write(f"Error: Cannot check workspace concurrency: {exc}\n")
        sys.exit(2)


def count_running_runs_by_agent(agent_name: str, runs_dir: Path | None = None, exclude_run_id: str | None = None) -> int:
    """Count currently running runs for a specific agent."""
    return sum(1 for r in get_running_runs(runs_dir, exclude_run_id=exclude_run_id) if r["agent"] == agent_name)


# Account selection under AccountLock counts both live runs and aswap instances
# in account_pin.select_account; it is the per-account capacity guard.
def check_spawn_concurrency(
    agent_name: str,
    runs_dir: Path | None = None,
    no_account_check: bool = False,
    config_path: Path | None = None,
    current_task_id: str | None = None,
    group: str | None = None,
    model: str | None = None,
    task_role: str | None = None,
) -> tuple[bool, str]:
    """Check both total agent limit and per-account limits before spawning.

    Returns (True, profile) for configured codex profiles, (True, "") otherwise,
    or (False, error_message) if a limit is reached.
    """
    limits = get_agent_limits(agent_name, config_path=config_path)
    max_p = limits.get("max_parallel", 4)
    running_count = count_running_runs_by_agent(agent_name, runs_dir, exclude_run_id=current_task_id)
    if running_count >= max_p:
        return False, (
            f"Agent '{agent_name}' has reached its maximum parallel limit ({max_p} running runs)."
            + spawn_fallback_hint(
                agent_name, group, config_path, model, task_role=task_role
            )
        )

    if agent_name == "codex":
        from . import codex_failover
        if codex_failover.enabled():
            return True, ""
        profiles = limits.get("profiles") or []
        if profiles:
            max_per_profile = limits.get("max_per_profile") or 2
            counts = dict.fromkeys(profiles, 0)
            for run in get_running_runs(runs_dir, exclude_run_id=current_task_id):
                profile = run["data"].get("profile")
                if run["agent"] == "codex" and profile in counts:
                    counts[profile] += 1
            available = [p for p in profiles if counts[p] < max_per_profile]
            if not available:
                return False, (
                    f"All codex profiles have reached the per-profile limit ({max_per_profile} running runs per profile)."
                    + spawn_fallback_hint(
                        agent_name, group, config_path, model, task_role=task_role
                    )
                )
            cooldowns = _active_relay_cooldowns()
            healthy = [p for p in available if p not in cooldowns]
            pool = healthy if healthy else available
            min_count = min(counts[p] for p in pool)
            candidates = [p for p in pool if counts[p] == min_count]
            r_dir = (runs_dir or get_default_runs_dir()).expanduser().resolve()
            profile = _pick_round_robin_profile(
                candidates, list(profiles), r_dir / "_relay", weights=limits.get("profile_weights")
            )
            return True, profile

    # select_account guards the free/pinned pool, per-account caps and Windows account affinity.
    if agent_name == "agy" and not no_account_check and is_aswap_enabled(config_path):
        from .account_pin import ModelUnavailableRefusal, select_account
        ok, account = select_account(model, runs_dir, current_task_id, config_path=config_path, group=group)
        if not ok and isinstance(account, ModelUnavailableRefusal):
            from .fallback import find_qualifying_fallback_model
            if find_qualifying_fallback_model(
                "agy", model, config_path=config_path, group=group, task_role=task_role
            ) is not None:
                return True, ""
        return (True, "") if ok else (False, account)

    return True, ""
