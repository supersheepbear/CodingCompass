"""ZCode headless worker backend with a bubblewrap sandbox."""

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

from ..accounts import _is_run_process_alive
from ..compass_config import load_read_only_dirs
from ..zcode_update import install_root
from .base import WorkerBackend
from .commit import auto_commit, auto_commit_skip_reason
from .zcode_sandbox import build_sandbox

MODEL_ALIAS = "ds-flash-eco"
UPSTREAM_MODEL = "deepseek-v4.1-flash-eco"
PROMPT_LIMIT = 96 * 1024
_REASONING_LEVELS = {
    "low": "low",
    "medium": "high",
    "high": "high",
    "xhigh": "max",
    "max": "max",
}
_COMMIT_INSTRUCTION = "do not run git commit; agy-task commits your changes after the turn"
_INSTALL_HINT = (
    "ZCode not found; install it under ~/.local/share/compass/zcode/current "
    "(see references/manual/tools-sessions.md#backend-setup)"
)


def _locate_odkey_cmd() -> list[str] | None:
    override = os.environ.get("ODKEY_BIN")
    if override is not None:
        parts = override.strip().split()
        return parts or None
    found = shutil.which("odkey")
    if found:
        return [found]
    cand = Path.home() / ".local" / "bin" / "odkey"
    if cand.is_file() and os.access(cand, os.X_OK):
        return [str(cand)]
    return None


