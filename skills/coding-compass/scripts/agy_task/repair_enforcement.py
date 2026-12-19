"""Validation and merging for repair_policy and repair_enforcement settings."""

DEFAULT_REPAIR_ENFORCEMENT = {
    "long_test_seconds": 120,
    "src_net_warn_lines": 150,
    "test_time_warn_ratio": 0.5,
    "path_prefixes": {"src": ["src/"], "tests": ["tests/"], "tools": ["benchmarks/"]},
    "test_command_patterns": ["pytest", "unittest", "rehearsal"],
}


def validate_repair_policy(policy) -> list[str]:
    if not isinstance(policy, dict):
        return ["repair_policy must be an object"]
    fields = {"mode", "hard_cap_rounds", "hard_cap_hours", "extended_cap_rounds", "extended_cap_hours",
              "formal_reviewer_fixed"}
    errors = [f"Unknown repair_policy key '{key}'" for key in policy.keys() - fields]
    errors += [f"Missing repair_policy field '{key}'" for key in fields - policy.keys()]
    if policy.get("mode") != "convergence":
        errors.append("repair_policy.mode must be 'convergence'")
    for key in ("hard_cap_rounds", "hard_cap_hours", "extended_cap_rounds", "extended_cap_hours"):
        value = policy.get(key)
        if type(value) is not int or value <= 0:
            errors.append(f"repair_policy.{key} must be a positive integer")
    for base, extended in (("hard_cap_rounds", "extended_cap_rounds"),
                           ("hard_cap_hours", "extended_cap_hours")):
        base_value, extended_value = policy.get(base), policy.get(extended)
        if type(base_value) is int and type(extended_value) is int and extended_value < base_value:
            errors.append(f"repair_policy.{extended} must be >= repair_policy.{base}")
    if type(policy.get("formal_reviewer_fixed")) is not bool:
        errors.append("repair_policy.formal_reviewer_fixed must be a boolean")
    return errors


def _parse_enforcement_field(key: str, value) -> tuple[bool, object, str]:
    if key in ("long_test_seconds", "src_net_warn_lines"):
        return isinstance(value, int) and not isinstance(value, bool) and value > 0, value, f"repair_enforcement.{key} must be a positive integer"
    if key == "test_time_warn_ratio":
        ok = isinstance(value, (int, float)) and not isinstance(value, bool) and 0 < value <= 1
        return ok, (float(value) if ok else value), "repair_enforcement.test_time_warn_ratio must be in (0, 1]"
    if key == "test_command_patterns":
        ok = isinstance(value, list) and all(isinstance(x, str) and x.strip() for x in value)
        return ok, ([x.strip() for x in value] if ok else value), f"repair_enforcement.{key} must be a list of nonempty strings"
    pp_ok = isinstance(value, dict) and all(isinstance(k, str) and isinstance(p, list) and all(isinstance(s, str) for s in p) for k, p in value.items())
    return pp_ok, ({k: [s for s in p if s.strip()] for k, p in value.items()} if pp_ok else value), "repair_enforcement.path_prefixes must map names to string lists"


def validate_repair_enforcement(value) -> list[str]:
    if not isinstance(value, dict):
        return ["'repair_enforcement' must be an object"]
    errs = [f"Unknown key '{k}' in repair_enforcement" for k in value if k not in DEFAULT_REPAIR_ENFORCEMENT]
    return errs + [msg for k, v in value.items() if k in DEFAULT_REPAIR_ENFORCEMENT for ok, _, msg in [_parse_enforcement_field(k, v)] if not ok]


def merge_repair_enforcement(base: dict, raw: dict) -> dict:
    """Merge valid repair_enforcement fields over base copy, ignoring invalid values."""
    cfg = {k: (dict(v) if isinstance(v, dict) else list(v) if isinstance(v, list) else v) for k, v in base.items()}
    for k, v in (raw if isinstance(raw, dict) else {}).items():
        if k not in DEFAULT_REPAIR_ENFORCEMENT:
            continue
        ok, cleaned, _ = _parse_enforcement_field(k, v)
        if ok and not (k == "test_command_patterns" and not cleaned):
            cfg[k] = {**cfg[k], **cleaned} if k == "path_prefixes" else cleaned
    return cfg
