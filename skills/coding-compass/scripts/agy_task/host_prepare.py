"""Run the declared host preparation command before a sandboxed writer starts."""

import subprocess
from pathlib import Path

from .briefs import is_sandboxed_backend
from .compass_config import load_compass_config_value

HOST_PREPARE_KEY = "host_prepare_command"
HOST_PREPARE_TIMEOUT = 600.0


def run_host_prepare_command(cwd: Path, agent: str | None, *, writable: bool) -> list[str]:
    """Return refusal errors after running the project's host preparation command."""
    if not writable or not is_sandboxed_backend(agent) or not Path(cwd).is_dir():
        return []
    raw, source, err = load_compass_config_value(Path(cwd), HOST_PREPARE_KEY)
    if err:
        return [err]
    if raw is None:
        return []
    if not isinstance(raw, str) or not raw.strip():
        return [
            f"Refusal: Invalid {HOST_PREPARE_KEY} in {source}: "
            "expected a non-empty command string"
        ]
    try:
        result = subprocess.run(
            raw.strip(),
            shell=True,
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=HOST_PREPARE_TIMEOUT,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return [f"{HOST_PREPARE_KEY} timed out after {HOST_PREPARE_TIMEOUT:.0f}s"]
    except OSError as exc:
        return [f"{HOST_PREPARE_KEY} failed: {exc}"]
    if result.returncode:
        detail = (result.stderr or result.stdout).strip() or result.returncode
        return [f"{HOST_PREPARE_KEY} failed: {detail}"]
    return []
