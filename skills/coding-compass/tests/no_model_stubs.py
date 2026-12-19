"""Executable POSIX stand-ins that keep the suite away from real model CLIs.

Windows uses the committed ``.cmd`` fixtures; POSIX only honours real
executable files, so these stubs are generated in a temporary directory and
placed first on ``PATH`` for the whole run.
"""

import atexit
import os
from pathlib import Path
import shutil
import tempfile
from typing import Optional

MODEL_COMMANDS = ("codex", "pi", "agy", "command-code", "claude")
BIN_ENV_VARS = ("CODEX_BIN", "PI_BIN", "AGY_BIN", "COMMANDCODE_BIN")

_STUB_DIR: Optional[str] = None
_BODY = (
    "#!/bin/sh\n"
    "echo 'tests must not start a real model; put a fake first on PATH "
    "or set the matching _BIN variable' >&2\n"
    "exit 3\n"
)


def install_posix_stubs() -> str:
    """Create an executable exit-3 stub for every model CLI.

    Returns:
        The directory holding the stubs.

    Raises:
        RuntimeError: When the directory or any stub cannot be written; the
            suite treats this as a refusal to run.
    """
    global _STUB_DIR
    if _STUB_DIR is not None:
        return _STUB_DIR
    directory = None
    try:
        directory = Path(tempfile.mkdtemp(prefix="compass-no-model-bin-"))
        for name in MODEL_COMMANDS:
            path = directory / name
            path.write_text(_BODY, encoding="utf-8")
            path.chmod(0o755)
        probe_path = str(directory) + os.pathsep + os.environ.get("PATH", "")
        for name in MODEL_COMMANDS:
            path = directory / name
            resolved = shutil.which(name, path=probe_path)
            if not os.access(path, os.X_OK) or not resolved or Path(resolved) != path:
                raise RuntimeError(f"Model-blocking test stub is not executable: {path}")
    except (OSError, RuntimeError) as error:
        if directory is not None:
            shutil.rmtree(directory, ignore_errors=True)
        raise RuntimeError(
            f"Failed to install model-blocking test stubs: {error}"
        ) from error
    atexit.register(shutil.rmtree, directory, ignore_errors=True)
    _STUB_DIR = str(directory)
    return _STUB_DIR


def block_posix_models() -> None:
    """Put the POSIX model stubs first on PATH and drop their _BIN overrides."""
    for var in BIN_ENV_VARS:
        os.environ.pop(var, None)
    stub = install_posix_stubs()
    if not os.environ.get("PATH", "").startswith(stub):
        os.environ["PATH"] = stub + os.pathsep + os.environ.get("PATH", "")
