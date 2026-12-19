"""Immutable review-policy snapshots and atomic review activity registration."""

from __future__ import annotations

import contextlib
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
from typing import Any, Callable

from .model_policy import (
    REVIEW_CLASSES,
    TRAIT_FIELDS,
    ReviewRunFacts,
    ReviewSeatDecision,
    ReviewSeatRequest,
    ReviewSlotState,
    decide_review_seat,
    model_traits,
    validate_replacement_relationships,
)

RISK_TIERS = ("high", "medium", "low", "structural")
RISK_TO_ROLE = {
    "high": "round1_reviewers",
    "medium": "round1_reviewers_medium",
    "low": "round1_reviewers_low",
    "structural": "round1_reviewers_structural",
}
FINGERPRINT_FIELDS = (
    "schema_version",
    "risk",
    "ordered_lineup",
    "evidence_identities",
    "model_traits",
    "replacement_rules",
    "fallback_reviewers",
    "formal_reviewer_fixed",
    "baseline",
)
PRIVATE_KEYS = {"channel", "profile", "account", "home", "key_pool_path", "quota_group"}


def _canonical(value: object) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")


def config_fingerprint(snapshot: dict) -> str:
    """Return the SHA256 of the policy fields that decide review acceptance."""
    return hashlib.sha256(_canonical({key: snapshot.get(key) for key in FINGERPRINT_FIELDS})).hexdigest()


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, path)


def _safe_id(value: object) -> str:
    if not isinstance(value, str) or not value.strip() or re.search(r"[/\\]|\.\.", value):
        raise ValueError(f"invalid activity id '{value}'")
    return value.strip()


def _lineup_for(config: dict, risk: str) -> list[str]:
    if risk not in RISK_TIERS:
        raise ValueError(f"Unknown risk tier '{risk}'; expected {', '.join(RISK_TIERS)}")
    roles = config.get("roles")
    if not isinstance(roles, dict):
        raise ValueError("config is missing roles")
    lineup = roles.get(RISK_TO_ROLE[risk])
    if not isinstance(lineup, list) or not lineup:
        raise ValueError(f"roles.{RISK_TO_ROLE[risk]} must be a nonempty lineup")
    for target in lineup:
        model_traits(config, target)
    return list(lineup)


def _replacement_rules(config: dict, lineup: list[str]) -> dict:
    rules = config.get("replacement_rules")
    if not isinstance(rules, dict):
        raise ValueError("config is missing replacement_rules")
    seats = set(lineup)
    return {
        seat: {target: dict(rule) for target, rule in mapping.items()}
        for seat, mapping in rules.items()
        if seat in seats and isinstance(mapping, dict)
    }


def _identity_table(config: dict, targets: set[str]) -> dict[str, str]:
    identities: dict[str, str] = {}
    candidate_ids = set()
    for target in targets:
        identity = model_traits(config, target).get("review_identity")
        if isinstance(identity, str) and identity.strip():
            identities[target] = identity
            candidate_ids.add(identity)
    if candidate_ids:
        for agent_name, agent_info in (config.get("agents") or {}).items():
            for model_name, info in (agent_info.get("models") or {}).items():
                target = f"{agent_name}/{model_name}"
                identity = info.get("review_identity")
                if isinstance(identity, str) and identity in candidate_ids:
                    identities[target] = identity
    return identities


