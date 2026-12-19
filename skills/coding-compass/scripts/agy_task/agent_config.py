"""Agent and model configuration loader and validator for agy-task."""

import copy
import json
import os
from pathlib import Path
try:
    import tomllib
except ImportError:  # pragma: no cover
    tomllib = None

from compass_local import load_local_config

from .model_policy import (
    REVIEW_CLASSES,
    TASK_ROLES,
    fallback_targets,
    validate_replacement_relationships,
)
from .repair_enforcement import (
    DEFAULT_REPAIR_ENFORCEMENT,
    merge_repair_enforcement,
    validate_repair_enforcement,
    validate_repair_policy,
)


class AgentConfigError(ValueError):
    """Agent configuration could not be read, merged, or validated."""


ROOT_ALLOWED_KEYS = {
    "schema_version", "roles", "roles_note", "fallback_when", "benchmark", "agents",
    "max_parallel_tickets", "repair_policy", "repair_enforcement", "call_aliases",
    "replacement_rules", "task_fallbacks", "smoke_targets", "repair_diagnosis",
    "legacy_review_policy", "connections",
}
DEFAULT_MAX_PARALLEL_TICKETS = 5
AGENT_ALLOWED_KEYS = {"command", "models", "default_model", "max_parallel", "max_per_account", "max_turns", "profiles", "max_per_profile", "pinned_max_per_account", "use_aswap"}
MODEL_ALLOWED_KEYS = {
    "channel", "effort", "role", "bench", "account", "review_class",
    "review_identity", "executor_note_roles", "network", "account_tier", "anonymous_tokens",
}
KNOWN_TOOLS = ("codex", "agy", "claude", "pi", "opencode", "commandcode", "zcode")
FORMAL_REVIEW_ROLES = (
    "round1_reviewers", "round1_reviewers_medium", "round1_reviewers_low",
    "round1_reviewers_structural",
)
REQUIRED_ROLE_NAMES = ("worker", "reviewer", "round1_reviewers", "fallback_workers", "fallback_reviewers")
SEAT_LIST_ROLES = (*FORMAL_REVIEW_ROLES, "pre_reviewers", "roundtable")
OPTIONAL_SEAT_LIST_ROLES = ("roundtable_optional",)
MAP_ROLES = ("seat_fallbacks",)
ALL_ROLE_NAMES = (*REQUIRED_ROLE_NAMES, "worker_hard", "worker_high_risk", "card_writer", "card_writer_fallbacks", "pr_writer", "investigation", *SEAT_LIST_ROLES[1:], *OPTIONAL_SEAT_LIST_ROLES, "architecture_reviewer", "fallback_architecture_reviewers", "strong_models", *MAP_ROLES)


def _validate_target(agents: dict, label: str, target: object) -> str | None:
    if not isinstance(target, str) or "/" not in target:
        return f"{label} '{target}' must be an agent/model string"
    agent, model = target.split("/", 1)
    info = agents.get(agent)
    if not isinstance(info, dict) or not isinstance(info.get("models"), dict) or model not in info["models"]:
        return f"{label} '{target}' not found in agents/models"
    return None


def _model_info(agents: dict, target: str) -> dict | None:
    agent, model = target.split("/", 1)
    info = agents.get(agent)
    if not isinstance(info, dict):
        return None
    models = info.get("models")
    if not isinstance(models, dict):
        return None
    value = models.get(model)
    return value if isinstance(value, dict) else None


def _validate_model_attributes(agent_name: str, model_name: str, info: dict, errors: list[str]) -> None:
    label = f"Model '{model_name}' of agent '{agent_name}'"
    required = MODEL_ALLOWED_KEYS - {"effort", "account"}
    for field in required:
        if field not in info:
            errors.append(f"{label} missing required '{field}'")
    if info.get("review_class") not in REVIEW_CLASSES:
        errors.append(f"{label} review_class must be strong, executor, or none")
    identity = info.get("review_identity")
    if identity is not None and (not isinstance(identity, str) or not identity.strip()):
        errors.append(f"{label} review_identity must be a nonempty string or null")
    note_roles = info.get("executor_note_roles")
    if not isinstance(note_roles, list) or any(role not in TASK_ROLES for role in note_roles):
        errors.append(f"{label} executor_note_roles must be a list of known task roles")
    if type(info.get("network")) is not bool:
        errors.append(f"{label} network must be a boolean")
    tier = info.get("account_tier")
    if agent_name == "agy":
        if tier not in ("cheap", "premium"):
            errors.append(f"{label} account_tier must be cheap or premium")
    elif tier is not None:
        errors.append(f"{label} account_tier must be null for non-agy agents")
    tokens = info.get("anonymous_tokens")
    if not isinstance(tokens, list) or any(not isinstance(token, str) or not token.strip() for token in tokens):
        errors.append(f"{label} anonymous_tokens must be a list of nonempty strings")


