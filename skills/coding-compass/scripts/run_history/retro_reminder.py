"""Retrospective reminder logic for Coding Compass."""

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import time
from typing import Any, Callable, Dict, Optional, Tuple, Union

from .common import is_reserved_runs_entry


def find_repo_root(start: Optional[Union[str, Path]] = None) -> Path:
    """Locate the git repository root starting from start or cwd."""
    cur = Path(start or Path.cwd()).resolve()
    for p in [cur, *cur.parents]:
        if (p / ".git").exists():
            return p
    return cur


def get_repo_key(repo_root: Optional[Union[str, Path]]) -> str:
    """Generate a sanitized identifier for repository isolation."""
    if not repo_root:
        return "default"
    p = Path(repo_root).resolve()
    return re.sub(r"[^\w\.-]", "_", p.name.lower())


def get_last_retro_time(runs_dir: Path, repo_key: str) -> float:
    """Timestamp of the last retro marked done for this repo; retros are PR comments, not repo files."""
    dismiss_file = runs_dir / "_panel" / "retro_dismiss.json"
    try:
        data = json.loads(dismiss_file.read_text(encoding="utf-8"))
        entry = data.get("repos", {}).get(repo_key) or {}
        return float(entry.get("at_ts") or 0.0)
    except (OSError, ValueError, AttributeError, TypeError):
        return 0.0


def get_merged_batches_info(
    repo_root: Optional[Union[str, Path]] = None,
    since_timestamp: float = 0.0,
) -> Tuple[int, float]:
    """Count merged batches and return (count, latest_commit_timestamp).

    Cheap local signal: counts git merge commits matching 'compass/' or 'Merge pull request'
    or 'Merge branch' occurring after since_timestamp.
    """
    root = Path(repo_root).resolve() if repo_root else find_repo_root()
    if not (root / ".git").exists():
        return 0, 0.0

    cmd = ["git", "log", "--merges", "--format=%ct %s"]
    if since_timestamp > 0.0:
        cmd.append(f"--since={int(since_timestamp)}")

    try:
        proc = subprocess.run(
            cmd,
            cwd=str(root),
            capture_output=True,
            text=True,
            errors="replace",
            timeout=5.0,
        )
        if proc.returncode != 0:
            return 0, 0.0
        count = 0
        latest_ts = 0.0
        for line in proc.stdout.splitlines():
            parts = line.strip().split(" ", 1)
            if not parts:
                continue
            try:
                commit_ts = float(parts[0])
            except (ValueError, IndexError):
                continue
            if commit_ts <= since_timestamp:
                continue
            msg = parts[1] if len(parts) > 1 else ""
            if any(kw in msg for kw in ("compass/", "Merge pull request", "Merge branch")):
                count += 1
                if commit_ts > latest_ts:
                    latest_ts = commit_ts
        return count, latest_ts
    except Exception:
        return 0, 0.0


def get_merged_batches_count(
    repo_root: Optional[Union[str, Path]] = None,
    since_timestamp: float = 0.0,
) -> int:
    """Count merged batches since timestamp."""
    count, _ = get_merged_batches_info(repo_root=repo_root, since_timestamp=since_timestamp)
    return count


def _plan_matches_repo(text: str, repo_root: Optional[Path]) -> bool:
    """Check if a plan file belongs to the target repo_root."""
    if not repo_root:
        return True
    m = re.search(r"^Repository:\s*(.+)$", text, re.MULTILINE | re.IGNORECASE)
    if not m:
        return True
    repo_val = m.group(1).strip().lower()
    repo_name = repo_root.name.lower()
    repo_str = str(repo_root).lower().replace("\\", "/")
    val_norm = repo_val.replace("\\", "/")
    if val_norm in repo_str or repo_name in val_norm or repo_name == val_norm:
        return True
    return False


def dismiss_retro(
    runs_dir: Optional[Union[str, Path]] = None,
    repo_root: Optional[Union[str, Path]] = None,
    why: str = "已处理",
    parent: Optional[str] = None,
) -> Dict[str, Any]:
    """Record a dismissal for the retro reminder (isolated per repository)."""
    from agy_task.run_folders import get_default_runs_dir
    from agy_task.decisions import record_decision

    r_dir = (Path(runs_dir) if runs_dir else get_default_runs_dir()).expanduser().resolve()
    panel_dir = r_dir / "_panel"
    panel_dir.mkdir(parents=True, exist_ok=True)
    dismiss_file = panel_dir / "retro_dismiss.json"

    repo_key = get_repo_key(repo_root)
    now_dt = datetime.now(timezone.utc)
    dismiss_obj = {
        "at": now_dt.isoformat(),
        "at_ts": now_dt.timestamp(),
        "why": str(why or "已处理").strip(),
    }

    existing: dict = {}
    if dismiss_file.is_file():
        try:
            existing = json.loads(dismiss_file.read_text(encoding="utf-8"))
        except Exception:
            existing = {}
    if "repos" not in existing or not isinstance(existing["repos"], dict):
        existing["repos"] = {}
    existing["repos"][repo_key] = dismiss_obj
    existing.update(dismiss_obj)
    dismiss_file.write_text(json.dumps(existing, indent=2, ensure_ascii=False), encoding="utf-8")

    try:
        record_decision(
            runs_dir=r_dir,
            kind="note",
            why=str(why or "已处理").strip(),
            run_id="retro",
            parent_arg=parent,
        )
    except Exception:
        pass

    return dismiss_obj


