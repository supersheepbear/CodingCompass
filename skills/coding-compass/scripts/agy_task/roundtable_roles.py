"""Role definitions and model assignment for agy-task roundtable."""

from pathlib import Path
import re

from .agent_config import load_agent_config, resolve_agent_model

ROLE_NAMES = ["怀疑者", "架构师", "用户代言人", "务实派"]

ROLES = {
    "怀疑者": {
        "en_name": "Skeptic",
        "prompt": (
            "假设方案会失败并论证原因；坚守 YAGNI 原则；挖掘隐藏假设。"
            " (Assumes the motion fails and argues why; enforces YAGNI; hunts hidden assumptions.)\n"
            "Your job is to make the strongest case from this perspective, even if your all-things-considered judgement would land elsewhere."
        ),
    },
    "架构师": {
        "en_name": "Architect",
        "prompt": (
            "从长期结构出发论证：模块深度、耦合度、演进成本。"
            " (Argues from long-term structure: module depth, coupling, cost of evolution.)\n"
            "Your job is to make the strongest case from this perspective, even if your all-things-considered judgement would land elsewhere."
        ),
    },
    "用户代言人": {
        "en_name": "User Advocate",
        "prompt": (
            "从最终使用或调用该结果的使用者体验出发论证；关注真实工作流胜过假设的工作流。"
            " (Argues from the experience of whoever uses or calls the result; real workflows over hypothetical ones.)\n"
            "Your job is to make the strongest case from this perspective, even if your all-things-considered judgement would land elsewhere."
        ),
    },
    "务实派": {
        "en_name": "Pragmatist",
        "prompt": (
            "从最短可行路径出发论证：维护负担、机会成本、本周能交付什么。"
            " (Argues from the shortest viable path: maintenance burden, opportunity cost, what ships this week.)\n"
            "Your job is to make the strongest case from this perspective, even if your all-things-considered judgement would land elsewhere."
        ),
    },
}


def resolve_roundtable_model(model_str: str, config_path: Path | None = None) -> tuple[str, str, dict]:
    """Resolve a seat argument through the shared target resolver.

    Call aliases resolve to their real target, an unqualified model name is
    accepted only when exactly one agent owns it, and an explicit agent/model
    target still names that real model. Ambiguous bare model names are refused
    with an agent/model hint instead of picking the first tool that has them.
    """
    cfg = load_agent_config(config_path)
    target = model_str.strip()
    if not target:
        raise ValueError("Roundtable target cannot be empty; pass agent/model or a configured alias")
    agents = cfg.get("agents", {})
    aliases = cfg.get("call_aliases") if isinstance(cfg.get("call_aliases"), dict) else {}
    try:
        if "/" in target:
            agent_name, model_name = target.split("/", 1)
            if agent_name in agents and model_name in (agents[agent_name].get("models") or {}):
                return resolve_agent_model(agent_name, model_name, config_path=config_path)
        owners = [
            name for name, info in agents.items()
            if target in (info.get("models") or {})
        ]
        if len(owners) == 1:
            return resolve_agent_model(owners[0], target, config_path=config_path)
        if len(owners) > 1:
            raise ValueError(
                f"model '{target}' is owned by several agents: {', '.join(sorted(owners))}"
            )
        if target in aliases or target in agents:
            return resolve_agent_model(target, config_path=config_path)
        if "/" in target:
            agent_name, model_name = target.split("/", 1)
            return resolve_agent_model(agent_name, model_name, config_path=config_path)
        return resolve_agent_model(None, target, config_path=config_path)
    except ValueError as exc:
        raise ValueError(f"Unknown or ambiguous roundtable target '{model_str}': {exc}. Use agent/model.") from exc


def base_role_name(role: str) -> str:
    """Return the base role key in ROLES for a possibly suffixed seat role."""
    if role in ROLES:
        return role
    stripped = re.sub(r"-\d+$", "", role)
    return stripped if stripped in ROLES else role


def assign_roundtable_roles(models_arg: str | None = None, config_path: Path | None = None) -> tuple[list[dict], list[str]]:
    """Assign perspective roles to every configured or requested roundtable seat.

    Uses every entry in --models or roles.roundtable in order, preserving
    duplicates, and cycles ROLE_NAMES when seats exceed the base roles. When
    --models is omitted, appends entries from roles.roundtable_optional as
    optional seats. A missing or empty roles.roundtable is refused instead of
    walking the tool catalog to invent a lineup.
    """
    cfg = load_agent_config(config_path)
    seat_models: list[tuple[str, str, dict, bool]] = []
    explicit_models = bool(models_arg and str(models_arg).strip())
    if explicit_models:
        tokens = [m.strip() for m in str(models_arg).split(",") if m.strip()]
        for tok in tokens:
            ag, mo, inf = resolve_roundtable_model(tok, config_path=config_path)
            seat_models.append((ag, mo, inf, False))
    else:
        configured = cfg["roles"].get("roundtable") or []
        if not configured:
            raise ValueError(
                "roles.roundtable is empty; configure the required roundtable lineup or pass --models"
            )
        for tok in configured:
            ag, mo, inf = resolve_roundtable_model(tok, config_path=config_path)
            seat_models.append((ag, mo, inf, False))
        for tok in cfg["roles"].get("roundtable_optional") or []:
            ag, mo, inf = resolve_roundtable_model(tok, config_path=config_path)
            seat_models.append((ag, mo, inf, True))

    assignments: list[dict] = []
    role_counts: dict[str, int] = {}
    for idx, (ag, mo, inf, is_optional) in enumerate(seat_models):
        base_role = ROLE_NAMES[idx % len(ROLE_NAMES)]
        count = role_counts.get(base_role, 0) + 1
        role_counts[base_role] = count
        role_label = base_role if count == 1 else f"{base_role}-{count}"
        assignments.append({
            "seat_index": idx + 1,
            "role": role_label,
            "base_role": base_role,
            "prompt": ROLES[base_role]["prompt"],
            "agent": ag,
            "model": mo,
            "model_info": inf,
            "reused_default": False,
            "optional": is_optional,
        })

    return assignments, []