def _validate_target_list(agents: dict, label: str, values, errors: list[str]) -> None:
    if not isinstance(values, list):
        errors.append(f"{label} must be an ordered list of agent/model targets")
        return
    if any(value in values[:i] for i, value in enumerate(values)):
        errors.append(f"{label} must have unique targets (duplicate target)")
    for target in values:
        if err := _validate_target(agents, label, target):
            errors.append(err)


def _validate_strong_projection(agents: dict, roles: dict, errors: list[str]) -> None:
    strong = {
        f"{agent}/{model}"
        for agent, info in agents.items()
        for model, model_info in (info.get("models") or {}).items()
        if isinstance(model_info, dict) and model_info.get("review_class") == "strong"
    }
    listed = set(roles.get("strong_models") or [])
    for target in sorted(strong - listed):
        errors.append(f"roles.strong_models is missing strong model '{target}'")
    for target in sorted(listed - strong):
        errors.append(f"roles.strong_models lists '{target}' which is not review_class strong")


def _validate_seat_strong(agents: dict, roles: dict, role: str, task_role: str, errors: list[str],
                          *, minimum: int = 1, all_strong: bool = False) -> None:
    seats = roles.get(role)
    if isinstance(seats, str):
        seats = [seats]
    if not isinstance(seats, list) or not seats:
        return
    eligible = []
    for target in seats:
        if not isinstance(target, str) or "/" not in target:
            continue
        info = _model_info(agents, target)
        if info is None:
            continue
        if info.get("review_class") == "strong":
            eligible.append(target)
    if len(eligible) < (len(seats) if all_strong else minimum):
        errors.append(f"Role '{role}' must include at least {len(seats) if all_strong else minimum} eligible strong {task_role} seat(s)")


def _validate_replacement_rules(agents: dict, roles: dict, rules, errors: list[str]) -> None:
    if not isinstance(rules, dict):
        errors.append("'replacement_rules' must be an object")
        return
    if "seat_fallbacks" not in roles:
        return
    fallbacks = roles.get("seat_fallbacks") if isinstance(roles.get("seat_fallbacks"), dict) else {}
    for seat, candidates in fallbacks.items():
        mapping = rules.get(seat)
        if not isinstance(mapping, dict):
            errors.append(f"replacement_rules missing seat '{seat}'")
            continue
        if not isinstance(candidates, list):
            continue
        for target in candidates:
            if isinstance(target, str) and target not in mapping:
                errors.append(f"replacement_rules.{seat}.{target} is not declared")
    for seat, mapping in rules.items():
        if not isinstance(mapping, dict):
            errors.append(f"replacement_rules.{seat} must be an object")
            continue
        if seat not in fallbacks:
            errors.append(f"replacement_rules seat '{seat}' has no declared seat_fallbacks entry")
        for target in mapping:
            if target not in (fallbacks.get(seat) or []):
                errors.append(f"replacement_rules.{seat}.{target} is not declared in seat_fallbacks")
    errors.extend(validate_replacement_relationships({"agents": agents}, rules))


def _validate_task_fallbacks(agents: dict, task_fallbacks, errors: list[str]) -> None:
    if not isinstance(task_fallbacks, dict):
        errors.append("'task_fallbacks' must be an object")
        return
    for role, targets in task_fallbacks.items():
        if role not in TASK_ROLES:
            errors.append(f"Unknown task_role '{role}' in task_fallbacks")
            continue
        _validate_target_list(agents, f"task_fallbacks.{role}", targets, errors)


def _validate_smoke_targets(agents: dict, smoke_targets, errors: list[str]) -> None:
    if not isinstance(smoke_targets, dict):
        errors.append("'smoke_targets' must be an object")
        return
    for tool in ("agy", "codex", "pi"):
        if tool not in smoke_targets:
            errors.append(f"smoke_targets missing required tool '{tool}'")
    for tool, target in smoke_targets.items():
        if tool not in KNOWN_TOOLS:
            errors.append(f"smoke_targets has unknown tool '{tool}'")
            continue
        if err := _validate_target(agents, f"smoke_targets.{tool}", target):
            errors.append(err)
        elif not str(target).startswith(f"{tool}/"):
            errors.append(f"smoke_targets.{tool} must target the '{tool}' tool")


