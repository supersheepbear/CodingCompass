"""Synthetic review-seat facts, dimensions, invariants and event generation.

The module is intentionally independent of production decision code: expectations
come from the review-rulings contract, not from production return values.
"""

from __future__ import annotations

import copy
import random
from dataclasses import dataclass, field

DIMENSIONS = {
    "D": tuple(f"D{i:02d}" for i in range(1, 13)),
    "E": tuple(f"E{i:02d}" for i in range(1, 13)),
    "I": tuple(f"I{i:02d}" for i in range(1, 21)),
    "K": tuple(f"K{i:02d}" for i in range(1, 22)),
}

RULING_CROSS_DIMENSIONS = {
    "pre_review_same_ticket_formal_seat": (
        "pre_reviewer with no --review sequence must not create an activity; "
        "covered by spawn/resume entry, not the registration checker"
    ),
    "resume_running_run": "RUNNING run resume must be refused (K26)",
    "resume_unknown_ended_run": "ended UNKNOWN run resume follows real facts (K27)",
    "resume_legacy_review_run": (
        "legacy group=review run with no sequence resumes without qualification; "
        "covered by spawn/resume entry and K18 evidence"
    ),
}

REQUIRED_DIMENSIONS = DIMENSIONS["D"]
REQUIRED_EVENTS = DIMENSIONS["E"]
REQUIRED_INVARIANTS = tuple(item for item in DIMENSIONS["I"] if item != "I17")
REQUIRED_K = tuple(f"K{i:02d}" for i in range(1, 21))

STRONG = "codex/model-s"
REPLACE_STRONG = "codex/model-f"
SECOND_HOP = "codex/model-n"
THIRD_HOP = "codex/model-o"
EXECUTOR = "opencode/model-d"
NONE_CLASS = "agy/model-x"
OLD_ALIAS = "codex/model-old"

ALL_TARGETS = (
    STRONG,
    REPLACE_STRONG,
    SECOND_HOP,
    THIRD_HOP,
    EXECUTOR,
    NONE_CLASS,
    OLD_ALIAS,
)
ALL_RISKS = ("high", "medium", "low", "structural")
STATUSES = (
    "ERROR",
    "TIMEOUT",
    "INTERRUPTED",
    "SUCCESS",
    "RUNNING",
    "WAITING_QUOTA",
    "QUEUED",
    "UNKNOWN",
)
OPERATIONS = ("register", "resume", "recognize")


def _model(
    role: str, review_class: str, identity: str | None, task_roles: tuple[str, ...]
) -> dict:
    return {
        "channel": "synthetic",
        "effort": "high",
        "role": role,
        "bench": "synthetic",
        "task_roles": list(task_roles),
        "review_class": review_class,
        "review_identity": identity,
        "executor_note_roles": [],
        "network": True,
        "account_tier": None,
        "anonymous_tokens": [],
    }


_REVIEWER = ("reviewer", "roundtable", "investigation")


def build_config(*, lineup: list[str] | None = None) -> dict:
    """Return a valid schema-2 config whose strong/executor seats are synthetic names."""
    high = list(lineup or [STRONG, EXECUTOR])
    models = {
        "model-s": _model("strong seat", "strong", "codex/strong", _REVIEWER),
        "model-f": _model(
            "strong direct replacement", "strong", "codex/strong", _REVIEWER
        ),
        "model-n": _model("strong second hop", "strong", "codex/strong", _REVIEWER),
        "model-o": _model("strong third hop", "strong", "codex/strong", _REVIEWER),
        "model-d": _model("executor seat", "executor", "opencode/exec", _REVIEWER),
        "model-x": _model("none seat", "none", None, ("reviewer",)),
        "model-old": _model(
            "old evidence alias", "executor", "codex/strong", _REVIEWER
        ),
    }
    agents = {
        "codex": {
            "command": "codex",
            "default_model": "model-s",
            "max_parallel": 4,
            "models": {
                k: v
                for k, v in models.items()
                if k in ("model-s", "model-f", "model-n", "model-o", "model-old")
            },
        },
        "opencode": {
            "command": "opencode",
            "default_model": "model-d",
            "max_parallel": 4,
            "models": {"model-d": models["model-d"]},
        },
        "agy": {
            "command": "agy",
            "default_model": "model-x",
            "max_parallel": 4,
            "models": {"model-x": models["model-x"]},
        },
    }
    return {
        "schema_version": 2,
        "roles": {
            "worker": STRONG,
            "worker_hard": STRONG,
            "reviewer": STRONG,
            "round1_reviewers": high,
            "round1_reviewers_medium": high,
            "round1_reviewers_low": high,
            "round1_reviewers_structural": [STRONG, STRONG, EXECUTOR],
            "roundtable": [STRONG, REPLACE_STRONG],
            "fallback_reviewers": [REPLACE_STRONG],
            "strong_models": [STRONG, REPLACE_STRONG, SECOND_HOP, THIRD_HOP],
        },
        "replacement_rules": {
            STRONG: {
                REPLACE_STRONG: {"allowed": True, "require_basis": False},
                SECOND_HOP: {"allowed": True, "require_basis": True},
                THIRD_HOP: {"allowed": True, "require_basis": True},
            },
            REPLACE_STRONG: {
                SECOND_HOP: {"allowed": True, "require_basis": True},
            },
        },
        "task_fallbacks": {"reviewer": [REPLACE_STRONG]},
        "legacy_review_policy": {
            "baseline_sha": "1" * 40,
            "config_fingerprint": "2" * 64,
            "formal_reviewer_fixed": True,
        },
        "repair_policy": {
            "mode": "convergence",
            "hard_cap_rounds": 8,
            "hard_cap_hours": 3,
            "extended_cap_rounds": 16,
            "extended_cap_hours": 6,
            "formal_reviewer_fixed": True,
        },
        "agents": agents,
    }


