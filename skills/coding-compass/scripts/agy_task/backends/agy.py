"""Antigravity CLI (agy) backend implementation."""

import json
import os
from pathlib import Path
import shutil
import sys
from typing import Any

from .base import ARGV_PROMPT_LIMIT, WorkerBackend, write_stdin_prompt
from .commit import auto_commit
from ..accounts import is_quota_exhausted as agy_is_quota_exhausted
from ..agent_config import is_aswap_enabled
from ..guard import GuardHookInstaller

_SSH_ENV_VARS = ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY")
_AUTO_DENIED_MARKER = "permission that headless mode cannot prompt for"
_AUTO_DENIED_ERROR = "agy 自动拒绝了需要权限的工具（无头模式），没有产出；续跑一次或换人"


def agy_env(source: dict[str, str] | None = None) -> dict[str, str]:
    """Environment for agy children; SSH session markers trigger its missing login file."""
    env = dict(os.environ if source is None else source)
    for name in _SSH_ENV_VARS:
        env.pop(name, None)
    return env


def _locate_agy_cmd() -> list[str]:
    agy_bin = os.environ.get("AGY_BIN") or shutil.which("agy")
    if not agy_bin:
        local_agy = Path(os.environ.get("LOCALAPPDATA", "")) / "agy" / "bin" / "agy.exe"
        if local_agy.exists():
            agy_bin = str(local_agy)
        else:
            agy_bin = "agy"
    return [sys.executable, agy_bin] if agy_bin.endswith(".py") else [agy_bin]


_EFFORT_SUFFIXES = ("low", "medium", "high")


def model_for_effort(model: str | None, effort: str | None) -> str | None:
    """agy encodes effort in the model id (synthetic-model-high/-medium/-low) and rejects a mismatched --effort."""
    if not model or not effort:
        return model
    base, sep, suffix = model.rpartition("-")
    if sep and suffix in _EFFORT_SUFFIXES and effort in _EFFORT_SUFFIXES:
        return f"{base}-{effort}"
    return model