def _validate_repair_diagnosis(agents: dict, value, errors: list[str]) -> None:
    if not isinstance(value, dict):
        errors.append("'repair_diagnosis' must be an object")
        return
    seats, synthesis = value.get("seats"), value.get("synthesis")
    if not isinstance(seats, list) or len(seats) != 3:
        errors.append("repair_diagnosis.seats must list exactly three targets")
    else:
        for target in seats:
            if err := _validate_target(agents, "repair_diagnosis.seats", target):
                errors.append(err)
    if err := _validate_target(agents, "repair_diagnosis.synthesis", synthesis):
        errors.append(err)


def _validate_legacy_policy(value, errors: list[str]) -> None:
    if not isinstance(value, dict):
        errors.append("'legacy_review_policy' must be an object")
        return
    for field in ("baseline_sha", "config_fingerprint"):
        if not isinstance(value.get(field), str) or not value[field].strip():
            errors.append(f"legacy_review_policy.{field} must be a nonempty string")


def _validate_policy_sections(data: dict, agents: dict, roles: dict, errors: list[str]) -> None:
    aliases = data.get("call_aliases")
    if not isinstance(aliases, dict):
        errors.append("'call_aliases' must be an object")
    else:
        for name, target in aliases.items():
            if not isinstance(name, str) or not name.strip():
                errors.append("call_aliases names must be nonempty strings")
            if err := _validate_target(agents, f"call_aliases.{name}", target):
                errors.append(err)
            elif target in aliases:
                errors.append(f"call_aliases.{name} must point to a real target, not another alias")
    _validate_replacement_rules(agents, roles, data.get("replacement_rules"), errors)
    _validate_task_fallbacks(agents, data.get("task_fallbacks"), errors)
    _validate_smoke_targets(agents, data.get("smoke_targets"), errors)
    _validate_repair_diagnosis(agents, data.get("repair_diagnosis"), errors)
    _validate_legacy_policy(data.get("legacy_review_policy"), errors)
    _validate_strong_projection(agents, roles, errors)
    for role in (*FORMAL_REVIEW_ROLES, "reviewer", "architecture_reviewer"):
        minimum = 0 if role == "round1_reviewers_low" else 1
        _validate_seat_strong(agents, roles, role, "reviewer", errors, minimum=minimum)
    _validate_seat_strong(agents, roles, "fallback_architecture_reviewers", "architecture_reviewer", errors,
                          all_strong=True)
    _validate_seat_strong(agents, data.get("task_fallbacks") or {}, "architecture_reviewer",
                          "architecture_reviewer fallback", errors, all_strong=True)


def get_repair_enforcement_defaults(config_path: Path | None = None) -> dict:
    """Return repair_enforcement thresholds from agents.json merged over defaults."""
    try:
        loaded = load_agent_config(config_path).get("repair_enforcement") or {}
    except (OSError, ValueError):
        loaded = {}
    return merge_repair_enforcement(DEFAULT_REPAIR_ENFORCEMENT, loaded)


def get_agents_json_path() -> Path:
    env_path = os.environ.get("AGY_TASK_AGENTS_CONFIG")
    if env_path:
        return Path(env_path).resolve()
    # Path relative to this file: ../../agents/agents.json
    return (Path(__file__).resolve().parent.parent.parent / "agents" / "agents.json").resolve()