DIFF_S = "codex/gpt-6.1-sol"
DIFF_F = "codex/gpt-6.2-sol"
DIFF_N = "agy/gemini-4-neon-high"
DIFF_O = "claude/claude-opus-5-5"
DIFF_D = "opencode/relay/deepseek-v4.1-flash-eco"
DIFF_DALT = "opencode/relay/deepseek-v4.1-flash"
DIFF_TARGETS = (DIFF_S, DIFF_F, DIFF_N, DIFF_O, DIFF_D, DIFF_DALT)
DIFF_SOURCES = (DIFF_S, DIFF_F, DIFF_N, DIFF_O, DIFF_D)
DIFF_LINEUPS = {
    "high": [DIFF_S, DIFF_D, DIFF_D, DIFF_D],
    "medium": [DIFF_S, DIFF_D, DIFF_D],
    "low": [DIFF_S, DIFF_D, DIFF_D],
    "structural": [DIFF_S, DIFF_S, DIFF_D, DIFF_D, DIFF_D],
}


def _diff_model(role: str, review_class: str, identity: str) -> dict:
    return _model(role, review_class, identity, _REVIEWER)


def legacy_diff_config() -> dict:
    """Schema-2 config using the real baseline target names and all four lineups."""
    models = {
        "gpt-6.1-sol": _diff_model("baseline strong", "strong", "codex/sol"),
        "gpt-6.2-sol": _diff_model("strong alias", "strong", "codex/sol"),
        "gemini-4-neon-high": _diff_model("neon strong", "strong", "agy/neon"),
        "claude-opus-5-5": _diff_model("opus strong", "strong", "claude/opus"),
        "relay/deepseek-v4.1-flash-eco": _diff_model(
            "deepseek eco executor", "executor", "opencode/deepseek"
        ),
        "relay/deepseek-v4.1-flash": _diff_model(
            "deepseek executor", "executor", "opencode/deepseek"
        ),
    }
    return {
        "schema_version": 2,
        "roles": {
            "worker": DIFF_S,
            "worker_hard": DIFF_S,
            "reviewer": DIFF_S,
            "round1_reviewers": list(DIFF_LINEUPS["high"]),
            "round1_reviewers_medium": list(DIFF_LINEUPS["medium"]),
            "round1_reviewers_low": list(DIFF_LINEUPS["low"]),
            "round1_reviewers_structural": list(DIFF_LINEUPS["structural"]),
            "strong_models": [DIFF_S, DIFF_F, DIFF_N, DIFF_O],
            "fallback_reviewers": [DIFF_S, DIFF_F, DIFF_N, DIFF_O],
            "seat_fallbacks": {
                DIFF_S: [DIFF_F, DIFF_N, DIFF_O],
                DIFF_D: [DIFF_F, DIFF_N, DIFF_O],
            },
        },
        "replacement_rules": {
            DIFF_S: {
                DIFF_F: {"allowed": True, "require_basis": False},
                DIFF_N: {"allowed": True, "require_basis": True},
                DIFF_O: {"allowed": True, "require_basis": True},
            },
        },
        "task_fallbacks": {"reviewer": [DIFF_F]},
        "legacy_review_policy": {
            "baseline_sha": "1" * 40,
            "config_fingerprint": "2" * 64,
            "formal_reviewer_fixed": True,
        },
        "repair_policy": {
            "mode": "convergence",
            "hard_cap_rounds": 8,
            "hard_cap_hours": 3,
            "extended_cap_rounds": 16,
            "extended_cap_hours": 6,
            "formal_reviewer_fixed": True,
        },
        "agents": {
            "codex": {
                "command": "codex",
                "default_model": "gpt-6.1-sol",
                "max_parallel": 4,
                "models": {
                    "gpt-6.1-sol": models["gpt-6.1-sol"],
                    "gpt-6.2-sol": models["gpt-6.2-sol"],
                },
            },
            "agy": {
                "command": "agy",
                "default_model": "gemini-4-neon-high",
                "max_parallel": 4,
                "models": {"gemini-4-neon-high": models["gemini-4-neon-high"]},
            },
            "claude": {
                "command": "claude",
                "default_model": "claude-opus-5-5",
                "max_parallel": 4,
                "models": {"claude-opus-5-5": models["claude-opus-5-5"]},
            },
            "opencode": {
                "command": "opencode",
                "default_model": "relay/deepseek-v4.1-flash-eco",
                "max_parallel": 4,
                "models": {
                    "relay/deepseek-v4.1-flash-eco": models[
                        "relay/deepseek-v4.1-flash-eco"
                    ],
                    "relay/deepseek-v4.1-flash": models["relay/deepseek-v4.1-flash"],
                },
            },
        },
    }


def traits(target: str) -> dict:
    agent, model = target.split("/", 1)
    return build_config()["agents"][agent]["models"][model]


def qualified(target: str) -> bool:
    info = traits(target) if target in ALL_TARGETS else {}
    return info.get("review_class") not in (None, "none") and "reviewer" in info.get(
        "task_roles", []
    )


def is_strong(target: str) -> bool:
    return traits(target)["review_class"] == "strong"


