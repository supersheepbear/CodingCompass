"""Platform-specific process, lock, path, and quoting helpers.

This module handles process, lock, path, and interpreter OS differences.
Process liveness is defined in ``platform_process`` and re-exported here.
Desktop, browser, and notification helpers live in ``platform_desktop``.
Callers import helpers instead of testing ``sys.platform`` themselves.

The Windows branches reproduce the previous call-site code verbatim so a
Windows run behaves exactly as before. The POSIX branches use the standard
stdlib equivalents.

Platform checks are evaluated at call time (not cached at import) so tests can
patch ``sys.platform`` to exercise either branch on one machine.
"""

import errno
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile
from typing import BinaryIO

from platform_process import pid_alive, run_pid_alive


IS_WINDOWS: bool = sys.platform == "win32"


def no_window_creationflags() -> int:
    """Return the creation flags that hide a console window.

    Returns:
        ``subprocess.CREATE_NO_WINDOW`` on Windows, otherwise ``0``.
    """
    return subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0


def hidden_kwargs() -> dict:
    """Return ``subprocess`` keyword arguments that hide a console window.

    Returns:
        ``{"creationflags": CREATE_NO_WINDOW}`` on Windows, otherwise ``{}``.
    """
    if sys.platform == "win32":
        return {"creationflags": subprocess.CREATE_NO_WINDOW}
    return {}


def detached_kwargs() -> dict:
    """Return ``subprocess`` keyword arguments for a fully detached child.

    Returns:
        On Windows ``{"creationflags": DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP}``;
        otherwise ``{"start_new_session": True}``.
    """
    if sys.platform == "win32":
        detached_process = getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
        new_process_group = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        return {"creationflags": detached_process | new_process_group}
    return {"start_new_session": True}


def child_process_group_kwargs() -> dict:
    """Return ``subprocess`` keyword arguments for a child in its own group.

    Returns:
        On Windows ``{"creationflags": CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP}``;
        otherwise ``{"start_new_session": True}``.
    """
    if sys.platform == "win32":
        return {
            "creationflags": subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
        }
    return {"start_new_session": True}


def lock_file(stream: BinaryIO, *, blocking: bool) -> bool:
    """Take an exclusive lock on ``stream``.

    Args:
        stream: Open binary file object positioned anywhere; the lock covers
            one byte at offset 0.
        blocking: When True wait for the lock; when False return False at once
            if another holder owns it.

    Returns:
        True when the lock is held. False when ``blocking`` is False and the
        lock is already held.

    Raises:
        OSError: For a blocking acquisition that fails, or for a non-blocking
            failure other than contention.
    """
    try:
        if sys.platform == "win32":
            import msvcrt
            if stream.tell() == 0:
                stream.write(b"\0")
                stream.flush()
            stream.seek(0)
            msvcrt.locking(
                stream.fileno(), msvcrt.LK_LOCK if blocking else msvcrt.LK_NBLCK, 1
            )
        else:
            import fcntl
            fcntl.flock(
                stream.fileno(), fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB)
            )
    except OSError as error:
        if not blocking and error.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
            return False
        raise
    return True


def unlock_file(stream: BinaryIO) -> None:
    """Release the lock taken by :func:`lock_file`.

    Args:
        stream: The same open file object that holds the lock.

    Returns:
        None.
    """
    if sys.platform == "win32":
        import msvcrt
        stream.seek(0)
        msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl
        fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def temp_dir() -> Path:
    """Return the directory for temporary files.

    Returns:
        ``%TEMP%`` (then ``%TMP%``) on Windows; ``$TMPDIR`` (then ``/tmp``) on
        POSIX.
    """
    if sys.platform == "win32":
        for name in ("TEMP", "TMP"):
            value = os.environ.get(name)
            if value:
                return Path(value)
        return Path(tempfile.gettempdir())
    value = os.environ.get("TMPDIR")
    if value:
        return Path(value)
    return Path("/tmp")


def shell_quote(parts: list[str]) -> str:
    """Render ``parts`` as a copy-pasteable command for the host shell.

    Args:
        parts: Command words to quote and join.

    Returns:
        A PowerShell call-operator command on Windows, otherwise ``shlex.join``
        output.
    """
    if sys.platform == "win32":
        return "& " + " ".join("'" + part.replace("'", "''") + "'" for part in parts)
    return shlex.join(parts)


def host_lock_dir() -> Path:
    """Return the machine-wide directory for cross-session locks.

    Returns:
        ``%ProgramData%\\coding-compass`` on Windows; ``/tmp/coding-compass`` on
        POSIX.
    """
    if sys.platform == "win32":
        program_data = os.environ.get("ProgramData", "C:/ProgramData")
        return Path(program_data) / "coding-compass"
    return Path("/tmp/coding-compass")


def which_launcher(name: str) -> list[str]:
    """Resolve a launcher name or path to an executable argument list.

    Looks the command up on ``PATH`` first. A bare name that is not on ``PATH``
    falls back to the per-user ``~/.local/bin`` install location used by the
    agent CLIs.

    Args:
        name: Executable name (``command-code``) or an explicit path.

    Returns:
        A single-element list holding the resolved path.

    Raises:
        FileNotFoundError: When neither ``PATH`` nor ``~/.local/bin`` contains
            an executable named ``name``; the message names the command.
    """
    import shutil

    name = os.path.expanduser(name)
    found = shutil.which(name)
    if found:
        return [found]
    if not os.path.dirname(name):
        fallback = Path.home() / ".local" / "bin" / name
        if fallback.is_file() and os.access(fallback, os.X_OK):
            return [str(fallback)]
    raise FileNotFoundError(f"{name}: launcher not found on PATH")


def python_command() -> str:
    """Return the interpreter name used in installed hook commands.

    Returns:
        ``"python"`` on Windows, matching every existing install, and
        ``"python3"`` on POSIX, where ``python`` often does not exist.
    """
    return "python" if sys.platform == "win32" else "python3"


def is_absolute_path_literal(text: str) -> bool:
    """Return True when ``text`` is a drive-letter or POSIX-rooted path.

    Args:
        text: A path literal, optionally wrapped in quotes.

    Returns:
        True for ``C:/x`` and ``/x``; False for relative paths, empty text and
        ``None``.
    """
    value = str(text or "").strip().strip("\"'")
    if not value:
        return False
    if re.match(r"^[A-Za-z]:[\\/]", value):
        return True
    return value.startswith("/")


def temp_dir_label() -> str:
    """Return the temp-directory label written into a worker brief.

    Returns:
        ``%TEMP%`` on Windows; ``$TMPDIR`` on POSIX when that variable is set,
        otherwise ``/tmp`` so the literal label still resolves without it.
    """
    if sys.platform == "win32":
        return "%TEMP%"
    return "$TMPDIR" if os.environ.get("TMPDIR") else "/tmp"
