"""Round preflight: record versions, upgrade tools, smoke test, rollback on failure, refresh accounts."""

import json
from contextlib import nullcontext
from platform_process import capture_task
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

from . import codex_failover
from . import zcode_update
from .account_pin import smoke_account, SmokeAccountUnavailable
from .accounts import check_account_preflight, get_aswap_cmd, query_aswap_list
from .agent_config import is_aswap_enabled, load_agent_config
from .backends.agy import agy_env, model_for_effort
from .notify import notify_tool_failure
from .run_folders import get_default_runs_dir


def get_tool_cmd(bin_spec: str) -> list[str]:
    """Resolve a tool binary specification into a command list."""
    if bin_spec.endswith(".py") and Path(bin_spec).exists():
        return [sys.executable, str(Path(bin_spec).resolve())]
    found = shutil.which(bin_spec)
    if found:
        if found.endswith(".py"):
            return [sys.executable, found]
        return [found]
    if Path(bin_spec).is_file():
        return [str(Path(bin_spec).resolve())]
    return [bin_spec]


def extract_version_number(output: str) -> str:
    """Extract semantic version string from tool version output."""
    m = re.search(r"(\d+\.\d+\.\d+[\w\.\-]*)", output)
    if m:
        return m.group(1).strip()
    return output.strip()


