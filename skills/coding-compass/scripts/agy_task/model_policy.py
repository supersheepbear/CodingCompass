"""Capability and review-policy queries over validated configurations or snapshots."""

from __future__ import annotations

from dataclasses import dataclass

TASK_ROLES = (
    "worker",
    "worker_hard",
    "worker_high_risk",
    "pr_writer",
    "card_writer",
    "pre_reviewer",
    "reviewer",
    "architecture_reviewer",
    "roundtable",
    "investigation",
    "smoke",
    "repair_diagnose",
    "repair_synthesis",
)
REVIEW_CLASSES = {"strong", "executor", "none"}
GROUP_ROLES = {
    "worker": "worker",
    "batch": "worker",
    "review": "reviewer",
    "roundtable": "roundtable",
    "docs": "pr_writer",
    "investigation": "investigation",
    "smoke": "smoke",
}
REVIEW_TASK_ROLES = {"reviewer", "architecture_reviewer", "pre_reviewer", "roundtable"}
TRAIT_FIELDS = (
    "review_class",
    "review_identity",
    "executor_note_roles",
    "network",
    "account_tier",
    "anonymous_tokens",
)
ROLE_KEY_ALIASES = {
    "worker_hard": "worker", "fallback_workers": "worker",
    "card_writer_fallbacks": "card_writer", "pre_reviewers": "pre_reviewer",
    "fallback_reviewers": "reviewer", "fallback_architecture_reviewers": "architecture_reviewer",
    "roundtable_optional": "roundtable",
}


def _split(target: object) -> tuple[str, str]:
    if not isinstance(target, str) or "/" not in target:
        raise ValueError(f"target '{target}' must be an agent/model string")
    return target.split("/", 1)


def _traits(source: dict, target: str) -> dict:
    if not isinstance(source, dict):
        raise ValueError("policy source must be an object")
    table = source.get("model_traits")
    if isinstance(table, dict):
        traits = table.get(target)
        if not isinstance(traits, dict):
            raise ValueError(f"target '{target}' missing from review policy")
        return traits
    agent, model = _split(target)
    info = (source.get("agents") or {}).get(agent, {}).get("models", {}).get(model)
    if not isinstance(info, dict):
        raise ValueError(f"target '{target}' not found in agents/models")
    return info


def model_traits(source: dict, target: str) -> dict:
    """Return the public model attributes for ``target`` from a config or snapshot."""
    traits = _traits(source, target)
    result = {key: traits.get(key) for key in TRAIT_FIELDS}
    # Existing review snapshots retain their frozen eligibility rules.
    if "model_traits" in source and "task_roles" in traits:
        result["task_roles"] = traits["task_roles"]
    return result


def group_purpose(group: str | None) -> str | None:
    """Return the configured purpose for a known group name, or None for a free-form label."""
    return GROUP_ROLES.get((group or "").strip().lower())


def infer_legacy_task_role(source: dict, target: str, *, group: str | None = None) -> str | None:
    """Infer brief notes for old runs without enforcing model eligibility."""
    mapped = group_purpose(group)
    if mapped is not None:
        return mapped
    roles = source.get("roles") or {}
    matched = [role for role in TASK_ROLES if role not in REVIEW_TASK_ROLES and role != "worker_high_risk" and roles.get(role) == target]
    if "worker" in matched and "worker_hard" in matched:
        matched.remove("worker_hard")
    if "worker" in matched:
        return "worker"
    if len(matched) == 1:
        return matched[0]
    return {"agy/gemini-4-hydrogen-high": "pr_writer", "codex/gpt-6.2-sol": "card_writer"}.get(target)