def _pick_key() -> str:
    odkey_cmd = _locate_odkey_cmd()
    if not odkey_cmd:
        raise ValueError("zcode backend requires odkey to pick a DeepSeek key")
    try:
        proc = subprocess.run(
            odkey_cmd + ["pick", "--json"],
            capture_output=True, text=True, timeout=10, check=False,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise ValueError(f"zcode backend cannot run odkey: {error}") from None
    if proc.returncode != 0:
        raise ValueError(f"zcode backend odkey pick failed (exit {proc.returncode})")
    try:
        data = json.loads(proc.stdout)
    except ValueError:
        raise ValueError("zcode backend odkey pick returned invalid JSON") from None
    key_file = data.get("key_file") if isinstance(data, dict) else None
    if not isinstance(key_file, str) or not key_file:
        raise ValueError("zcode backend odkey pick returned no key_file")
    try:
        content = Path(key_file).read_text(encoding="utf-8").strip()
    except OSError as error:
        raise ValueError(f"zcode backend cannot read odkey key file: {error}") from None
    if not content:
        raise ValueError("zcode backend odkey key file is empty")
    return content


def _runtime_root(name: str) -> Path:
    xdg = os.environ.get("XDG_RUNTIME_DIR")
    if xdg and Path(xdg).is_dir():
        return Path(xdg) / name
    uid = getattr(os, "getuid", lambda: 0)()
    return Path("/tmp") / f"{name}-{uid}"


def _runs_dir_hash(runs_dir: Path) -> str:
    return hashlib.sha256(str(Path(runs_dir).resolve()).encode("utf-8")).hexdigest()[:12]


def key_root_for(runs_dir: Path) -> Path:
    return _runtime_root("compass-zcode") / _runs_dir_hash(runs_dir)


def key_dir_for(run_id: str, runs_dir: Path) -> Path:
    safe = str(run_id).replace("/", "_").replace(os.sep, "_")
    return key_root_for(runs_dir) / safe


def state_dir_for(run_dir: Path) -> Path:
    digest = hashlib.sha256(str(Path(run_dir).resolve()).encode("utf-8")).hexdigest()[:20]
    return _runtime_root("compass-zcode-state") / digest


def _ensure_private_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    return path


def cleanup_stale_key_dirs(runs_dir: Path) -> None:
    """Delete this runs_dir's key directories whose run is no longer alive."""
    root = key_root_for(runs_dir)
    if not root.is_dir():
        return
    for entry in sorted(root.iterdir()):
        if not entry.is_dir() or entry.is_symlink():
            continue
        run_dir = Path(runs_dir) / entry.name
        try:
            data = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = None
        if isinstance(data, dict) and _is_run_process_alive(run_dir, data):
            continue
        shutil.rmtree(entry, ignore_errors=True)


def cleanup_run_key_dir(run_id: str, runs_dir: Path) -> None:
    shutil.rmtree(key_dir_for(run_id, runs_dir), ignore_errors=True)


def _locate_zcode_cmd() -> tuple[list[str], Path]:
    override = os.environ.get("ZCODE_BIN")
    if override and override.strip():
        parts = override.strip().split()
        install_path = Path(parts[0]).resolve()
        return parts, install_path
    root = Path(os.environ.get("ZCODE_INSTALL_DIR") or (install_root() / "current"))
    install_dir = root.expanduser().resolve()
    node_candidates = (install_dir / "node/bin/node", install_dir / "bin/node")
    script_candidates = (
        install_dir / "dist/zcode.cjs",
        install_dir / "apps/zcode-cli/packages/cli/dist/zcode.cjs",
    )
    node = next((p for p in node_candidates if p.is_file() and os.access(p, os.X_OK)), None)
    script = next((p for p in script_candidates if p.is_file()), None)
    if node is None or script is None:
        raise FileNotFoundError(_INSTALL_HINT)
    return [str(node), str(script)], install_dir


def _provider_config(api_key: str, reasoning_level: str) -> dict:
    return {
        "schemaVersion": 1,
        "config": {
            "providerConfigRules": {
                "providerRules": [{
                    "providerId": "ds",
                    "providerName": "DeepSeek via AMR",
                    "config": {
                        "group": "standard-personal",
                        "access": {"type": "api-key", "apiKey": api_key},
                        "api": {
                            "type": "openai-chat-completions",
                            "baseUrl": "https://relay.example.com/v1",
                        },
                        "personalModelIds": [UPSTREAM_MODEL],
                    },
                }],
            },
            "modelConfigRules": {"providerModelRules": [], "manualProviderModelRules": []},
            "defaultModelSelection": {
                "providerId": "ds",
                "modelId": UPSTREAM_MODEL,
                "options": {"reasoningLevel": reasoning_level},
            },
        },
    }


def _write_private_json(path: Path, payload: dict) -> None:
    _ensure_private_dir(path.parent)
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(path, 0o600)
    except BaseException:
        path.unlink(missing_ok=True)
        raise


def _reasoning_level(effort: str | None) -> str:
    level = effort if effort is not None else "high"
    if level not in _REASONING_LEVELS:
        raise ValueError(
            f"zcode backend does not support effort '{level}'; "
            f"use one of {', '.join(_REASONING_LEVELS)}"
        )
    return _REASONING_LEVELS[level]


def validate_read_dirs(raw_dirs: list[str]) -> list[tuple[Path, Path]]:
    """Return (resolved source, original target) pairs; refuse paths the sandbox must not expose."""
    home = Path.home().resolve()
    key_root = _runtime_root("compass-zcode").resolve()
    mounts: list[tuple[Path, Path]] = []
    problems: list[str] = []
    for raw in raw_dirs:
        if not raw.strip():
            problems.append("--read-dir: empty path")
            continue
        target = Path(os.path.abspath(os.path.expanduser(raw)))
        try:
            resolved = target.resolve(strict=True)
        except (OSError, RuntimeError) as error:
            problems.append(f"--read-dir {raw!r}: not an existing directory ({error})")
            continue
        if not resolved.is_dir():
            problems.append(f"--read-dir {raw!r}: not a directory")
        elif home.is_relative_to(resolved):
            problems.append(f"--read-dir {raw!r}: must not be HOME or an ancestor of HOME")
        elif resolved.is_relative_to(key_root) or key_root.is_relative_to(resolved):
            problems.append(f"--read-dir {raw!r}: must not include or sit under the ZCode key root")
        else:
            mounts.append((resolved, target))
    if problems:
        raise ValueError("; ".join(problems))
    return list(dict.fromkeys(mounts))


def _read_only_paths(cwd: Path) -> list[Path]:
    directories, warnings = load_read_only_dirs(cwd)
    for warning in warnings:
        sys.stderr.write(f"Warning: {warning}\n")
    return [*directories.keys(), *directories.values()]


class ZCodeBackend(WorkerBackend):
    skip_success_normalization = True

    def __init__(self):
        super().__init__("zcode")

    def build_cmd(
        self, prompt, current_cid, json_schema_file, timeout_sec,
        model, effort, cwd, run_dir, turn_dir, profile=None, network=False,
        path_prompt=None,
    ):
        self.resume_session = current_cid or None
        if not model:
            raise ValueError("zcode backend requires an explicit model")
        if model != MODEL_ALIAS:
            raise ValueError(
                f"zcode backend only supports model '{MODEL_ALIAS}' (upstream {UPSTREAM_MODEL})"
            )
        level = _reasoning_level(effort)
        cwd_path = Path(cwd).resolve()
        run_path = Path(run_dir).resolve()
        try:
            run_record = json.loads((run_path / "run.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            run_record = {}
        if not isinstance(run_record, dict):
            run_record = {}
        raw_temp = run_record.get("temp_dir")
        if not isinstance(raw_temp, str) or not raw_temp.strip():
            raise ValueError("zcode backend requires run.json temp_dir (spawn creates it)")
        temp_dir = Path(raw_temp.strip()).expanduser().resolve()
        if not temp_dir.is_dir():
            raise ValueError(f"zcode backend temp_dir does not exist: {temp_dir}")
        if temp_dir == cwd_path or temp_dir.is_relative_to(cwd_path) or cwd_path.is_relative_to(temp_dir):
            raise ValueError(
                f"zcode backend temp_dir and worktree must not contain each other: {temp_dir}"
            )
        writable = auto_commit_skip_reason(run_record.get("group"), run_record.get("task_role")) is None
        raw_read_dirs = run_record.get("read_dirs")
        if raw_read_dirs is None:
            read_dir_mounts = []
        elif isinstance(raw_read_dirs, list) and all(isinstance(item, str) for item in raw_read_dirs):
            read_dir_mounts = validate_read_dirs(raw_read_dirs)
        else:
            raise ValueError("zcode backend run.json read_dirs must be a list of path strings")
        read_only_dirs = _read_only_paths(cwd_path)
        zcode_cmd, install_dir = _locate_zcode_cmd()

        instruction = _COMMIT_INSTRUCTION
        full_prompt = prompt if instruction in (prompt or "") else f"{instruction}\n\n{prompt}"
        if len(full_prompt.encode("utf-8")) > PROMPT_LIMIT:
            raise ValueError(f"zcode backend prompt exceeds {PROMPT_LIMIT} bytes (UTF-8)")

        cleanup_stale_key_dirs(run_path.parent)
        key_root = _ensure_private_dir(_runtime_root("compass-zcode"))
        _ensure_private_dir(key_root_for(run_path.parent))
        key_dir = _ensure_private_dir(key_dir_for(run_path.name, run_path.parent))
        _ensure_private_dir(_runtime_root("compass-zcode-state"))
        state_dir = _ensure_private_dir(state_dir_for(run_path))
        provider_config = key_dir / "provider_config.json"
        try:
            key_text = _pick_key()
            _write_private_json(provider_config, _provider_config(key_text, level))
            sandbox = build_sandbox(
                cwd=cwd_path,
                temp_dir=temp_dir,
                key_dir=key_dir,
                key_root=key_root,
                provider_config=provider_config,
                state_dir=state_dir,
                install_dir=install_dir,
                writable=writable,
                read_only_dirs=read_only_dirs,
                read_dir_mounts=read_dir_mounts,
            )
        except BaseException:
            cleanup_run_key_dir(run_path.name, run_path.parent)
            raise

        cmd = sandbox + [
            *zcode_cmd,
            "--prompt", full_prompt,
            "--cwd", str(cwd_path),
            "--mode", "yolo",
            "--output-format", "stream-json",
            "--no-color",
        ]
        if current_cid:
            cmd.extend(["--resume", str(current_cid)])
        return cmd

    def feed_stream_line(self, line, processor):
        if getattr(processor, "zcode_result_count", 0):
            processor.zcode_after_result = True
        try:
            obj = json.loads(line)
        except ValueError:
            return
        if not isinstance(obj, dict):
            return
        kind = obj.get("type")
        session_id = obj.get("sessionId")
        if isinstance(session_id, str) and session_id:
            if not getattr(processor, "zcode_session_id", None):
                processor.zcode_session_id = session_id
        if kind == "result":
            count = getattr(processor, "zcode_result_count", 0) + 1
            processor.zcode_result_count = count
            if count == 1:
                response = obj.get("response")
                processor.zcode_result_session = session_id if isinstance(session_id, str) else None
                processor.zcode_result_response = response if isinstance(response, str) else ""
                raw_usage = obj.get("usage") if isinstance(obj.get("usage"), dict) else {}
                mapped = {}
                for source, target in (
                    ("inputTokens", "input_tokens"),
                    ("outputTokens", "output_tokens"),
                    ("cacheReadTokens", "cached_input_tokens"),
                ):
                    if raw_usage.get(source) is not None:
                        mapped[target] = raw_usage[source]
                processor.usage = mapped
                processor.last_response_text = processor.zcode_result_response
                processor.result_data = {"response": processor.zcode_result_response, "usage": mapped}
        elif kind == "turn.completed":
            payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
            if str(payload.get("resultType") or "").lower() == "error":
                processor.zcode_turn_completed_error = True
        elif kind == "turn.failed":
            main = getattr(processor, "zcode_session_id", None)
            if not (main and session_id and session_id != main):
                processor.zcode_main_failed = True
                payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
                processor.zcode_failure_detail = payload.get("error") or payload.get("message") or ""

    def evaluate_protocol(self, processor, exit_code):
        errors: list[str] = []
        count = getattr(processor, "zcode_result_count", 0)
        if exit_code != 0:
            errors.append(f"process exit code {exit_code}")
        if count == 0:
            errors.append("missing result event")
        elif count > 1:
            errors.append(f"multiple result events ({count})")
        if count >= 1:
            if getattr(processor, "zcode_after_result", False):
                errors.append("result is not the final event")
            main = getattr(processor, "zcode_session_id", None)
            result_session = getattr(processor, "zcode_result_session", None)
            requested = getattr(self, "resume_session", None)
            if not result_session:
                errors.append("result has no sessionId")
            elif main and result_session != main:
                errors.append("result sessionId differs from main session")
            elif requested and result_session != requested:
                errors.append("result sessionId differs from requested resume session")
            if not getattr(processor, "zcode_result_response", ""):
                errors.append("result has an empty response")
        if getattr(processor, "zcode_turn_completed_error", False):
            errors.append("turn.completed resultType is error")
        if getattr(processor, "zcode_main_failed", False):
            detail = str(getattr(processor, "zcode_failure_detail", "") or "").strip()
            errors.append("turn.failed in main session" + (f": {detail}" if detail else ""))
        data = processor.result_data if isinstance(processor.result_data, dict) else {}
        if errors:
            processor.conversation_id = None
            data.update(status="ERROR", error="zcode protocol: " + "; ".join(errors))
            processor.result_data = data
            return False
        processor.conversation_id = processor.zcode_result_session
        data.update(status="SUCCESS")
        data.pop("error", None)
        processor.result_data = data
        return True

    def cleanup_round(self, run_dir, turn_dir, runs_dir):
        cleanup_run_key_dir(Path(run_dir).name, Path(runs_dir))

    def post_turn(self, cwd, run_dir, turn_dir, result_payload, task_id, title):
        auto_commit(cwd, run_dir, turn_dir, result_payload, task_id, title)

def reject_resume_cwd(run_data: dict, cwd: Path) -> None:
    agent = str(run_data.get("agent") or run_data.get("backend") or "").lower()
    if agent != "zcode":
        return
    saved = run_data.get("cwd")
    if not saved:
        return
    saved_cwd = Path(saved).resolve()
    if Path(cwd).resolve() != saved_cwd:
        sys.stderr.write(
            f"Error: zcode resume must use the original cwd {saved_cwd}, got {Path(cwd).resolve()}\n"
        )
        raise SystemExit(2)
