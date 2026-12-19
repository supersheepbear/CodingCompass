"""Synthetic model-policy configuration inputs used by fast tests."""

from __future__ import annotations


def _model(role: str, task_roles, review_class: str, identity: str | None, *,
           note_roles=None, tier=None, tokens=None, effort: str = "high") -> dict:
    return {
        "channel": "synthetic",
        "effort": effort,
        "role": role,
        "bench": "synthetic",
        "task_roles": list(task_roles),
        "review_class": review_class,
        "review_identity": identity,
        "executor_note_roles": list(note_roles or []),
        "network": True,
        "account_tier": tier,
        "anonymous_tokens": list(tokens or []),
    }


def build_model_config() -> dict:
    """Return a valid schema-2 configuration built only from synthetic targets."""
    codex_a = _model(
        "strong worker and reviewer",
        ("worker", "worker_hard", "card_writer", "pre_reviewer", "reviewer",
         "architecture_reviewer", "roundtable", "investigation", "smoke",
         "repair_diagnose", "repair_synthesis"),
        "strong", "codex/strong",
    )
    codex_b = _model(
        "strong reviewer and card writer",
        ("card_writer", "reviewer", "architecture_reviewer", "roundtable",
         "investigation"),
        "strong", "codex/strong",
    )
    codex_old = _model("old evidence alias", ("reviewer",), "executor", "codex/strong")
    codex_new = _model("new evidence alias", ("reviewer",), "executor", "codex/strong")
    opencode_b = _model(
        "executor worker and reviewer",
        ("worker", "worker_hard", "pr_writer", "pre_reviewer", "reviewer",
         "roundtable", "investigation", "repair_diagnose"),
        "executor", "opencode/exec", effort="high",
    )
    agy_a = _model(
        "strong review fallback",
        ("reviewer", "roundtable", "repair_synthesis", "investigation"),
        "strong", "agy/strong", tier="premium",
    )
    agy_c = _model(
        "docs writer and diagnosis seat",
        ("worker", "worker_hard", "pr_writer", "repair_diagnose", "smoke", "investigation"),
        "none", None, tier="cheap", tokens=["hydrogen"],
    )
    commandcode_c = _model(
        "executor backup",
        ("worker", "worker_hard", "pre_reviewer", "reviewer", "roundtable",
         "investigation"),
        "executor", "commandcode/exec",
    )
    pi_smoke = _model(
        "smoke and investigation",
        ("smoke", "investigation"),
        "none", None, tokens=["grok"],
    )
    agy_c["account"] = "synthetic-pin"

    return {
        "schema_version": 2,
        "roles": {
            "worker": "codex/model-a",
            "worker_hard": "codex/model-a",
            "card_writer": "codex/model-a",
            "card_writer_fallbacks": ["codex/model-b"],
            "pre_reviewers": ["opencode/model-b", "opencode/model-b"],
            "reviewer": "codex/model-a",
            "round1_reviewers": ["codex/model-a", "opencode/model-b"],
            "round1_reviewers_medium": ["codex/model-a", "opencode/model-b"],
            "round1_reviewers_low": ["codex/model-a", "opencode/model-b"],
            "round1_reviewers_structural": [
                "codex/model-a", "codex/model-b", "opencode/model-b",
            ],
            "architecture_reviewer": "codex/model-a",
            "fallback_architecture_reviewers": ["codex/model-b"],
            "pr_writer": "agy/model-c",
            "roundtable": ["codex/model-a", "codex/model-b"],
            "fallback_workers": ["commandcode/model-c"],
            "fallback_reviewers": ["codex/model-b"],
            "seat_fallbacks": {
                "codex/model-a": ["codex/model-b", "agy/model-a"],
                "agy/model-a": ["codex/model-b"],
            },
            "strong_models": ["codex/model-a", "codex/model-b", "agy/model-a"],
        },
        "call_aliases": {
            "sol": "codex/model-a",
            "executor": "opencode/model-b",
            "docs": "agy/model-c",
        },
        "replacement_rules": {
            "codex/model-a": {
                "codex/model-b": {"allowed": True, "require_basis": False},
                "agy/model-a": {"allowed": True, "require_basis": True},
            },
            "agy/model-a": {
                "codex/model-b": {"allowed": True, "require_basis": False},
            },
        },
        "task_fallbacks": {
            "worker": ["commandcode/model-c"],
            "worker_hard": ["commandcode/model-c"],
            "reviewer": ["codex/model-b"],
            "card_writer": ["codex/model-b"],
            "architecture_reviewer": ["codex/model-b"],
            "pr_writer": [],
            "roundtable": [
                "codex/model-a", "codex/model-b", "agy/model-a", "commandcode/model-c",
            ],
        },
        "smoke_targets": {
            "agy": "agy/model-c",
            "codex": "codex/model-a",
            "pi": "pi/model-smoke",
        },
        "repair_diagnosis": {
            "seats": ["codex/model-a", "agy/model-c", "opencode/model-b"],
            "synthesis": "agy/model-a",
        },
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
                "default_model": "model-a",
                "max_parallel": 4,
                "models": {
                    "model-a": codex_a,
                    "model-b": codex_b,
                    "model-old": codex_old,
                    "model-new": codex_new,
                },
            },
            "opencode": {
                "command": "opencode",
                "default_model": "model-b",
                "max_parallel": 4,
                "models": {"model-b": opencode_b},
            },
            "agy": {
                "command": "agy",
                "default_model": "model-c",
                "max_parallel": 4,
                "max_per_account": 3,
                "models": {"model-a": agy_a, "model-c": agy_c},
            },
            "commandcode": {
                "command": "command-code",
                "default_model": "model-c",
                "max_parallel": 4,
                "models": {"model-c": commandcode_c},
            },
            "pi": {
                "command": "pi",
                "default_model": "model-smoke",
                "max_parallel": 4,
                "models": {"model-smoke": pi_smoke},
            },
        },
    }