def resolve_task_role(
    source: dict,
    target: str,
    *,
    group: str | None = None,
    entry_role: str | None = None,
    explicit: str | None = None,
    saved: str | None = None,
) -> str:
    """Resolve exactly one task role for ``target`` following the dispatch table."""
    traits = _traits(source, target)
    if saved is not None and explicit is not None and explicit != saved:
        raise ValueError(f"saved task_role '{saved}' conflicts with explicit '{explicit}'")
    if saved is None and entry_role is not None and explicit is not None and explicit != entry_role:
        raise ValueError(f"entry task_role '{entry_role}' conflicts with explicit '{explicit}'")
    role = saved or explicit or entry_role or group_purpose(group)
    if role is None:
        matched = set()
        for key, value in (source.get("roles") or {}).items():
            purpose = "reviewer" if key.startswith("round1_reviewers") else ROLE_KEY_ALIASES.get(key, key)
            if purpose in TASK_ROLES and purpose != "worker_high_risk" and (value == target or isinstance(value, list) and target in value):
                matched.add(purpose)
        candidates = matched if len(matched) == 1 else matched - REVIEW_TASK_ROLES
        if "worker" in candidates:
            role = "worker"
        elif len(candidates) == 1:
            role = candidates.pop()
        else:
            role = {"agy/gemini-4-hydrogen-high": "pr_writer", "codex/gpt-6.2-sol": "card_writer"}.get(target)
        if role is None:
            detail = "; target has no task role in configured roles" if not matched else ""
            raise ValueError(f"ambiguous task_role for target '{target}'{detail}; pass --task-role")
    if role not in TASK_ROLES:
        raise ValueError(f"unknown task_role '{role}'")
    if role == "architecture_reviewer" and traits.get("review_class") != "strong":
        raise ValueError(f"architecture_reviewer target '{target}' must have review_class strong")
    return role


def fallback_targets(config: dict, task_role: str, current_target: str | None) -> list[str]:
    """Return the ordered fallback chain for ``task_role`` without inventing candidates."""
    if task_role not in TASK_ROLES:
        raise ValueError(f"unknown task_role '{task_role}'")
    chain = (config.get("task_fallbacks") or {}).get(task_role)
    if not isinstance(chain, list):
        raise ValueError(f"task_fallbacks.{task_role} must be a list of targets")
    result = []
    for target in chain:
        _traits(config, target)
        if target != current_target:
            result.append(target)
    return result


def _identity(source: dict, target: str) -> str | None:
    identities = source.get("evidence_identities")
    if isinstance(identities, dict) and target in identities:
        value = identities[target]
    else:
        value = _traits(source, target).get("review_identity")
    return value if isinstance(value, str) and value.strip() else None


def _lineup(policy: dict) -> list[str]:
    for key in ("ordered_lineup", "lineup"):
        value = policy.get(key)
        if isinstance(value, list):
            return [str(target) for target in value]
    raise ValueError("review policy is missing an ordered lineup")


def _basis_seat(run_data: dict) -> str | None:
    explicit = run_data.get("replaces_seat")
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip()
    return None


def validate_replacement_relationships(source: dict, rules: dict, lineup: list[str] | None = None) -> list[str]:
    """Return field-path errors for snapshot/config replacement target relationships."""
    errors: list[str] = []
    for seat, mapping in rules.items():
        if not isinstance(mapping, dict):
            errors.append(f"replacement_rules.{seat} must be an object")
            continue
        seat_traits = None
        try:
            seat_traits = model_traits(source, seat)
        except ValueError:
            if lineup is not None:
                errors.append(f"replacement_rules.{seat} seat '{seat}' is not in model_traits")
        strong_seat = bool(seat_traits and seat_traits.get("review_class") == "strong")
        for target, rule in mapping.items():
            path = f"replacement_rules.{seat}.{target}"
            if not isinstance(rule, dict) or type(rule.get("allowed")) is not bool or type(rule.get("require_basis")) is not bool:
                errors.append(f"{path} must declare allowed and require_basis booleans")
                continue
            try:
                target_traits = model_traits(source, target)
            except ValueError:
                errors.append(f"{path} target '{target}' is not in model_traits")
                continue
            if "task_roles" in target_traits and target_traits.get("review_class") == "none":
                errors.append(f"{path} cannot use a review_class none target")
            if rule.get("allowed") is not True:
                continue
            if "task_roles" in target_traits and "reviewer" not in target_traits["task_roles"]:
                errors.append(f"{path} lacks task_role 'reviewer'")
            if strong_seat and target_traits.get("review_class") != "strong":
                errors.append(f"{path} cannot replace a strong seat without review_class strong")
    return errors