@dataclass
class ReferenceSeat:
    """Minimal independent facts: original seat, current binding and history."""

    original_seat: str
    current_target: str
    current_run_id: str
    binding_state: str = "bound"
    saved_basis: str | None = None
    status: str | None = None
    active: bool | None = False
    resume_allowed: bool | None = False
    record_conflict: bool = False
    attempts: list[dict] = field(default_factory=list)
    history: list[dict] = field(default_factory=list)

    def apply(
        self, target: str, run_id: str, action: str, saved_basis: str | None = None
    ) -> None:
        self.current_target = target
        self.current_run_id = run_id
        self.binding_state = "bound"
        self.saved_basis = saved_basis
        self.status = "RUNNING"
        self.active = True
        self.resume_allowed = None
        self.history.append({"action": action, "target": target, "run_id": run_id})


@dataclass
class Event:
    kind: str
    target: str | None = None
    basis: str | None = None
    run_id: str | None = None
    status: str | None = None
    verdict: str | None = None
    operation: str = "register"
    config: dict | None = None
    fault: str | None = None
    risk: str = "high"
    k: int = 1
    m: int = 2
    quota_from: str | None = None
    activity: str | None = None
    active_unknown: bool = False

    def as_dict(self) -> dict:
        return {key: value for key, value in self.__dict__.items() if value is not None}


def _rule(config: dict, seat: str, target: str) -> dict | None:
    mapping = config.get("replacement_rules", {}).get(seat, {})
    rule = mapping.get(target)
    return rule if isinstance(rule, dict) else None


def _lineup(config: dict, risk: str = "high") -> list[str]:
    key = {
        "high": "round1_reviewers",
        "medium": "round1_reviewers_medium",
        "low": "round1_reviewers_low",
        "structural": "round1_reviewers_structural",
    }[risk]
    return list(config.get("roles", {}).get(key) or [])


def _policy_targets(config: dict) -> set[str]:
    """Targets the snapshot can know, including identity-compatible peers."""
    targets = set(_lineup(config))
    for mapping in (config.get("replacement_rules") or {}).values():
        if isinstance(mapping, dict):
            targets.update(mapping)
    identities = {traits(target)["review_identity"] for target in targets}
    for target in ALL_TARGETS:
        if traits(target)["review_identity"] in identities:
            targets.add(target)
    return targets


def _replacement_allowed(
    config: dict, original: str, target: str, basis: str | None
) -> str | None:
    """Return an error code when the replacement is not authorised, else None."""
    if target == original:
        return None
    if not qualified(target):
        return "TARGET_UNQUALIFIED"
    if is_strong(original) and not is_strong(target):
        return "STRONG_SEAT_REQUIRED"
    rule = _rule(config, original, target)
    if rule is None or rule.get("allowed") is not True:
        return "REPLACEMENT_DENIED"
    if rule.get("require_basis") is True and basis is None:
        return "BASIS_REQUIRED"
    return None


def _unique(items: list[str]) -> list[str]:
    return list(dict.fromkeys(items))


def _empty_slot_auth(
    config: dict,
    target: str,
    explicit: str | None,
    quota: str | None,
    lineup: list[str],
) -> dict:
    basis = explicit
    if basis is None and target not in lineup and quota is not None and quota in lineup:
        basis = quota
    if basis is not None:
        if basis not in lineup:
            return {"allowed": False, "error": "REPLACEMENT_DENIED"}
        error = _replacement_allowed(config, basis, target, basis)
        if error is not None:
            return {"allowed": False, "error": error}
        return {
            "allowed": True,
            "action": "OPEN",
            "original": basis,
            "effective_basis": basis if basis != target else None,
            "is_swap": basis != target,
        }
    if target in lineup:
        if not qualified(target):
            return {"allowed": False, "error": "TARGET_UNQUALIFIED"}
        return {
            "allowed": True,
            "action": "OPEN",
            "original": target,
            "effective_basis": None,
            "is_swap": False,
        }
    candidates = _unique(
        [
            item
            for item in lineup
            if (_rule(config, item, target) or {}).get("allowed") is True
            and (_rule(config, item, target) or {}).get("require_basis") is False
        ]
    )
    if len(candidates) == 1:
        error = _replacement_allowed(config, candidates[0], target, None)
        if error is not None:
            return {"allowed": False, "error": error}
        return {
            "allowed": True,
            "action": "OPEN",
            "original": candidates[0],
            "effective_basis": candidates[0] if candidates[0] != target else None,
            "is_swap": candidates[0] != target,
        }
    if len(candidates) > 1:
        return {"allowed": False, "error": "SEAT_AMBIGUOUS"}
    required = _unique(
        [
            item
            for item in lineup
            if (_rule(config, item, target) or {}).get("allowed") is True
            and (_rule(config, item, target) or {}).get("require_basis") is True
        ]
    )
    if required:
        return {"allowed": False, "error": "BASIS_REQUIRED"}
    return {"allowed": False, "error": "REPLACEMENT_DENIED"}


