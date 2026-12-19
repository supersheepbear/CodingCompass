"""Run folders structure, paths, git metadata, and reserved runs-dir entries."""

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

_SCRIPTS_DIR = Path(__file__).resolve().parent.parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))
import git_remotes
from platform_ops import run_pid_alive as is_pid_alive

def _load_default_model_effort() -> tuple[str, str]:
    from .agent_config import resolve_agent_model
    _, model, info = resolve_agent_model()
    return model, info.get("effort", "high")


def __getattr__(name: str):
    if name == "DEFAULT_MODEL":
        return _load_default_model_effort()[0]
    if name == "DEFAULT_EFFORT":
        return _load_default_model_effort()[1]
    raise AttributeError(name)


def get_default_runs_dir() -> Path:
    env_dir = os.environ.get("AGY_TASK_RUNS_DIR") or os.environ.get("CODING_COMPASS_SUITE_RUNS_DIR")
    if env_dir and env_dir.strip():
        return Path(env_dir).expanduser().resolve()
    return Path.home() / ".agent-runs"



def is_reserved_runs_entry(name: str | Path) -> bool:
    """Return True if name is a reserved top-level entry in runs_dir (starts with '_')."""
    entry_name = name.name if isinstance(name, Path) else str(name)
    return entry_name.startswith("_")


def get_git_info(cwd: Path) -> tuple[str | None, str | None, Path | None]:
    """Returns (worktree_path, branch, exclude_file_path)."""
    def _git(*args: str) -> str | None:
        res = subprocess.run(
            ["git", "-C", str(cwd), *args],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=2.0,
        )
        return res.stdout.strip() if res.returncode == 0 else None

    try:
        worktree = _git("rev-parse", "--show-toplevel")
        if worktree is None:
            return None, None, None
        branch = _git("rev-parse", "--abbrev-ref", "HEAD")
        raw_ex = _git("rev-parse", "--git-path", "info/exclude")
        exclude_path = None
        if raw_ex:
            p = Path(raw_ex)
            exclude_path = p if p.is_absolute() else (cwd / p).resolve()
        return worktree, branch, exclude_path
    except Exception:
        return None, None, None


def derive_parent_transcript_hint(parent_session_id: str | None, project_dir: Path | None) -> str | None:
    if not parent_session_id:
        return None

    env_hint = os.environ.get("CLAUDE_TRANSCRIPTS_DIR")
    if env_hint:
        p = Path(env_hint).expanduser().resolve()
        if p.is_dir():
            return str(p)

    claude_config = os.environ.get("CLAUDE_CONFIG_DIR")
    claude_dir = Path(claude_config).expanduser().resolve() if claude_config else Path.home() / ".claude"
    projects_dir = claude_dir / "projects"
    if not projects_dir.is_dir():
        return None

    slug = None
    if project_dir:
        slug = re.sub(r"[^a-zA-Z0-9]", "-", str(project_dir.resolve()))
        candidate = projects_dir / slug
        if (candidate / f"{parent_session_id}.jsonl").exists():
            return str(candidate.resolve())

    try:
        for p in projects_dir.iterdir():
            if p.is_dir() and (p / f"{parent_session_id}.jsonl").exists():
                return str(p.resolve())
    except Exception:
        pass

    if slug:
        candidate = projects_dir / slug
        if candidate.is_dir():
            return str(candidate.resolve())

    return None