AUTHORITIES = {"ORIGINAL", "RULE", "SAVED_BINDING", "IDENTITY"}
SUCCESS_STATUSES = {"SUCCESS", "PASS", "FAIL"}
TERMINAL_STATUSES = {"ERROR", "TIMEOUT", "INTERRUPTED", "STOPPED"}
OPERATIONS = {"register", "resume", "recognize"}


@dataclass(frozen=True)
class ReviewRunFacts:
    """Read-only facts the run layer reports about one already recorded run."""

    initial_record: str = "missing"
    target: str | None = None
    run_id: str | None = None
    activity_id: str | None = None
    k: int | None = None
    m: int | None = None
    task_role: str | None = None
    latest_status: str | None = None
    verdict: str | None = None
    active: bool | None = None
    resume_allowed: bool | None = None
    resume_reason: str | None = None
    session: str | None = None
    fingerprint: str | None = None
    model_config_version: int | None = None


@dataclass(frozen=True)
class ReviewSlotState:
    """Persisted seat state plus the run facts the decision needs."""

    activity_id: str | None = None
    k: int | None = None
    task_role: str | None = None
    original_seat: str | None = None
    current_target: str | None = None
    current_run_id: str | None = None
    binding_state: str = "pending"
    saved_basis: str | None = None
    saved_authority: str | None = None
    attempts: tuple[dict, ...] = ()
    run: ReviewRunFacts | None = None


@dataclass(frozen=True)
class ReviewSeatRequest:
    """The request under judgement, including its own and saved identifiers."""

    operation: str
    target: str
    run_id: str | None = None
    explicit_basis: str | None = None
    quota_fallbacks: object = None
    activity_id: str | None = None
    k: int | None = None
    m: int | None = None
    task_role: str | None = None
    risk: str | None = None
    fingerprint: str | None = None
    saved_activity_id: str | None = None
    saved_k: int | None = None
    saved_m: int | None = None
    saved_task_role: str | None = None
    saved_risk: str | None = None
    saved_fingerprint: str | None = None
    record_format: str | None = None


@dataclass(frozen=True)
class ReviewSeatDecision:
    """The single public result the registration layer writes and hands back."""

    slot_key: tuple[str | None, int | None]
    original_seat: str | None
    target: str
    run_id: str | None
    action: str
    authority: str
    effective_basis: str | None
    previous_run_id: str | None
    is_swap: bool


def _fail(code: str, message: str) -> None:
    raise ValueError(f"{code}: {message}")


def _quota_origin(quota_fallbacks: object) -> str | None:
    if isinstance(quota_fallbacks, list) and quota_fallbacks:
        hop = quota_fallbacks[0]
        if isinstance(hop, dict):
            agent = hop.get("from_agent")
            model = hop.get("from_model")
            if isinstance(agent, str) and isinstance(model, str) and agent and model:
                return f"{agent}/{model}"
    return None


def _request_basis(request: ReviewSeatRequest) -> str | None:
    explicit = request.explicit_basis.strip() if isinstance(request.explicit_basis, str) else None
    return explicit or None


def _direct_permissions(
    target: str, lineup: list[str], rules: dict
) -> tuple[list[str], list[str]]:
    direct: list[str] = []
    required: list[str] = []
    for seat in lineup:
        rule = (rules.get(seat) or {}).get(target)
        if not isinstance(rule, dict) or rule.get("allowed") is not True:
            continue
        if rule.get("require_basis") is False:
            if seat not in direct:
                direct.append(seat)
        else:
            required.append(seat)
    return direct, required