def _decide_expected(
    config: dict, seat: ReferenceSeat | None, event: Event, risk: str = "high"
) -> dict:
    """Compute the expected bind/deny result from the rulings, independent of production."""
    target = event.target or ""
    explicit = event.basis
    quota = event.quota_from
    if target not in _policy_targets(config):
        return {"allowed": False, "error": "TARGET_UNQUALIFIED"}
    if (
        seat is not None
        and seat.record_conflict
        and event.run_id == seat.current_run_id
        and event.operation != "recognize"
    ):
        return {"allowed": False, "error": "RUN_RECORD_UNAVAILABLE"}
    if event.operation == "recognize":
        if seat is not None and (
            target == seat.original_seat or seat.current_target == target
        ):
            return {
                "allowed": True,
                "action": "RECOGNIZE",
                "original": seat.original_seat,
            }
        return {"allowed": False, "error": "RUN_RECORD_UNAVAILABLE"}
    lineup = _lineup(config, risk)
    if seat is None:
        auth = _empty_slot_auth(config, target, explicit, quota, lineup)
        if not auth.get("allowed"):
            return auth
        if event.operation == "resume":
            return {"allowed": False, "error": "RUN_RECORD_UNAVAILABLE"}
        return auth
    original = seat.original_seat
    if seat.binding_state == "pending" and event.operation == "resume":
        return {"allowed": False, "error": "RUN_RECORD_UNAVAILABLE"}
    same_run = event.run_id == seat.current_run_id
    if same_run:
        if target != seat.current_target:
            return {"allowed": False, "error": "RUN_BINDING_CONFLICT"}
        if explicit is not None and explicit != original:
            return {"allowed": False, "error": "BASIS_MISMATCH"}
        if target != original:
            inherit = seat.saved_basis == original and seat.current_target == target
            rule = _rule(config, original, target)
            needs_basis = isinstance(rule, dict) and rule.get("require_basis") is True
            quota_counts = quota is not None and quota in (
                original,
                seat.current_target,
            )
            evidence = (
                explicit if explicit is not None else (quota if quota_counts else None)
            )
            if (
                rule is None
                or rule.get("allowed") is not True
                or not qualified(target)
                or (is_strong(original) and not is_strong(target))
            ):
                error = _replacement_allowed(config, original, target, evidence)
                if error is not None and not inherit:
                    return {"allowed": False, "error": error}
            elif needs_basis and evidence is None and not inherit:
                return {"allowed": False, "error": "BASIS_REQUIRED"}
        if event.operation == "resume":
            if seat.active is not False:
                return {"allowed": False, "error": "SEAT_BUSY"}
            if (seat.status or "").upper() in (
                "",
                "RUNNING",
                "QUEUED",
                "WAITING_QUOTA",
                "PENDING",
                "STARTING",
            ):
                return {"allowed": False, "error": "SEAT_BUSY"}
            return {
                "allowed": True,
                "action": "RESUME",
                "original": original,
                "is_swap": False,
            }
        if seat.binding_state == "pending":
            return {
                "allowed": True,
                "action": "FINISH_BINDING",
                "original": original,
                "is_swap": False,
            }
        return {
            "allowed": True,
            "action": "REUSE",
            "original": original,
            "is_swap": False,
        }
    if explicit is not None and explicit != original:
        return {"allowed": False, "error": "BASIS_MISMATCH"}
    if target != original:
        inherit = seat.saved_basis == original and seat.current_target == target
        rule = _rule(config, original, target)
        needs_basis = isinstance(rule, dict) and rule.get("require_basis") is True
        quota_counts = quota is not None and quota in (original, seat.current_target)
        evidence = (
            explicit if explicit is not None else (quota if quota_counts else None)
        )
        if (
            rule is None
            or rule.get("allowed") is not True
            or not qualified(target)
            or (is_strong(original) and not is_strong(target))
        ):
            error = _replacement_allowed(config, original, target, evidence)
            if error is not None and not inherit:
                return {"allowed": False, "error": error}
        elif needs_basis and evidence is None and not inherit:
            return {"allowed": False, "error": "BASIS_REQUIRED"}
    if event.operation == "resume":
        if seat.current_run_id != event.run_id:
            return {"allowed": False, "error": "RUN_BINDING_CONFLICT"}
        if seat.active is not False:
            return {"allowed": False, "error": "SEAT_BUSY"}
        if (seat.status or "").upper() in (
            "",
            "RUNNING",
            "QUEUED",
            "WAITING_QUOTA",
            "PENDING",
            "STARTING",
        ):
            return {"allowed": False, "error": "SEAT_BUSY"}
        return {
            "allowed": True,
            "action": "RESUME",
            "original": original,
            "is_swap": False,
        }
    if seat.binding_state == "pending":
        if target != seat.current_target:
            return {"allowed": False, "error": "RUN_BINDING_CONFLICT"}
        if event.run_id == seat.current_run_id:
            return {
                "allowed": True,
                "action": "FINISH_BINDING",
                "original": original,
                "is_swap": False,
            }
        return {
            "allowed": True,
            "action": "RECLAIM",
            "original": original,
            "is_swap": False,
        }
    if seat.status == "SUCCESS":
        return {"allowed": False, "error": "REOPEN_DENIED"}
    if (
        seat.status not in ("ERROR", "TIMEOUT", "INTERRUPTED")
        or seat.active is not False
    ):
        return {"allowed": False, "error": "SEAT_BUSY"}
    action = "REOPEN" if target == seat.current_target else "REPLACE"
    effective = None if target == original else original
    return {
        "allowed": True,
        "action": action,
        "original": original,
        "effective_basis": effective,
        "is_swap": target != seat.current_target,
    }


