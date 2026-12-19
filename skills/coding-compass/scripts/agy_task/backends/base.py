"""Base interface for worker execution backends in agy-task."""

from pathlib import Path
from typing import Any

ARGV_PROMPT_LIMIT = 32_768


def write_stdin_prompt(turn_dir: Path, filename: str, payload: str) -> Path:
    """Persist an oversized prompt next to brief.md for stdin transport."""
    path = Path(turn_dir) / filename
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(payload, encoding="utf-8")
    return path


class WorkerBackend:
    """Abstract interface for worker backends (e.g. agy, codex)."""

    def __init__(self, name: str):
        self.name = name
        self.stdin_path: Path | None = None

    def build_cmd(
        self,
        prompt: str,
        current_cid: str | None,
        json_schema_file: Path | None,
        timeout_sec: float | None,
        model: str | None,
        effort: str | None,
        cwd: Path,
        run_dir: Path,
        turn_dir: Path,
        profile: str | None = None,
        network: bool = False,
        path_prompt: str | None = None,
    ) -> list[str]:
        """Construct CLI command list to spawn or resume worker process."""
        raise NotImplementedError

    def get_env(self, cwd: Path, run_dir: Path, runs_dir: Path) -> dict:
        """Return environment variable dictionary overrides for worker process."""
        return {}

    def setup_guard(self, cwd: Path, run_dir: Path, enabled: bool) -> Any:
        """Install safety guard hooks. Returns an installer/handle with cleanup() method."""
        return None

    def feed_stream_line(self, line: str, processor: Any) -> None:
        """Parse one streaming output line from the worker process."""
        raise NotImplementedError

    def finalize_stream(self, processor: Any) -> None:
        """Called after all lines are fed to finalize processor state."""
        pass

    def evaluate_protocol(self, processor: Any, exit_code: int) -> bool | None:
        """Return the stream protocol decision, or None when the backend has no own protocol."""
        return None

    def cleanup_round(self, run_dir: Path, turn_dir: Path, runs_dir: Path) -> None:
        """Release resources held between building a round's command and its child exit."""
        pass

    def normalize_result(self, exit_code: int, stderr_content: str, result_payload: dict, turn_dir: Path) -> None:
        """Apply the shared success normalization unless this backend decides its own terminal state."""
        from ..accounts import normalize_turn_success
        if not getattr(self, "skip_success_normalization", False):
            normalize_turn_success(exit_code, stderr_content, result_payload, turn_dir)

    def is_quota_exhausted(
        self,
        status: str,
        exit_code: int,
        error_msg: str | None = None,
        stderr_text: str | None = None,
        result_payload: dict | None = None,
    ) -> bool:
        """Determine if this turn failed due to quota exhaustion."""
        return False

    def handles_account_preflight(self) -> bool:
        """Return True if backend participates in aswap multi-account pool."""
        return False

    def post_turn(
        self,
        cwd: Path,
        run_dir: Path,
        turn_dir: Path,
        result_payload: dict,
        task_id: str,
        title: str | None,
    ) -> None:
        """Perform post-turn actions (e.g. auto-commit for codex)."""
        pass