def _review_qualified_traits(traits: dict) -> bool:
    return "task_roles" not in traits or (traits.get("review_class") != "none" and "reviewer" in traits["task_roles"])


def _facts_consistent(
    facts: ReviewRunFacts | None,
    *,
    target: str,
    run_id: str,
    activity_id: str | None,
    k: int | None,
    task_role: str | None,
    fingerprint: str | None,
) -> bool:
    if facts is None or facts.initial_record != "complete":
        return False
    if facts.target != target or facts.run_id != run_id:
        return False
    if activity_id is not None and facts.activity_id != activity_id:
        return False
    if k is not None and facts.k != k:
        return False
    if task_role is not None and facts.task_role != task_role:
        return False
    if fingerprint is not None and facts.fingerprint is not None and facts.fingerprint != fingerprint:
        return False
    return True


def _unstarted(facts: ReviewRunFacts | None) -> bool:
    if facts is None:
        return False
    if facts.initial_record not in ("missing", "invalid"):
        return False
    return facts.active is not True


def _legacy_source_seat(snapshot: dict, source: str | None, lineup: list[str]) -> str | None:
    if not isinstance(source, str) or not source.strip():
        return None
    if source in lineup:
        return source
    try:
        identity = _identity(snapshot, source)
    except ValueError:
        return None
    if identity is None:
        return None
    for seat in lineup:
        if _identity(snapshot, seat) == identity:
            return seat
    return None


def _recognize_legacy(
    snapshot: dict,
    slot_key: tuple[str | None, int | None],
    request: ReviewSeatRequest,
    target: str,
    target_traits: dict,
    lineup: list[str],
    rules: dict,
) -> ReviewSeatDecision:
    if not _review_qualified_traits(target_traits):
        _fail("TARGET_UNQUALIFIED", f"target '{target}' cannot satisfy a review seat")
    explicit = _request_basis(request)
    quota = _quota_origin(request.quota_fallbacks)
    target_strong = target_traits.get("review_class") == "strong"
    if explicit is not None:
        seat = _legacy_source_seat(snapshot, explicit, lineup)
        if seat is None or not target_strong or seat == target:
            _fail(
                "REPLACEMENT_DENIED",
                f"target '{target}' has no matching old-review replacement seat",
            )
        if _traits(snapshot, seat).get("review_class") != "strong":
            _fail(
                "REPLACEMENT_DENIED",
                f"old-review replacement seat '{seat}' is not a strong seat",
            )
        return ReviewSeatDecision(
            slot_key, seat, target, request.run_id, "RECOGNIZE", "RULE",
            seat, None, target != seat,
        )
    if target in lineup:
        return ReviewSeatDecision(
            slot_key, target, target, request.run_id, "RECOGNIZE", "ORIGINAL", None, None, False,
        )
    identity = _identity(snapshot, target)
    if identity is not None:
        for seat in lineup:
            if _identity(snapshot, seat) == identity:
                return ReviewSeatDecision(
                    slot_key, seat, target, request.run_id, "RECOGNIZE", "IDENTITY",
                    seat, None, target != seat,
                )
    direct, required = _direct_permissions(target, lineup, rules)
    if len(direct) > 1:
        _fail("SEAT_AMBIGUOUS", f"target '{target}' matches original seats {', '.join(direct)}")
    if direct:
        seat = direct[0]
        return ReviewSeatDecision(
            slot_key, seat, target, request.run_id, "RECOGNIZE", "RULE", seat, None, True,
        )
    if quota is not None:
        seat = _legacy_source_seat(snapshot, quota, lineup)
        if seat is not None and target_strong:
            seat_traits = _traits(snapshot, seat)
            if seat_traits.get("review_class") == "strong" and seat != target:
                rule = (rules.get(seat) or {}).get(target)
                if isinstance(rule, dict) and rule.get("allowed") is True:
                    return ReviewSeatDecision(
                        slot_key, seat, target, request.run_id, "RECOGNIZE", "RULE",
                        seat, None, target != seat,
                    )
        _fail(
            "REPLACEMENT_DENIED",
            f"target '{target}' has no matching old-review replacement seat",
        )
    if required:
        _fail("BASIS_REQUIRED", f"target '{target}' needs an explicit original seat")
    _fail("REPLACEMENT_DENIED", f"target '{target}' has no permitted review seat")