def validate_agent_config(data: dict) -> list[str]:
    """Validate agents configuration dictionary. Returns list of error messages."""
    errors = []
    if not isinstance(data, dict):
        return ["Configuration root must be a JSON object"]

    for k in data:
        if k not in ROOT_ALLOWED_KEYS:
            errors.append(f"Unknown key '{k}' in agents config root")

    if data.get("schema_version") != 2:
        errors.append("schema_version must be 2")

    agents = data.get("agents")
    if not isinstance(agents, dict) or not agents:
        errors.append("Missing or empty 'agents' dictionary in agents config")
        return errors

    if "max_parallel_tickets" in data:
        value = data["max_parallel_tickets"]
        if type(value) is not int or value <= 0:
            errors.append("max_parallel_tickets must be a positive integer")
    if "repair_policy" in data:
        errors.extend(validate_repair_policy(data["repair_policy"]))
    if "repair_enforcement" in data:
        errors.extend(validate_repair_enforcement(data["repair_enforcement"]))

    if "roles_note" in data and not isinstance(data["roles_note"], str):
        errors.append("'roles_note' must be a string")

    roles = data.get("roles")
    if not isinstance(roles, dict) or not roles:
        errors.append("Missing or invalid 'roles' in agents config")
    else:
        for name in REQUIRED_ROLE_NAMES:
            if name not in roles:
                errors.append(f"Missing required role '{name}'")
        for name, targets in roles.items():
            if name not in ALL_ROLE_NAMES:
                errors.append(f"Unknown role '{name}'")
                continue
            if name in MAP_ROLES:
                if not isinstance(targets, dict):
                    errors.append(f"Role '{name}' must be an object mapping seats to backup target lists")
                    continue
                for seat, backups in targets.items():
                    if err := _validate_target(agents, f"Role '{name}' seat", seat):
                        errors.append(err)
                    if not isinstance(backups, list):
                        errors.append(f"Role '{name}' backups for '{seat}' must be a list")
                        continue
                    if any(b in backups[:i] for i, b in enumerate(backups)):
                        errors.append(f"Role '{name}' backups for '{seat}' must have unique targets (duplicate target)")
                    for target in backups:
                        if err := _validate_target(agents, f"Role '{name}' target", target):
                            errors.append(err)
                        elif target == seat:
                            errors.append(f"Role '{name}' backup '{target}' cannot equal seat '{seat}'")
                continue
            is_list = name.startswith("fallback_") or name == "card_writer_fallbacks" or name in SEAT_LIST_ROLES or name in OPTIONAL_SEAT_LIST_ROLES or name == "strong_models"
            if is_list and not isinstance(targets, list):
                errors.append(f"Role '{name}' must be an ordered list of agent/model targets")
                continue
            if name in SEAT_LIST_ROLES and not targets:
                errors.append(f"Role '{name}' must be nonempty")
            if (name.startswith("fallback_") or name == "card_writer_fallbacks" or name == "strong_models") and any(target in targets[:i] for i, target in enumerate(targets)):
                errors.append(f"Role '{name}' must have unique targets (duplicate target)")
            for target in targets if is_list else [targets]:
                if err := _validate_target(agents, f"Role '{name}' target", target):
                    errors.append(err)

    for agent_name, agent_info in agents.items():
        if agent_name not in KNOWN_TOOLS:
            errors.append(f"Unknown agent tool '{agent_name}'. Supported tools: {', '.join(KNOWN_TOOLS)}")
            continue
        if not isinstance(agent_info, dict):
            errors.append(f"Agent '{agent_name}' must be an object")
            continue

        for ak in agent_info:
            if ak not in AGENT_ALLOWED_KEYS:
                errors.append(f"Unknown key '{ak}' in agent '{agent_name}'")

        if not agent_info.get("command"):
            errors.append(f"Agent '{agent_name}' missing required 'command'")
        if "default_model" not in agent_info:
            errors.append(f"Agent '{agent_name}' missing required 'default_model'")

        # Validate concurrency limits
        if "max_parallel" not in agent_info:
            errors.append(f"Agent '{agent_name}' missing required 'max_parallel'")
        else:
            mp = agent_info["max_parallel"]
            if not isinstance(mp, int) or isinstance(mp, bool) or mp <= 0:
                errors.append(f"Agent '{agent_name}' 'max_parallel' must be a positive integer")

        if agent_name == "agy" and "max_per_account" not in agent_info:
            errors.append(f"Agent '{agent_name}' missing required 'max_per_account'")
        elif "max_per_account" in agent_info:
            mpa = agent_info["max_per_account"]
            if not isinstance(mpa, int) or isinstance(mpa, bool) or mpa <= 0:
                errors.append(f"Agent '{agent_name}' 'max_per_account' must be a positive integer")

        for key in ("max_turns", "max_per_profile", "pinned_max_per_account"):
            if key in agent_info:
                value = agent_info[key]
                if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
                    errors.append(f"Agent '{agent_name}' '{key}' must be a positive integer")
        if "use_aswap" in agent_info:
            if not isinstance(agent_info["use_aswap"], bool):
                errors.append(f"Agent '{agent_name}' 'use_aswap' must be a boolean")
            if agent_name != "agy":
                errors.append(f"Agent '{agent_name}' 'use_aswap' is only supported for agent 'agy'")
        if "profiles" in agent_info:
            profiles = agent_info["profiles"]
            if (not isinstance(profiles, list)
                    or any(not isinstance(p, str) or not p.strip() for p in profiles)
                    or len(set(profiles)) != len(profiles)):
                errors.append(f"Agent '{agent_name}' 'profiles' must be a list of unique profile names")

        models = agent_info.get("models")
        if not isinstance(models, dict) or not models:
            errors.append(f"Agent '{agent_name}' missing or empty 'models' dictionary")
            continue

        default_model = agent_info.get("default_model")
        if default_model is not None and default_model not in models:
            errors.append(f"Agent '{agent_name}' default_model '{default_model}' is not one of its models")

        for model_name, model_info in models.items():
            if not isinstance(model_info, dict):
                errors.append(f"Model '{model_name}' of agent '{agent_name}' must be an object")
                continue
            for mk in model_info:
                if mk not in MODEL_ALLOWED_KEYS and mk != "task_roles":  # Ignored in older schema-2 configs.
                    errors.append(f"Unknown key '{mk}' in model '{model_name}' of agent '{agent_name}'")

            _validate_model_attributes(agent_name, model_name, model_info, errors)
            if "account" in model_info and (not isinstance(model_info["account"], str) or not model_info["account"].strip()):
                errors.append(f"Model '{model_name}' account must be a nonempty string")
            if "account" in model_info and agent_name != "agy":
                errors.append(f"Model '{model_name}' account is only supported for agent 'agy'")
            if "effort" in model_info and not isinstance(model_info["effort"], str):
                errors.append(f"Model '{model_name}' effort must be a string (empty omits the flag)")

    if isinstance(roles, dict) and agents:
        _validate_policy_sections(data, agents, roles, errors)

    return errors