def sync_run_json_turn_start(
    run_json_path: Path,
    task_id: str,
    title: str | None,
    current_turn: int,
    parent_id: str | None,
    cwd: Path,
    worktree: str | None,
    branch: str | None,
    current_account: str,
    ticket_links: list[dict] | None,
    group: str | None = None,
    spec: dict | None = None,
    agent: str | None = None,
    model: str | None = None,
    effort: str | None = None,
    task_role: str | None = None,
    brief_body_offset: int | None = None,
) -> dict:
    now_iso = datetime.now(timezone.utc).isoformat()
    run_data = {}
    if run_json_path.exists():
        try:
            run_data = json.loads(run_json_path.read_text(encoding="utf-8"))
        except Exception:
            run_data = {}

    if current_turn == 1 and ("run_id" not in run_data or "created_at" not in run_data):
        parent_run_id = parent_id or os.environ.get("AGY_TASK_RUN_ID")
        parent_session_id = os.environ.get("CLAUDE_CODE_SESSION_ID")
        kind = "nested" if parent_run_id else "worker"
        project = str(Path(worktree).resolve()) if worktree else str(cwd.resolve())
        repo = get_git_github_repo(cwd)
        parent_transcript_hint = derive_parent_transcript_hint(parent_session_id, Path(project))
        existing_group = run_data.get("group")
        existing_spec = run_data.get("spec")
        act_agent = agent or run_data.get("agent") or run_data.get("backend") or "agy"
        act_model = model or run_data.get("model")
        if not act_model:
            from .agent_config import resolve_agent_model
            _, act_model, default_info = resolve_agent_model()
            if effort is None and not run_data.get("effort"):
                effort = default_info.get("effort", "high")
        act_effort = effort if effort is not None else run_data.get("effort", "high")
        previous = run_data
        run_data = {
            "run_id": task_id,
            "title": title or task_id,
            "kind": kind,
            "agent": act_agent,
            "backend": act_agent,
            "model": act_model,
            "effort": act_effort,
            "cwd": str(cwd.resolve()),
            "session_cwd": str(cwd.resolve()),
            "project": project,
            "branch": branch,
            "repo": repo,
            "created_at": now_iso,
            "updated_at": now_iso,
            "turn_count": 1,
            "latest_status": "RUNNING",
            "conversation_id": None,
            "account": current_account,
            "account_switches": [],
            "parent_session_id": parent_session_id,
            "parent_run_id": parent_run_id,
            "parent_transcript_hint": parent_transcript_hint,
            "ticket_links": list(ticket_links) if ticket_links is not None else [],
            "group": group if group is not None else existing_group,
            "spec": spec if spec is not None else existing_spec,
        }
        # keep fields written earlier by spawn (budget_sec, paid, ...) that this rebuild does not set
        run_data = {**{k: v for k, v in previous.items() if k not in run_data}, **run_data}
        if task_role is not None:
            run_data["task_role"] = task_role
        if "host_pid" not in run_data:
            from .quota_wait import current_host_identity
            run_data.update(current_host_identity(task_id))
    else:
        from .quota_wait import current_host_identity
        run_data["turn_count"] = current_turn
        run_data["latest_status"] = "RUNNING"
        run_data["cwd"] = str(cwd.resolve())
        run_data["updated_at"] = now_iso
        run_data["account"] = current_account
        run_data.pop("host_pid", None)
        run_data.pop("host_create_time", None)
        run_data.update(current_host_identity(task_id))
        if effort is not None:
            run_data["effort"] = effort
        if task_role is not None:
            run_data["task_role"] = task_role
        if "account_switches" not in run_data:
            run_data["account_switches"] = []
        if "group" not in run_data:
            run_data["group"] = group
        if "spec" not in run_data:
            run_data["spec"] = spec
    if brief_body_offset is not None:
        if current_turn == 1:
            run_data["brief_body_offset"] = brief_body_offset
        else:
            run_data.setdefault("brief_body_offsets", {})[str(current_turn)] = brief_body_offset
    run_json_path.write_text(json.dumps(run_data, indent=2, ensure_ascii=False), encoding="utf-8")
    try:
        from .board_bridge import refresh_run_board
        refresh_run_board(run_json_path)
    except Exception as exc:
        sys.stderr.write(f"Warning: 进度板自动动作失败：{exc}\n")
    return run_data


def record_start_failure(run_json_path: Path, result_path: Path, *, task_id: str,
                         agent: str, model: str | None, reason: str,
                         account: str | None = None, conversation_id: str | None = None) -> None:
    """Persist a pre-launch refusal so the run folder keeps its real reason."""
    if has_previous_turn(run_json_path):
        return
    now = datetime.now(timezone.utc).isoformat()
    try:
        data = json.loads(run_json_path.read_text(encoding="utf-8")) if run_json_path.exists() else {}
    except Exception:
        data = {}
    data.setdefault("run_id", task_id)
    data.setdefault("title", task_id)
    data.setdefault("agent", agent)
    data.setdefault("backend", agent)
    data.setdefault("model", model)
    data.setdefault("account", "unknown")
    data.setdefault("account_switches", [])
    data.setdefault("conversation_id", None)
    data.setdefault("created_at", now)
    payload = {"status": "ERROR", "exit_code": 1, "error": reason, "response": "",
               "agent": agent, "model": model, "account": data.get("account")}
    for path, content in ((run_json_path, data), (result_path, payload)):
        try:
            _write_json_atomic(path, content)
        except Exception as e:
            sys.stderr.write(f"failed to write {path.name} for start failure: {e}\n")
    if account is not None:
        update_run_json_turn_end(run_json_path, "ERROR", account, conversation_id)
    finish_run(run_json_path, "ERROR", data.get("turn_count") or 1, force=True)