def get_tool_version(tool_cmd: list[str], env: dict[str, str] | None = None) -> str | None:
    """Run tool --version and return extracted version string."""
    try:
        res = subprocess.run(
            tool_cmd + ["--version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15.0,
            env=env,
        )
        if res.returncode == 0:
            out = res.stdout.strip() or res.stderr.strip()
            return extract_version_number(out)
    except Exception:
        pass
    return None


def resolve_smoke_targets(config_path: Path | None = None) -> dict[str, dict]:
    """Return each tool's configured smoke model; missing or invalid targets are refused."""
    config = load_agent_config(config_path)
    targets = config.get("smoke_targets")
    if not isinstance(targets, dict) or not targets:
        raise ValueError("smoke_targets must be configured before running round preflight")
    resolved: dict[str, dict] = {}
    for tool in ("agy", "codex", "pi"):
        target = targets.get(tool)
        if not isinstance(target, str) or "/" not in target:
            raise ValueError(f"smoke_targets.{tool} must name a {tool}/model target")
        agent, model = target.split("/", 1)
        if agent != tool or not model.strip():
            raise ValueError(f"smoke_targets.{tool} target '{target}' must name the {tool} tool")
        resolved[tool] = {"model": model, "effort": config["agents"][agent]["models"][model].get("effort")}
    return resolved


def build_smoke_checks(agy_cmd: list[str], codex_cmd: list[str], pi_cmd: list[str],
                       smoke_models: dict[str, dict]) -> list[tuple[str, list[str]]]:
    """Build each smoke argv from the configured model and reasoning effort."""
    checks = [
        ("agy", agy_cmd + ["-p", "Reply with exactly: SMOKE-OK", "--model",
                           model_for_effort(smoke_models["agy"]["model"], smoke_models["agy"]["effort"])]),
        ("codex", codex_cmd + ["exec", "--skip-git-repo-check", "-m", smoke_models["codex"]["model"],
                               "Reply with exactly: SMOKE-OK"]),
        ("pi", pi_cmd + ["-p", "--model", smoke_models["pi"]["model"], "Reply with exactly: SMOKE-OK"]),
    ]
    for tool, argv in checks:
        if effort := smoke_models[tool]["effort"]:
            argv.extend(["-c", f'model_reasoning_effort="{effort}"'] if tool == "codex"
                        else ["--thinking" if tool == "pi" else "--effort", effort])
    return checks


def locate_agy_binary() -> Path | None:
    """Find the path to the agy binary for backup/restore."""
    bin_spec = os.environ.get("AGY_BIN", "agy")
    p = Path(bin_spec)
    if p.is_file():
        return p.resolve()
    found = shutil.which(bin_spec)
    if found:
        return Path(found).resolve()
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        candidate = Path(local_app_data) / "agy" / "bin" / "agy.exe"
        if candidate.is_file():
            return candidate.resolve()
    return None


def run_round_preflight(args, notifier=None) -> int:
    """Execute preflight --round steps."""
    runs_dir = Path(args.runs_dir).expanduser().resolve() if getattr(args, "runs_dir", None) else get_default_runs_dir()

    if notifier is None:
        env_log = os.environ.get("AGY_TASK_NOTIFY_LOG")
        if env_log:
            def _env_notifier(tool_name: str, message: str, runs_dir=None):
                p = Path(env_log)
                try:
                    data = json.loads(p.read_text(encoding="utf-8")) if p.exists() else []
                except Exception:
                    data = []
                data.append({"tool": tool_name, "message": message, "runs_dir": str(runs_dir) if runs_dir else None})
                p.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
            notifier = _env_notifier
        else:
            notifier = notify_tool_failure

    try:
        smoke_models = resolve_smoke_targets()
    except (OSError, ValueError) as exc:
        print(f"[preflight] Cannot resolve smoke targets: {exc}")
        return 1

    agy_cmd = get_tool_cmd(os.environ.get("AGY_BIN", "agy"))
    pi_cmd = get_tool_cmd(os.environ.get("PI_BIN", "pi"))
    codex_cmd = get_tool_cmd(os.environ.get("CODEX_BIN", "codex"))
    npm_cmd = get_tool_cmd(os.environ.get("NPM_BIN", "npm"))

    # Step 1: Record versions
    recorded_versions = {
        "agy": get_tool_version(agy_cmd, agy_env()),
        "pi": get_tool_version(pi_cmd),
        "codex": get_tool_version(codex_cmd),
    }
    print(f"[preflight] Recorded versions: agy={recorded_versions['agy']}, pi={recorded_versions['pi']}, codex={recorded_versions['codex']}")

    # Backup standalone agy binary before update
    agy_bin_path = locate_agy_binary()
    agy_backup_path = None
    if agy_bin_path and agy_bin_path.is_file():
        try:
            agy_backup_path = agy_bin_path.with_name(agy_bin_path.name + ".bak")
            shutil.copy2(agy_bin_path, agy_backup_path)
            print(f"[preflight] Backed up agy binary to {agy_backup_path}")
        except Exception as e:
            print(f"[preflight] Warning: Failed to backup agy binary: {e}")
            agy_backup_path = None

    # Step 2: Upgrade agy / pi / codex
    has_upgrade_failure = False
    print("[preflight] Upgrading tools: agy update, pi update self, npm i -g @openai/codex@latest")
    for name, ucmd, timeout in [
        ("agy", agy_cmd + ["update"], 120.0),
        ("pi", pi_cmd + ["update", "self"], 120.0),
        ("codex", npm_cmd + ["i", "-g", "@openai/codex@latest"], 180.0),
    ]:
        try:
            tool_env = agy_env() if name == "agy" else None
            res = subprocess.run(ucmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout, env=tool_env)
            if res.returncode != 0:
                print(f"[preflight] Upgrade for {name} failed (exit code {res.returncode})")
                has_upgrade_failure = True
        except Exception as e:
            print(f"[preflight] Upgrade for {name} encountered error: {e}")
            has_upgrade_failure = True

    # ZCode is not a simple self-update command: build the newest formal tag and switch atomically.
    zcode_update.update_zcode(notifier=notifier, runs_dir=runs_dir)

    # Step 3: Smoke-run each tool
    smoke_checks = build_smoke_checks(agy_cmd, codex_cmd, pi_cmd, smoke_models)

    aswap_enabled = is_aswap_enabled()
    failed_tools = []
    for tool_name, smoke_cmd in smoke_checks:
        print(f"[preflight] Smoke testing {tool_name}...")
        try:
            if tool_name == "codex" and codex_failover.enabled():
                code = codex_failover.smoke(smoke_cmd, timeout_sec=60.0)
            else:
                tool_env = agy_env() if tool_name == "agy" else None
                with smoke_account(smoke_cmd, len(agy_cmd), runs_dir, model=smoke_models["agy"]["model"]) if tool_name == "agy" and aswap_enabled else nullcontext(smoke_cmd) as routed:
                    if tool_name == "agy" and sys.platform.startswith("linux"):
                        res = capture_task(routed, text=True, encoding="utf-8", errors="replace", timeout=60.0, env=tool_env)
                    else:
                        res = subprocess.run(
                            routed, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60.0, env=tool_env)
                code = res.returncode
            if code != 0:
                print(f"[preflight] Smoke test for {tool_name} failed (exit code {code})")
                failed_tools.append(tool_name)
            else:
                print(f"[preflight] Smoke test for {tool_name}: OK")
        except SmokeAccountUnavailable as e:
            print(f"[preflight] Smoke test for {tool_name}: SKIPPED (account unavailable: {e})")
        except Exception as e:
            print(f"[preflight] Smoke test for {tool_name} encountered error: {e}")
            failed_tools.append(tool_name)

    # Step 4: Rollback a tool whose smoke fails and notify
    for tool_name in failed_tools:
        old_v = recorded_versions.get(tool_name)
        if tool_name == "codex":
            if old_v:
                rollback_pkg = f"@openai/codex@{old_v}"
                print(f"[preflight] Rolling back codex to {rollback_pkg}...")
                subprocess.run(npm_cmd + ["i", "-g", rollback_pkg], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=180.0)
                notifier("codex", f"codex 冒烟失败，已回滚到 {rollback_pkg}", runs_dir=runs_dir)
            else:
                notifier("codex", "codex 冒烟失败，未找到旧版本", runs_dir=runs_dir)
        elif tool_name == "pi":
            if old_v:
                rollback_pkg = f"@earendil-works/pi-coding-agent@{old_v}"
                print(f"[preflight] Rolling back pi to {rollback_pkg}...")
                subprocess.run(npm_cmd + ["i", "-g", rollback_pkg], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=180.0)
                notifier("pi", f"pi 冒烟失败，已回滚到 {rollback_pkg}", runs_dir=runs_dir)
            else:
                notifier("pi", "pi 冒烟失败，未找到旧版本", runs_dir=runs_dir)
        elif tool_name == "agy":
            if agy_backup_path and agy_backup_path.is_file() and agy_bin_path:
                print(f"[preflight] Restoring agy binary from backup {agy_backup_path}...")
                try:
                    shutil.copy2(agy_backup_path, agy_bin_path)
                    agy_backup_path.unlink(missing_ok=True)
                    notifier("agy", "agy 冒烟失败，已从备份还原", runs_dir=runs_dir)
                except Exception as e:
                    notifier("agy", f"agy 冒烟失败，从备份还原出错: {e}", runs_dir=runs_dir)
            else:
                notifier("agy", "agy 冒烟失败，未找到旧版本备份", runs_dir=runs_dir)

    # Cleanup backup if agy smoke succeeded
    if "agy" not in failed_tools and agy_backup_path and agy_backup_path.exists():
        try:
            agy_backup_path.unlink(missing_ok=True)
        except Exception:
            pass

    # Step 5: aswap refresh + aswap list --json and pick accounts
    has_account_failure = False
    if aswap_enabled:
        aswap_cmd = get_aswap_cmd()
        if aswap_cmd:
            print("[preflight] Refreshing aswap accounts...")
            try:
                res_ref = subprocess.run(aswap_cmd + ["refresh"], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60.0)
                if res_ref.returncode != 0:
                    print(f"[preflight] aswap refresh failed (exit code {res_ref.returncode})")
                    has_account_failure = True
            except Exception as e:
                print(f"[preflight] aswap refresh encountered error: {e}")
                has_account_failure = True
            query_aswap_list()
            ok_acct, picked_acct = check_account_preflight(runs_dir=runs_dir)
            print(f"[preflight] Picked account: {picked_acct} (managed: {ok_acct})")
            if not ok_acct:
                has_account_failure = True
        else:
            print("[preflight] aswap not available; skipping account refresh")

    return 1 if (failed_tools or has_upgrade_failure or has_account_failure) else 0