LOCAL_TARGET_KEYS = {"roles", "task_fallbacks", "call_aliases", "smoke_targets", "repair_diagnosis"}
LOCAL_SCALAR_KEYS = {"max_parallel_tickets"}
LOCAL_OVERRIDE_KEYS = LOCAL_TARGET_KEYS | LOCAL_SCALAR_KEYS | {"agents", "connections"}


def _merge_local_targets(base: dict, overrides: dict, path: str, agents: dict) -> None:
    """Merge model selections by key; validate references before replacing lists."""
    for key, value in overrides.items():
        label = f"{path}.{key}"
        if path == "roles.seat_fallbacks":
            if err := _validate_target(agents, f"local override {label}", key):
                raise ValueError(err)
        if isinstance(value, dict):
            if key in base and not isinstance(base[key], dict):
                raise ValueError(f"local override {label} must name a model target or list")
            _merge_local_targets(base.setdefault(key, {}), value, label, agents)
        else:
            for index, target in enumerate(value if isinstance(value, list) else [value]):
                target_path = f"{label}[{index}]" if isinstance(value, list) else label
                if err := _validate_target(agents, f"local override {target_path}", target):
                    raise ValueError(err)
            base[key] = list(value) if isinstance(value, list) else value


def _apply_local_overrides(data: dict, overrides) -> dict:
    """Apply the supported local-config paths, replacing whole lists."""
    if not isinstance(data, dict):
        raise ValueError("Configuration root must be a JSON object")
    if overrides is None:
        return data
    if not isinstance(overrides, dict):
        raise ValueError("local_overrides must be an object")
    if "replacement_rules" in overrides:
        raise ValueError("local override replacement_rules: 放行规则由 roles.seat_fallbacks 和模型强弱属性推出，本机不能单独设置")
    allowed_top = LOCAL_OVERRIDE_KEYS
    for key in overrides:
        if key not in allowed_top:
            raise ValueError(f"local override path '{key}' is not allowed")
    for key in allowed_top:
        if key in overrides and key not in LOCAL_SCALAR_KEYS and not isinstance(overrides[key], dict):
            raise ValueError(f"local override path '{key}' must be an object")
    if "max_parallel_tickets" in overrides:
        value = overrides["max_parallel_tickets"]
        if type(value) is not int or value <= 0:
            raise ValueError("local override max_parallel_tickets must be a positive integer")
        data["max_parallel_tickets"] = value
    agents = data.setdefault("agents", {})
    for tool, tool_overrides in (overrides.get("agents") or {}).items():
        models = tool_overrides.get("models") if isinstance(tool_overrides, dict) else None
        registered = agents[tool].get("models") if isinstance(agents.get(tool), dict) else None
        if not isinstance(models, dict) or not isinstance(registered, dict):
            continue
        known = set(registered)
        for model, model_overrides in models.items():
            if isinstance(model_overrides, dict) and "copy_from" in model_overrides:
                if model in known:
                    raise ValueError(f"local override agents.{tool}.models.{model} copy_from only allowed for new models")
                if not isinstance(source := model_overrides["copy_from"], str) or source not in known:
                    raise ValueError(f"local override agents.{tool}.models.{model}.copy_from references unknown model '{tool}/{source}'")
                registered[model] = copy.deepcopy(registered[source])
    for key in LOCAL_TARGET_KEYS:
        if key in overrides:
            _merge_local_targets(data[key], overrides[key], key, agents)
    # A locally replaced seat chain also replaces its permissions; retain existing
    # decisions for surviving targets and require an explicit basis for new ones.
    seat_overrides = overrides.get("roles", {}).get("seat_fallbacks")
    for seat, candidates in (seat_overrides.items() if isinstance(seat_overrides, dict) else ()):
        if not isinstance(candidates, list):
            continue
        previous = data["replacement_rules"].get(seat, {})
        strong = _model_info(agents, seat).get("review_class") == "strong"
        for target in candidates:
            if strong and _model_info(agents, target).get("review_class") != "strong":
                raise ValueError(f"local override roles.seat_fallbacks.{seat}: candidate '{target}' must have review_class strong")
        data["replacement_rules"][seat] = {
            target: previous.get(target, {
                "allowed": True,
                "require_basis": True,
            }) for target in candidates
        }
    for tool, tool_overrides in (overrides.get("agents") or {}).items():
        if tool not in agents:
            raise ValueError(f"local override references unknown agent '{tool}'")
        if not isinstance(tool_overrides, dict):
            raise ValueError(f"local override agents.{tool} must be an object")
        for key, value in tool_overrides.items():
            if key in ("profiles", "max_per_profile", "max_parallel"):
                if key == "profiles":
                    if (not isinstance(value, list)
                            or any(not isinstance(item, str) or not item.strip() for item in value)
                            or len(set(value)) != len(value)):
                        raise ValueError(
                            f"local override agents.{tool}.profiles must be a list of unique strings")
                elif type(value) is not int or value <= 0:
                    raise ValueError(f"local override agents.{tool}.{key} must be a positive integer")
                agents[tool][key] = list(value) if isinstance(value, list) else value
            elif key == "default_model":
                label = f"local override agents.{tool}.default_model"
                if value is not None and (err := _validate_target(agents, label, f"{tool}/{value}")):
                    raise ValueError(err)
                agents[tool][key] = value
            elif key == "models":
                if not isinstance(value, dict):
                    raise ValueError(f"local override agents.{tool}.models must be an object")
                models = agents[tool].setdefault("models", {})
                for model, model_overrides in value.items():
                    if model not in models:
                        raise ValueError(f"local override agents.{tool}.models.{model} references unknown model '{tool}/{model}'")
                    if not isinstance(model_overrides, dict):
                        raise ValueError(f"local override agents.{tool}.models.{model} must be an object")
                    for field, field_value in model_overrides.items():
                        if field not in ("account", "channel", "effort", "copy_from"):
                            raise ValueError(f"local override path agents.{tool}.models.{model}.{field} is not allowed")
                        if not isinstance(field_value, str):
                            raise ValueError(f"local override agents.{tool}.models.{model}.{field} must be a string")
                        if field == "account" and (tool != "agy" or not field_value.strip()):
                            raise ValueError(f"local override agents.{tool}.models.{model}.account is not allowed")
                        if field != "copy_from":
                            models[model][field] = field_value
            else:
                raise ValueError(f"local override path agents.{tool}.{key} is not allowed")
    connections = data.setdefault("connections", {})
    for tool, connection in (overrides.get("connections") or {}).items():
        if tool not in agents:
            raise ValueError(f"local override references unknown connection tool '{tool}'")
        if not isinstance(connection, dict):
            raise ValueError(f"local override connections.{tool} must be an object")
        for key, value in connection.items():
            if key not in ("profile", "key_pool_path", "quota_group", "channel"):
                raise ValueError(f"local override path connections.{tool}.{key} is not allowed")
            if value is not None and not isinstance(value, str):
                raise ValueError(f"local override connections.{tool}.{key} must be a string or null")
            connections.setdefault(tool, {})[key] = value
    return data


