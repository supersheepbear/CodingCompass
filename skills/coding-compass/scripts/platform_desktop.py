"""Platform-specific desktop, browser discovery, and notification helpers.

Platform checks are evaluated at call time so tests can exercise either branch.
"""

import os
from pathlib import Path
import subprocess
import sys


def desktop_dir() -> Path | None:
    """Return the user's Desktop directory, or None if unavailable.

    On Windows, resolves via the Explorer User Shell Folders registry key,
    falling back to %USERPROFILE%\\Desktop, then ~/Desktop.
    On POSIX, resolves via $XDG_DESKTOP_DIR, ~/.config/user-dirs.dirs,
    or ~/Desktop if the directory exists. Returns None on headless/desktop-less
    environments.
    """
    if sys.platform == "win32":
        try:
            import winreg
            key = winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders",
            )
            val, _ = winreg.QueryValueEx(key, "Desktop")
            winreg.CloseKey(key)
            if val:
                expanded = os.path.expandvars(val)
                p = Path(expanded)
                if p.exists():
                    return p
        except Exception:
            pass
        userprofile = os.environ.get("USERPROFILE")
        if userprofile:
            p = Path(userprofile) / "Desktop"
            if p.exists():
                return p
        return Path.home() / "Desktop"

    env_desktop = os.environ.get("XDG_DESKTOP_DIR")
    if env_desktop:
        p = Path(os.path.expandvars(env_desktop)).expanduser()
        if p.is_dir():
            return p

    try:
        home_dir = Path.home()
    except Exception:
        home_path = os.environ.get("HOME") or os.environ.get("USERPROFILE")
        home_dir = Path(home_path) if home_path else None

    config_home = os.environ.get("XDG_CONFIG_HOME")
    config_dir = Path(config_home) if config_home else ((home_dir / ".config") if home_dir else None)
    if config_dir:
        user_dirs = config_dir / "user-dirs.dirs"
        if user_dirs.is_file():
            try:
                for line in user_dirs.read_text(encoding="utf-8", errors="replace").splitlines():
                    line = line.strip()
                    if line.startswith("XDG_DESKTOP_DIR="):
                        raw = line.split("=", 1)[1].strip().strip('"').strip("'")
                        if home_dir:
                            raw = raw.replace("$HOME", str(home_dir))
                        p = Path(os.path.expandvars(raw)).expanduser()
                        if p.is_dir():
                            return p
            except Exception:
                pass

    if home_dir:
        fallback = home_dir / "Desktop"
        if fallback.is_dir():
            return fallback

    return None


def shortcut_style() -> str:
    """Return the desktop shortcut style for the current platform.

    Returns:
        ``"cmd+vbs"`` on Windows, ``"desktop"`` on POSIX.
    """
    return "cmd+vbs" if sys.platform == "win32" else "desktop"


def find_browser() -> str | None:
    """Return a CDP-supported Chromium browser path, or None on discovery errors."""
    try:
        import shutil

        if sys.platform == "win32":
            candidates = [
                r"C:\Program Files\Google\Chrome\Application\chrome.exe",
                r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
                os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
                r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
                r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
                os.path.expandvars(r"%LOCALAPPDATA%\Microsoft\Edge\Application\msedge.exe"),
                shutil.which("chrome"),
                shutil.which("msedge"),
                shutil.which("google-chrome"),
                shutil.which("chromium"),
                shutil.which("microsoft-edge"),
            ]
            for c in candidates:
                if c and os.path.isfile(c):
                    return str(c)
            return None

        names = (
            "chromium",
            "chromium-browser",
            "google-chrome",
            "google-chrome-stable",
            "chrome",
            "brave-browser",
            "microsoft-edge",
        )
        for name in names:
            p = shutil.which(name)
            if p and os.path.isfile(p) and os.access(p, os.X_OK):
                return str(p)

        for fallback in (
            "/snap/bin/chromium",
            "/usr/bin/chromium",
            "/usr/bin/chromium-browser",
            "/usr/bin/google-chrome",
        ):
            if os.path.isfile(fallback) and os.access(fallback, os.X_OK):
                return fallback

        return None
    except Exception:
        return None


NOTIFY_APP_ID = "Coding Compass"
NOTIFY_TIMEOUT_SECONDS = 10.0
NOTIFY_DISPLAY_VARS = ("DISPLAY", "WAYLAND_DISPLAY")
PS_TOAST_SCRIPT = """
[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null
$template = [Windows.UI.Notifications.ToastTemplateType]::ToastText02
$xml = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent($template)
$textNodes = $xml.GetElementsByTagName('text')
$textNodes.Item(0).AppendChild($xml.CreateTextNode($env:NOTIFY_TITLE)) > $null
$textNodes.Item(1).AppendChild($xml.CreateTextNode($env:NOTIFY_MSG)) > $null
$toast = [Windows.UI.Notifications.ToastNotification]::new($xml)
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe').Show($toast)
""".strip()


def _windows_toast(title: str, message: str, timeout: float) -> bool:
    """Show the Windows WinRT toast used by every existing caller."""
    env = os.environ.copy()
    env["NOTIFY_TITLE"] = str(title)
    env["NOTIFY_MSG"] = str(message)
    cmd = ["powershell", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden",
           "-Command", PS_TOAST_SCRIPT]
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
            creationflags=creationflags,
        )
        if proc.returncode != 0:
            err = proc.stderr.strip() if proc.stderr else f"exit code {proc.returncode}"
            sys.stderr.write(f"Warning: notification failed: {err}\n")
            return False
        return True
    except Exception as error:
        sys.stderr.write(f"Warning: notification failed: {error}\n")
        return False


def _posix_desktop_notify(title: str, message: str, timeout: float) -> bool:
    """Show a desktop notification with ``notify-send``."""
    try:
        proc = subprocess.run(
            ["notify-send", str(title), str(message)],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        if proc.returncode != 0:
            err = proc.stderr.strip() if proc.stderr else f"exit code {proc.returncode}"
            sys.stderr.write(f"Warning: notification failed: {err}\n")
            return False
        return True
    except Exception as error:
        sys.stderr.write(f"Warning: notification failed: {error}\n")
        return False


def notify(
    title: str,
    message: str,
    app_id: str = NOTIFY_APP_ID,
    timeout: float = NOTIFY_TIMEOUT_SECONDS,
) -> bool:
    """Show a desktop notification on the current machine. Never raises.

    Args:
        title: Notification title.
        message: Notification body.
        app_id: Kept for parity with the existing Windows toast call site.
        timeout: Seconds to wait for the notifier.

    Returns:
        True when a notification was shown. False on a headless POSIX box (no
        ``DISPLAY`` or ``WAYLAND_DISPLAY``) or when the notifier failed.
    """
    if sys.platform == "win32":
        return _windows_toast(title, message, timeout)
    if not any(os.environ.get(name) for name in NOTIFY_DISPLAY_VARS):
        return False
    return _posix_desktop_notify(title, message, timeout)