def build_review_snapshot(config: dict, risk: str, activity_id: str) -> dict:
    """Build the complete, redacted review policy for one review activity."""
    activity = _safe_id(activity_id)
    lineup = _lineup_for(config, risk)
    rules = _replacement_rules(config, lineup)
    targets = set(lineup)
    for mapping in rules.values():
        targets.update(mapping)
    identities = _identity_table(config, targets)
    for target in identities:
        targets.add(target)
    traits = {target: model_traits(config, target) for target in sorted(targets)}
    legacy = config.get("legacy_review_policy") if isinstance(config.get("legacy_review_policy"), dict) else {}
    fallback_reviewers = (config.get("task_fallbacks") or {}).get("reviewer", [])
    snapshot = {
        "schema_version": 2,
        "activity_id": activity,
        "risk": risk,
        "ordered_lineup": lineup,
        "evidence_identities": identities,
        "model_traits": traits,
        "replacement_rules": rules,
        "fallback_reviewers": list(fallback_reviewers),
        "formal_reviewer_fixed": bool((config.get("repair_policy") or {}).get("formal_reviewer_fixed", False)),
        "baseline": {
            "baseline_sha": legacy.get("baseline_sha"),
            "config_fingerprint": legacy.get("config_fingerprint"),
        },
    }
    snapshot["config_fingerprint"] = config_fingerprint(snapshot)
    return snapshot


def _validate_snapshot(data: object) -> dict:
    if not isinstance(data, dict):
        raise ValueError("review snapshot must be an object")
    if data.get("schema_version") != 2:
        raise ValueError("review snapshot schema_version must be 2")
    _safe_id(data.get("activity_id"))
    if data.get("risk") not in RISK_TIERS:
        raise ValueError(f"review snapshot risk '{data.get('risk')}' is invalid")
    lineup = data.get("ordered_lineup")
    if not isinstance(lineup, list) or not lineup:
        raise ValueError("review snapshot ordered_lineup must be a nonempty list")
    traits = data.get("model_traits")
    if not isinstance(traits, dict) or not traits:
        raise ValueError("review snapshot model_traits must be a nonempty object")
    for target in lineup:
        info = traits.get(target)
        if not isinstance(info, dict):
            raise ValueError(f"review snapshot is missing model_traits for '{target}'")
    for target, info in traits.items():
        if not isinstance(info, dict):
            raise ValueError(f"review snapshot model_traits for '{target}' must be an object")
        for field in TRAIT_FIELDS:
            if field not in info:
                raise ValueError(f"review snapshot model_traits for '{target}' missing '{field}'")
        if info.get("review_class") not in REVIEW_CLASSES:
            raise ValueError(f"review snapshot review_class for '{target}' is invalid")
        if "task_roles" in info and not isinstance(info["task_roles"], list):
            raise ValueError(f"review snapshot task_roles for '{target}' must be a list")
        if any(key in info for key in PRIVATE_KEYS):
            raise ValueError(f"review snapshot model_traits for '{target}' contains a private field")
    identities = data.get("evidence_identities")
    if not isinstance(identities, dict) or any(
        not isinstance(key, str) or not isinstance(value, str) or not value.strip()
        for key, value in identities.items()
    ):
        raise ValueError("review snapshot evidence_identities must map targets to nonempty strings")
    rules = data.get("replacement_rules")
    if not isinstance(rules, dict):
        raise ValueError("review snapshot replacement_rules must be an object")
    errors = validate_replacement_relationships(data, rules, lineup)
    if errors:
        raise ValueError(errors[0])
    stored = data.get("config_fingerprint")
    if not isinstance(stored, str) or stored != config_fingerprint(data):
        raise ValueError("review snapshot fingerprint mismatch")
    return data


