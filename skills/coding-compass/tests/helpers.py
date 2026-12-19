import json
import os
from pathlib import Path
import sys
import time
from typing import Any
import unittest

try:
    from .helpers_text import assert_text_in
    from .helpers_cmd import spawn_cmd, run_cli
except ImportError:
    from helpers_text import assert_text_in
    from helpers_cmd import spawn_cmd, run_cli

os.environ["CODING_COMPASS_TEST"] = "1"
os.environ.setdefault("AGY_TASK_BRIEF_CHECK", "0")
os.environ.pop("AGY_TASK_RUN_ID", None)
sys.path.insert(0, str(Path(__file__).resolve().parent)); __import__("suite_guard")  # never start a real model
_suite_runs = os.environ.get("CODING_COMPASS_SUITE_RUNS_DIR")
if _suite_runs: os.environ["AGY_TASK_RUNS_DIR"] = _suite_runs
else: os.environ.pop("AGY_TASK_RUNS_DIR", None)

def slow(obj: Any) -> Any:
    """Mark a test method or TestCase class as slow.

    Skipped when CODING_COMPASS_FAST is set (e.g. via run_fast.py).
    Full suite (python -m unittest discover) runs all tests.
    """
    setattr(obj, "__slow__", True)
    if os.environ.get("CODING_COMPASS_FAST") == "1":
        return unittest.skip("slow test (skipped in fast set)")(obj)
    return obj

def use_temp_home(testcase: Any, premium_accounts: list[str] | None = None) -> Path:
    """Point HOME at a temp config so tests never read the caller's local config."""
    home = Path(testcase.temp_dir) / "home"
    config = home / ".config" / "compass" / "local.json"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(json.dumps({
        "schema_version": 1,
        "accounts": {"premium_accounts": list(premium_accounts or [])},
    }), encoding="utf-8")
    os.environ["HOME"] = str(home)
    os.environ["USERPROFILE"] = str(home)
    return home

def wait_for_host_exit(
    runs_dir: Path,
    run_id: str | None = None,
    timeout: float = 30.0,
) -> bool:
    """Wait until detached hosts have exited before deleting their temp dir.

    A host still rewriting ``run.json`` counts as pending, and so does a
    run.json that has no positive ``host_pid`` yet: a host that has not
    written its new PID is still awaited. With ``run_id`` only that run is
    watched, otherwise every ``*/run.json`` under ``runs_dir``. Returns False
    when ``timeout`` expires so callers can assert.
    """
    scripts = str(Path(__file__).resolve().parent.parent / "scripts")
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    from platform_process import pid_alive

    root = Path(runs_dir) / run_id if run_id else Path(runs_dir)
    deadline = time.monotonic() + timeout
    while True:
        pending = False
        run_jsons = [root / "run.json"] if run_id else sorted(root.glob("*/run.json"))
        for path in run_jsons:
            try:
                pid = json.loads(path.read_text(encoding="utf-8")).get("host_pid")
            except (OSError, ValueError):
                pending = True
                continue
            if isinstance(pid, int) and pid > 0:
                pending |= pid_alive(pid)
            else:
                pending = True
        if not pending:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.02)


def codex_first_agents_config(directory: Path) -> Path:
    """Synthetic agents config whose worker fallback runs codex first, then agy."""
    try:
        from .model_config_fixtures import build_model_config
    except ImportError:
        from model_config_fixtures import build_model_config
    cfg = build_model_config()
    fallbacks = ["codex/model-a", "agy/model-c"]
    cfg["roles"]["fallback_workers"] = list(fallbacks)
    cfg["task_fallbacks"]["worker"] = list(fallbacks)
    cfg["task_fallbacks"]["worker_hard"] = list(fallbacks)
    path = Path(directory) / "agents_codex_first.json"
    path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
    return path