def _recognize_new(
    snapshot: dict,
    slot_key: tuple[str | None, int | None] | None,
    slot: ReviewSlotState,
    request: ReviewSeatRequest,
    target: str,
    lineup: list[str],
) -> ReviewSeatDecision:
    if slot_key is None:
        _fail("RUN_RECORD_UNAVAILABLE", "recognize needs the activity and k of the queried run")
    if not isinstance(request.run_id, str) or not request.run_id.strip():
        _fail("RUN_RECORD_UNAVAILABLE", "recognize needs the real run id of the queried run")
    run_id = request.run_id
    attempt = next((item for item in slot.attempts if item.get("run_id") == run_id), None)
    original = None
    authority = None
    effective = None
    is_swap = True
    if (
        slot.activity_id is not None
        and slot_key[0] is not None
        and slot.activity_id != slot_key[0]
    ):
        _fail("RUN_RECORD_UNAVAILABLE", "recognize slot activity conflicts with its key")
    if attempt is not None:
        if attempt.get("target") not in (None, target):
            _fail("RUN_RECORD_UNAVAILABLE", f"run '{run_id}' target does not match the attempt")
        if attempt.get("k") != slot_key[1]:
            _fail("RUN_RECORD_UNAVAILABLE", f"run '{run_id}' belongs to another seat k")
        original = attempt.get("original_seat")
        authority = attempt.get("authority")
        effective = attempt.get("replaces_seat")
        is_swap = bool(attempt.get("is_swap", True))
    elif slot.current_run_id == run_id:
        if slot.current_target is not None and slot.current_target != target:
            _fail("RUN_RECORD_UNAVAILABLE", f"run '{run_id}' target conflicts with the bound seat")
        original = slot.original_seat
        authority = slot.saved_authority
        effective = slot.saved_basis
        is_swap = target != (original or target)
    else:
        _fail("RUN_RECORD_UNAVAILABLE", f"run '{run_id}' is not a recorded attempt of this seat")
    if not isinstance(original, str) or original not in lineup:
        _fail("RUN_RECORD_UNAVAILABLE", f"seat does not record a valid original seat for run '{run_id}'")
    if authority not in AUTHORITIES:
        authority = "ORIGINAL" if target == original else "RULE"
    if target == original:
        effective = None
    elif effective is None:
        effective = original
    return ReviewSeatDecision(
        slot_key, original, target, run_id, "RECOGNIZE", authority, effective, None, is_swap,
    )