def _denial_reasons(
    config: dict, seat: ReferenceSeat | None, event: Event, risk: str
) -> set[str]:
    """Return every rejection reason that holds for this step, not only the first."""
    reasons: set[str] = set()
    target = event.target or ""
    explicit = event.basis
    quota = event.quota_from
    lineup = _lineup(config, risk)
    if target not in _policy_targets(config):
        reasons.add("TARGET_UNQUALIFIED")
        return reasons
    if seat is None:
        if event.operation == "resume":
            reasons.add("RUN_RECORD_UNAVAILABLE")
        basis = explicit
        if (
            basis is None
            and target not in lineup
            and quota is not None
            and quota in lineup
        ):
            basis = quota
        if basis is not None:
            if basis not in lineup:
                reasons.add("REPLACEMENT_DENIED")
            else:
                if not qualified(target):
                    reasons.add("TARGET_UNQUALIFIED")
                if is_strong(basis) and not is_strong(target):
                    reasons.add("STRONG_SEAT_REQUIRED")
                rule = _rule(config, basis, target)
                if rule is None or rule.get("allowed") is not True:
                    reasons.add("REPLACEMENT_DENIED")
                elif rule.get("require_basis") is True and explicit is None:
                    reasons.add("BASIS_REQUIRED")
        elif target in lineup:
            if not qualified(target):
                reasons.add("TARGET_UNQUALIFIED")
        else:
            candidates = _unique(
                [
                    item
                    for item in lineup
                    if (_rule(config, item, target) or {}).get("allowed") is True
                    and (_rule(config, item, target) or {}).get("require_basis")
                    is False
                ]
            )
            if len(candidates) > 1:
                reasons.add("SEAT_AMBIGUOUS")
            elif candidates:
                if not qualified(target):
                    reasons.add("TARGET_UNQUALIFIED")
                if is_strong(candidates[0]) and not is_strong(target):
                    reasons.add("STRONG_SEAT_REQUIRED")
            else:
                required = _unique(
                    [
                        item
                        for item in lineup
                        if (_rule(config, item, target) or {}).get("allowed") is True
                        and (_rule(config, item, target) or {}).get("require_basis")
                        is True
                    ]
                )
                reasons.add("BASIS_REQUIRED" if required else "REPLACEMENT_DENIED")
    else:
        original = seat.original_seat
        same_run = event.run_id == seat.current_run_id
        if seat.record_conflict and same_run:
            reasons.add("RUN_RECORD_UNAVAILABLE")
        if seat.binding_state == "pending" and event.operation == "resume":
            reasons.add("RUN_RECORD_UNAVAILABLE")
        if same_run and target != seat.current_target:
            reasons.add("RUN_BINDING_CONFLICT")
        if event.operation == "resume":
            if seat.current_run_id != event.run_id:
                reasons.add("RUN_BINDING_CONFLICT")
            if seat.active is not False:
                reasons.add("SEAT_BUSY")
            if (seat.status or "").upper() in (
                "",
                "RUNNING",
                "QUEUED",
                "WAITING_QUOTA",
                "PENDING",
                "STARTING",
            ):
                reasons.add("SEAT_BUSY")
        elif seat.binding_state == "pending":
            if target != seat.current_target:
                reasons.add("RUN_BINDING_CONFLICT")
        elif seat.status == "SUCCESS":
            reasons.add("REOPEN_DENIED")
        elif (
            seat.status not in ("ERROR", "TIMEOUT", "INTERRUPTED")
            or seat.active is not False
        ):
            reasons.add("SEAT_BUSY")
        if explicit is not None and explicit != original:
            reasons.add("BASIS_MISMATCH")
        if target != original:
            inherit = seat.saved_basis == original and seat.current_target == target
            rule = _rule(config, original, target)
            needs_basis = isinstance(rule, dict) and rule.get("require_basis") is True
            quota_counts = quota is not None and quota in (
                original,
                seat.current_target,
            )
            evidence = (
                explicit if explicit is not None else (quota if quota_counts else None)
            )
            if needs_basis and evidence is None and not inherit:
                reasons.add("BASIS_REQUIRED")
            if rule is None or rule.get("allowed") is not True:
                reasons.add("REPLACEMENT_DENIED")
            if is_strong(original) and not is_strong(target):
                reasons.add("STRONG_SEAT_REQUIRED")
            if not qualified(target):
                reasons.add("TARGET_UNQUALIFIED")
    return reasons


def expected_outcome(
    config: dict, seat: ReferenceSeat | None, event: Event, risk: str = "high"
) -> dict:
    """Return the primary expected result plus all valid rejection reasons."""
    outcome = _decide_expected(config, seat, event, risk)
    if not outcome.get("allowed"):
        reasons = _denial_reasons(config, seat, event, risk)
        if outcome.get("error") is not None:
            reasons.add(outcome["error"])
        if event.fault:
            reasons.add("WRITE_FAILED")
        outcome = dict(outcome)
        outcome["valid_errors"] = frozenset(reasons)
    return outcome


def invariant_violations(
    event: Event,
    expected: dict,
    observed: dict | None,
    error_code: str | None,
    before: dict | None = None,
    registered: bool = False,
) -> list[tuple[str, str]]:
    """Compare an observed registration with independent expectations."""
    problems: list[tuple[str, str]] = []
    if expected.get("allowed"):
        if observed is None:
            problems.append(
                (
                    "I19",
                    f"expected {expected['action']} but registration failed: {error_code}",
                )
            )
            return problems
        if observed.get("original_seat") not in (None, expected.get("original")):
            problems.append(
                (
                    "I01",
                    f"original seat {observed.get('original_seat')} != {expected.get('original')}",
                )
            )
        if observed.get("target") != event.target:
            problems.append(
                ("I02", f"current target {observed.get('target')} != {event.target}")
            )
        action = observed.get("action")
        if action is not None and action != expected.get("action"):
            problems.append(("I19", f"action {action} != {expected.get('action')}"))
        if observed.get("run_id") != event.run_id:
            problems.append(("I19", f"run {observed.get('run_id')} != {event.run_id}"))
        if before is not None:
            old_attempts = before.get("attempts") or []
            new_attempts = observed.get("attempts") or []
            if action in ("OPEN", "REOPEN", "REPLACE", "RECLAIM"):
                if len(new_attempts) != len(old_attempts) + 1:
                    problems.append(
                        ("I11", f"attempts {len(old_attempts)} -> {len(new_attempts)}")
                    )
                if new_attempts and new_attempts[-1].get("run_id") != event.run_id:
                    problems.append(
                        (
                            "I11",
                            f"last attempt run {new_attempts[-1].get('run_id')} != {event.run_id}",
                        )
                    )
            elif action in ("REUSE", "FINISH_BINDING", "RESUME") and len(
                new_attempts
            ) != len(old_attempts):
                problems.append(
                    (
                        "I11",
                        f"attempts changed on {action}: {len(old_attempts)} -> {len(new_attempts)}",
                    )
                )
        problems.extend(is_swap_violations(event, expected, observed))
    else:
        if registered:
            problems.append(
                (
                    "I10",
                    (
                        "expected denial but registration succeeded with run "
                        + str(observed.get("run_id") if observed else None)
                    ),
                )
            )
        elif observed is not None and observed.get("changed"):
            problems.append(
                ("I10", f"denied request changed binding to {observed.get('target')}")
            )
        valid_errors = expected.get("valid_errors") or frozenset(
            {expected.get("error")}
        )
        if error_code is not None and error_code not in valid_errors:
            problems.append(
                (
                    "I12",
                    f"error {error_code} not in {sorted(str(item) for item in valid_errors)}",
                )
            )
    return problems