def load_agent_config(config_path: Path | None = None, *, local_overrides=None) -> dict:
    """Load and validate agents config from specified path or default location."""
    path = config_path or get_agents_json_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise AgentConfigError(f"Failed to parse {path}: {exc}") from exc

    overrides = local_overrides
    if overrides is None:
        local = load_local_config()
        overrides = {key: local[key] for key in LOCAL_OVERRIDE_KEYS | {"replacement_rules"} if key in local}
    try:
        data = _apply_local_overrides(data, overrides)
    except ValueError as exc:
        raise AgentConfigError(str(exc)) from exc
    errors = validate_agent_config(data)
    if errors:
        raise AgentConfigError(f"Invalid agents configuration in {path} (after local overrides): "
                               + "; ".join(errors))
    return data


def get_max_parallel_tickets(
    config_path: Path | None = None,
    *,
    local_overrides=None,
) -> int:
    """Return the configured implementation-ticket parallelism limit."""
    cfg = load_agent_config(config_path, local_overrides=local_overrides)
    value = cfg.get("max_parallel_tickets", DEFAULT_MAX_PARALLEL_TICKETS)
    return value if type(value) is int and value > 0 else DEFAULT_MAX_PARALLEL_TICKETS


def is_aswap_enabled(config_path: Path | None = None) -> bool:
    """Return whether agy is configured to use aswap account management (default False)."""
    cfg = load_agent_config(config_path)
    return bool(cfg.get("agents", {}).get("agy", {}).get("use_aswap", False))


