"""Fake aswap executable shared by account tests."""
import json
from pathlib import Path


def enable_aswap_config(dest_dir: Path, *, use_aswap: bool = True) -> Path:
    """Write the synthetic model config in dest_dir with agents.agy.use_aswap set."""
    try:
        from .model_config_fixtures import build_model_config
    except ImportError:
        from model_config_fixtures import build_model_config
    cfg = build_model_config()
    cfg.setdefault("agents", {}).setdefault("agy", {}).setdefault("models", {})[
        "gemini-3.8-flash-medium"
    ] = {
        "channel": "synthetic",
        "effort": "medium",
        "role": "synthetic cheap worker and smoke",
        "bench": "synthetic",
        "task_roles": ["investigation", "smoke"],
        "review_class": "none",
        "review_identity": None,
        "executor_note_roles": [],
        "network": True,
        "account_tier": "cheap",
        "anonymous_tokens": ["gemini"],
    }
    cfg.setdefault("agents", {}).setdefault("agy", {})["use_aswap"] = use_aswap
    out = Path(dest_dir) / "agents.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
    return out


def with_model_pins(rows: list[dict]) -> list[dict]:
    """Complete free-only fixtures with synthetic pinned accounts, always excluded by routing."""
    try:
        from .model_config_fixtures import build_model_config
    except ImportError:
        from model_config_fixtures import build_model_config
    from agy_task.account_pin import account_keys
    pins = {m["account"] for m in build_model_config()["agents"]["agy"]["models"].values() if m.get("account")}
    result = list(rows)
    for pin in sorted(pins):
        if not any(pin.lower() in account_keys(row) for row in result):
            result.append({"number": 900 + len(result), "alias": pin, "email": f"{pin}@reserved.test",
                           "managed": True, "usageStatus": "ok", "quota": 0})
    return result


def create_fake_aswap(
    dest_path: Path,
    state_file: Path,
    log_file: Path,
) -> Path:
    """Create a fake aswap Python executable for tests."""
    dest = Path(dest_path)
    dest.parent.mkdir(parents=True, exist_ok=True)

    script_content = f'''import os
import sys
import json
import subprocess
from pathlib import Path

state_file = Path(r"{state_file.resolve()}")
log_file = Path(r"{log_file.resolve()}")

args = sys.argv[1:]
logs = []
if log_file.exists():
    try:
        logs = json.loads(log_file.read_text(encoding="utf-8"))
    except Exception:
        pass
logs.append(args)
log_file.write_text(json.dumps(logs), encoding="utf-8")

if args and args[0] == "run":
    if "--no-failover" not in args or "--max-hops" in args or "--require-session" in args:
        sys.exit(2)
    rest = args[args.index("--") + 1:]
    if rest and not rest[0].startswith("-"):
        sys.stderr.write("Error: unexpected argument \\"" + rest[0] + "\\"\\n")
        sys.exit(2)
    state = json.loads(state_file.read_text(encoding="utf-8"))
    if args[1] != state.get("email") and not state.get("next_managed", True):
        sys.stderr.write("Account is still unmanaged after aswap switch\\n")
        sys.exit(1)
    agy_bin = os.environ.get("AGY_BIN") or "agy"
    launcher = [sys.executable, agy_bin] if agy_bin.endswith(".py") else [agy_bin]
    rows = [{{"number": i, **a}} for i, a in enumerate(state.get("accounts", []), 1)]
    row = next(a for a in rows if args[1] in [a.get("email"), a.get("alias"), str(a["number"])])
    sys.exit(subprocess.call(launcher + rest))

if "status" in args:
    state = json.loads(state_file.read_text(encoding="utf-8"))
    payload = {{
        "schemaVersion": 1,
        "backend": "wincred",
        "signedIn": True,
        "managed": state.get("managed", False),
        "email": state.get("email", "none@example.com"),
        "runningInstances": state.get("running_instances", state.get("runningInstances", [])),
        "accounts": [{{"number": i, "usageStatus": "ok", **a}} for i, a in enumerate(state.get("accounts", []), 1)],
    }}
    print(json.dumps(payload))
    sys.exit(0)

if "list" in args:
    state = json.loads(state_file.read_text(encoding="utf-8"))
    payload = {{
        "schemaVersion": 1,
        "backend": "wincred",
        "accounts": [{{"number": i, "usageStatus": "ok", **a}} for i, a in enumerate(state.get("accounts", []), 1)],
        "runningInstances": state.get("running_instances", state.get("runningInstances", [])),
        "activeAccountNumber": state.get("activeAccountNumber", 1),
    }}
    print(json.dumps(payload))
    sys.exit(0)

if "switch" in args:
    state = json.loads(state_file.read_text(encoding="utf-8"))
    if state.get("switch_fail", False):
        sys.stderr.write("fake aswap switch failure\\n")
        sys.exit(1)
    sw_idx = args.index("switch")
    target = None
    if sw_idx + 1 < len(args) and not args[sw_idx + 1].startswith("-"):
        target = args[sw_idx + 1]
    if target:
        new_email = target
        state["email"] = new_email
        state["managed"] = state.get("next_managed", True)
    else:
        new_email = state.get("next_email", "switched@example.com")
        state["email"] = new_email
        state["managed"] = state.get("next_managed", True)
        if "next_next_email" in state:
            state["next_email"] = state.pop("next_next_email")
    state_file.write_text(json.dumps(state), encoding="utf-8")
    sys.exit(0)

sys.exit(0)
'''
    dest.write_text(script_content, encoding="utf-8")
    return dest