def create_fake_agy(
    dest_path: Path,
    record_file: Path | None = None,
    default_conv_id: str = "conv-fake-1",
) -> Path:
    """Create a fake agy Python executable for tests.

    Supports:
    - --conversation <id>
    - -p <prompt>
    - writing invocation details to FAKE_AGY_RECORD_FILE or record_file
    - FAKE_AGY_MODE environment variable:
        'success' (default): returns init and result event with SUCCESS
        'bare_429': returns HTTP 429 error without quota keywords, exit 1
        'exhaustion_once': fails turn 1 with RESOURCE_EXHAUSTED, succeeds on turn 2
        'exhaustion_always': always fails with quota exhaustion keywords, exit 1
    """
    dest = Path(dest_path)
    dest.parent.mkdir(parents=True, exist_ok=True)

    rec_code = ""
    if record_file:
        rec_code = f"""
record_file = Path(r"{record_file.resolve()}")
try:
    with open(record_file, "w", encoding="utf-8") as f:
        json.dump({{
            "cwd": os.getcwd(),
            "AGY_TASK_RUN_ID": os.environ.get("AGY_TASK_RUN_ID"),
            "conv_id": conv_id,
            "prompt": prompt,
            "args": args,
        }}, f)
except Exception:
    pass
"""

    script_content = f'''import sys
import json
import os
from pathlib import Path

args = sys.argv[1:]
conv_id = "{default_conv_id}"
for i, arg in enumerate(args):
    if arg == "--conversation" and i + 1 < len(args):
        conv_id = args[i + 1]

prompt = ""
if "-p" in args:
    p_idx = args.index("-p")
    if p_idx + 1 < len(args):
        prompt = args[p_idx + 1]

env_rec = os.environ.get("FAKE_AGY_RECORD_FILE")
if env_rec:
    try:
        with open(env_rec, "w", encoding="utf-8") as f:
            json.dump({{
                "cwd": os.getcwd(),
                "AGY_TASK_RUN_ID": os.environ.get("AGY_TASK_RUN_ID"),
                "conv_id": conv_id,
                "prompt": prompt,
                "args": args,
            }}, f)
    except Exception:
        pass
{rec_code}
env_log = os.environ.get("FAKE_AGY_LOG_FILE")
if env_log:
    p_log = Path(env_log)
    logs = []
    if p_log.exists():
        try:
            logs = json.loads(p_log.read_text(encoding="utf-8"))
        except Exception:
            pass
    logs.append(args)
    p_log.write_text(json.dumps(logs), encoding="utf-8")

mode = os.environ.get("FAKE_AGY_MODE", "success")

if mode == "success":
    print(json.dumps({{"event": "init", "conversation_id": conv_id}}))
    print(json.dumps({{"event": "step_update", "step_update": {{"conversation_id": conv_id, "step_index": 0, "state": "DONE", "step_type": "user_input"}}}}))
    custom_resp = os.environ.get("FAKE_AGY_RESPONSE")
    resp_val = custom_resp if custom_resp is not None else (f"Reply to: {{prompt[:20]}}" if prompt else "Done")
    print(json.dumps({{
        "event": "result",
        "result": {{
            "conversation_id": conv_id,
            "status": "SUCCESS",
            "response": resp_val,
            "duration_seconds": 0.1,
            "num_turns": 1,
            "usage": {{"total_tokens": 10}},
        }}
    }}))
    sys.exit(0)
elif mode == "bare_429":
    print(json.dumps({{"event": "init", "conversation_id": conv_id}}))
    sys.stderr.write("HTTP 429 Too Many Requests: temporary rate limit\\n")
    print(json.dumps({{
        "event": "result",
        "result": {{"status": "ERROR", "error": "HTTP 429 Too Many Requests", "conversation_id": conv_id}}
    }}))
    sys.exit(1)
elif mode == "exhaustion_once":
    call_count = 1
    if env_log and Path(env_log).exists():
        try:
            call_count = len(json.loads(Path(env_log).read_text(encoding="utf-8")))
        except Exception:
            pass
    print(json.dumps({{"event": "init", "conversation_id": conv_id}}))
    if call_count == 1:
        sys.stderr.write("429 RESOURCE_EXHAUSTED: quota exceeded for current model\\n")
        print(json.dumps({{
            "event": "result",
            "result": {{"status": "ERROR", "error": "RESOURCE_EXHAUSTED: quota exceeded", "conversation_id": conv_id}}
        }}))
        sys.exit(1)
    else:
        print(json.dumps({{
            "event": "result",
            "result": {{"status": "SUCCESS", "response": "resumed ok", "conversation_id": conv_id}}
        }}))
        sys.exit(0)
elif mode == "exhaustion_always":
    print(json.dumps({{"event": "init", "conversation_id": conv_id}}))
    sys.stderr.write("Resource has been exhausted (quota exceeded)\\n")
    print(json.dumps({{
        "event": "result",
        "result": {{"status": "ERROR", "error": "Quota exhausted", "conversation_id": conv_id}}
    }}))
    sys.exit(1)
else:
    print(json.dumps({{"event": "init", "conversation_id": conv_id}}))
    print(json.dumps({{"event": "result", "result": {{"status": "SUCCESS", "response": "Default", "conversation_id": conv_id}}}}))
    sys.exit(0)
'''

    dest.write_text(script_content, encoding="utf-8")
    return dest