def check_retro_reminder(
    runs_dir: Optional[Union[str, Path]] = None,
    repo_root: Optional[Union[str, Path]] = None,
    history_model: Optional[dict] = None,
    now: Optional[float] = None,
    batch_count: Optional[int] = None,
    batch_timestamp: Optional[float] = None,
    notify: bool = False,
    notifier: Optional[Callable[[str, str], bool]] = None,
) -> Optional[Dict[str, Any]]:
    """Query /retro manually; notifications require an explicit notify=True."""
    from agy_task.run_folders import get_default_runs_dir
    from agy_task.notify import notify_retro_reminder
    from agy_task.decisions import _is_real_runs_dir

    if os.environ.get("CODING_COMPASS_TEST"):
        if not runs_dir:
            return None

    r_dir = (Path(runs_dir) if runs_dir else get_default_runs_dir()).expanduser().resolve()
    if os.environ.get("CODING_COMPASS_TEST") and _is_real_runs_dir(r_dir):
        return None

    root = Path(repo_root).resolve() if repo_root else (None if os.environ.get("CODING_COMPASS_TEST") else find_repo_root())
    repo_key = get_repo_key(root)
    latest_retro_time = get_last_retro_time(r_dir, repo_key)

    trigger_reason: Optional[str] = None
    trigger_time: float = 0.0

    # 1. Check if any plan file is 'done' and newer than the last retro
    plans_dir = r_dir / "_plans"
    if plans_dir.is_dir():
        for sess_dir in plans_dir.iterdir():
            if sess_dir.is_dir() and not is_reserved_runs_entry(sess_dir.name):
                for plan_file in sess_dir.glob("*.md"):
                    try:
                        text = plan_file.read_text(encoding="utf-8", errors="replace")
                        if not _plan_matches_repo(text, root):
                            continue
                        if re.search(r"^Status:\s*done\b", text, re.MULTILINE | re.IGNORECASE):
                            mtime = plan_file.stat().st_mtime
                            if mtime > latest_retro_time and mtime > trigger_time:
                                trigger_reason = f"plan done: {plan_file.name}"
                                trigger_time = mtime
                    except Exception:
                        pass

    # 2. Check if 3 batches have merged since the last retro
    if batch_count is not None:
        batches = batch_count
        latest_batch_ts = batch_timestamp if batch_timestamp is not None else (now if now is not None else 1000.0)
    else:
        batches, latest_batch_ts = (
            get_merged_batches_info(root, since_timestamp=latest_retro_time) if root else (0, 0.0)
        )

    if batches >= 3 and not trigger_reason:
        trigger_reason = f"{batches} batches merged since retro"
        trigger_time = latest_batch_ts if latest_batch_ts > 0 else (now if now is not None else 1000.0)

    if not trigger_reason:
        return None

    # Cleared if a retro was marked done after the trigger
    if latest_retro_time >= trigger_time:
        return None

    # Check if dismissed (per repository)
    panel_dir = r_dir / "_panel"
    dismiss_file = panel_dir / "retro_dismiss.json"
    if dismiss_file.is_file():
        try:
            d_data = json.loads(dismiss_file.read_text(encoding="utf-8"))
            repo_dismiss = (
                d_data.get("repos", {}).get(repo_key)
                if isinstance(d_data.get("repos"), dict)
                else None
            )
            if repo_dismiss is None and d_data.get("at_ts"):
                repo_dismiss = d_data
            if repo_dismiss:
                dismiss_ts = repo_dismiss.get("at_ts", 0.0)
                if not dismiss_ts and repo_dismiss.get("at"):
                    dismiss_ts = datetime.fromisoformat(repo_dismiss["at"]).timestamp()
                if dismiss_ts >= trigger_time:
                    return None
        except Exception:
            pass

    # Check and trigger notification once per reminder trigger (per repository)
    if notify:
        notified_file = panel_dir / "retro_notified.json"
        already_notified = False
        n_data_all: dict = {}
        if notified_file.is_file():
            try:
                n_data_all = json.loads(notified_file.read_text(encoding="utf-8"))
                repo_notify = (
                    n_data_all.get("repos", {}).get(repo_key)
                    if isinstance(n_data_all.get("repos"), dict)
                    else None
                )
                if repo_notify is None and n_data_all.get("trigger_time") is not None:
                    repo_notify = n_data_all
                if repo_notify and repo_notify.get("trigger_time") == trigger_time:
                    already_notified = True
            except Exception:
                pass
        if not already_notified:
            try:
                panel_dir.mkdir(parents=True, exist_ok=True)
                now_iso = datetime.now(timezone.utc).isoformat()
                if "repos" not in n_data_all or not isinstance(n_data_all["repos"], dict):
                    n_data_all["repos"] = {}
                n_data_all["repos"][repo_key] = {"trigger_time": trigger_time, "at": now_iso}
                n_data_all["trigger_time"] = trigger_time
                n_data_all["at"] = now_iso
                notified_file.write_text(json.dumps(n_data_all, indent=2, ensure_ascii=False), encoding="utf-8")
                if callable(notifier):
                    notifier("建议做 /retro", "计划已完成或已合并 3 批，建议进行环境复盘", runs_dir=r_dir)
                else:
                    notify_retro_reminder(runs_dir=r_dir)
            except Exception:
                pass

    return {
        "type": "retro",
        "run_id": "retro",
        "title": "建议做 /retro",
        "message": "建议做 /retro",
        "reason": trigger_reason,
        "trigger_time": trigger_time,
    }
