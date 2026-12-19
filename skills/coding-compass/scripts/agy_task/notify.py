"""Windows toast notification configuration, switch logic, and hooks."""

import json
import os
from pathlib import Path
import sys

from .run_folders import get_default_runs_dir

_SCRIPTS_DIR = Path(__file__).resolve().parent.parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))


def is_notify_enabled(runs_dir: Path | str | None = None) -> bool:
    """Check if notifications are enabled. Off by default."""
    if os.environ.get("CODING_COMPASS_TEST"):
        return False

    env_val = os.environ.get("AGY_TASK_NOTIFY")
    if env_val == "0":
        return False
    if env_val == "1":
        return True

    r_dir = (Path(runs_dir) if runs_dir else get_default_runs_dir()).expanduser().resolve()
    settings_file = r_dir / "_panel" / "notify.json"
    if settings_file.is_file():
        try:
            data = json.loads(settings_file.read_text(encoding="utf-8"))
            return bool(data.get("enabled", False))
        except Exception:
            pass
    return False


def set_notify_enabled(enabled: bool, runs_dir: Path | str | None = None) -> Path:
    """Update <runs-dir>/_panel/notify.json with enabled state."""
    r_dir = (Path(runs_dir) if runs_dir else get_default_runs_dir()).expanduser().resolve()
    panel_dir = r_dir / "_panel"
    panel_dir.mkdir(parents=True, exist_ok=True)
    settings_file = panel_dir / "notify.json"
    content = json.dumps({"enabled": bool(enabled)}, indent=2) + "\n"
    settings_file.write_text(content, encoding="utf-8")
    return settings_file


def notify_if_enabled(
    title: str,
    message: str,
    runs_dir: Path | str | None = None,
) -> bool:
    """Send a desktop notification only if switch is enabled.

    Worker events must never reach the phone; only the supervisor's explicit
    ``notify --phone`` entry publishes to ntfy.
    """
    if not is_notify_enabled(runs_dir):
        return False

    import notify
    return notify.send_notification(title, message)


def notify_needs_approval(
    task_id: str,
    run_dir: Path,
    runs_dir: Path | str | None = None,
) -> bool:
    """Send notification when a turn ends with NEEDS_APPROVAL."""
    target = ""
    req_file = run_dir / "approval_request.json"
    if req_file.exists():
        try:
            req_data = json.loads(req_file.read_text(encoding="utf-8"))
            target = req_data.get("target", "")
        except Exception:
            pass
    msg = f"{task_id} {target}".strip() if target else task_id
    return notify_if_enabled("需要你批准", msg, runs_dir=runs_dir)


def notify_quota_exhausted(
    task_id: str,
    runs_dir: Path | str | None = None,
) -> bool:
    """Send notification when agy-task gives up because quota is exhausted."""
    return notify_if_enabled("额度全部用完", f"任务 {task_id} 额度全部用完", runs_dir=runs_dir)


def notify_tool_failure(
    tool_name: str,
    message: str,
    runs_dir: Path | str | None = None,
) -> bool:
    """Send notification when tool update/smoke fails."""
    return notify_if_enabled(f"{tool_name} 升级冒烟失败", message, runs_dir=runs_dir)


def notify_secret_detected(
    task_id: str,
    masked_secret: str,
    runs_dir: Path | str | None = None,
) -> bool:
    """Send notification when a secret is detected in receipt."""
    return notify_if_enabled("检测到敏感凭据", f"{task_id} 回执包含敏感凭据: {masked_secret}", runs_dir=runs_dir)


def notify_retro_reminder(
    runs_dir: Path | str | None = None,
) -> bool:
    """Send notification when a retro reminder is triggered."""
    return notify_if_enabled("建议做 /retro", "计划已完成或已合并 3 批，建议进行环境复盘", runs_dir=runs_dir)


def cmd_notify(args) -> int:
    """Handle `agy-task.py notify` CLI command."""
    runs_dir = Path(args.runs_dir).expanduser().resolve() if getattr(args, "runs_dir", None) else None

    if getattr(args, "enable", False):
        path = set_notify_enabled(True, runs_dir=runs_dir)
        print(f"Notifications enabled ({path})")
        return 0

    if getattr(args, "disable", False):
        path = set_notify_enabled(False, runs_dir=runs_dir)
        print(f"Notifications disabled ({path})")
        return 0

    if getattr(args, "phone", False):
        import notify
        title = args.title or notify.PHONE_TITLE
        message = args.message or ""
        notify.send_phone_notification(title, message)
        return 0

    if getattr(args, "title", None) is not None or getattr(args, "message", None) is not None:
        title = args.title or "Coding Compass"
        message = args.message or ""
        notify_if_enabled(title, message, runs_dir=runs_dir)
        return 0

    status = "enabled" if is_notify_enabled(runs_dir) else "disabled"
    print(f"Notifications are currently {status}")
    return 0