def decide_review_seat(
    snapshot: dict,
    *,
    slot_key: tuple[str | None, int | None] | None,
    slot: ReviewSlotState | None,
    request: ReviewSeatRequest,
) -> ReviewSeatDecision:
    """Return the one decision for opening, reopening, resuming or recognizing a seat."""
    if not isinstance(snapshot, dict):
        raise ValueError("review policy must be an object")
    if not isinstance(request, ReviewSeatRequest):
        raise TypeError("request must be a ReviewSeatRequest")
    if request.operation not in OPERATIONS:
        raise ValueError(f"unsupported review seat operation '{request.operation}'")
    if not isinstance(request.target, str) or "/" not in request.target:
        _fail("TARGET_UNQUALIFIED", f"target '{request.target}' must be an agent/model string")
    target = request.target
    try:
        target_traits = _traits(snapshot, target)
    except ValueError:
        _fail("TARGET_UNQUALIFIED", f"target '{target}' is not present in this review policy")
    lineup = _lineup(snapshot)
    rules = snapshot.get("replacement_rules")
    if not isinstance(rules, dict):
        rules = {}
    fingerprint = snapshot.get("config_fingerprint")
    slot_fingerprint = fingerprint if isinstance(fingerprint, str) else None

    if request.operation == "recognize":
        if request.record_format == "modern":
            if slot is None or slot_key is None:
                _fail(
                    "RUN_RECORD_UNAVAILABLE",
                    "new-format review record is missing its activity snapshot context",
                )
            return _recognize_new(snapshot, slot_key, slot, request, target, lineup)
        if slot is not None or slot_key is not None:
            return _recognize_new(snapshot, slot_key, slot, request, target, lineup)
        return _recognize_legacy(
            snapshot, slot_key, request, target, target_traits, lineup, rules,
        )

    if slot_key is None or slot_key[0] is None or slot_key[1] is None:
        _fail("RUN_RECORD_UNAVAILABLE", "register/resume needs a real activity and k")
    activity_id, k = slot_key
    if not isinstance(request.run_id, str) or not request.run_id.strip():
        _fail("RUN_RECORD_UNAVAILABLE", "register/resume needs a real run id")
    run_id = request.run_id

    same_run = (
        slot is not None
        and slot.current_run_id is not None
        and slot.current_run_id == run_id
    )
    if same_run:
        if slot.current_target is not None and slot.current_target != target:
            _fail("RUN_BINDING_CONFLICT", f"run '{run_id}' already belongs to target '{slot.current_target}'")
        if slot.activity_id is not None and slot.activity_id != activity_id:
            _fail("RUN_BINDING_CONFLICT", f"run '{run_id}' already belongs to activity '{slot.activity_id}'")
        if slot.k is not None and slot.k != k:
            _fail("RUN_BINDING_CONFLICT", f"run '{run_id}' already belongs to k={slot.k}")
        if slot.task_role is not None and request.task_role is not None and slot.task_role != request.task_role:
            _fail("RUN_BINDING_CONFLICT", f"run '{run_id}' already belongs to task_role '{slot.task_role}'")
    elif slot is not None:
        if slot.activity_id is not None and slot.activity_id != activity_id:
            _fail("ACTIVITY_MISMATCH", f"slot belongs to activity '{slot.activity_id}'")
        if slot.k is not None and slot.k != k:
            _fail("RUN_BINDING_CONFLICT", f"slot belongs to k={slot.k}, not k={k}")

    if (
        slot is not None
        and not same_run
        and slot.binding_state == "pending"
        and slot.current_target is not None
        and slot.current_target != target
        and _unstarted(slot.run)
    ):
        _fail("RUN_BINDING_CONFLICT", "a pending placeholder may only be reclaimed by its own target")

    explicit = _request_basis(request)
    quota = _quota_origin(request.quota_fallbacks)
    saved_basis = slot.saved_basis if slot is not None else None
    if slot is not None and slot.original_seat is None:
        _fail("RUN_RECORD_UNAVAILABLE", "seat record is missing its original seat")

    if slot is not None and slot.original_seat is not None:
        original = slot.original_seat
    elif explicit is not None:
        original = explicit
    elif quota is not None and quota in lineup:
        original = quota
    elif target in lineup:
        original = target
    else:
        direct, required = _direct_permissions(target, lineup, rules)
        if len(direct) > 1:
            _fail("SEAT_AMBIGUOUS", f"target '{target}' matches original seats {', '.join(direct)}")
        if direct:
            original = direct[0]
        elif required:
            _fail("BASIS_REQUIRED", f"target '{target}' needs an explicit original seat")
        else:
            _fail("REPLACEMENT_DENIED", f"target '{target}' has no permitted review seat")

    if original not in lineup:
        _fail("REPLACEMENT_DENIED", f"original seat '{original}' is not in the ordered lineup")
    if explicit is not None and explicit != original:
        _fail("BASIS_MISMATCH", f"basis '{explicit}' does not match original seat '{original}'")
    provided = explicit
    if provided is None and quota is not None:
        if quota == original or (slot is not None and quota == slot.current_target):
            provided = original

    task_role = request.task_role or (slot.task_role if slot is not None else None) or "reviewer"
    if "task_roles" in target_traits and task_role not in target_traits["task_roles"]:
        _fail("TARGET_UNQUALIFIED", f"target '{target}' lacks task_role '{task_role}'")
    if not _review_qualified_traits(target_traits):
        _fail("TARGET_UNQUALIFIED", f"target '{target}' cannot satisfy a review seat")
    original_traits = _traits(snapshot, original)
    if original_traits.get("review_class") == "strong" and target_traits.get("review_class") != "strong":
        _fail("STRONG_SEAT_REQUIRED", f"strong original seat '{original}' requires a strong target")

    if target == original:
        authority = "ORIGINAL"
        effective = None
    else:
        rule = (rules.get(original) or {}).get(target)
        if not isinstance(rule, dict) or rule.get("allowed") is not True:
            _fail(
                "REPLACEMENT_DENIED",
                f"target '{target}' may not replace original seat '{original}'",
            )
        inherit = (
            provided is None
            and saved_basis == original
            and slot is not None
            and slot.current_target == target
        )
        if inherit:
            authority = "SAVED_BINDING"
        elif rule.get("require_basis") is True and provided is None:
            _fail("BASIS_REQUIRED", f"target '{target}' needs basis '{original}'")
        else:
            authority = "RULE"
        effective = original

    previous_target = (
        slot.current_target if slot is not None and slot.current_target is not None else original
    )
    is_swap = target != previous_target
    previous_run_id = slot.current_run_id if slot is not None else None

    def decision(action: str, *, previous: str | None = None) -> ReviewSeatDecision:
        return ReviewSeatDecision(
            slot_key, original, target, run_id, action, authority, effective,
            previous if previous is not None else None, is_swap,
        )

    if request.operation == "resume":
        if slot is None:
            _fail("RUN_RECORD_UNAVAILABLE", "cannot resume a seat with no recorded binding")
        if slot.current_run_id != run_id:
            _fail("RUN_BINDING_CONFLICT", f"resume must reuse run '{slot.current_run_id}', not '{run_id}'")
        if slot.binding_state == "pending":
            _fail(
                "RUN_RECORD_UNAVAILABLE",
                "a pending binding must be confirmed by register before resume",
            )
        if slot.binding_state != "bound":
            _fail("RUN_RECORD_UNAVAILABLE", f"unknown binding state '{slot.binding_state}'")
        if not _facts_consistent(
            slot.run, target=target, run_id=run_id,
            activity_id=activity_id, k=k, task_role=task_role, fingerprint=slot_fingerprint,
        ):
            _fail("RUN_RECORD_UNAVAILABLE", f"run '{run_id}' record is missing or inconsistent")
        if slot.run is None or slot.run.active is not False:
            _fail("SEAT_BUSY", f"run '{run_id}' may still be active")
        session = slot.run.session
        if not isinstance(session, str) or not session.strip():
            _fail("REOPEN_DENIED", f"resume of run '{run_id}' needs a recorded conversation_id")
        status = (slot.run.latest_status or "").upper()
        if status in {"", "RUNNING", "QUEUED", "WAITING_QUOTA", "PENDING", "STARTING"}:
            _fail("SEAT_BUSY", f"run '{run_id}' previous turn has not ended")
        return decision("RESUME")

    if slot is None:
        return decision("OPEN")

    if same_run:
        if slot.binding_state == "bound":
            if _facts_consistent(
                slot.run, target=target, run_id=run_id,
                activity_id=activity_id, k=k, task_role=task_role, fingerprint=slot_fingerprint,
            ):
                return decision("REUSE")
            _fail("RUN_RECORD_UNAVAILABLE", f"bound run '{run_id}' record is missing or inconsistent")
        if slot.binding_state == "pending":
            if _facts_consistent(
                slot.run, target=target, run_id=run_id,
                activity_id=activity_id, k=k, task_role=task_role, fingerprint=slot_fingerprint,
            ):
                return decision("FINISH_BINDING")
            if _unstarted(slot.run):
                return decision("RECLAIM", previous=run_id)
            _fail("RUN_RECORD_UNAVAILABLE", f"pending run '{run_id}' cannot be confirmed unstarted")
        _fail("RUN_RECORD_UNAVAILABLE", f"unknown binding state '{slot.binding_state}'")

    if slot.binding_state == "pending":
        if _unstarted(slot.run):
            if slot.current_target != target:
                _fail(
                    "RUN_BINDING_CONFLICT",
                    "a pending placeholder may only be reclaimed by its own target",
                )
            return decision("RECLAIM", previous=slot.current_run_id)
        if _facts_consistent(
            slot.run, target=slot.current_target or target,
            run_id=slot.current_run_id or run_id,
            activity_id=activity_id, k=k, task_role=slot.task_role,
            fingerprint=slot_fingerprint,
        ):
            _fail("RUN_BINDING_CONFLICT", f"pending seat k={k} already owns a complete run")
        _fail("RUN_RECORD_UNAVAILABLE", f"pending seat k={k} record is inconsistent")

    if slot.binding_state != "bound":
        _fail("RUN_RECORD_UNAVAILABLE", f"unknown binding state '{slot.binding_state}'")
    if not _facts_consistent(
        slot.run, target=slot.current_target or target,
        run_id=slot.current_run_id or run_id,
        activity_id=activity_id, k=k, task_role=slot.task_role, fingerprint=slot_fingerprint,
    ):
        _fail("RUN_RECORD_UNAVAILABLE", f"bound seat k={k} record is missing or inconsistent")
    if slot.run is None:
        _fail("RUN_RECORD_UNAVAILABLE", f"bound seat k={k} has no run facts")
    status = (slot.run.latest_status or "").upper()
    if status in SUCCESS_STATUSES:
        _fail("REOPEN_DENIED", f"run '{slot.current_run_id}' already succeeded")
    if status not in TERMINAL_STATUSES:
        _fail("SEAT_BUSY", f"run '{slot.current_run_id}' status '{status or 'unknown'}' is not terminal")
    if slot.run.active is not False:
        _fail("SEAT_BUSY", f"run '{slot.current_run_id}' may still have an active process")
    if target == slot.current_target:
        return decision("REOPEN", previous=slot.current_run_id)
    return decision("REPLACE", previous=slot.current_run_id)