def resolve_agent_model(
    agent_name: str | None = None,
    model_name: str | None = None,
    config_path: Path | None = None,
    *,
    local_overrides=None,
) -> tuple[str, str, dict]:
    """Resolve agent name and model name, returning (agent_name, model_name, model_info).

    Explicit tools with no model use agents.<tool>.default_model. Without any
    target the configured worker is used. Call aliases are resolved to their
    real target and never rewritten back to another alias.
    """
    cfg = load_agent_config(config_path, local_overrides=local_overrides)
    agents = cfg.get("agents", {})
    aliases = cfg.get("call_aliases") if isinstance(cfg.get("call_aliases"), dict) else {}
    if agent_name in aliases:
        if model_name:
            raise ValueError(f"call alias '{agent_name}' already names a model")
        agent_name, model_name = aliases[agent_name].split("/", 1)

    if agent_name is None and model_name is None:
        agent_name, model_name = cfg["roles"]["worker"].split("/", 1)
    elif agent_name is not None and model_name is None:
        if agent_name not in agents:
            raise ValueError(f"Unknown agent '{agent_name}'. Available agents: {', '.join(sorted(agents.keys()))}")
        model_name = agents[agent_name].get("default_model")
        if not model_name:
            raise ValueError(f"Agent '{agent_name}' has no default_model")
    elif agent_name is None:
        matches = [
            name for name, info in agents.items()
            if model_name in (info.get("models") or {})
        ]
        if len(matches) != 1:
            raise ValueError(f"Model '{model_name}' must be qualified by exactly one agent: {', '.join(sorted(matches))}")
        agent_name = matches[0]

    if agent_name not in agents:
        raise ValueError(f"Unknown agent '{agent_name}'. Available agents: {', '.join(sorted(agents.keys()))}")
    models = agents[agent_name].get("models", {})
    if not model_name or model_name not in models:
        raise ValueError(
            f"Unknown model '{model_name}' for agent '{agent_name}'. Available models: {', '.join(sorted(models.keys()))}"
        )
    return agent_name, model_name, models[model_name]


def worker_fallback_allowed(cfg: dict, agent_name: str | None, model_name: str | None) -> bool:
    """Whether this target belongs to a configured worker chain."""
    roles = cfg.get("roles") or {}
    current = f"{agent_name}/{model_name}"
    worker_targets = {t for t in (roles.get("worker"), roles.get("worker_hard")) if t}
    chains = cfg.get("task_fallbacks") or {}
    return current in worker_targets or any(current in (chains.get(role) or []) for role in ("worker", "worker_hard"))


def spawn_fallback_hint(agent_name: str, group: str | None = None, config_path: Path | None = None,
                        model_name: str | None = None, *, task_role: str | None = None) -> str:
    """Name the next configured fallback for a refused backend, or ''."""
    try:
        cfg = load_agent_config(config_path)
    except (OSError, ValueError):
        return ""
    is_review = (group or "").strip().lower() == "review"
    if is_review and cfg.get("repair_policy", {}).get("formal_reviewer_fixed", False):
        return ""
    role = task_role if task_role is not None else ("reviewer" if is_review else "worker")
    if role in ("worker", "worker_hard") and not worker_fallback_allowed(cfg, agent_name, model_name):
        return ""
    current = f"{agent_name}/{model_name}" if model_name else None
    try:
        targets = fallback_targets(cfg, role, current)
    except ValueError:
        targets = []
    if not targets and role not in ("worker", "worker_hard"):
        try:
            targets = fallback_targets(cfg, "worker", current)
        except ValueError:
            targets = []
    if not targets:
        return ""
    for target in targets:
        agent, model = target.split("/", 1)
        if agent != agent_name:
            return f" Try --agent {agent} --model {model} --task-role {role}."
    return ""


