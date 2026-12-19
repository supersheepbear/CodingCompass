"""Pi CLI backend implementation."""

import json
import os
import shutil
from pathlib import Path
from typing import Any

from .base import WorkerBackend
from .commit import auto_commit

DEFAULT_GUARD_EXTENSION_PATH = (
    Path(__file__).resolve().parent.parent.parent / "pi_guard" / "compass-guard.ts"
)


def _locate_pi_cmd() -> list[str]:
    env_bin = os.environ.get("PI_BIN")
    if env_bin:
        return env_bin.strip().split()

    found = shutil.which("pi")
    if found:
        if found.lower().endswith((".cmd", ".bat")):
            npm_js = (
                Path(found).parent
                / "node_modules"
                / "@earendil-works"
                / "pi-coding-agent"
                / "dist"
                / "bundle"
                / "cli.js"
            )
            node_bin = shutil.which("node")
            if npm_js.exists() and node_bin:
                return [node_bin, str(npm_js.resolve())]
        return [found]

    return ["pi"]


def get_guard_extension_path() -> Path:
    env_path = os.environ.get("PI_GUARD_EXTENSION")
    if env_path:
        return Path(env_path).resolve()
    return DEFAULT_GUARD_EXTENSION_PATH.resolve()


class PiGuardHandle:
    """Handle for installed Pi guard extension."""

    def __init__(self, extension_path: Path):
        self.extension_path = extension_path

    def cleanup(self):
        pass


class PiBackend(WorkerBackend):
    """Backend for Pi CLI."""

    def __init__(self):
        super().__init__("pi")
        self.guard_extension_path: Path | None = None

    def handles_account_preflight(self) -> bool:
        return False

    def setup_guard(self, cwd: Path, run_dir: Path, enabled: bool) -> Any:
        ext_path = get_guard_extension_path()
        if not ext_path.exists():
            raise RuntimeError(
                f"Pi guard extension not found at {ext_path}. "
                "Pi refuses to start without guard extension (fail closed)."
            )
        self.guard_extension_path = ext_path
        if not enabled:
            return None
        return PiGuardHandle(ext_path)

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
        if not model:
            raise ValueError("pi backend requires an explicit model")
        cmd = _locate_pi_cmd()
        cmd.extend(["-p", "--mode", "json"])

        if self.guard_extension_path:
            cmd.extend(["-e", str(self.guard_extension_path.resolve())])

        cmd.extend(["--session-dir", str(run_dir.resolve())])

        if current_cid:
            cmd.extend(["--session-id", current_cid])

        cmd.extend(["--model", model])

        if effort:
            cmd.extend(["--thinking", effort])

        instruction = (
            "do not run git add/commit/merge/stash; "
            "agy-task commits your changes after the turn"
        )
        cmd.append(instruction + "\n\n" + prompt)
        return cmd

    def feed_stream_line(self, line: str, processor: Any) -> None:
        try:
            ev = json.loads(line)
        except ValueError:
            return

        ev_type = ev.get("type")
        if ev_type == "session":
            sid = ev.get("id")
            if sid:
                processor.conversation_id = sid
        elif ev_type in ("tool_execution_start", "tool_execution_end"):
            processor.last_response_text = ""
            processor.pi_last_message_end = None
            tool_name = ev.get("toolName") or "tool"
            if ev_type == "tool_execution_start" and tool_name in (
                "powershell",
                "bash",
            ):
                inp = ev.get("input", {}) or {}
                cmd_str = inp.get("command", "") or ""
                if "unittest discover" in cmd_str:
                    if not hasattr(processor, "pi_full_suite_runs"):
                        processor.pi_full_suite_runs = 0
                    processor.pi_full_suite_runs += 1
        elif ev_type in ("message_end", "turn_end"):
            msg = ev.get("message", {})
            # Pi also emits the completed message at turn_end.
            duplicate = ev_type == "turn_end" and msg == getattr(
                processor, "pi_last_message_end", None
            )
            processor.pi_last_message_end = msg if ev_type == "message_end" else None
            if msg.get("role") == "assistant":
                content = msg.get("content", [])
                has_tool_call = isinstance(content, list) and any(
                    isinstance(c, dict) and c.get("type") == "toolCall" for c in content
                )
                if has_tool_call:
                    processor.last_response_text = ""
                text = ""
                if isinstance(content, list):
                    text_parts = [
                        c.get("text", "")
                        for c in content
                        if isinstance(c, dict) and c.get("type") == "text"
                    ]
                    if text_parts:
                        text = "".join(text_parts)
                elif isinstance(content, str):
                    text = content

                if text and not has_tool_call and not duplicate:
                    prev = processor.last_response_text
                    processor.last_response_text = (
                        prev + "\n\n" + text if prev else text
                    )

                usage = msg.get("usage", {})
                if usage:
                    processor.usage = {
                        "input_tokens": usage.get("input", 0),
                        "output_tokens": usage.get("output", 0),
                        "cached_input_tokens": usage.get("cacheRead", 0),
                    }
            processor.turn_count = (processor.turn_count or 0) + 1
        elif ev_type == "error":
            msg = ev.get("message", "") or ""
            exhaustion_keywords = (
                "quota",
                "429",
                "rate_limit",
                "resource_exhausted",
                "insufficient_quota",
            )
            if any(kw in msg.lower() for kw in exhaustion_keywords):
                processor.quota_detected = True

    def finalize_stream(self, processor: Any) -> None:
        if hasattr(processor, "pi_full_suite_runs"):
            processor.full_suite_runs_observed = processor.pi_full_suite_runs

    def post_turn(
        self,
        cwd: Path,
        run_dir: Path,
        turn_dir: Path,
        result_payload: dict,
        task_id: str,
        title: str | None,
    ) -> None:
        auto_commit(cwd, run_dir, turn_dir, result_payload, task_id, title)

    def is_quota_exhausted(
        self,
        status: str,
        exit_code: int,
        error_msg: str | None = None,
        stderr_text: str | None = None,
        result_payload: dict | None = None,
    ) -> bool:
        if exit_code == 0:
            return False

        signals = f"{stderr_text or ''} {error_msg or ''} {(result_payload or {}).get('error') or ''}".lower()
        exhaustion_keywords = (
            "quota",
            "429",
            "rate_limit",
            "resource_exhausted",
            "insufficient_quota",
            "balance",
            "credit",
            "exceeded your current quota",
        )
        return any(kw in signals for kw in exhaustion_keywords)