def load_review_snapshot(path: Path) -> dict:
    """Load a persisted snapshot or a review-activity file that embeds one."""
    path = Path(path)
    if not path.is_file():
        raise FileNotFoundError(f"review snapshot not found at {path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise ValueError(f"Failed to parse review snapshot {path}: {exc}") from exc
    if isinstance(data, dict) and "snapshot" in data:
        if not isinstance(data.get("snapshot"), dict):
            raise ValueError(f"review activity {path} has an invalid snapshot")
        snapshot = _validate_snapshot(data["snapshot"])
        if data.get("activity_id") != snapshot.get("activity_id"):
            raise ValueError(f"review activity {path} activity_id mismatch")
        return snapshot
    return _validate_snapshot(data)


def _sequence_parts(review_sequence: object) -> tuple[int, int | None]:
    if isinstance(review_sequence, dict):
        k, m = review_sequence.get("k"), review_sequence.get("m")
    elif isinstance(review_sequence, (list, tuple)) and len(review_sequence) == 2:
        k, m = review_sequence
    elif isinstance(review_sequence, int) and not isinstance(review_sequence, bool):
        k, m = review_sequence, None
    else:
        raise ValueError("review_sequence must be an integer or a (k, m) pair")
    if type(k) is not int or k < 1 or (m is not None and (type(m) is not int or m < k)):
        raise ValueError(f"invalid review sequence '{review_sequence}'")
    return k, m


def _acquire_lock(handle) -> str:
    try:
        import fcntl
    except ImportError:
        try:
            import msvcrt
        except ImportError as exc:
            raise RuntimeError("no cross-platform file lock is available") from exc
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
        return "msvcrt"
    fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
    return "fcntl"


def _release_lock(handle, backend: str) -> None:
    if backend == "msvcrt":
        import msvcrt

        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        return
    import fcntl

    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


@contextlib.contextmanager
def _activity_lock(root: Path):
    root.mkdir(parents=True, exist_ok=True)
    with open(root / ".lock", "a+b") as handle:
        backend = _acquire_lock(handle)
        try:
            yield
        finally:
            _release_lock(handle, backend)


def _read_activities(root: Path) -> list[dict]:
    activities = []
    for path in sorted(root.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            raise ValueError(f"Failed to parse review activity {path}: {exc}") from exc
        if isinstance(data, dict):
            activities.append(data)
    return activities


def _match_activities(activities: list[dict], ticket: object, m: int | None, risk: str | None) -> list[dict]:
    result = []
    for activity in activities:
        if activity.get("ticket") != ticket:
            continue
        sequence = activity.get("review_sequence") or {}
        if sequence.get("m") != m:
            continue
        if risk is not None and activity.get("risk") != risk:
            continue
        result.append(activity)
    return result


RUN_RECORD_FIELDS = (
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


@dataclass(frozen=True)
class ReviewActivityRegistration:
    """The validated snapshot and the decision the caller must act on."""

    snapshot: dict
    decision: ReviewSeatDecision


def _read_run_record(runs_dir: Path, run_id: str) -> tuple[str, dict]:
    path = Path(runs_dir) / run_id / "run.json"
    if not path.is_file():
        return "missing", {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return "invalid", {}
    if not isinstance(data, dict):
        return "invalid", {}
    return "valid", data


def _sequence_of(data: dict) -> tuple[int | None, int | None]:
    sequence = data.get("review_sequence")
    if isinstance(sequence, dict):
        return sequence.get("k"), sequence.get("m")
    k = data.get("review_k")
    m = data.get("review_m")
    return (k if isinstance(k, int) else None), (m if isinstance(m, int) else None)


def _record_complete(data: dict) -> bool:
    if not all(field in data for field in RUN_RECORD_FIELDS):
        return False
    if not isinstance(data.get("run_id"), str) or not data.get("run_id").strip():
        return False
    agent = data.get("agent") or data.get("backend")
    if not isinstance(agent, str) or not agent.strip():
        return False
    if not isinstance(data.get("model"), str) or not data.get("model").strip():
        return False
    if not isinstance(data.get("latest_status"), str) or not data.get("latest_status"):
        return False
    if not isinstance(data.get("task_role"), str) or not data.get("task_role"):
        return False
    if not isinstance(data.get("review_activity_id"), str) or not data.get("review_activity_id"):
        return False
    if not isinstance(data.get("review_config_fingerprint"), str) or not data.get(
        "review_config_fingerprint"
    ):
        return False
    if data.get("model_config_version") != 2:
        return False
    k, m = _sequence_of(data)
    return type(k) is int and type(m) is int


def _facts_complete(facts: ReviewRunFacts) -> bool:
    return (
        facts.initial_record == "complete"
        and isinstance(facts.target, str)
        and bool(facts.target)
        and isinstance(facts.run_id, str)
        and bool(facts.run_id)
        and isinstance(facts.activity_id, str)
        and bool(facts.activity_id)
        and type(facts.k) is int
        and type(facts.m) is int
        and isinstance(facts.task_role, str)
        and bool(facts.task_role)
        and isinstance(facts.latest_status, str)
        and bool(facts.latest_status)
        and isinstance(facts.fingerprint, str)
        and bool(facts.fingerprint)
        and facts.model_config_version == 2
    )


def _facts_from_data(state: str, data: dict) -> ReviewRunFacts:
    agent = data.get("agent") or data.get("backend")
    model = data.get("model")
    target = None
    if isinstance(agent, str) and isinstance(model, str) and agent and model:
        target = f"{agent}/{model}"
    k, m = _sequence_of(data)
    return ReviewRunFacts(
        initial_record=state,
        target=target,
        run_id=data.get("run_id"),
        activity_id=data.get("review_activity_id"),
        k=k,
        m=m,
        task_role=data.get("task_role"),
        latest_status=data.get("latest_status"),
        verdict=data.get("verdict") or data.get("review_verdict"),
        active=data.get("active") if type(data.get("active")) is bool else None,
        resume_allowed=(
            data.get("resume_allowed")
            if type(data.get("resume_allowed")) is bool
            else None
        ),
        resume_reason=data.get("resume_reason"),
        session=data.get("conversation_id") or data.get("session_id"),
        fingerprint=data.get("review_config_fingerprint"),
        model_config_version=data.get("model_config_version"),
    )


def _read_run_facts(
    runs_dir: Path, run_id: str, read_run_facts: Callable[[str], Any] | None
) -> ReviewRunFacts:
    if read_run_facts is not None:
        value = read_run_facts(run_id)
        if isinstance(value, ReviewRunFacts):
            return value if _facts_complete(value) else ReviewRunFacts(initial_record="invalid")
        if isinstance(value, dict):
            complete = _record_complete(value)
            return _facts_from_data("complete" if complete else "invalid", value)
        if value is None:
            return ReviewRunFacts(initial_record="missing")
        raise ValueError(f"read_run_facts('{run_id}') must return facts or a mapping")
    state, data = _read_run_record(runs_dir, run_id)
    if state != "valid":
        return ReviewRunFacts(initial_record=state)
    complete = _record_complete(data)
    return _facts_from_data("complete" if complete else "invalid", data)


def _slot_state(
    activity: dict,
    k: int,
    slot: dict,
    runs_dir: Path,
    read_run_facts: Callable[[str], Any] | None,
) -> ReviewSlotState:
    run_id = slot.get("run_id")
    facts = (
        _read_run_facts(runs_dir, str(run_id), read_run_facts)
        if isinstance(run_id, str) and run_id
        else ReviewRunFacts(initial_record="missing")
    )
    return ReviewSlotState(
        activity_id=activity.get("activity_id"),
        k=k,
        task_role=slot.get("task_role") or activity.get("task_role"),
        original_seat=slot.get("original_seat"),
        current_target=slot.get("target"),
        current_run_id=run_id if isinstance(run_id, str) else None,
        binding_state=slot.get("status", "pending"),
        saved_basis=slot.get("replaces_seat"),
        saved_authority=slot.get("authority"),
        attempts=tuple(activity.get("attempts") or ()),
        run=facts,
    )


def _safe_verify_new_run(
    runs_dir: Path,
    *,
    run_id: str,
    target: str,
    snapshot: dict,
    activity: dict,
    k: int,
    m: int | None,
    task_role: str,
    read_run_facts: Callable[[str], Any] | None,
) -> bool:
    try:
        return _verify_new_run(
            runs_dir,
            run_id=run_id,
            target=target,
            snapshot=snapshot,
            activity=activity,
            k=k,
            m=m,
            task_role=task_role,
            read_run_facts=read_run_facts,
        )
    except BaseException:
        return False


def _verify_new_run(
    runs_dir: Path,
    *,
    run_id: str,
    target: str,
    snapshot: dict,
    activity: dict,
    k: int,
    m: int | None,
    task_role: str,
    read_run_facts: Callable[[str], Any] | None,
) -> bool:
    facts = _read_run_facts(runs_dir, run_id, read_run_facts)
    if facts.initial_record != "complete":
        return False
    if facts.run_id != run_id or facts.target != target:
        return False
    if facts.activity_id != activity.get("activity_id"):
        return False
    if facts.k != k or (m is not None and facts.m != m):
        return False
    if facts.task_role != task_role:
        return False
    if facts.fingerprint != snapshot.get("config_fingerprint"):
        return False
    if facts.model_config_version != 2:
        return False
    return True


def open_review_activity(
    runs_dir: Path,
    *,
    config: dict,
    target: str,
    ticket: object,
    review_sequence: object,
    run_id: str,
    write_run: Callable[[dict, ReviewSeatDecision], Any],
    activity_id: str | None = None,
    risk: str | None = None,
    replaces_seat: str | None = None,
    task_role: str = "reviewer",
    quota_fallbacks: object = None,
    operation: str = "register",
    read_run_facts: Callable[[str], Any] | None = None,
) -> ReviewActivityRegistration:
    """Register or resume one review seat and hand back its decision."""
    if operation not in ("register", "resume"):
        raise ValueError(f"unsupported review operation '{operation}'")
    if not callable(write_run):
        raise ValueError("write_run must be callable")
    if read_run_facts is not None and not callable(read_run_facts):
        raise ValueError("read_run_facts must be callable")
    k, m = _sequence_parts(review_sequence)
    root = Path(runs_dir) / "_review_activities"
    requested_id = _safe_id(activity_id) if activity_id is not None else None
    with _activity_lock(root):
        activities = _read_activities(root)
        activity = None
        if requested_id is not None:
            activity = next((item for item in activities if item.get("activity_id") == requested_id), None)
            if activity is None and k != 1:
                raise ValueError(f"RUN_RECORD_UNAVAILABLE: review activity '{requested_id}' does not exist for k={k}")
        else:
            matches = _match_activities(activities, ticket, m, risk)
            if len(matches) > 1:
                raise ValueError("SEAT_AMBIGUOUS: multiple review activities match this ticket and sequence")
            activity = matches[0] if matches else None
            if activity is None and k != 1:
                raise ValueError("RUN_RECORD_UNAVAILABLE: no review activity exists for this later seat")

        if activity is not None:
            if activity.get("ticket") != ticket:
                raise ValueError("ACTIVITY_MISMATCH: review activity ticket mismatch")
            sequence = activity.get("review_sequence") or {}
            if sequence.get("m") != m:
                raise ValueError("ACTIVITY_MISMATCH: review activity sequence mismatch")
            if risk is not None and risk != activity.get("risk"):
                raise ValueError(f"ACTIVITY_MISMATCH: review activity risk '{activity.get('risk')}' differs from explicit '{risk}'")
            selected_risk = activity.get("risk")
            snapshot = _validate_snapshot(activity.get("snapshot"))
            if requested_id is not None:
                snapshot_id = snapshot.get("activity_id")
                if snapshot_id != requested_id:
                    raise ValueError("ACTIVITY_MISMATCH: review activity snapshot id mismatch")
        else:
            selected_risk = risk if risk is not None else "high"
            if k != 1:
                raise ValueError("RUN_RECORD_UNAVAILABLE: cannot create a review activity without its chief seat")
            snapshot = build_review_snapshot(config, selected_risk, requested_id or run_id)
            activity = {
                "schema_version": 2,
                "activity_id": snapshot["activity_id"],
                "ticket": ticket,
                "review_sequence": {"k": k, "m": m},
                "risk": selected_risk,
                "snapshot": snapshot,
                "slot_runs": {},
                "attempts": [],
            }

        path = root / f"{activity['activity_id']}.json"
        slot_data = (activity.get("slot_runs") or {}).get(str(k))
        prior_slot = dict(slot_data) if slot_data is not None else None
        slot = (
            _slot_state(activity, k, slot_data, Path(runs_dir), read_run_facts)
            if slot_data is not None
            else None
        )
        saved_task_role = slot.task_role if slot is not None else None
        effective_task_role = task_role
        if saved_task_role is not None and task_role == "reviewer":
            effective_task_role = saved_task_role
        request = ReviewSeatRequest(
            operation=operation,
            target=target,
            run_id=run_id,
            explicit_basis=replaces_seat,
            quota_fallbacks=quota_fallbacks,
            activity_id=activity["activity_id"],
            k=k,
            m=m,
            task_role=effective_task_role,
            risk=selected_risk,
            fingerprint=snapshot.get("config_fingerprint"),
            saved_activity_id=activity["activity_id"],
            saved_k=k,
            saved_m=m,
            saved_task_role=saved_task_role,
            saved_risk=selected_risk,
            saved_fingerprint=snapshot.get("config_fingerprint"),
        )
        decision = decide_review_seat(
            snapshot, slot_key=(activity["activity_id"], k), slot=slot, request=request,
        )
        registration = ReviewActivityRegistration(snapshot=snapshot, decision=decision)
        if decision.action in ("REUSE", "RESUME"):
            return registration
        if decision.action == "FINISH_BINDING":
            activity.setdefault("slot_runs", {})[str(k)]["status"] = "bound"
            _write_json(path, activity)
            return registration

        new_slot = {
            "run_id": run_id,
            "target": target,
            "status": "pending",
            "original_seat": decision.original_seat,
            "authority": decision.authority,
            "task_role": effective_task_role,
        }
        if decision.effective_basis:
            new_slot["replaces_seat"] = decision.effective_basis
        activity.setdefault("slot_runs", {})[str(k)] = new_slot
        attempt = {
            "k": k,
            "run_id": run_id,
            "target": target,
            "original_seat": decision.original_seat,
            "action": decision.action,
            "authority": decision.authority,
            "is_swap": decision.is_swap,
        }
        if decision.previous_run_id is not None:
            attempt["replaces"] = decision.previous_run_id
        if decision.effective_basis:
            attempt["replaces_seat"] = decision.effective_basis
        activity.setdefault("attempts", []).append(attempt)
        _write_json(path, activity)
        try:
            write_run(snapshot, decision)
        except BaseException:
            if _safe_verify_new_run(
                Path(runs_dir), run_id=run_id, target=target, snapshot=snapshot,
                activity=activity, k=k, m=m, task_role=effective_task_role,
                read_run_facts=read_run_facts,
            ):
                activity["attempts"][-1]["result"] = "write_run incomplete confirmation"
            else:
                if prior_slot is not None:
                    activity["slot_runs"][str(k)] = prior_slot
                else:
                    activity["slot_runs"].pop(str(k), None)
                activity["attempts"][-1]["result"] = "write_run failed"
            _write_json(path, activity)
            raise
        if not _safe_verify_new_run(
            Path(runs_dir), run_id=run_id, target=target, snapshot=snapshot,
            activity=activity, k=k, m=m, task_role=effective_task_role,
            read_run_facts=read_run_facts,
        ):
            if prior_slot is not None:
                activity["slot_runs"][str(k)] = prior_slot
            else:
                activity["slot_runs"].pop(str(k), None)
            activity["attempts"][-1]["result"] = "write_run failed"
            _write_json(path, activity)
            raise ValueError(f"RUN_RECORD_UNAVAILABLE: run '{run_id}' was not written completely")
        activity["slot_runs"][str(k)]["status"] = "bound"
        _write_json(path, activity)
        return registration