def _env_codex_profiles() -> list[str] | None:
    """Parse a non-empty CODEX_FAILOVER_FALLBACK_PROFILES value, else no candidate."""
    env_profiles = os.environ.get("CODEX_FAILOVER_FALLBACK_PROFILES")
    if env_profiles is None:
        return None
    parsed = list(dict.fromkeys(p.strip() for p in env_profiles.split(",") if p.strip()))
    return parsed if parsed else None


def _read_legacy_failover_toml() -> dict | None:
    """Read CODEX_HOME/failover.toml only; never the environment or local JSON."""
    codex_home_raw = os.environ.get("CODEX_HOME", "").strip()
    if os.environ.get("CODING_COMPASS_TEST") == "1" and not codex_home_raw:
        return None
    if tomllib is None:
        return None

    codex_home = Path(codex_home_raw).expanduser() if codex_home_raw else Path.home() / ".codex"
    failover_path = codex_home / "failover.toml"
    if not failover_path.is_file():
        return None
    try:
        data = tomllib.loads(failover_path.read_text(encoding="utf-8"))
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _normalize_profile_weights(raw: object) -> dict[str, int]:
    if not isinstance(raw, dict):
        return {}
    return {
        k.strip(): v for k, v in raw.items()
        if isinstance(k, str) and k.strip() and not isinstance(v, bool) and isinstance(v, int) and v >= 1
    }


def _load_legacy_codex_profiles() -> list[str] | None:
    """Read fallback_profiles from CODEX_HOME/failover.toml."""
    data = _read_legacy_failover_toml()
    if not data or "fallback_profiles" not in data:
        return None
    raw = data["fallback_profiles"]
    if not isinstance(raw, list):
        return None
    return list(dict.fromkeys(p.strip() for p in raw if isinstance(p, str) and p.strip()))


def _load_legacy_codex_profile_weights() -> dict[str, int]:
    """Read [profile_weights] from CODEX_HOME/failover.toml."""
    data = _read_legacy_failover_toml()
    return _normalize_profile_weights(data.get("profile_weights")) if data else {}


def get_agent_limits(agent_name: str, config_path: Path | None = None) -> dict:
    """Get max_parallel, max_per_account, and max_turns for an agent.

    Codex profiles resolve in one place: non-empty environment, then the
    explicit merged configuration value (including an explicit empty list),
    then the legacy CODEX_HOME file, then no candidate.
    """
    cfg = load_agent_config(config_path)
    agents = cfg.get("agents", {})
    agent_info = agents.get(agent_name, {})
    profiles = agent_info.get("profiles", [])
    profile_weights: dict[str, int] = {}
    if agent_name == "codex":
        env_profiles = _env_codex_profiles()
        if env_profiles is not None:
            profiles = env_profiles
        elif "profiles" in agent_info:
            profiles = list(agent_info["profiles"])
        else:
            profiles = _load_legacy_codex_profiles() or []
        if "profile_weights" in agent_info:
            profile_weights = _normalize_profile_weights(agent_info.get("profile_weights"))
        else:
            profile_weights = _load_legacy_codex_profile_weights()
    return {
        "max_parallel": agent_info.get("max_parallel", 4),
        "max_per_account": agent_info.get("max_per_account", 3 if agent_name == "agy" else None),
        "pinned_max_per_account": agent_info.get("pinned_max_per_account", 6),
        "max_turns": agent_info.get("max_turns"),
        "profiles": profiles,
        "profile_weights": profile_weights,
        "max_per_profile": agent_info.get("max_per_profile"),
    }


def count_running_agent_runs(agent_name: str, runs_dir: Path | None = None) -> int:
    """Count currently RUNNING runs for an agent in runs_dir."""
    from .run_folders import get_default_runs_dir, is_reserved_runs_entry, check_and_mark_interrupted

    r_dir = (runs_dir or get_default_runs_dir()).expanduser().resolve()
    if not r_dir.exists():
        return 0

    count = 0
    for child in r_dir.iterdir():
        if not child.is_dir() or is_reserved_runs_entry(child.name):
            continue
        run_json = child / "run.json"
        if not run_json.exists():
            continue
        try:
            data = json.loads(run_json.read_text(encoding="utf-8"))
        except Exception:
            continue
        if data.get("latest_status") == "RUNNING":
            if check_and_mark_interrupted(child):
                continue
            child_agent = data.get("agent") or data.get("backend") or "agy"
            if child_agent == agent_name:
                count += 1
    return count