def update_run_json_turn_end(
    run_json_path: Path,
    status: str,
    account: str,
    conversation_id: str | None,
    review_turn: dict | None = None,
):
    if not run_json_path.exists():
        return
    try:
        run_data = json.loads(run_json_path.read_text(encoding="utf-8"))
        run_data["latest_status"] = status
        run_data["updated_at"] = datetime.now(timezone.utc).isoformat()
        run_data["account"] = account
        if not run_data.get("conversation_id") and conversation_id:
            run_data["conversation_id"] = conversation_id
        if review_turn is not None:
            history = list(run_data.get("review_turns") or [])
            turn_num = review_turn.get("turn")
            history = [item for item in history if not (isinstance(item, dict) and item.get("turn") == turn_num)]
            history.append(review_turn)
            run_data["review_turns"] = history
        _write_json_atomic(run_json_path, run_data)
    except Exception as e:
        sys.stderr.write(f"failed to update run.json at turn end: {e}\n")


def has_previous_turn(run_json_path: Path) -> bool:
    turns_dir = Path(run_json_path).parent / "turns"
    return turns_dir.is_dir() and any(turns_dir.glob("*/result.json"))


def _write_json_atomic(path: Path, payload: dict, *, indent: int | None = 2) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, indent=indent, ensure_ascii=False)
        os.replace(tmp_path, path)
    finally:
        tmp_path.unlink(missing_ok=True)