class AgyBackend(WorkerBackend):
    """Backend for Antigravity CLI."""

    def __init__(self):
        super().__init__("agy")
        self.selected_account: str | None = None
        self.excluded_accounts: set[str] = set()

    def handles_account_preflight(self) -> bool:
        return is_aswap_enabled()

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
        path_prompt: str | None = None,
    ) -> list[str]:
        if not model:
            raise ValueError("agy backend requires an explicit model")
        cmd = _locate_agy_cmd()
        launcher_len = len(cmd)
        cmd.extend(["--output-format", "stream-json"])
        model = model_for_effort(model, effort)
        cmd.extend(["--model", model])
        if effort:
            cmd.extend(["--effort", effort])
        if current_cid:
            cmd.extend(["--conversation", current_cid])
        if json_schema_file:
            cmd.extend(["--json-schema", str(json_schema_file.resolve())])
        if timeout_sec:
            cmd.extend(["--print-timeout", f"{int(timeout_sec)}s"])
        self.stdin_path = None
        if len(prompt.encode("utf-8")) > ARGV_PROMPT_LIMIT:
            payload = json.dumps(
                {"event": "user", "message": {"role": "user", "content": prompt}},
                ensure_ascii=False,
            ) + "\n"
            self.stdin_path = write_stdin_prompt(turn_dir, "stdin-prompt.ndjson", payload)
            cmd.extend(["--input-format", "stream-json", "-p", ""])
        else:
            cmd.extend(["-p", prompt])
        from ..account_pin import wrap_command
        bypass = getattr(self, "no_account_check", False) or not is_aswap_enabled()
        self.selected_account = None
        if not is_aswap_enabled():  # no_account_check is true whenever use_aswap is off, so never test it here
            from ..accounts import pick_best_account
            resolved_run = run_dir.resolve()
            runs_dir = resolved_run.parent if (resolved_run / "run.json").is_file() else None
            excluded = getattr(self, "excluded_accounts", None)
            extra = {"exclude": excluded} if excluded else {}
            picked = (
                pick_best_account(model, runs_dir=runs_dir, exclude_run_id=resolved_run.name, **extra)
                if runs_dir is not None
                else pick_best_account(model, **extra)
            )  # also on resume: the login is machine-wide and may be the other tier's
            if isinstance(picked, str) and picked:
                self.selected_account = picked
        return wrap_command(cmd, run_dir, launcher_len, bypass=bypass)

    def setup_guard(self, cwd: Path, run_dir: Path, enabled: bool) -> Any:
        if not enabled:
            return None
        installer = GuardHookInstaller(cwd)
        installer.install()
        return installer

    def feed_stream_line(self, line: str, processor: Any) -> None:
        try:
            ev = json.loads(line)
        except Exception:
            if agy_is_quota_exhausted("ERROR", 1, stderr_text=line):
                processor.aswap_quota_exhausted = True
            return

        ev_type = ev.get("event")
        if ev_type == "init":
            processor.conversation_id = ev.get("conversation_id")
        elif ev_type == "step_update":
            step = ev.get("step_update", {})
            if not processor.conversation_id:
                processor.conversation_id = step.get("conversation_id")
            text_delta = step.get("text_delta")
            if text_delta:
                processor.last_response_text += text_delta
        elif ev_type == "result":
            res = ev.get("result", {})
            processor.result_data = res
            # Keep structured diagnostics before finalize reduces the result payload.
            # The runner still requires a failed exit; assistant response is never evidence.
            if agy_is_quota_exhausted("ERROR", 1, result_payload=res):
                processor.aswap_quota_exhausted = True
            if not processor.conversation_id:
                processor.conversation_id = res.get("conversation_id")
            if "response" in res:
                processor.last_response_text = res["response"]
            if "num_turns" in res:
                processor.turn_count = res["num_turns"]
            if "usage" in res:
                processor.usage = res["usage"]

    def normalize_result(self, exit_code: int, stderr_content: str, result_payload: dict, turn_dir: Path) -> None:
        super().normalize_result(exit_code, stderr_content, result_payload, turn_dir)
        if (
            not str(result_payload.get("response") or "").strip()
            and _AUTO_DENIED_MARKER in (stderr_content or "")
        ):
            old_error = str(result_payload.get("error") or "").strip()
            result_payload["status"] = "ERROR"
            result_payload["error"] = (
                f"{_AUTO_DENIED_ERROR}; {old_error}" if old_error else _AUTO_DENIED_ERROR
            )

    def post_turn(self, cwd: Path, run_dir: Path, turn_dir: Path, result_payload: dict, task_id: str, title: str | None) -> None:
        # The guard's .agents/ files are still installed here; keep them out of the worker's commit.
        auto_commit(cwd, run_dir, turn_dir, result_payload, task_id, title, exclude=(".agents/hooks.json", ".agents/guard_refcount.json", ".agents/.guard_refcount.lock"))

    def is_quota_exhausted(
        self,
        status: str,
        exit_code: int,
        error_msg: str | None = None,
        stderr_text: str | None = None,
        result_payload: dict | None = None,
    ) -> bool:
        return agy_is_quota_exhausted(
            status=status,
            exit_code=exit_code,
            error_msg=error_msg,
            stderr_text=stderr_text,
            result_payload=result_payload,
        )

    def is_model_unavailable(
        self,
        status: str,
        exit_code: int,
        error_msg: str | None = None,
        stderr_text: str | None = None,
        result_payload: dict | None = None,
    ) -> bool:
        from ..accounts import is_model_unavailable as agy_is_model_unavailable
        return agy_is_model_unavailable(
            status=status,
            exit_code=exit_code,
            error_msg=error_msg,
            stderr_text=stderr_text,
            result_payload=result_payload,
        )
