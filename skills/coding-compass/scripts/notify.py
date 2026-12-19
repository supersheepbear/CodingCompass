#!/usr/bin/env python3
"""
notify.py - Desktop notifications for worker events and phone push for the supervisor.

Desktop: a Windows toast via PowerShell WinRT, or notify-send on Linux when a
display is attached. Every worker event goes to the desktop only. The phone
push is supervisor-only: ``send_phone_notification`` is called by the explicit
``agy-task.py notify --phone`` entry, never by worker event code. It publishes
to ntfy with the topic read from ~/.config/compass/ntfy-topic. The topic is
never printed. A missing topic file skips the phone silently; a network failure
only writes a warning. Never raises.
"""

import json
from pathlib import Path
import sys
import urllib.request

import compass_local

_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))
import platform_desktop  # noqa: E402

APP_ID = "Coding Compass"
TIMEOUT_SECONDS = 10.0
NTFY_URL = "https://ntfy.sh/"
PHONE_TITLE = "compass"


def _default_topic_file() -> Path | None:
    """Use the local notify.topic_file when declared, else the generic HOME path."""
    try:
        config = compass_local.load_local_config()
        section = config.get("notify")
        if section is not None and not isinstance(section, dict):
            raise compass_local.LocalConfigError("local config notify must be an object")
        value = section.get("topic_file") if isinstance(section, dict) else None
        if value is not None:
            return compass_local.local_path(value, Path.home())
    except compass_local.LocalConfigError as exc:
        sys.stderr.write(f"Warning: local notify configuration unusable: {exc}\n")
        return None
    return Path.home() / ".config" / "compass" / "ntfy-topic"


def read_ntfy_topic(topic_file: Path | str | None = None) -> str | None:
    """Read the ntfy topic from the topic file.

    Args:
        topic_file: Override for the configured or default ntfy topic file.

    Returns:
        The first non-empty line, or None when the file is missing or empty.
        Callers must never log the returned topic.
    """
    if topic_file is not None:
        path = Path(topic_file)
    else:
        path = _default_topic_file()
        if path is None:
            return None
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return None
    topic = lines[0].strip() if lines else ""
    return topic or None


def _post_json(request: urllib.request.Request, timeout: float) -> int:
    """Publish one request with urllib and return the HTTP status."""
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return int(getattr(response, "status", 0) or 0)


def send_ntfy(
    title: str,
    message: str,
    *,
    topic_file: Path | str | None = None,
    sender=None,
    timeout: float = TIMEOUT_SECONDS,
) -> bool:
    """Publish a title and message to ntfy's JSON endpoint.

    The body is JSON so Chinese text never goes into an HTTP header, and the
    URL stays ``https://ntfy.sh/`` so no file attachment is produced. This is
    the low-level transport. Worker event code must not call it; the only caller
    is ``send_phone_notification`` behind the supervisor's explicit entry.

    Args:
        title: Notification title.
        message: Notification body.
        topic_file: Override for the default topic file.
        sender: Callable ``(request, timeout) -> status``; tests inject it.
        timeout: Seconds to wait for the network.

    Returns:
        True on a 2xx response. False when the topic file is missing or empty,
        or the publish failed; failures only write a warning.
    """
    topic = read_ntfy_topic(topic_file)
    if not topic:
        return False
    body = json.dumps(
        {"topic": topic, "title": str(title), "message": str(message)},
        ensure_ascii=False,
    ).encode("utf-8")
    request = urllib.request.Request(
        NTFY_URL,
        data=body,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    deliver = sender or _post_json
    try:
        status = int(deliver(request, timeout))
    except Exception as error:
        sys.stderr.write(f"Warning: ntfy notification failed: {error}\n")
        return False
    if 200 <= status < 300:
        return True
    sys.stderr.write(f"Warning: ntfy notification failed: HTTP {status}\n")
    return False


def send_notification(
    title: str,
    message: str,
    app_id: str = APP_ID,
    timeout: float = TIMEOUT_SECONDS,
) -> bool:
    """Show a desktop notification. Worker events never reach the phone.

    Args:
        title: Desktop notification title.
        message: Desktop notification body.
        app_id: Passed to the Windows toast for signature parity.
        timeout: Seconds to wait for the desktop transport.

    Returns:
        True when the desktop transport succeeded, False otherwise. Never raises.
    """
    return platform_desktop.notify(title, message, app_id=app_id, timeout=timeout)


def send_phone_notification(
    title: str,
    message: str,
    *,
    topic_file: Path | str | None = None,
    sender=None,
    timeout: float = TIMEOUT_SECONDS,
) -> bool:
    """Supervisor-only phone push. Worker event code must not call this.

    Args:
        title: Phone notification title.
        message: Phone notification body.
        topic_file: Override for the default ntfy topic file.
        sender: Injected ntfy sender; tests pass one to stay offline.
        timeout: Seconds to wait for the network.

    Returns:
        True on a 2xx publish, False when the topic is missing or the publish
        failed. Never raises.
    """
    return send_ntfy(
        title,
        message,
        topic_file=topic_file,
        sender=sender,
        timeout=timeout,
    )


def main(argv: list[str] | None = None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    if len(args) < 2:
        sys.stderr.write('Usage: notify.py "<title>" "<message>"\n')
        return 1

    title = args[0]
    message = args[1]
    success = send_notification(title, message)
    return 0 if success else 1


if __name__ == "__main__":
    sys.exit(main())
