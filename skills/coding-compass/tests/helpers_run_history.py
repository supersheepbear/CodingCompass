import json
import os
from pathlib import Path
import sys
from typing import Any, Dict, List, Optional
import unittest

os.environ["CODING_COMPASS_TEST"] = "1"
os.environ.setdefault("AGY_TASK_BRIEF_CHECK", "0")
os.environ.pop("AGY_TASK_RUN_ID", None)
_suite_runs = os.environ.get("CODING_COMPASS_SUITE_RUNS_DIR")
if _suite_runs: os.environ["AGY_TASK_RUNS_DIR"] = _suite_runs
else: os.environ.pop("AGY_TASK_RUNS_DIR", None)

try:
    from .helpers import slow
except ImportError:
    try:
        from helpers import slow
    except ImportError:
        def slow(obj: Any) -> Any:
            setattr(obj, "__slow__", True)
            if os.environ.get("CODING_COMPASS_FAST") == "1":
                return unittest.skip("slow test (skipped in fast set)")(obj)
            return obj


def create_fake_gh(
    dest_path: Path | str,
    responses_file: Optional[Path | str] = None,
    record_file: Optional[Path | str] = None,
) -> Path:
    """Create a fake gh Python executable for tests.

    Supports:
    - -F cursor=...
    - reading JSON responses from FAKE_GH_RESPONSES_FILE or responses_file
    - recording invocations to FAKE_GH_RECORD_FILE or record_file
    """
    dest = Path(dest_path)
    dest.parent.mkdir(parents=True, exist_ok=True)

    rf_init = ""
    if responses_file:
        rf_init = f'default_responses_file = r"{Path(responses_file).resolve()}"\n'
    else:
        rf_init = 'default_responses_file = None\n'

    rec_init = ""
    if record_file:
        rec_init = f'default_record_file = r"{Path(record_file).resolve()}"\n'
    else:
        rec_init = 'default_record_file = None\n'

    script_content = f'''import sys
import json
import os

{rf_init}{rec_init}responses_file = os.environ.get("FAKE_GH_RESPONSES_FILE") or default_responses_file
if not responses_file or not os.path.exists(responses_file):
    sys.stderr.write("No responses file configured\\n")
    sys.exit(1)

with open(responses_file, "r", encoding="utf-8") as f:
    config = json.load(f)

record_file = os.environ.get("FAKE_GH_RECORD_FILE") or default_record_file
if record_file:
    records = []
    if os.path.exists(record_file):
        try:
            with open(record_file, "r", encoding="utf-8") as rf:
                records = json.load(rf)
        except Exception:
            records = []
    records.append(sys.argv[1:])
    with open(record_file, "w", encoding="utf-8") as rf:
        json.dump(records, rf)

cursor = None
for i, arg in enumerate(sys.argv):
    if arg == "-F" and i + 1 < len(sys.argv):
        val = sys.argv[i + 1]
        if val.startswith("cursor="):
            cursor = val.split("cursor=", 1)[1]

pages = config.get("pages", {{}})
key = cursor if cursor else "__first__"
resp = pages.get(key)
if resp is None:
    exit_code = config.get("exit_code", 1)
    err_msg = config.get("error_message", f"Unexpected cursor {{cursor}}")
    sys.stderr.write(err_msg + "\\n")
    sys.exit(exit_code)

if isinstance(resp, dict) and "raw_output" in resp:
    sys.stdout.buffer.write(resp["raw_output"].encode("utf-8"))
    sys.exit(resp.get("exit_code", 0))

if isinstance(resp, dict) and "exit_code" in resp:
    sys.stderr.write(resp.get("error_message", "Error") + "\\n")
    sys.exit(resp["exit_code"])

sys.stdout.buffer.write(json.dumps(resp, ensure_ascii=False).encode("utf-8"))
sys.exit(0)
'''
    dest.write_text(script_content, encoding="utf-8")
    return dest


def create_synthetic_transcript(
    proj_dir: Path,
    session_id: str,
    records: List[Dict[str, Any]],
    custom_title: Optional[str] = None,
    cwd: Optional[str] = None,
) -> Path:
    """Create a synthetic Claude Code transcript .jsonl file."""
    proj_dir = Path(proj_dir)
    proj_dir.mkdir(parents=True, exist_ok=True)
    t_file = proj_dir / f"{session_id}.jsonl"

    lines = []
    if custom_title:
        lines.append(json.dumps({"type": "custom-title", "customTitle": custom_title}))

    for rec in records:
        if cwd and rec.get("type") == "user" and "cwd" not in rec:
            rec = dict(rec)
            rec["cwd"] = cwd
        lines.append(json.dumps(rec))

    t_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return t_file


def create_fake_agy(dest_path: Path | str) -> Path:
    """Create a synthetic agy executable for testing run spawning."""
    dest = Path(dest_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(
        '''import sys
import json
import os

args = sys.argv[1:]
conv_id = "conv-fake-1"
for i, arg in enumerate(args):
    if arg == "--conversation" and i + 1 < len(args):
        conv_id = args[i + 1]

prompt = ""
if "-p" in args:
    p_idx = args.index("-p")
    if p_idx + 1 < len(args):
        prompt = args[p_idx + 1]

print(json.dumps({"event": "init", "conversation_id": conv_id}))
print(json.dumps({
    "event": "step_update",
    "step_update": {"conversation_id": conv_id, "step_index": 0, "state": "DONE", "step_type": "user_input"}
}))
print(json.dumps({
    "event": "result",
    "result": {
        "conversation_id": conv_id,
        "status": "SUCCESS",
        "response": f"Reply to: {prompt[:20]}",
        "duration_seconds": 0.5,
        "num_turns": 1,
        "usage": {"total_tokens": 100}
    }
}))
sys.exit(0)
''',
        encoding="utf-8",
    )
    return dest