def is_swap_violations(
    event: Event, expected: dict, observed: dict
) -> list[tuple[str, str]]:
    value = observed.get("is_swap")
    if (
        value is not None
        and expected.get("action") in ("REOPEN", "REPLACE", "OPEN")
        and bool(value) != bool(expected.get("is_swap"))
    ):
        return [("I15", f"is_swap {value} != {expected.get('is_swap')}")]
    return []


def generate_events(seed: int, count: int) -> list[Event]:
    """Generate a reproducible mix that actually varies the D dimensions."""
    rng = random.Random(seed)
    risk = ALL_RISKS[seed % len(ALL_RISKS)]
    result_events: list[Event] = []
    issued: list[str] = []
    run_targets: dict[str, str] = {}
    run_status: dict[str, str] = {}
    last_run: str | None = None
    for index in range(count):
        run_id = f"r{seed}-{index}"
        choice = rng.random()
        if index == 0:
            issued.append(run_id)
            run_targets[run_id] = STRONG
            last_run = run_id
            result_events.append(
                Event("open", target=STRONG, run_id=run_id, risk=risk, k=1, m=3)
            )
            continue
        if choice < 0.12:
            result_events.append(Event("config", config=build_config()))
            activity = f"act-new-{seed}-{index}"
            result_events.append(Event("new_activity", activity=activity, risk=risk))
            issued.append(run_id)
            run_targets[run_id] = STRONG
            result_events.append(
                Event(
                    "open",
                    target=STRONG,
                    run_id=run_id,
                    risk=risk,
                    k=1,
                    m=3,
                    activity=activity,
                )
            )
            last_run = run_id
            continue
        if choice < 0.19:
            target = rng.choice((REPLACE_STRONG, SECOND_HOP, THIRD_HOP))
            issued.append(run_id)
            run_targets[run_id] = target
            result_events.append(
                Event(
                    "open",
                    target=target,
                    run_id=run_id,
                    risk=risk,
                    k=1,
                    m=3,
                    fault="write_after",
                )
            )
            result_events.append(
                Event(
                    "open",
                    target=target,
                    run_id=run_id,
                    risk=risk,
                    k=1,
                    m=3,
                    operation="resume",
                )
            )
            last_run = run_id
            continue
        k = rng.choice((1, 1, 2))
        if choice < 0.58 or not issued:
            target = rng.choice(ALL_TARGETS)
            if (
                last_run is not None
                and run_status.get(last_run) in ("ERROR", "TIMEOUT", "INTERRUPTED")
                and rng.random() < 0.5
            ):
                target = run_targets.get(last_run, target)
            mode = rng.choice((0, 1, 2, 3, 4, 5))
            basis = None
            quota_from = None
            if mode == 1:
                basis = STRONG
            elif mode == 2:
                quota_from = STRONG
                target = rng.choice((REPLACE_STRONG, SECOND_HOP, THIRD_HOP))
            elif mode == 3:
                quota_from = REPLACE_STRONG
                target = rng.choice((REPLACE_STRONG, SECOND_HOP, THIRD_HOP))
            elif mode == 4:
                basis = STRONG
                quota_from = REPLACE_STRONG
                target = rng.choice((REPLACE_STRONG, SECOND_HOP, THIRD_HOP))
            elif mode == 5:
                basis = rng.choice((STRONG, REPLACE_STRONG, SECOND_HOP))
            issued.append(run_id)
            run_targets[run_id] = target
            result_events.append(
                Event(
                    "open",
                    target=target,
                    basis=basis,
                    quota_from=quota_from,
                    run_id=run_id,
                    risk=risk,
                    k=k,
                    m=3,
                )
            )
            last_run = run_id
        elif choice < 0.83 and issued:
            chosen = rng.choice(issued)
            status = rng.choice(STATUSES)
            run_status[chosen] = status
            last_run = chosen
            result_events.append(
                Event(
                    "result",
                    run_id=chosen,
                    status=status,
                    verdict=rng.choice(
                        ("PASS", "FAIL", None),
                    ),
                    active_unknown=rng.random() < 0.15,
                )
            )
        elif issued:
            chosen = rng.choice(issued)
            target = run_targets.get(chosen, STRONG)
            result_events.append(
                Event(
                    "open",
                    target=target,
                    run_id=chosen,
                    risk=risk,
                    k=k,
                    m=3,
                    operation="resume",
                )
            )
    return result_events