# Fake aswap lives separately to keep each helper module within the line limit.
try:
    from .helpers_aswap import create_fake_aswap, enable_aswap_config, with_model_pins
except ImportError:
    from helpers_aswap import create_fake_aswap, enable_aswap_config, with_model_pins


def create_finished_run(
    runs_dir: Path,
    run_id: str,
    status: str = "SUCCESS",
    turn_count: int = 1,
    title: str | None = None,
    conversation_id: str | None = None,
    parent_session_id: str | None = None,
    parent_run_id: str | None = None,
    ticket_links: list | None = None,
) -> Path:
    """Create a finished run folder in runs_dir and return latest turn result.json path."""
    run_dir = Path(runs_dir) / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    cid = conversation_id or f"conv-{run_id}"

    run_data = {
        "run_id": run_id,
        "title": title or run_id,
        "kind": "nested" if parent_run_id else "worker",
        "backend": "agy",
        "turn_count": turn_count,
        "latest_status": status,
        "conversation_id": cid,
        "parent_session_id": parent_session_id,
        "parent_run_id": parent_run_id,
        "ticket_links": ticket_links or [],
    }
    (run_dir / "run.json").write_text(json.dumps(run_data, indent=2), encoding="utf-8")

    res_data = {}
    for t in range(1, turn_count + 1):
        t_dir = run_dir / "turns" / f"{t:03d}"
        t_dir.mkdir(parents=True, exist_ok=True)
        (t_dir / "brief.md").write_text(f"Brief {t}", encoding="utf-8")
        res_data = {
            "conversation_id": cid,
            "status": status,
            "exit_code": 0 if status == "SUCCESS" else 1,
            "response": f"Reply {t}",
            "duration": 0.1,
            "num_turns": 1,
        }
        (t_dir / "result.json").write_text(json.dumps(res_data, indent=2), encoding="utf-8")

    (run_dir / "result.json").write_text(json.dumps(res_data, indent=2), encoding="utf-8")
    return run_dir / "turns" / f"{turn_count:03d}" / "result.json"


def create_running_run(
    runs_dir: Path,
    run_id: str,
    turn_count: int = 1,
    title: str | None = None,
    parent_session_id: str | None = None,
    parent_run_id: str | None = None,
) -> Path:
    """Create a currently-running run folder and return active turn directory."""
    run_dir = Path(runs_dir) / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    cid = f"conv-{run_id}"

    run_data = {
        "run_id": run_id, "title": title or run_id,
        "kind": "nested" if parent_run_id else "worker", "backend": "agy",
        "turn_count": turn_count, "latest_status": "RUNNING",
        "conversation_id": cid, "parent_session_id": parent_session_id,
        "parent_run_id": parent_run_id,
    }
    (run_dir / "run.json").write_text(json.dumps(run_data, indent=2), encoding="utf-8")

    for t in range(1, turn_count):
        t_dir = run_dir / "turns" / f"{t:03d}"
        t_dir.mkdir(parents=True, exist_ok=True)
        (t_dir / "brief.md").write_text(f"Brief {t}", encoding="utf-8")
        res_data = {"conversation_id": cid, "status": "SUCCESS", "exit_code": 0, "response": f"Reply {t}"}
        (t_dir / "result.json").write_text(json.dumps(res_data, indent=2), encoding="utf-8")

    curr_t_dir = run_dir / "turns" / f"{turn_count:03d}"
    curr_t_dir.mkdir(parents=True, exist_ok=True)
    (curr_t_dir / "brief.md").write_text("Working on it...", encoding="utf-8")
    return curr_t_dir


def find_free_port() -> int:
    """Find and return an available free ephemeral TCP port on loopback."""
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]

