"""Codex CLI backend implementation with unelevated sandbox and auto-commit."""
import json
import os
from pathlib import Path
import shutil
import subprocess  # compatibility: existing callers patch codex.subprocess.run
import sys
import tempfile
from typing import Any

from ..receipt import extract_receipt
from .base import WorkerBackend
from .commit import auto_commit, extract_commit_message  # noqa: F401
from .codex_paths import DENIAL_SIGS, extract_report_dir, extract_written_targets, is_path_allowed, is_real_path  # noqa: F401


def with_commit_instruction(prompt: str) -> str:
    """Return the text Codex reads from its saved brief."""
    instruction = "do not run git commit; agy-task commits your changes after the turn"
    return prompt if instruction in prompt else f"{instruction}\n\n{prompt}"


def _locate_codex_cmd() -> list[str]:
    env_bin = os.environ.get("CODEX_BIN")
    if env_bin:
        return env_bin.strip().split()
    found = shutil.which("codex")
    if found:
        if found.lower().endswith((".cmd", ".bat")):
            npm_js = Path(found).parent / "node_modules" / "@openai" / "codex" / "bin" / "codex.js"
            node_bin = shutil.which("node")
            if npm_js.exists() and node_bin:
                return [node_bin, str(npm_js.resolve())]
        return [found]
    return ["codex"]