def fixed_cases() -> list[tuple[str, list[Event]]]:
    """The K-case core combinations from the card, in event form."""
    s1, f1, n1, o1, d1 = "ks", "kf", "kn", "ko", "kd"
    return [
        (
            "K01",
            [
                Event("open", target=STRONG, run_id=s1),
                Event("result", run_id=s1, status="ERROR"),
                Event("open", target=EXECUTOR, basis=STRONG, run_id=d1),
            ],
        ),
        (
            "K02",
            [
                Event("open", target=STRONG, run_id=s1),
                Event("result", run_id=s1, status="ERROR"),
                Event("open", target=REPLACE_STRONG, basis=STRONG, run_id=f1),
                Event("result", run_id=f1, status="ERROR"),
                Event("open", target=SECOND_HOP, basis=STRONG, run_id=n1),
                Event("result", run_id=n1, status="ERROR"),
                Event("open", target=THIRD_HOP, basis=STRONG, run_id=o1),
            ],
        ),
        (
            "K03",
            [
                Event("open", target=STRONG, run_id=s1),
                Event("result", run_id=s1, status="ERROR"),
                Event("open", target=REPLACE_STRONG, run_id=f1),
            ],
        ),
        (
            "K04",
            [
                Event("open", target=STRONG, run_id=s1),
                Event("result", run_id=s1, status="ERROR"),
                Event("open", target=SECOND_HOP, basis=STRONG, run_id=n1),
                Event("result", run_id=n1, status="ERROR"),
                Event("open", target=SECOND_HOP, run_id="n2"),
                Event("open", target=EXECUTOR, basis=STRONG, run_id=d1),
            ],
        ),
        (
            "K05",
            [
                Event("open", target=EXECUTOR, basis=STRONG, run_id=d1),
                Event("open", target=EXECUTOR, run_id="d2"),
            ],
        ),
        (
            "K06",
            [
                Event("config", config=_identity_config()),
                Event("open", target=REPLACE_STRONG, run_id=f1),
                Event("open", target=SECOND_HOP, run_id=n1),
            ],
        ),
        (
            "K07",
            [
                Event("open", target=STRONG, run_id=s1),
                Event("result", run_id=s1, status="ERROR"),
                Event("open", target=STRONG, run_id=s1),
                Event("result", run_id=s1, status="TIMEOUT"),
                Event("open", target=STRONG, run_id=s1),
                Event("result", run_id=s1, status="INTERRUPTED"),
                Event("open", target=STRONG, run_id=s1),
                Event("result", run_id=s1, status="SUCCESS", verdict="PASS"),
                Event("open", target=STRONG, run_id="s2"),
            ],
        ),
        (
            "K08",
            [
                Event("open", target=STRONG, run_id=s1),
                Event("result", run_id=s1, status="SUCCESS", verdict="FAIL"),
                Event("open", target=STRONG, run_id="s2"),
            ],
        ),
        (
            "K09",
            [
                Event("open", target=STRONG, run_id=s1),
                Event("result", run_id=s1, status="ERROR"),
                Event("open", target=STRONG, run_id=s1),
                Event("open", target=STRONG, run_id="s2"),
            ],
        ),
        (
            "K10",
            [
                Event("open", target=STRONG, run_id=s1),
                Event("result", run_id=s1, status="ERROR"),
                Event(
                    "open",
                    target=REPLACE_STRONG,
                    basis=STRONG,
                    run_id="f1",
                    fault="write_after",
                ),
                Event("delete_run", run_id="f1"),
                Event("open", target=REPLACE_STRONG, run_id="f2"),
            ],
        ),
        (
            "K11",
            [
                Event("open", target=STRONG, run_id=s1),
                Event("result", run_id=s1, status="ERROR"),
                Event("open", target=REPLACE_STRONG, run_id="f1", fault="write_before"),
                Event("open", target=REPLACE_STRONG, run_id="f1"),
                Event("result", run_id="f1", status="ERROR"),
                Event("open", target=REPLACE_STRONG, run_id="f2", fault="write_after"),
                Event("open", target=REPLACE_STRONG, run_id="f2"),
            ],
        ),
        (
            "K12",
            [
                Event("open", target=STRONG, run_id=s1),
                Event("corrupt_run", run_id=s1, target=REPLACE_STRONG),
                Event("open", target=STRONG, run_id=s1),
            ],
        ),
        (
            "K14",
            [
                Event("open", target=STRONG, run_id=s1),
                Event("result", run_id=s1, status="ERROR"),
                Event("config", config=_changed_config()),
                Event("open", target=REPLACE_STRONG, basis=STRONG, run_id=f1),
            ],
        ),
        (
            "K16",
            [
                Event("open", target=STRONG, run_id=s1),
                Event("result", run_id=s1, status="ERROR"),
                Event("open", target=REPLACE_STRONG, basis=STRONG, run_id=f1),
                Event("open", target=REPLACE_STRONG, run_id="f2"),
                Event("result", run_id="f2", status="ERROR"),
                Event("open", target=STRONG, run_id="s2"),
            ],
        ),
        (
            "K19",
            [
                Event("open", target=STRONG, run_id=s1),
                Event("result", run_id=s1, status="SUCCESS", verdict="FAIL"),
                Event("open", target=STRONG, run_id=s1, operation="resume"),
                Event("result", run_id=s1, status="ERROR"),
                Event("open", target=REPLACE_STRONG, run_id=f1),
                Event("result", run_id=f1, status="SUCCESS", verdict="PASS"),
            ],
        ),
        (
            "K23",
            [
                Event("open", target=STRONG, run_id=s1),
                Event("result", run_id=s1, status="ERROR"),
                Event("open", target=SECOND_HOP, basis=STRONG, run_id=n1),
                Event("result", run_id=n1, status="ERROR"),
                Event("open", target=THIRD_HOP, run_id=o1),
            ],
        ),
        (
            "K24",
            [
                Event("open", target=STRONG, run_id=s1),
                Event("result", run_id=s1, status="ERROR"),
                Event("open", target=REPLACE_STRONG, quota_from=STRONG, run_id=f1),
                Event("result", run_id=f1, status="TIMEOUT"),
                Event("open", target=SECOND_HOP, quota_from=REPLACE_STRONG, run_id=n1),
                Event("result", run_id=n1, status="INTERRUPTED"),
                Event("open", target=THIRD_HOP, quota_from=SECOND_HOP, run_id=o1),
            ],
        ),
        (
            "K25",
            [
                Event("open", target=STRONG, run_id=s1, fault="write_after"),
                Event("open", target=STRONG, run_id=s1, operation="resume"),
            ],
        ),
        (
            "K26",
            [
                Event("open", target=STRONG, run_id=s1),
                Event("open", target=STRONG, run_id=s1, operation="resume"),
            ],
        ),
        (
            "K27",
            [
                Event("open", target=STRONG, run_id=s1),
                Event("result", run_id=s1, status="UNKNOWN"),
                Event("open", target=STRONG, run_id=s1, operation="resume"),
            ],
        ),
    ]