def _copy_file_atomic(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    data = Path(src).read_bytes()
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{dst.name}.", suffix=".tmp", dir=str(dst.parent)
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
        os.replace(tmp_path, dst)
    finally:
        tmp_path.unlink(missing_ok=True)


def finish_run(run_json_path: Path, status: str, turn: int, *, force: bool = False) -> None:
    """Write the run's final status, then wake the supervisor best-effort."""
    if not status:
        return
    try:
        run_data = json.loads(run_json_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        if not force:
            return
        run_data = {}
    current_turn = run_data.get("turn_count") or 1
    if current_turn != turn:
        return
    current = run_data.get("latest_status")
    if current == "STOPPED" and status != "STOPPED":
        return
    if current != status and (current or force):
        run_data["latest_status"] = status
        run_data["updated_at"] = datetime.now(timezone.utc).isoformat()
        _write_json_atomic(run_json_path, run_data)
    from . import supervisor_wake

    run_dir = Path(run_json_path).parent
    supervisor_wake.wake_after_run(run_dir, run_dir.name, status, turn)
    try:
        from .board_bridge import refresh_run_board
        refresh_run_board(run_json_path)
    except Exception as exc:
        sys.stderr.write(f"Warning: 进度板自动动作失败：{exc}\n")


def finish_resume(run_json_path: Path, rc: int, turn: int) -> int:
    """Close a resume exit that left no terminal status, then return rc."""
    if rc and run_json_path.is_file():
        try:
            run_data = json.loads(run_json_path.read_text(encoding="utf-8"))
            if run_data.get("latest_status") in (None, "RUNNING"):
                finish_run(run_json_path, "ERROR", turn)
        except (OSError, ValueError):
            pass
    return rc


def update_run_json_fields(run_json_path: Path, **fields) -> None:
    """Merge selected fields into the latest run.json without replacing the rest."""
    if not run_json_path.exists():
        return
    try:
        run_data = json.loads(run_json_path.read_text(encoding="utf-8"))
        run_data.update(fields)
        run_json_path.write_text(json.dumps(run_data, indent=2, ensure_ascii=False), encoding="utf-8")
    except Exception as e:
        sys.stderr.write(f"failed to update run.json fields: {e}\n")


parse_github_remote = git_remotes.parse_github_remote
get_git_github_repo = git_remotes.resolve_git_github_repo


def check_turn_interrupted(turn_dir: Path, stale_sec: float | None = None) -> bool:
    """Check if a turn folder meets the INTERRUPTED criteria."""
    if (turn_dir / "result.json").is_file():
        return False

    from .quota_wait import turn_is_waiting
    if turn_is_waiting(turn_dir):
        return False

    if stale_sec is None:
        try:
            stale_sec = float(os.environ.get("AGY_TASK_STALE_STREAM_SEC", "120.0"))
        except ValueError:
            stale_sec = 120.0

    pid_file = turn_dir / "pid"
    if pid_file.is_file():
        try:
            pid = int(pid_file.read_text(encoding="utf-8").strip())
            if is_pid_alive(pid):
                return False
        except (ValueError, OSError):
            return False

    # Stale check falls back to stream / brief / run.json mtime
    candidates = [
        turn_dir / "stream.ndjson",
        turn_dir / "brief.md",
        turn_dir / "run.json",
        turn_dir.parent.parent / "run.json",
        turn_dir.parent / "run.json",
    ]
    for cand in candidates:
        if cand.is_file():
            return (time.time() - cand.stat().st_mtime) > stale_sec
    return False


def _read_run_json(run_dir: Path) -> dict:
    try:
        data = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def check_run_interrupted(run_dir: Path, stale_sec: float | None = None) -> bool:
    """Check if the latest turn of a run is interrupted."""
    from .quota_wait import host_process_state
    data = _read_run_json(run_dir)
    if host_process_state(data) == "alive":
        return False
    try:
        turn_count = int(data.get("turn_count", 1))
    except Exception:
        turn_count = 1
    turns_dir = run_dir / "turns"
    if turns_dir.is_dir():
        turn_dir = turns_dir / f"{turn_count:03d}"
        if not turn_dir.is_dir():
            digit_dirs = sorted(d for d in turns_dir.iterdir() if d.is_dir() and d.name.isdigit())
            if digit_dirs:
                turn_dir = digit_dirs[-1]
        return check_turn_interrupted(turn_dir, stale_sec=stale_sec) if turn_dir.is_dir() else False
    return check_turn_interrupted(run_dir, stale_sec=stale_sec)


def check_and_mark_interrupted(run_dir: Path, stale_sec: float | None = None, write_result: bool = True) -> bool:
    """If run is interrupted, update run.json latest_status to 'INTERRUPTED' and return True."""
    if not check_run_interrupted(run_dir, stale_sec=stale_sec):
        return False
    from .quota_wait import host_process_state
    if write_result and host_process_state(_read_run_json(run_dir)) == "exited":
        from .stop import record_host_interrupted
        record_host_interrupted(run_dir, update_status=False)
    run_json_path = run_dir / "run.json"
    if run_json_path.is_file():
        try:
            data = json.loads(run_json_path.read_text(encoding="utf-8"))
            if data.get("latest_status") in (None, "", "RUNNING", "WAITING_QUOTA"):
                finish_run(run_json_path, "INTERRUPTED", data.get("turn_count") or 1, force=True)
        except Exception as e:
            sys.stderr.write(f"failed to update run.json to INTERRUPTED: {e}\n")
    return True


def _read_text_or_empty(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return ""


_RESUME_NEW_SESSION_HEADER = "## 上一轮你的结论"
_RESUME_NEW_SESSION_LIMIT = 4000


def _latest_reply_with_status(run_dir: Path, before_turn: int) -> tuple[str, str]:
    turns_dir = run_dir / "turns"
    if not turns_dir.is_dir():
        return "", ""
    for turn_dir in sorted((p for p in turns_dir.iterdir() if p.is_dir() and p.name.isdecimal()),
                           key=lambda p: int(p.name), reverse=True):
        if int(turn_dir.name) >= before_turn:
            continue
        try:
            result = json.loads((turn_dir / "result.json").read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            continue
        response = str(result.get("response") or "").strip()
        if response:
            return str(result.get("status") or "UNKNOWN").upper(), response
    return "", ""


def _resume_new_session_prompt(run_dir: Path, current_turn: int, resume_brief: str) -> str:
    status, previous = _latest_reply_with_status(run_dir, current_turn)
    if len(previous) > _RESUME_NEW_SESSION_LIMIT:
        previous = previous[:_RESUME_NEW_SESSION_LIMIT].rstrip() + "\n…（上一轮回复已截断）"
    header = _RESUME_NEW_SESSION_HEADER + (f"（上一轮终态：{status}）" if previous else "")
    return f"{header}\n{previous or '（上一轮没有可摘录的回复）'}\n\n{resume_brief}"


def _read_brief_tail_options(run_json_path: Path) -> dict | None:
    """Return the spawn-recorded tail switches, or None when this run never had a standard tail."""
    try:
        data = json.loads(run_json_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    options = data.get("brief_tail_options") if isinstance(data, dict) else None
    return options if isinstance(options, dict) else None