class CodexBackend(WorkerBackend):
    def __init__(self):
        super().__init__("codex")
        self.last_warning: str | None = None

    def handles_account_preflight(self) -> bool:
        return False

    def build_cmd(self, prompt: str, current_cid: str | None, json_schema_file: Path | None, timeout_sec: float | None, model: str | None, effort: str | None, cwd: Path, run_dir: Path, turn_dir: Path, profile: str | None = None, network: bool = False, official: bool = False, path_prompt: str | None = None) -> list[str]:
        if not model:
            raise ValueError("codex backend requires an explicit model")
        cmd = _locate_codex_cmd()
        if official:
            cmd.extend(["-c", "model_provider=openai"])
        elif profile:
            cmd.extend(["-p", profile])
        temp_dir = str(Path(os.environ.get("TEMP", os.environ.get("TMP", tempfile.gettempdir()))).resolve())
        extra_dirs = [temp_dir, str(extract_report_dir(path_prompt or prompt, cwd))]
        if sys.platform != "win32":
            extra_dirs = [d for d in extra_dirs if Path(d).is_dir()]
        if current_cid:
            # `codex exec resume` has no -s / -C / --add-dir: same settings via -c, cwd comes from the process
            roots = ", ".join(json.dumps(d) for d in extra_dirs)
            cmd.extend(["exec", "resume", current_cid, "--json", "--skip-git-repo-check", "--dangerously-bypass-hook-trust",
                        "-c", 'sandbox_mode="workspace-write"', "-c", f"sandbox_workspace_write.writable_roots=[{roots}]"])
        else:
            cmd.extend(["exec", "--json", "--skip-git-repo-check", "-s", "workspace-write", "--dangerously-bypass-hook-trust"])
        cmd.extend(["-c", 'approval_policy="never"'])  # exec is non-interactive; resumed threads may carry on-request
        if network:
            cmd.extend(["-c", "sandbox_workspace_write.network_access=true"])
        # Set the tool-command environment explicitly; inherited CLI variables may be filtered out.
        uv_cache = json.dumps(str(Path(temp_dir) / "coding-compass-uv-cache"))
        cmd.extend(["-c", f"shell_environment_policy.set.UV_CACHE_DIR={uv_cache}",
                    "-c", 'shell_environment_policy.set.POLARS_SKIP_CPU_CHECK="1"'])
        if sys.platform == "win32":
            # codex drops PYTHONPATH from commands; the shim stops sandboxed Python >= 3.13 locking itself out of mkdtemp dirs
            shim = json.dumps(str(Path(__file__).resolve().parent / "codex_shim"))
            cmd.extend(["-c", 'windows.sandbox="unelevated"', "-c", f"shell_environment_policy.set.PYTHONPATH={shim}"])
        if cwd and not current_cid:
            cmd.extend(["-C", str(cwd.resolve())])
        cmd.extend(["-m", model])
        if effort:
            cmd.extend(["-c", f'model_reasoning_effort="{effort}"'])
        cmd.extend(["-o", str((turn_dir / "last_message.txt").resolve())])
        if json_schema_file:
            cmd.extend(["--output-schema", str(json_schema_file.resolve())])

        if not current_cid:
            cmd.extend(a for d in extra_dirs for a in ("--add-dir", d))

        (turn_dir / "brief.md").write_bytes(with_commit_instruction(prompt).encode("utf-8"))
        cmd.append("-")
        return cmd

    def setup_guard(self, cwd: Path, run_dir: Path, enabled: bool) -> Any:
        return None

    def get_env(self, cwd: Path, run_dir: Path, runs_dir: Path) -> dict:
        return {}

    def feed_stream_line(self, line: str, processor: Any) -> None:
        try:
            ev = json.loads(line)
        except Exception:
            return
        ev_type = ev.get("type")
        if ev_type == "thread.started":
            processor.conversation_id = ev.get("thread_id")
        elif ev_type == "item.completed":
            item = ev.get("item", {})
            itype = item.get("type")
            if itype in ("command_execution", "CommandExecution"):
                cmd_val = item.get("command", "") or ""
                cmd_text = " ".join(cmd_val) if isinstance(cmd_val, list) else str(cmd_val)
                if "unittest discover" in cmd_text:
                    processor.codex_full_suite_runs = getattr(processor, "codex_full_suite_runs", 0) + 1
                ec, st = item.get("exit_code"), item.get("status")
                if ec not in (0, None) or st in ("failed", "error"):
                    out_t = item.get("aggregated_output") or item.get("output") or ""
                    err_t = item.get("stderr") or ""
                    full = f"{cmd_text}\n{out_t}\n{err_t}"
                    if any(sig in full.lower() for sig in DENIAL_SIGS):
                        if not hasattr(processor, "codex_denial_items"):
                            processor.codex_denial_items = []
                        processor.codex_denial_items.append(full)
            elif itype in ("agent_message", "AgentMessage"):
                text = item.get("text", "") or ""
                if not text and isinstance(item.get("content"), list):
                    text = "".join(c.get("text", "") for c in item["content"] if isinstance(c, dict))
                if text:
                    processor.last_response_text = text
            elif itype == "error":
                from ..codex_failover import bounded_signal, codex_balance_exhausted
                msg = item.get("message", "") or ""
                if codex_balance_exhausted(msg) or bounded_signal(msg, (
                        "quota", "rate_limit", "rate limit", "resource_exhausted",
                        "429 too many requests", "status: 429", "status 429",
                        "http 429", "http/1.1 429", "http/2 429")):
                    processor.quota_detected = True
        elif ev_type == "turn.completed":
            if ev.get("usage"):
                processor.usage = ev.get("usage")
            processor.turn_count = (processor.turn_count or 0) + 1

    def finalize_stream(self, processor: Any) -> None:
        self.last_warning = None
        last_msg_file = processor.output_dir / "last_message.txt"
        if last_msg_file.exists():
            try:
                content = last_msg_file.read_text(encoding="utf-8").strip()
                if content:
                    processor.last_response_text = content
            except Exception:
                pass
        if hasattr(processor, "codex_full_suite_runs"):
            processor.full_suite_runs_observed = processor.codex_full_suite_runs

        resp = processor.last_response_text or ""
        receipt = extract_receipt(resp)
        has_conclusion = bool(receipt and (receipt.get("conclusion") or "").strip())

        denials = list(getattr(processor, "codex_denial_items", []))
        if not denials:
            for fname in ("stream.ndjson",):
                sf = processor.output_dir / fname if (processor.output_dir / fname).exists() else processor.run_dir / fname
                if sf.is_file():
                    try:
                        for l in sf.read_text(encoding="utf-8", errors="replace").splitlines():
                            ev = json.loads(l)
                            if ev.get("type") == "item.completed":
                                it = ev.get("item", {})
                                if it.get("type") in ("command_execution", "CommandExecution"):
                                    if it.get("exit_code") not in (0, None) or it.get("status") in ("failed", "error"):
                                        cv = it.get("command", "")
                                        c_s = " ".join(cv) if isinstance(cv, list) else str(cv)
                                        out_t = it.get("aggregated_output") or it.get("output") or ""
                                        err_t = it.get("stderr") or ""
                                        f_txt = f"{c_s}\n{out_t}\n{err_t}"
                                        if any(sig in f_txt.lower() for sig in DENIAL_SIGS):
                                            denials.append(f_txt)
                    except Exception:
                        pass

        if denials:
            for item in denials:
                targets = extract_written_targets(item)
                real_oob = [t for t in targets if is_real_path(t) and not is_path_allowed(t, processor.cwd, processor.run_dir)]
                if real_oob:
                    tgt = real_oob[0]
                    if has_conclusion:
                        self.last_warning = f"Denial for path '{tgt}' recorded as warning because turn completed with Receipt Conclusion"
                        processor.warning = self.last_warning
                        print(f"Warning: {self.last_warning}")
                        return
                    reason = f"wanted to write {tgt}, blocked"
                    self.last_blocked_reason = reason
                    processor.result_data = processor.result_data or {}
                    processor.result_data["status"] = "BLOCKED"
                    processor.result_data["blocked_reason"] = reason
                    processor.result_data["error"] = reason
                    processor.last_response_text = f"BLOCKED: {reason}"
                    return
            if has_conclusion:
                self.last_warning = "Command access denial recorded as warning because turn completed with Receipt Conclusion"
                processor.warning = self.last_warning
                print(f"Warning: {self.last_warning}")
                return

    def post_turn(self, cwd: Path, run_dir: Path, turn_dir: Path, result_payload: dict, task_id: str, title: str | None) -> None:
        if getattr(self, "last_warning", None):
            result_payload["warning"] = self.last_warning
        if getattr(self, "last_blocked_reason", None):
            result_payload["blocked_reason"] = self.last_blocked_reason

        auto_commit(cwd, run_dir, turn_dir, result_payload, task_id, title)

    def is_quota_exhausted(self, status: str, exit_code: int, error_msg: str | None = None, stderr_text: str | None = None, result_payload: dict | None = None) -> bool:
        if exit_code == 0:
            return False
        from ..codex_failover import bounded_signal, codex_balance_exhausted
        signals = f"{stderr_text or ''} {error_msg or ''} {(result_payload or {}).get('error') or ''}"
        return codex_balance_exhausted(signals) or bounded_signal(
            signals, ("quota", "rate_limit", "rate limit", "resource_exhausted", "insufficient_quota",
                      "429 too many requests", "status: 429", "status 429",
                      "http 429", "http/1.1 429", "http/2 429"),
        )