def _quota_config() -> dict:
    config = copy.deepcopy(build_config())
    config["replacement_rules"][STRONG] = {
        REPLACE_STRONG: {"allowed": True, "require_basis": False},
        SECOND_HOP: {"allowed": True, "require_basis": False},
        THIRD_HOP: {"allowed": True, "require_basis": True},
    }
    return config


def _changed_config() -> dict:
    config = copy.deepcopy(build_config())
    config["replacement_rules"][STRONG] = {}
    return config


def _identity_config() -> dict:
    config = copy.deepcopy(build_config())
    config["replacement_rules"][STRONG] = {
        REPLACE_STRONG: {"allowed": True, "require_basis": True},
        SECOND_HOP: {"allowed": False, "require_basis": True},
    }
    return config


def not_connected_cases() -> dict[str, str]:
    return {
        "K21": "batch->runner handoff belongs to integrated scope",
    }


class Coverage:
    """Counts only states actually read back or events actually observed."""

    FIELDS = (
        "configured",
        "attempted",
        "observed",
        "rejected",
        "construct_failed",
        "not_connected",
    )

    def __init__(self) -> None:
        self.rows: dict[str, dict[str, int]] = {}
        self.dimensions: dict[str, int] = {key: 0 for key in DIMENSIONS["D"]}
        self.values: dict[str, dict[str, int]] = {key: {} for key in DIMENSIONS["D"]}
        self.events: dict[str, int] = {key: 0 for key in DIMENSIONS["E"]}
        self.invariants: dict[str, int] = {key: 0 for key in DIMENSIONS["I"]}

    def bump(self, row: str, field_name: str) -> None:
        data = self.rows.setdefault(row, {name: 0 for name in self.FIELDS})
        data[field_name] += 1

    def observe_invariants(self, invariant: str) -> None:
        self.invariants[invariant] = self.invariants.get(invariant, 0) + 1

    def observe_dimension(self, dimension: str, value: object) -> None:
        self.dimensions[dimension] += 1
        bucket = self.values.setdefault(dimension, {})
        bucket[str(value)] = bucket.get(str(value), 0) + 1

    def observe_contract(self, steps: list[dict]) -> None:
        for step in steps:
            for dimension, values in (step.get("dims") or {}).items():
                for value in values:
                    self.observe_dimension(dimension, value)
            for event_id in step.get("events") or []:
                self.events[event_id] += 1
            for invariant_id in step.get("invariants") or []:
                self.invariants[invariant_id] += 1

    def as_dict(self) -> dict:
        return {
            "rows": self.rows,
            "dimensions": self.dimensions,
            "values": self.values,
            "events": self.events,
            "invariants": self.invariants,
        }

    def record_steps(self, case_id: str, steps: list[dict]) -> None:
        for step in steps:
            if (step.get("event") or {}).get("kind") != "open":
                continue
            self.bump(case_id, "attempted")
            if step.get("error"):
                self.bump(case_id, "rejected")
            if step.get("observed"):
                self.bump(case_id, "observed")

    def must_combination(
        self, case_id: str, observed: bool, construct_failed: bool = False
    ) -> None:
        if construct_failed:
            self.bump(case_id, "construct_failed")
        elif observed:
            self.bump(case_id, "observed")
        else:
            self.bump(case_id, "not_connected")

    def missing(self) -> list[str]:
        missing = [
            key for key in REQUIRED_DIMENSIONS if self.dimensions.get(key, 0) == 0
        ]
        missing.extend(key for key in REQUIRED_EVENTS if self.events.get(key, 0) == 0)
        missing.extend(
            key for key in REQUIRED_INVARIANTS if self.invariants.get(key, 0) == 0
        )
        missing.extend(
            row
            for row in REQUIRED_K
            if self.rows.get(row, {}).get("configured", 0) > 0
            and self.rows.get(row, {}).get("not_connected", 0) == 0
            and self.rows.get(row, {}).get("attempted", 0) == 0
            and self.rows.get(row, {}).get("observed", 0) == 0
        )
        return missing
