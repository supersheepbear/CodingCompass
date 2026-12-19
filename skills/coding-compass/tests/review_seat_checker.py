"""Execute, observe, reproduce and shrink review-seat event sequences.

The checker never imports a private production helper. It drives the public
registration/decision entry with synthetic configs and offline run files, then
compares only observable records with independently written expectations.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import os
import random
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

try:
    from . import review_seat_events as events
except ImportError:
    import review_seat_events as events

KNOWN_CODES = {
    "ACTIVITY_MISMATCH",
    "SEAT_AMBIGUOUS",
    "TARGET_UNQUALIFIED",
    "STRONG_SEAT_REQUIRED",
    "BASIS_MISMATCH",
    "BASIS_REQUIRED",
    "REPLACEMENT_DENIED",
    "SEAT_BUSY",
    "REOPEN_DENIED",
    "RUN_BINDING_CONFLICT",
    "RUN_RECORD_UNAVAILABLE",
}
LEGACY_COMMIT = "ffa4980"
LEGACY_FILES = (
    "skills/coding-compass/scripts/agy_task/model_policy.py",
    "skills/coding-compass/scripts/agy_task/review_snapshot.py",
)


class ProductionMissing(RuntimeError):
    """The 02b unified decision entry is not present in this checkout."""


def repo_root() -> Path:
    return Path(__file__).resolve().parents[3]


def stable_error(exc: BaseException) -> str | None:
    code = str(exc).split(":", 1)[0].strip()
    return code if code in KNOWN_CODES else None


class RunStore:
    """Offline run folder used as the checker's fake external dependency."""

    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def path(self, run_id: str) -> Path:
        return self.root / run_id / "run.json"

    def write_run(
        self,
        run_id: str,
        target: str,
        activity_id: str | None,
        k: int,
        m: int = 2,
        snapshot: dict | None = None,
    ) -> None:
        data = {
            "run_id": run_id,
            "agent": target.split("/", 1)[0],
            "model": target.split("/", 1)[1],
            "review_activity_id": activity_id,
            "review_sequence": {"k": k, "m": m},
            "task_role": "reviewer",
            "group": "review",
            "latest_status": "RUNNING",
            "status": "RUNNING",
            "active": True,
            "model_config_version": 2,
            "turns": [],
        }
        if snapshot is not None:
            data["review_snapshot"] = snapshot
            data["review_config_fingerprint"] = snapshot.get("config_fingerprint")
        path = self.path(run_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    def set_result(
        self,
        run_id: str,
        status: str,
        verdict: str | None = None,
        active_unknown: bool = False,
    ) -> None:
        path = self.path(run_id)
        if not path.is_file():
            return
        data = json.loads(path.read_text(encoding="utf-8"))
        terminal = status in ("ERROR", "TIMEOUT", "INTERRUPTED")
        active = (
            None if active_unknown else status in ("RUNNING", "QUEUED", "WAITING_QUOTA")
        )
        resumable = terminal or status == "SUCCESS"
        turn = {
            "status": status,
            "verdict": verdict or ("PASS" if status == "SUCCESS" else None),
        }
        data.setdefault("turns", []).append(turn)
        data["latest_status"] = status
        data["status"] = status
        data["verdict"] = turn["verdict"]
        data["active"] = active
        data["resume_allowed"] = resumable
        data["resume_reason"] = None if resumable else "run is not in a resumable state"
        data["latest_turn"] = turn
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    def rewrite_target(self, run_id: str, target: str) -> None:
        path = self.path(run_id)
        if not path.is_file():
            return
        data = json.loads(path.read_text(encoding="utf-8"))
        data["agent"] = target.split("/", 1)[0]
        data["model"] = target.split("/", 1)[1]
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    def read(self, run_id: str) -> tuple[str, dict]:
        path = self.path(run_id)
        if not path.is_file():
            return "missing", {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return "invalid", {}
        if not isinstance(data, dict):
            return "invalid", {}
        return "valid", data


class ProductionBackend:
    """Adapter over the public 02b registration/decision entry."""

    def __init__(self) -> None:
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
        from agy_task import model_policy, review_snapshot

        self.policy = model_policy
        self.module = review_snapshot
        self.open_parameters = inspect.signature(
            review_snapshot.open_review_activity
        ).parameters
        self.unified = (
            hasattr(model_policy, "decide_review_seat")
            and "read_run_facts" in self.open_parameters
        )
        if not self.unified:
            raise ProductionMissing(
                "02b unified entry missing: model_policy.decide_review_seat and the "
                "read_run_facts registration signature are required"
            )

    def open(
        self,
        *,
        runs_dir: Path,
        config: dict,
        target: str,
        ticket: str,
        sequence: dict,
        run_id: str,
        store: RunStore,
        activity_id: str | None,
        risk: str,
        basis: str | None,
        operation: str,
        write_failure: str | None = None,
        quota_fallbacks: object = None,
    ) -> Any:
        params = self.open_parameters

        def writer(*args: Any) -> None:
            if write_failure == "write_before":
                raise OSError("synthetic write failure")
            snapshot, decision = args[0], args[1] if len(args) > 1 else None
            actual_run_id = getattr(decision, "run_id", None) or run_id
            actual_target = getattr(decision, "target", None) or target
            slot_key = getattr(decision, "slot_key", None)
            actual_activity = (
                slot_key[0] if isinstance(slot_key, tuple) and slot_key else activity_id
            )
            store.write_run(
                actual_run_id,
                actual_target,
                actual_activity,
                sequence["k"],
                sequence["m"],
                snapshot,
            )
            if write_failure == "write_after":
                raise OSError("synthetic confirmation failure")

        def facts(run_id_value: str) -> Any:
            state, data = store.read(run_id_value)
            if state != "valid":
                return self.policy.ReviewRunFacts(initial_record=state)
            required = (
                "run_id",
                "agent",
                "model",
                "latest_status",
                "task_role",
                "review_activity_id",
                "review_config_fingerprint",
                "review_sequence",
                "model_config_version",
            )
            complete = all(field in data for field in required)
            sequence = data.get("review_sequence") or {}
            return self.policy.ReviewRunFacts(
                initial_record="complete" if complete else "invalid",
                target=f"{data.get('agent')}/{data.get('model')}",
                run_id=data.get("run_id"),
                activity_id=data.get("review_activity_id"),
                k=sequence.get("k"),
                m=sequence.get("m"),
                task_role=data.get("task_role"),
                latest_status=data.get("latest_status"),
                verdict=data.get("verdict"),
                active=data.get("active") if type(data.get("active")) is bool else None,
                resume_allowed=(
                    data.get("resume_allowed")
                    if type(data.get("resume_allowed")) is bool
                    else None
                ),
                resume_reason=data.get("resume_reason"),
                session=data.get("conversation_id") or run_id_value,
                fingerprint=data.get("review_config_fingerprint"),
                model_config_version=data.get("model_config_version"),
            )

        kwargs: dict[str, Any] = {
            "runs_dir": runs_dir,
            "config": config,
            "target": target,
            "ticket": ticket,
            "review_sequence": sequence,
            "run_id": run_id,
            "write_run": writer,
            "activity_id": activity_id,
            "risk": risk,
            "replaces_seat": basis,
        }
        for name in ("task_role", "quota_fallbacks", "operation", "read_run_facts"):
            if name in params:
                if name == "read_run_facts":
                    kwargs[name] = facts
                elif name == "operation":
                    kwargs[name] = operation
                elif name == "task_role":
                    kwargs[name] = "reviewer"
                else:
                    kwargs[name] = quota_fallbacks
        return self.module.open_review_activity(**kwargs)


def activity_path(runs_dir: Path, activity_id: str) -> Path:
    return Path(runs_dir) / "_review_activities" / f"{activity_id}.json"


def first_activity(runs_dir: Path) -> str | None:
    root = Path(runs_dir) / "_review_activities"
    files = sorted(root.glob("*.json")) if root.is_dir() else []
    if len(files) != 1:
        return None
    return files[0].stem


def read_slot(runs_dir: Path, activity_id: str | None, k: int) -> dict | None:
    if not activity_id:
        return None
    path = activity_path(runs_dir, activity_id)
    if not path.is_file():
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    slot = (data.get("slot_runs") or {}).get(str(k))
    if not isinstance(slot, dict):
        return None
    attempts = data.get("attempts") or []
    last = attempts[-1] if attempts else {}
    return {
        "target": slot.get("target"),
        "original_seat": slot.get("original_seat"),
        "run_id": slot.get("run_id"),
        "binding_state": slot.get("status"),
        "action": last.get("action") if isinstance(last, dict) else None,
        "is_swap": last.get("is_swap") if isinstance(last, dict) else None,
        "attempts": attempts,
    }


def read_activity(runs_dir: Path, activity_id: str | None) -> dict | None:
    if not activity_id:
        return None
    path = activity_path(runs_dir, activity_id)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    return data if isinstance(data, dict) else None


def _collect_observations(
    *,
    event: events.Event,
    expected: dict,
    observed: dict | None,
    before: dict | None,
    activity: dict | None,
    risk: str,
    k: int,
    error: str | None,
    config_changed: bool,
    snapshot_config: dict | None,
    current_config: dict,
    run_data: dict | None,
    run_is_current: bool,
) -> dict:
    dims: dict[str, list[str]] = {}
    event_ids: list[str] = []
    invariant_ids: list[str] = []

    def add_dim(name: str, value: object) -> None:
        text = str(value)
        dims.setdefault(name, []).append(text)

    kind = event.kind
    target = event.target or ""
    original = (observed or {}).get("original_seat") or expected.get("original")
    current_target = (before or {}).get("target")
    if kind == "open":
        event_ids.append("E03" if event.operation == "resume" else "E01")
        if expected.get("action") == "REOPEN":
            event_ids.append("E04")
        if expected.get("action") == "REPLACE":
            event_ids.append("E05")
        if event.basis or event.quota_from:
            event_ids.append("E06")
        if (before or {}).get("binding_state") == "pending":
            event_ids.append("E07")
        if event.fault:
            event_ids.append("E08")
        if config_changed:
            event_ids.append("E10")
        if error == "SEAT_AMBIGUOUS":
            add_dim("D01", "ambiguous")
        elif activity is not None or observed is not None:
            add_dim("D01", "unique")
        add_dim("D02", f"risk:{risk}")
        add_dim("D02", f"k:{k}")
        if activity is not None:
            snapshot = activity.get("snapshot") or {}
            lineup = snapshot.get("ordered_lineup") or []
            strong = [item for item in lineup if events.is_strong(item)]
            if len(strong) != len(set(strong)):
                add_dim("D03", "strong_duplicate")
            else:
                add_dim("D03", "ordered")
            if target in lineup and lineup.index(target) != k - 1:
                add_dim("D03", "k_index_diff")
        add_dim(
            "D04", "empty" if before is None else before.get("binding_state", "bound")
        )
        if original:
            if target == original:
                add_dim("D05", "zero_hop")
            elif current_target == original:
                add_dim("D05", "one_hop")
            elif current_target is not None:
                add_dim("D05", "multi_hop")
        if original and target != original:
            rule = events._rule(current_config, original, target)
            if rule is None:
                add_dim("D06", "NO")
            else:
                add_dim("D06", "R0" if rule.get("require_basis") is False else "R1")
            same_identity = events.traits(target).get(
                "review_identity"
            ) == events.traits(original).get("review_identity")
            add_dim("D06", "identity_same" if same_identity else "identity_diff")
        elif target:
            add_dim("D06", "self")
        if event.basis:
            add_dim("D07", "explicit")
        if event.quota_from:
            if event.quota_from == current_target:
                add_dim("D07", "quota_current")
            elif event.quota_from == original:
                add_dim("D07", "quota_original")
            else:
                add_dim("D07", "quota_other")
        if event.basis and event.quota_from:
            add_dim("D07", "explicit+quota")
        if not event.basis and not event.quota_from:
            add_dim("D07", "none")
        if run_data is not None:
            add_dim("D09", f"active:{run_data.get('active')}")
            add_dim("D09", f"resume:{run_data.get('resume_allowed')}")
        if config_changed:
            add_dim("D11", "config_changed")
        elif snapshot_config is not None and snapshot_config is not current_config:
            add_dim("D11", "snapshot_frozen")
        else:
            add_dim("D11", "same_config")
        attempts = (observed or {}).get("attempts") or []
        if len(attempts) > 1:
            add_dim("D10", "attempt_history")
        invariant_ids.extend(("I01", "I02", "I19", "I15"))
        if target != original:
            invariant_ids.extend(("I03", "I04"))
        if event.basis is not None and event.basis == original and target == original:
            invariant_ids.append("I05")
        if expected.get("action") in ("REOPEN", "REPLACE"):
            invariant_ids.append("I07")
        if expected.get("error") == "REOPEN_DENIED":
            invariant_ids.append("I08")
        if event.fault:
            invariant_ids.extend(("I10", "I12"))
            add_dim("D12", event.fault)
    elif kind == "result":
        event_ids.append("E02")
        add_dim("D08", event.status or "ERROR")
        active = (
            None
            if event.active_unknown
            else event.status in ("RUNNING", "QUEUED", "WAITING_QUOTA")
        )
        resumable = event.status in ("ERROR", "TIMEOUT", "INTERRUPTED", "SUCCESS")
        add_dim("D09", f"active:{active}")
        add_dim("D09", f"resume:{resumable}")
        if event.status == "SUCCESS":
            invariant_ids.append("I08")
        if event.verdict == "FAIL":
            add_dim("D10", "fail_history")
        if not run_is_current:
            add_dim("D10", "late_result")
            event_ids.append("E11")
        invariant_ids.extend(("I11", "I18"))
    elif kind == "config":
        event_ids.append("E10")
        add_dim("D11", "config_change")
        invariant_ids.append("I12")
    elif kind == "new_activity":
        event_ids.append("E12")
        add_dim("D11", "new_activity")
    elif kind in ("delete_run", "corrupt_run"):
        event_ids.append("E07")
        add_dim("D04", kind)
        add_dim("D12", kind)
        invariant_ids.extend(("I09", "I10"))
    return {"dims": dims, "events": event_ids, "invariants": invariant_ids}


def run_session(
    backend: ProductionBackend,
    case_id: str,
    sequence_events: Iterable[events.Event],
    *,
    seed: int | None = None,
    temp_root: Path | None = None,
    omit_activity_id: bool = False,
) -> dict:
    """Run one event chain from a clean initial state and return observations."""
    root = Path(
        temp_root or tempfile.mkdtemp(prefix=f"seat-{case_id}-", dir=_temp_root())
    )
    if root.exists():
        import shutil

        shutil.rmtree(root)
    runs_dir = root / "runs"
    runs_dir.mkdir(parents=True, exist_ok=True)
    store = RunStore(runs_dir)
    config = events.build_config()
    snapshot_configs: dict[str, dict] = {}
    base_activity = f"act-{case_id}"
    activity_id = base_activity
    ticket = f"ticket-{case_id}"
    references: dict[tuple[str, int], events.ReferenceSeat] = {}
    run_refs: dict[str, tuple[str, int]] = {}
    config_changed = False
    record: dict[str, Any] = {
        "case_id": case_id,
        "seed": seed,
        "steps": [],
        "violations": [],
    }
    for index, event in enumerate(sequence_events):
        k = event.k
        m = event.m
        risk = event.risk
        if event.kind == "new_activity":
            activity_id = event.activity or f"{base_activity}-{index}"
            config_changed = True
        current_activity = (
            activity_id if not omit_activity_id else first_activity(runs_dir)
        )
        activity_data = read_activity(runs_dir, current_activity)
        before = read_slot(runs_dir, current_activity, k)
        reference = references.get((current_activity or activity_id, k))
        effective_config = snapshot_configs.get(activity_id, config)
        expected = events.expected_outcome(effective_config, reference, event, risk)
        observed = before
        error = None
        registered = False
        run_data = None
        run_is_current = False
        run_key = run_refs.get(event.run_id or "")
        if run_key is not None:
            run_data = store.read(event.run_id or "")[1] or None
            seat = references.get(run_key)
            run_is_current = bool(seat and seat.current_run_id == event.run_id)
        if event.kind == "result":
            if event.run_id:
                store.set_result(
                    event.run_id,
                    event.status or "ERROR",
                    event.verdict,
                    active_unknown=event.active_unknown,
                )
                run_key = run_refs.get(event.run_id)
                if run_key is not None:
                    seat = references.get(run_key)
                    if seat is not None and seat.current_run_id == event.run_id:
                        status = event.status or "ERROR"
                        seat.status = status
                        seat.active = (
                            None
                            if event.active_unknown
                            else status in ("RUNNING", "QUEUED", "WAITING_QUOTA")
                        )
                        seat.resume_allowed = status in (
                            "ERROR",
                            "TIMEOUT",
                            "INTERRUPTED",
                            "SUCCESS",
                        )
                run_data = store.read(event.run_id)[1] or None
            observations = _collect_observations(
                event=event,
                expected=expected,
                observed=observed,
                before=before,
                activity=activity_data,
                risk=risk,
                k=k,
                error=error,
                config_changed=config_changed,
                snapshot_config=(snapshot_configs.get(activity_id)),
                current_config=config,
                run_data=run_data,
                run_is_current=run_is_current,
            )
            record["steps"].append(
                {
                    "event": event.as_dict(),
                    "expected": expected,
                    "observed": observed,
                    "error": error,
                    **observations,
                }
            )
            continue
        if event.kind == "config":
            config = event.config or config
            config_changed = True
            observations = _collect_observations(
                event=event,
                expected=expected,
                observed=observed,
                before=before,
                activity=activity_data,
                risk=risk,
                k=k,
                error=error,
                config_changed=config_changed,
                snapshot_config=(snapshot_configs.get(activity_id)),
                current_config=config,
                run_data=run_data,
                run_is_current=run_is_current,
            )
            record["steps"].append(
                {
                    "event": event.as_dict(),
                    "expected": expected,
                    "observed": observed,
                    "error": error,
                    **observations,
                }
            )
            continue
        if event.kind == "new_activity":
            observations = _collect_observations(
                event=event,
                expected=expected,
                observed=observed,
                before=before,
                activity=activity_data,
                risk=risk,
                k=k,
                error=error,
                config_changed=config_changed,
                snapshot_config=None,
                current_config=config,
                run_data=run_data,
                run_is_current=run_is_current,
            )
            record["steps"].append(
                {
                    "event": event.as_dict(),
                    "expected": expected,
                    "observed": observed,
                    "error": error,
                    **observations,
                }
            )
            continue
        if event.kind == "delete_run":
            path = store.path(event.run_id or "")
            if path.is_file():
                path.unlink()
            observations = _collect_observations(
                event=event,
                expected=expected,
                observed=observed,
                before=before,
                activity=activity_data,
                risk=risk,
                k=k,
                error=error,
                config_changed=config_changed,
                snapshot_config=(snapshot_configs.get(activity_id)),
                current_config=config,
                run_data=run_data,
                run_is_current=run_is_current,
            )
            record["steps"].append(
                {
                    "event": event.as_dict(),
                    "expected": expected,
                    "observed": observed,
                    "error": error,
                    **observations,
                }
            )
            continue
        if event.kind == "corrupt_run":
            store.rewrite_target(event.run_id or "", event.target or "")
            if reference is not None:
                reference.record_conflict = True
            observations = _collect_observations(
                event=event,
                expected=expected,
                observed=observed,
                before=before,
                activity=activity_data,
                risk=risk,
                k=k,
                error=error,
                config_changed=config_changed,
                snapshot_config=(snapshot_configs.get(activity_id)),
                current_config=config,
                run_data=run_data,
                run_is_current=run_is_current,
            )
            record["steps"].append(
                {
                    "event": event.as_dict(),
                    "expected": expected,
                    "observed": observed,
                    "error": error,
                    **observations,
                }
            )
            continue
        if event.kind == "open":
            snapshot_configs.setdefault(activity_id, config)
        quota_fallbacks = None
        if event.quota_from:
            agent, model = event.quota_from.split("/", 1)
            quota_fallbacks = [{"from_agent": agent, "from_model": model}]
        try:
            registration = backend.open(
                runs_dir=runs_dir,
                config=config,
                target=event.target or "",
                ticket=ticket,
                sequence={"k": k, "m": m},
                run_id=event.run_id or "",
                store=store,
                activity_id=None if omit_activity_id else activity_id,
                risk=risk,
                basis=event.basis,
                operation=event.operation,
                write_failure=event.fault,
                quota_fallbacks=quota_fallbacks,
            )
            current_activity = (
                activity_id if not omit_activity_id else first_activity(runs_dir)
            )
            observed = read_slot(runs_dir, current_activity, k)
            activity_data = read_activity(runs_dir, current_activity)
            registered = True
            decision = getattr(registration, "decision", None)
            if observed is not None and decision is not None:
                observed["action"] = decision.action
                observed["is_swap"] = decision.is_swap
            if expected.get("allowed") and observed is not None:
                key = (current_activity or activity_id, k)
                action = decision.action if decision is not None else expected["action"]
                seat = references.get(key)
                if seat is None:
                    seat = events.ReferenceSeat(
                        original_seat=observed.get("original_seat")
                        or expected["original"],
                        current_target=event.target or "",
                        current_run_id=event.run_id or "",
                    )
                    seat.saved_basis = expected.get("effective_basis")
                    seat.status = "RUNNING"
                    seat.active = True
                    references[key] = seat
                elif action == "REUSE":
                    pass
                elif action == "FINISH_BINDING":
                    seat.binding_state = "bound"
                elif action == "RESUME":
                    pass
                else:
                    seat.apply(
                        event.target or "",
                        event.run_id or "",
                        action,
                        expected.get("effective_basis"),
                    )
                run_refs[event.run_id or ""] = key
        except ValueError as exc:
            error = stable_error(exc)
            current_activity = (
                activity_id if not omit_activity_id else first_activity(runs_dir)
            )
            observed = read_slot(runs_dir, current_activity, k)
            activity_data = read_activity(runs_dir, current_activity)
        except (OSError, RuntimeError, TypeError, KeyError) as exc:
            if event.fault:
                error = "WRITE_FAILED"
                current_activity = (
                    activity_id if not omit_activity_id else first_activity(runs_dir)
                )
                observed = read_slot(runs_dir, current_activity, k)
                activity_data = read_activity(runs_dir, current_activity)
                if event.fault == "write_before":
                    expected = {
                        "allowed": False,
                        "error": None,
                        "valid_errors": frozenset({"WRITE_FAILED"}),
                    }
                if event.fault == "write_after" and expected.get("allowed"):
                    key = (current_activity or activity_id, k)
                    seat = references.get(key)
                    if seat is None:
                        seat = events.ReferenceSeat(
                            original_seat=(observed or {}).get("original_seat")
                            or expected["original"],
                            current_target=event.target or "",
                            current_run_id=event.run_id or "",
                            binding_state="pending",
                            saved_basis=expected.get("effective_basis"),
                        )
                        references[key] = seat
                    else:
                        seat.apply(
                            event.target or "",
                            event.run_id or "",
                            expected["action"],
                            expected.get("effective_basis"),
                        )
                        seat.binding_state = "pending"
                    run_refs[event.run_id or ""] = key
            else:
                record["violations"].append(
                    (
                        f"{case_id}@{index}",
                        "I19",
                        f"unexpected {type(exc).__name__}: {exc}",
                    )
                )
                break
        if observed is not None and before is not None:
            observed["changed"] = observed.get("target") != before.get("target")
        if before is not None and observed is not None:
            old_attempts = before.get("attempts") or []
            new_attempts = observed.get("attempts") or []
            if new_attempts[: len(old_attempts)] != old_attempts:
                record["violations"].append(
                    (
                        f"{case_id}@{index}",
                        "I11",
                        "older attempts or history were dropped",
                    )
                )
        if (
            expected.get("allowed")
            and event.basis is not None
            and event.basis == expected.get("original")
            and event.target == expected.get("original")
            and observed is not None
        ):
            attempts = observed.get("attempts") or []
            if attempts and attempts[-1].get("replaces_seat"):
                record["violations"].append(
                    (
                        f"{case_id}@{index}",
                        "I05",
                        "self basis wrote a self-replacement record",
                    )
                )
        run_data = None
        run_key = run_refs.get(event.run_id or "")
        if run_key is not None:
            run_data = store.read(event.run_id or "")[1] or None
        observations = _collect_observations(
            event=event,
            expected=expected,
            observed=observed,
            before=before,
            activity=activity_data,
            risk=risk,
            k=k,
            error=error,
            config_changed=config_changed,
            snapshot_config=(snapshot_configs.get(activity_id)),
            current_config=config,
            run_data=run_data,
            run_is_current=bool(reference and reference.current_run_id == event.run_id),
        )
        violations = events.invariant_violations(
            event, expected, observed, error, before, registered
        )
        for invariant, message in violations:
            record["violations"].append((f"{case_id}@{index}", invariant, message))
        record["steps"].append(
            {
                "event": event.as_dict(),
                "expected": expected,
                "observed": observed,
                "error": error,
                **observations,
            }
        )
    record["events"] = [event.as_dict() for event in sequence_events]
    record["root"] = str(root)
    return record


def _temp_root() -> str:
    return os.environ.get("AGY_SEAT_CHECK_TEMP") or os.environ.get("TMPDIR") or "/tmp"


def shrink(
    sequence_events: list[events.Event], predicate: Callable[[list[events.Event]], bool]
) -> list[events.Event]:
    """Delete events until no single event can be removed and the predicate still holds."""
    current = list(sequence_events)
    changed = True
    while changed:
        changed = False
        for index in range(len(current)):
            candidate = current[:index] + current[index + 1 :]
            if predicate(candidate):
                current = candidate
                changed = True
                break
    return current


def shrink_record(
    backend: ProductionBackend,
    case_id: str,
    sequence_events: list[events.Event],
    seed: int,
    signature: tuple[str, str],
) -> list[events.Event]:
    def predicate(candidate: list[events.Event]) -> bool:
        record = run_session(backend, case_id, candidate, seed=seed)
        return any(
            (invariant, message) == signature
            for _step, invariant, message in record["violations"]
        )

    return shrink(sequence_events, predicate)


def export_legacy(temp_root: Path) -> dict:
    """Export the ffa4980 policy modules into an isolated importable package."""
    root = Path(temp_root) / "legacy-ffa4980"
    if root.exists():
        import shutil

        shutil.rmtree(root)
    package = root / "seat_old"
    package.mkdir(parents=True, exist_ok=True)
    (package / "__init__.py").write_text("", encoding="utf-8")
    digests = {}
    for source in LEGACY_FILES:
        text = subprocess.run(
            ["git", "-C", str(repo_root()), "show", f"{LEGACY_COMMIT}:{source}"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        name = Path(source).name
        (package / name).write_text(text, encoding="utf-8")
        digests[name] = hashlib.sha256(text.encode("utf-8")).hexdigest()
    return {"root": str(root), "package": str(package), "digests": digests}


_SENSITIVITY_SCRIPT = r"""
import json, sys
from pathlib import Path
import seat_old.review_snapshot as snap

config = json.loads(Path(sys.argv[1]).read_text())
out = []

def run(case, ops):
    runs = Path(sys.argv[2]) / case
    runs.mkdir(parents=True)
    activity = "act-" + case
    def register(target, basis, run_id):
        def writer(snapshot):
            path = runs / run_id / "run.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({"latest_status": "RUNNING",
                "agent": target.split("/")[0], "model": target.split("/")[1]}))
        snap.open_review_activity(runs, config=config, target=target, ticket="T",
            review_sequence={"k": 1, "m": 2}, run_id=run_id, write_run=writer,
            activity_id=activity, risk="high", replaces_seat=basis)
    def result(run_id, status):
        path = runs / run_id / "run.json"
        if not path.is_file():
            return
        data = json.loads(path.read_text())
        data["latest_status"] = status
        path.write_text(json.dumps(data))
    accepted = []
    rejected = []
    for op in ops:
        if op[0] == "result":
            result(op[1], op[2])
            continue
        _, target, basis, run_id = op
        try:
            register(target, basis, run_id)
            accepted.append(run_id)
        except Exception as exc:
            rejected.append({"run_id": run_id, "error": str(exc)})
    return {"case": case, "accepted": accepted, "rejected": rejected, "runs": str(runs)}

S, F, N, O, D = "codex/model-s", "codex/model-f", "codex/model-n", "codex/model-o", "opencode/model-d"
out.append(run("K01", [("open", S, None, "s"), ("result", "s", "ERROR"), ("open", D, S, "d")]))
out.append(run("K02", [("open", S, None, "s"), ("result", "s", "ERROR"),
    ("open", F, S, "f"), ("result", "f", "ERROR"), ("open", N, S, "n"),
    ("result", "n", "ERROR"), ("open", O, S, "o")]))
out.append(run("K03", [("open", S, None, "s"), ("result", "s", "ERROR"), ("open", F, None, "f")]))
Path(sys.argv[3]).write_text(json.dumps(out, ensure_ascii=False, indent=2))
"""


def sensitivity_ffa4980(temp_root: Path) -> dict:
    """Run the three known-defect cases against the real ffa4980 production files."""
    exported = export_legacy(temp_root)
    root = Path(exported["root"])
    config_path = root / "config.json"
    config_path.write_text(json.dumps(events.build_config()), encoding="utf-8")
    script = root / "sensitivity.py"
    script.write_text(_SENSITIVITY_SCRIPT, encoding="utf-8")
    output = root / "findings.json"
    env = dict(os.environ)
    env["PYTHONPATH"] = exported["package"]
    completed = subprocess.run(
        [
            sys.executable,
            str(script),
            str(config_path),
            str(root / "runs"),
            str(output),
        ],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if completed.returncode != 0:
        raise RuntimeError(
            f"legacy sensitivity subprocess failed: {completed.stderr.strip()}"
        )
    rows = json.loads(output.read_text(encoding="utf-8"))
    findings = {
        "K01": "strong seat accepted an executor with basis=S",
        "K02": "second hop with basis=S was rejected",
        "K03": "direct require_basis=false replacement was rejected",
    }
    caught = []
    data = {row["case"]: row for row in rows}
    if "d" in data["K01"]["accepted"]:
        caught.append("K01")
    if any(item["run_id"] in ("n", "o") for item in data["K02"]["rejected"]):
        caught.append("K02")
    if any(item["run_id"] == "f" for item in data["K03"]["rejected"]):
        caught.append("K03")
    return {
        "loaded": {
            "package": exported["package"],
            "digests": exported["digests"],
            "commit": LEGACY_COMMIT,
        },
        "expected": findings,
        "caught": caught,
        "rows": data,
    }


def coverage_self_check() -> dict:
    """Prove coverage only counts read-back observations and construct failures surface."""
    coverage = events.Coverage()
    coverage.bump("K02", "configured")
    coverage.must_combination("K02", observed=False, construct_failed=True)
    failed = dict(coverage.rows["K02"])
    failed_missing = coverage.missing()
    coverage.bump("K02", "configured")
    coverage.must_combination("K02", observed=True)
    normal = dict(coverage.rows["K02"])
    if failed["observed"] != 0 or failed["construct_failed"] != 1:
        raise AssertionError(f"construct failure was not counted: {failed}")
    if "K02" not in failed_missing:
        raise AssertionError(
            f"construct failure was not reported as missing: {failed_missing}"
        )
    if normal["observed"] != 1 or "K02" in coverage.missing():
        raise AssertionError(f"normal observation was not counted: {normal}")
    return {
        "failed": failed,
        "failed_missing": failed_missing,
        "normal": normal,
        "missing": coverage.missing(),
    }


_CONCURRENCY_SCRIPT = r"""
import json, sys, time
from pathlib import Path
from agy_task.review_snapshot import open_review_activity

runs_dir, config_path, activity_id, target, run_id, output, start = sys.argv[1:]
config = json.loads(Path(config_path).read_text())
runs = Path(runs_dir)

def writer(snapshot, decision):
    sequence = {"k": 1, "m": 2}
    data = {
        "run_id": decision.run_id,
        "agent": decision.target.split("/", 1)[0],
        "model": decision.target.split("/", 1)[1],
        "latest_status": "RUNNING",
        "task_role": "reviewer",
        "review_activity_id": decision.slot_key[0],
        "review_config_fingerprint": snapshot.get("config_fingerprint"),
        "review_sequence": sequence,
        "model_config_version": 2,
        "active": True,
    }
    path = runs / decision.run_id / "run.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))

while not Path(start).exists():
    time.sleep(0.002)
try:
    registration = open_review_activity(
        runs, config=config, target=target, ticket="TK13",
        review_sequence={"k": 1, "m": 2}, run_id=run_id, write_run=writer,
        activity_id=activity_id, risk="high",
    )
    result = {"ok": True, "target": registration.decision.target,
              "run_id": registration.decision.run_id}
except Exception as exc:
    result = {"ok": False, "error": str(exc)}
Path(output).write_text(json.dumps(result))
"""


def check_concurrency(temp_root: Path) -> dict:
    """K13: two real child processes race the same activity/k under the file lock."""
    root = Path(temp_root) / "K13"
    if root.exists():
        import shutil

        shutil.rmtree(root)
    root.mkdir(parents=True, exist_ok=True)
    runs_dir = root / "runs"
    config_path = root / "config.json"
    config_path.write_text(json.dumps(events.build_config()), encoding="utf-8")
    script = root / "race.py"
    script.write_text(_CONCURRENCY_SCRIPT, encoding="utf-8")
    start = root / "start"
    processes = []
    outputs = []
    try:
        for index, target in enumerate((events.STRONG, events.REPLACE_STRONG)):
            output = root / f"out-{index}.json"
            outputs.append(output)
            env = dict(os.environ)
            env["PYTHONPATH"] = str(repo_root() / "skills/coding-compass/scripts")
            processes.append(
                subprocess.Popen(
                    [
                        sys.executable,
                        str(script),
                        str(runs_dir),
                        str(config_path),
                        "act-K13",
                        target,
                        f"run-{index}",
                        str(output),
                        str(start),
                    ],
                    cwd=root,
                    env=env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
            )
        start.write_text("go", encoding="utf-8")
        for process in processes:
            process.wait(timeout=20)
    except (OSError, subprocess.SubprocessError) as exc:
        for process in processes:
            process.kill()
        return {"available": False, "reason": f"{type(exc).__name__}: {exc}"}
    rows = [json.loads(path.read_text(encoding="utf-8")) for path in outputs]
    activity = json.loads(
        (runs_dir / "_review_activities" / "act-K13.json").read_text(encoding="utf-8")
    )
    slot = (activity.get("slot_runs") or {}).get("1")
    successes = [row for row in rows if row.get("ok")]
    winner = successes[0] if len(successes) == 1 else None
    clean = (
        isinstance(slot, dict)
        and winner is not None
        and slot.get("target") == winner.get("target")
        and slot.get("run_id") == winner.get("run_id")
        and (activity.get("attempts") or [])
    )
    return {
        "available": True,
        "clean": clean,
        "successes": len(successes),
        "slot": slot,
        "rows": rows,
    }


def direct_entry_probe(backend: ProductionBackend) -> dict:
    """Call the pure decision and evidence-match entries directly with a public snapshot."""
    snapshot = backend.module.build_review_snapshot(
        events.build_config(), "high", "probe-activity"
    )
    request = backend.policy.ReviewSeatRequest(
        operation="register",
        target=events.STRONG,
        run_id="probe-run",
        activity_id="probe-activity",
        k=1,
        m=2,
        task_role="reviewer",
        risk="high",
        fingerprint=snapshot["config_fingerprint"],
    )
    decision = backend.policy.decide_review_seat(
        snapshot, slot_key=("probe-activity", 1), slot=None, request=request
    )
    seat = backend.policy.match_review_seat(
        snapshot,
        {"agent": "codex", "model": "model-s", "run_id": "probe-run"},
    )
    return {"action": decision.action, "matched": seat}


def _write_pass_result(run_id: str, store: RunStore, head_sha: str) -> None:
    result = {
        "verdict": "PASS",
        "head_sha": head_sha,
        "ended_at": "2026-12-05T00:00:00+00:00",
        "started_at": "2026-12-05T00:00:00+00:00",
    }
    path = store.path(run_id).parent / "result.json"
    path.write_text(json.dumps(result), encoding="utf-8")


def check_integrated_reviews(backend: ProductionBackend, temp_root: Path) -> dict:
    """K21: real registration -> real check_reviews plus batch handoff states."""
    root = Path(temp_root) / "integrated"
    if root.exists():
        import shutil

        shutil.rmtree(root)
    runs_dir = root / "runs"
    runs_dir.mkdir(parents=True, exist_ok=True)
    store = RunStore(runs_dir)
    config = events.build_config()
    activity_id = "act-K21-int"
    head_sha = "f" * 40
    for k, target, run_id, session in (
        (1, events.STRONG, "k21-s", "k21-session-s"),
        (2, events.EXECUTOR, "k21-d", "k21-session-d"),
    ):
        backend.open(
            runs_dir=runs_dir,
            config=config,
            target=target,
            ticket="K21",
            sequence={"k": k, "m": 2},
            run_id=run_id,
            store=store,
            activity_id=activity_id,
            risk="high",
            basis=None,
            operation="register",
        )
        data = store.read(run_id)[1]
        data["latest_status"] = "SUCCESS"
        data["active"] = False
        data["conversation_id"] = session
        (runs_dir / run_id / "run.json").write_text(
            json.dumps(data, ensure_ascii=False), encoding="utf-8"
        )
        _write_pass_result(run_id, store, head_sha)
    from agy_task import ship_review_checks

    ok, message = ship_review_checks.check_reviews(
        runs_dir, ["k21-s", "k21-d"], risk="high", commit_sha=head_sha
    )
    from agy_task.batch_lib.local_review import LocalReviewMixin

    view = LocalReviewMixin()
    view.runs_dir = runs_dir
    handoff_cases = {}
    for label, payload in (
        (
            "bound",
            {
                "activity_id": activity_id,
                "k": 1,
                "state": "bound",
                "new_run_id": "k21-s",
            },
        ),
        (
            "pending",
            {
                "activity_id": activity_id,
                "k": 3,
                "state": "pending",
                "new_run_id": "missing-run",
            },
        ),
        ("failed", {"activity_id": activity_id, "k": 3, "state": "failed"}),
    ):
        logical = f"batch-K21-{label}"
        path = runs_dir / logical / "run.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {"run_id": logical, "group": "review", "review_handoff": payload}
            ),
            encoding="utf-8",
        )
        handoff_cases[label] = LocalReviewMixin.review_binding(view, logical)["state"]
    return {
        "check_reviews": bool(ok),
        "message": message,
        "handoff": handoff_cases,
        "clean": bool(ok)
        and handoff_cases
        == {"bound": "bound", "pending": "pending", "failed": "failed"},
    }


def check_legacy_differential(backend: ProductionBackend, count: int = 100) -> dict:
    """I20: pure legacy records on the four real lineups must match d1ef239."""
    try:
        from . import legacy_seat_baseline_ref as legacy_ref
    except ImportError:
        import legacy_seat_baseline_ref as legacy_ref
    rng = random.Random(20261205)
    config = events.legacy_diff_config()
    risk_roles = legacy_ref.RISK_TO_REVIEW_ROLE
    risks = tuple(events.DIFF_LINEUPS)
    cases: list[dict] = [
        {
            "label": "6.2-alias",
            "risk": "high",
            "lineup": config["roles"][risk_roles["high"]],
            "target": events.DIFF_N,
            "explicit": events.DIFF_F,
            "quota": None,
            "unavailable": set(),
        }
    ]
    for index in range(count):
        risk = rng.choice(risks)
        lineup = config["roles"][risk_roles[risk]]
        target = rng.choice(events.DIFF_TARGETS)
        explicit = rng.choice((None, None, *events.DIFF_SOURCES))
        if explicit == target:
            explicit = None
        quota = rng.choice((None, None, *events.DIFF_SOURCES))
        unavailable = set(rng.sample(lineup, rng.randint(0, len(lineup))))
        cases.append(
            {
                "label": f"random-{index}-{risk}",
                "risk": risk,
                "lineup": lineup,
                "target": target,
                "explicit": explicit,
                "quota": quota,
                "unavailable": unavailable,
            }
        )
    mismatches = []
    for case in cases:
        target = case["target"]
        agent, model = target.split("/", 1)
        data = {
            "agent": agent,
            "model": model,
            "group": "review",
            "run_id": "legacy-run",
        }
        if case["explicit"]:
            data["replaces_seat"] = case["explicit"]
        if case["quota"]:
            from_agent, from_model = case["quota"].split("/", 1)
            data["quota_fallbacks"] = [
                {
                    "from_agent": from_agent,
                    "from_model": from_model,
                    "to_agent": agent,
                    "to_model": model,
                }
            ]
        baseline = legacy_ref.is_authorized_reviewer_run(
            data, case["unavailable"], config, case["lineup"]
        )[0]
        snapshot = backend.module.build_review_snapshot(
            config, case["risk"], "diff-activity"
        )
        try:
            seat = backend.policy.match_review_seat(snapshot, data)
        except ValueError:
            seat = None
        allowed = seat is not None
        if baseline != allowed:
            source = case["explicit"] or case["quota"]
            if source == events.DIFF_F:
                kind = "6.2-alias"
            elif case["lineup"] == [events.DIFF_D] and target in (
                events.DIFF_S,
                events.DIFF_F,
                events.DIFF_N,
                events.DIFF_O,
            ):
                kind = "strong-fills-deepseek"
            else:
                kind = "other"
            mismatches.append(
                {
                    "kind": kind,
                    "label": case["label"],
                    "risk": case["risk"],
                    "target": target,
                    "explicit": case["explicit"],
                    "quota": case["quota"],
                    "lineup": case["lineup"],
                    "baseline": baseline,
                    "new_seat": seat,
                }
            )
    samples = {}
    for item in mismatches:
        samples.setdefault(item["kind"], item)
    return {"observed": len(cases), "mismatches": mismatches, "samples": samples}


def comparator_self_check() -> dict:
    """B1: a denied expectation must flag a registration that actually succeeded."""
    event = events.Event("open", target=events.STRONG, run_id="new", risk="high")
    before = {"target": events.STRONG, "run_id": "old", "attempts": [{"run_id": "old"}]}
    observed = {
        "target": events.STRONG,
        "run_id": "new",
        "attempts": [{"run_id": "old"}, {"run_id": "new"}],
        "action": "REOPEN",
    }
    expected = {
        "allowed": False,
        "error": "REOPEN_DENIED",
        "valid_errors": frozenset({"REOPEN_DENIED"}),
    }
    planted = events.invariant_violations(
        event, expected, observed, None, before, registered=True
    )
    clean = events.invariant_violations(
        event, expected, before, "REOPEN_DENIED", before, registered=False
    )
    return {"planted": planted, "clean": clean}


def check_recognize(backend: ProductionBackend, temp_root: Path) -> dict:
    """K18/I06/I16: old keystroke evidence recognises; identity never authorises a new run."""
    root = Path(temp_root) / "recognize"
    if root.exists():
        import shutil

        shutil.rmtree(root)
    root.mkdir(parents=True, exist_ok=True)
    runs_dir = root / "runs"
    runs_dir.mkdir(parents=True, exist_ok=True)
    store = RunStore(runs_dir)
    config = events.build_config()
    snapshot = backend.module.build_review_snapshot(config, "high", "rec-act")
    old_seat = backend.policy.match_review_seat(
        snapshot, {"agent": "codex", "model": "model-old", "run_id": "old-run"}
    )
    own_quota = backend.policy.match_review_seat(
        snapshot,
        {
            "agent": "codex",
            "model": "model-s",
            "run_id": "old-own",
            "quota_fallbacks": [{"from_agent": "codex", "from_model": "model-f"}],
        },
    )
    identity_denied = False
    try:
        backend.open(
            runs_dir=runs_dir,
            config=config,
            target=events.OLD_ALIAS,
            ticket="REC",
            sequence={"k": 1, "m": 2},
            run_id="old-reg",
            store=store,
            activity_id="rec-denied",
            risk="high",
            basis=None,
            operation="register",
        )
    except ValueError as exc:
        identity_denied = stable_error(exc) in (
            "REPLACEMENT_DENIED",
            "TARGET_UNQUALIFIED",
            "STRONG_SEAT_REQUIRED",
        )
    registration = backend.open(
        runs_dir=runs_dir,
        config=config,
        target=events.STRONG,
        ticket="REC",
        sequence={"k": 1, "m": 2},
        run_id="rec-run",
        store=store,
        activity_id="rec-act",
        risk="high",
        basis=None,
        operation="register",
    )
    activity = read_activity(runs_dir, "rec-act") or {}
    slot_data = (activity.get("slot_runs") or {}).get("1") or {}
    state, data = store.read("rec-run")
    facts = backend.policy.ReviewRunFacts(
        initial_record="complete" if state == "valid" else "invalid",
        target=f"{data.get('agent')}/{data.get('model')}",
        run_id=data.get("run_id"),
        activity_id=data.get("review_activity_id"),
        k=(data.get("review_sequence") or {}).get("k"),
        m=(data.get("review_sequence") or {}).get("m"),
        task_role=data.get("task_role"),
        latest_status=data.get("latest_status"),
        verdict=data.get("verdict"),
        active=data.get("active"),
        resume_allowed=data.get("resume_allowed"),
        session="rec-session",
        fingerprint=data.get("review_config_fingerprint"),
        model_config_version=data.get("model_config_version"),
    )
    slot_state = backend.policy.ReviewSlotState(
        activity_id="rec-act",
        k=1,
        task_role=slot_data.get("task_role"),
        original_seat=slot_data.get("original_seat"),
        current_target=slot_data.get("target"),
        current_run_id=slot_data.get("run_id"),
        binding_state=slot_data.get("status", "pending"),
        saved_basis=slot_data.get("replaces_seat"),
        saved_authority=slot_data.get("authority"),
        attempts=tuple(activity.get("attempts") or ()),
        run=facts,
    )
    new_seat = backend.policy.match_review_seat(
        snapshot,
        {"agent": "codex", "model": "model-s", "run_id": "rec-run"},
        slot_key=("rec-act", 1),
        slot=slot_state,
    )
    return {
        "old_recognized": old_seat == events.STRONG,
        "own_quota_recognized": own_quota == events.STRONG,
        "identity_registration_denied": identity_denied,
        "new_recognized": new_seat == events.STRONG,
        "registration_original": registration.decision.original_seat,
    }


def check_structural_slots(backend: ProductionBackend, temp_root: Path) -> dict:
    """K17/I14: two structural strong slots bind and change independently."""
    root = Path(temp_root) / "structural"
    if root.exists():
        import shutil

        shutil.rmtree(root)
    root.mkdir(parents=True, exist_ok=True)
    runs_dir = root / "runs"
    runs_dir.mkdir(parents=True, exist_ok=True)
    store = RunStore(runs_dir)
    config = events.build_config()
    activity = "act-K17"
    sequence = {"k": 1, "m": 3}
    backend.open(
        runs_dir=runs_dir,
        config=config,
        target=events.STRONG,
        ticket="K17",
        sequence=sequence,
        run_id="s1",
        store=store,
        activity_id=activity,
        risk="structural",
        basis=None,
        operation="register",
    )
    backend.open(
        runs_dir=runs_dir,
        config=config,
        target=events.STRONG,
        ticket="K17",
        sequence={"k": 3, "m": 3},
        run_id="s2",
        store=store,
        activity_id=activity,
        risk="structural",
        basis=None,
        operation="register",
    )
    store.set_result("s1", "ERROR")
    store.set_result("s2", "ERROR")
    backend.open(
        runs_dir=runs_dir,
        config=config,
        target=events.REPLACE_STRONG,
        ticket="K17",
        sequence=sequence,
        run_id="f1",
        store=store,
        activity_id=activity,
        risk="structural",
        basis=events.STRONG,
        operation="register",
    )
    activity_data = read_activity(runs_dir, activity) or {}
    slot3_before = ((activity_data.get("slot_runs") or {}).get("3") or {}).get("target")
    backend.open(
        runs_dir=runs_dir,
        config=config,
        target=events.REPLACE_STRONG,
        ticket="K17",
        sequence={"k": 3, "m": 3},
        run_id="f2",
        store=store,
        activity_id=activity,
        risk="structural",
        basis=events.STRONG,
        operation="register",
    )
    activity_data = read_activity(runs_dir, activity) or {}
    slots = activity_data.get("slot_runs") or {}
    clean = (
        slot3_before == events.STRONG
        and (slots.get("1") or {}).get("target") == events.REPLACE_STRONG
        and (slots.get("1") or {}).get("original_seat") == events.STRONG
        and (slots.get("3") or {}).get("target") == events.REPLACE_STRONG
        and (slots.get("3") or {}).get("original_seat") == events.STRONG
        and len((slots.get("1") or {}).get("run_id") or "") > 0
    )
    return {"clean": clean, "slot3_before": slot3_before, "slots": slots}


def check_quota_sources(backend: ProductionBackend, temp_root: Path) -> dict:
    """D07: quota source from the original seat and from the current substitute."""
    results = {}
    for name, source in (
        ("quota-original", events.STRONG),
        ("quota-current", events.REPLACE_STRONG),
    ):
        chain = [
            events.Event("config", config=events._quota_config()),
            events.Event("open", target=events.STRONG, run_id="s1"),
            events.Event("result", run_id="s1", status="ERROR"),
            events.Event("open", target=events.REPLACE_STRONG, run_id="f1"),
            events.Event("result", run_id="f1", status="ERROR"),
            events.Event(
                "open", target=events.SECOND_HOP, run_id="n1", quota_from=source
            ),
        ]
        results[name] = run_session(
            backend, name, chain, temp_root=Path(temp_root) / name
        )
    return results


def _observation_signature(record: dict) -> list[tuple]:
    signature = []
    for step in record["steps"]:
        event = step.get("event") or {}
        observed = step.get("observed") or {}
        signature.append(
            (
                event.get("kind"),
                event.get("target"),
                event.get("basis"),
                (step.get("expected") or {}).get("allowed"),
                (step.get("expected") or {}).get("action"),
                (step.get("expected") or {}).get("error"),
                observed.get("target"),
                observed.get("original_seat"),
                observed.get("action"),
                step.get("error"),
            )
        )
    return signature


def check_activity_ids(backend: ProductionBackend, temp_root: Path) -> dict:
    """K15: explicit and omitted ids select the same unique activity; ambiguity refuses."""
    case = dict(events.fixed_cases())["K02"]
    explicit = run_session(
        backend, "K15-explicit", case, temp_root=temp_root / "explicit"
    )
    omitted = run_session(
        backend,
        "K15-omitted",
        case,
        temp_root=temp_root / "omitted",
        omit_activity_id=True,
    )
    same = _observation_signature(explicit) == _observation_signature(omitted)
    runs_dir = temp_root / "ambiguity" / "runs"
    runs_dir.mkdir(parents=True, exist_ok=True)
    store = RunStore(runs_dir)
    config = events.build_config()
    for activity_id in ("A1", "A2"):
        backend.open(
            runs_dir=runs_dir,
            config=config,
            target=events.STRONG,
            ticket="T15",
            sequence={"k": 1, "m": 2},
            run_id=f"run-{activity_id}",
            store=store,
            activity_id=activity_id,
            risk="high",
            basis=None,
            operation="register",
        )
    ambiguous = False
    try:
        backend.open(
            runs_dir=runs_dir,
            config=config,
            target=events.STRONG,
            ticket="T15",
            sequence={"k": 1, "m": 2},
            run_id="run-ambiguous",
            store=store,
            activity_id=None,
            risk="high",
            basis=None,
            operation="register",
        )
    except ValueError as exc:
        ambiguous = stable_error(exc) == "SEAT_AMBIGUOUS"
    return {"same": same, "ambiguous": ambiguous}


def run_u1(
    *,
    scope: str = "u1",
    seeds: int = 16,
    max_events: int = 24,
    temp_root: Path | None = None,
) -> dict:
    """Run fixed K cases and random seeds against the unified production entry."""
    started = time.monotonic()
    backend = ProductionBackend()
    coverage = events.Coverage()
    failures: list[dict] = []
    root = Path(temp_root or _temp_root())
    try:
        probe = direct_entry_probe(backend)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        probe = {"error": f"{type(exc).__name__}: {exc}"}
    if probe.get("action") != "OPEN" or probe.get("matched") != events.STRONG:
        failures.append({"case_id": "direct-entry-probe", "probe": probe})
    comparator = comparator_self_check()
    if not any(item[0] == "I10" for item in comparator["planted"]):
        failures.append(
            {"case_id": "comparator-self-check", "result": comparator["planted"]}
        )
    if comparator["clean"]:
        failures.append(
            {"case_id": "comparator-self-check", "clean": comparator["clean"]}
        )
    differential = check_legacy_differential(backend)
    coverage.invariants["I20"] += differential["observed"]
    if differential["mismatches"]:
        failures.append(
            {
                "case_id": "legacy-differential",
                "count": len(differential["mismatches"]),
                "samples": differential["samples"],
            }
        )
    for case_id, case_events in events.fixed_cases():
        coverage.bump(case_id, "configured")
        try:
            record = run_session(
                backend, case_id, case_events, temp_root=root / case_id
            )
        except (OSError, RuntimeError, TypeError, KeyError) as exc:
            coverage.must_combination(case_id, observed=False, construct_failed=True)
            failures.append(
                {"case_id": case_id, "construct": f"{type(exc).__name__}: {exc}"}
            )
            continue
        coverage.record_steps(case_id, record["steps"])
        coverage.observe_contract(record["steps"])
        if record["violations"]:
            failures.append(
                {
                    "case_id": case_id,
                    "violations": record["violations"],
                    "events": record["events"],
                    "seed": None,
                    "evidence": record["root"],
                }
            )
    coverage.bump("K15", "configured")
    try:
        k15 = check_activity_ids(backend, root / "K15")
    except (OSError, RuntimeError, TypeError, KeyError) as exc:
        k15 = {"same": False, "ambiguous": False, "construct": str(exc)}
    coverage.bump("K15", "attempted")
    if k15["same"]:
        coverage.bump("K15", "observed")
        coverage.invariants["I13"] += 2
    else:
        failures.append({"case_id": "K15", "activity_ids": k15})
    if not k15["ambiguous"]:
        failures.append({"case_id": "K15", "ambiguity_refused": False})
    coverage.bump("K17", "configured")
    try:
        k17 = check_structural_slots(backend, root / "K17")
    except (OSError, RuntimeError, TypeError, KeyError, ValueError) as exc:
        coverage.must_combination("K17", observed=False, construct_failed=True)
        failures.append({"case_id": "K17", "construct": str(exc)})
    else:
        coverage.bump("K17", "attempted")
        if k17.get("clean"):
            coverage.bump("K17", "observed")
            coverage.invariants["I14"] += 1
        else:
            failures.append({"case_id": "K17", "structural": k17})
    coverage.bump("K18", "configured")
    try:
        k18 = check_recognize(backend, root / "K18")
    except (OSError, RuntimeError, TypeError, KeyError, ValueError) as exc:
        coverage.must_combination("K18", observed=False, construct_failed=True)
        failures.append({"case_id": "K18", "construct": str(exc)})
    else:
        coverage.bump("K18", "attempted")
        coverage.invariants["I06"] += 1
        coverage.invariants["I16"] += 1
        if (
            k18.get("old_recognized")
            and k18.get("own_quota_recognized")
            and k18.get("identity_registration_denied")
            and k18.get("new_recognized")
        ):
            coverage.bump("K18", "observed")
        else:
            failures.append({"case_id": "K18", "recognize": k18})
    try:
        quota_records = check_quota_sources(backend, root / "quota")
    except (OSError, RuntimeError, TypeError, KeyError, ValueError) as exc:
        failures.append({"case_id": "quota-sources", "construct": str(exc)})
    else:
        for name, record in quota_records.items():
            coverage.observe_contract(record["steps"])
            if record["violations"]:
                failures.append(
                    {
                        "case_id": name,
                        "violations": record["violations"],
                        "events": record["events"],
                        "seed": None,
                        "evidence": record["root"],
                    }
                )
    coverage.bump("K20", "configured")
    coverage.bump("K20", "attempted")
    try:
        coverage_self_check()
    except AssertionError as exc:
        failures.append({"case_id": "K20", "self_check": str(exc)})
    else:
        coverage.bump("K20", "observed")
    coverage.bump("K21", "configured")
    if scope == "integrated":
        try:
            k21 = check_integrated_reviews(backend, root / "K21")
        except (
            OSError,
            RuntimeError,
            TypeError,
            KeyError,
            ValueError,
            ImportError,
        ) as exc:
            k21 = {"clean": False, "construct": f"{type(exc).__name__}: {exc}"}
        coverage.bump("K21", "attempted")
        if k21.get("clean"):
            coverage.bump("K21", "observed")
            coverage.invariants["I17"] += 1
        else:
            failures.append({"case_id": "K21", "integrated": k21})
    else:
        coverage.must_combination("K21", observed=False)
    coverage.bump("K13", "configured")
    k13 = check_concurrency(root / "K13")
    if not k13.get("available"):
        coverage.must_combination("K13", observed=False)
    else:
        coverage.bump("K13", "attempted")
        coverage.events["E09"] += 1
        coverage.dimensions["D12"] += 1
        coverage.invariants["I14"] += 1
        if k13.get("clean"):
            coverage.bump("K13", "observed")
        else:
            failures.append({"case_id": "K13", "concurrency": k13})
    for case_id in events.not_connected_cases():
        if case_id == "K21":
            continue
        coverage.bump(case_id, "configured")
        coverage.must_combination(case_id, observed=False)
    for seed in range(seeds):
        case_events = events.generate_events(seed, max_events)
        try:
            record = run_session(
                backend,
                f"seed-{seed}",
                case_events,
                seed=seed,
                temp_root=root / f"seed-{seed}",
            )
        except (OSError, RuntimeError, TypeError, KeyError) as exc:
            failures.append(
                {
                    "case_id": f"seed-{seed}",
                    "seed": seed,
                    "construct": f"{type(exc).__name__}: {exc}",
                }
            )
            continue
        coverage.observe_contract(record["steps"])
        if record["violations"]:
            first = record["violations"][0]
            minimum = shrink_record(
                backend,
                f"seed-{seed}",
                case_events,
                seed,
                (first[1], first[2]),
            )
            failures.append(
                {
                    "case_id": f"seed-{seed}",
                    "seed": seed,
                    "violations": record["violations"],
                    "events": record["events"],
                    "shrunken": [event.as_dict() for event in minimum],
                    "evidence": record["root"],
                }
            )
    missing = coverage.missing()
    if scope == "integrated":
        still_open = [
            row
            for row, data in coverage.rows.items()
            if data.get("not_connected", 0) > 0
        ]
        if still_open:
            failures.append({"case_id": "integrated", "not_connected": still_open})
        if coverage.rows.get("K21", {}).get("observed", 0) == 0:
            failures.append({"case_id": "integrated", "K21": "not connected"})
    duration = time.monotonic() - started
    return {
        "scope": scope,
        "failures": failures,
        "coverage": coverage,
        "missing": missing,
        "seeds": seeds,
        "max_events": max_events,
        "duration": duration,
    }


def main(argv: list[str] | None = None) -> int:
    del argv
    scope = os.environ.get("AGY_SEAT_CHECK_SCOPE", "u1")
    temp_root = Path(_temp_root()) / "review-seat-checker"
    temp_root.mkdir(parents=True, exist_ok=True)
    sensitivity = sensitivity_ffa4980(temp_root)
    self_check = coverage_self_check()
    print(
        json.dumps(
            {"scope": scope, "sensitivity": sensitivity, "self_check": self_check},
            ensure_ascii=False,
            indent=2,
        )
    )
    if len(sensitivity["caught"]) != 3:
        print(
            "FAIL: sensitivity did not catch all three ffa4980 defects", file=sys.stderr
        )
        return 1
    try:
        report = run_u1(scope=scope, temp_root=temp_root)
    except ProductionMissing as exc:
        print(f"BLOCKED: {exc}", file=sys.stderr)
        return 2
    summary = {key: value for key, value in report.items() if key != "coverage"}
    summary["coverage"] = report["coverage"].as_dict()
    print(json.dumps({"u1": summary}, default=str, ensure_ascii=False, indent=2))
    if report["failures"] or report["missing"]:
        print(
            "FAIL: review-seat checker found failures or missing combinations",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