def match_review_seat(
    policy: dict,
    run_data: dict,
    *,
    slot_key: tuple[str | None, int | None] | None = None,
    slot: ReviewSlotState | None = None,
) -> str | None:
    """Return the formal seat a run's evidence satisfies, or None when it cannot."""
    if not isinstance(policy, dict) or not isinstance(run_data, dict):
        raise ValueError("policy and run_data must be objects")
    target = f"{run_data.get('agent') or run_data.get('backend') or ''}/{run_data.get('model') or ''}"
    if target == "/":
        return None
    run_id = run_data.get("run_id")
    if not isinstance(run_id, str) or not run_id.strip():
        run_id = None
    modern = (
        run_data.get("model_config_version") == 2
        or any(key in run_data for key in (
            "review_activity_id", "review_config_fingerprint", "review_snapshot", "review_sequence"))
    )
    request = ReviewSeatRequest(
        operation="recognize",
        target=target,
        run_id=run_id,
        explicit_basis=_basis_seat(run_data),
        quota_fallbacks=run_data.get("quota_fallbacks"),
        record_format="modern" if modern else "legacy",
    )
    try:
        decision = decide_review_seat(policy, slot_key=slot_key, slot=slot, request=request)
    except ValueError as exc:
        if str(exc).startswith("RUN_RECORD_UNAVAILABLE"):
            raise
        return None
    return decision.original_seat
