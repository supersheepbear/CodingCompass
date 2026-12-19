"""OpenCode headless worker backend."""
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import platform_ops

from ..agent_config import get_agents_json_path, load_agent_config
from ..compass_config import load_read_only_dirs
from ..ticket_temp import run_temp_dir
from .base import ARGV_PROMPT_LIMIT, WorkerBackend, write_stdin_prompt
from .codex_paths import extract_report_dir
from .commit import auto_commit, auto_commit_skip_reason

_TEMP_LINE_RE = re.compile(r"(?m)^\s*Temp dir:[ \t]*([^\n]*)$")
_ROUND1_DIR_LINE_RE = re.compile(r"(?m)^\s*Round 1 answers dir:[ \t]*([^\n]*)$")

# 集中定义错误分类关键词，便于后续按真实 relay 报错调整。
_CONCURRENCY_SIGNALS = ("concurrency",)
_AUTH_SIGNALS = (
    "401", "403", "missing_api_key", "invalid_api_key",
    "unauthorized", "authentication", "invalid authorization", "auth error",
)
_QUOTA_SPECIFIC_SIGNALS = (
    "402", "quota", "insufficient_quota", "resource_exhausted",
    "balance", "credit", "insufficient", "exhausted",
)
_RATE_SIGNALS = ("429", "rate limit", "rate_limit", "too many requests")
_QUOTA_LIMIT_SIGNALS = ("limit",)
_NETWORK_SIGNALS = (
    "network", "fetch failed", "econnrefused", "econnreset", "enotfound",
    "etimedout", "eai_again", "connection refused", "connection reset",
    "timed out", "socket", "502", "503", "504", "server 5xx",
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


def _pick_odkey(run_path: Path) -> str | None:
    label_file = run_path / "opencode-key-label.txt"
    key_file: str | None = None
    try:
        odkey_cmd = _locate_odkey_cmd()
        if not odkey_cmd:
            return None
        proc = subprocess.run(
            odkey_cmd + ["pick", "--json"],
            capture_output=True, text=True, timeout=10, check=False,
        )
        if proc.returncode != 0:
            return None
        data = json.loads(proc.stdout)
        label = data.get("label") if isinstance(data, dict) else None
        picked = data.get("key_file") if isinstance(data, dict) else None
        if isinstance(label, str) and label and isinstance(picked, str) and picked:
            label_file.write_text(label, encoding="utf-8")
            key_file = picked
    except Exception:
        return None
    finally:
        if key_file is None:
            label_file.unlink(missing_ok=True)
    return key_file


def _locate_opencode_cmd() -> list[str]:
    override = os.environ.get("OPENCODE_BIN")
    if override:
        return override.strip().split()
    config_path = get_agents_json_path()
    config = load_agent_config(config_path) if config_path.exists() else {}
    command = config.get("agents", {}).get("opencode", {}).get("command")
    cmd_name = os.path.expanduser(command or "opencode")
    found = shutil.which(cmd_name)
    if found:
        return [found]
    if not os.path.dirname(cmd_name):
        names = [cmd_name + ".exe", cmd_name] if sys.platform == "win32" and not cmd_name.lower().endswith(".exe") else [cmd_name]
        for name in names:
            cand = Path.home() / ".opencode" / "bin" / name
            if cand.is_file() and (sys.platform == "win32" or os.access(cand, os.X_OK)):
                return [str(cand)]
    return platform_ops.which_launcher(cmd_name)


def _read_run_record(run_dir: Path | None) -> dict:
    if run_dir is None:
        return {}
    try:
        data = json.loads((Path(run_dir) / "run.json").read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


def _extract_allowed_temp_dirs(prompt: str, cwd: Path, run_data: dict | None = None) -> list[Path]:
    run_data = run_data or {}
    dirs: list[Path] = []
    for raw in _TEMP_LINE_RE.findall(prompt or ""):
        val = raw.strip()
        if not val or val.lower().startswith("none") or "<run-id>" in val:
            continue
        p = Path(os.path.expandvars(os.path.expanduser(val)))
        if not p.is_absolute():
            p = cwd / p
        dirs.append(p.resolve())
    recorded = run_data.get("temp_dir")
    if isinstance(recorded, str) and recorded.strip():
        p = Path(os.path.expandvars(os.path.expanduser(recorded.strip())))
        if not p.is_absolute():
            p = cwd / p
        if p.resolve() not in dirs:
            dirs.append(p.resolve())
    report_dir = extract_report_dir(prompt, cwd)
    try:
        in_cwd = report_dir.is_relative_to(cwd.resolve())
    except ValueError:
        in_cwd = False
    if not in_cwd and report_dir not in dirs:
        dirs.append(report_dir)
    for raw in _ROUND1_DIR_LINE_RE.findall(prompt or ""):
        val = raw.strip().strip("`")
        if not val:
            continue
        p = Path(os.path.expandvars(os.path.expanduser(val)))
        if not p.is_absolute():
            p = cwd / p
        resolved = p.resolve()
        if resolved not in dirs:
            dirs.append(resolved)
    return dirs


def _ticket_card_dir(run_data: dict, run_id: str) -> Path | None:
    """Return this ticket's card dir from the ticket identity, wherever Temp dir points."""
    links = run_data.get("ticket_links")
    if not links:
        return None
    return run_temp_dir(run_id, ticket_links=links, temp_root=platform_ops.temp_dir()).parent


def _explicit_allow_dirs(run_path: Path) -> list[Path]:
    """Read --allow-dir entries, excluding the run and runs roots runner adds."""
    excluded = {run_path.resolve(), run_path.parent.resolve()}
    dirs: list[Path] = []
    for raw in (os.environ.get("AGY_GUARD_ALLOWED_DIRS") or "").split(os.pathsep):
        if not raw.strip():
            continue
        path = Path(os.path.expandvars(os.path.expanduser(raw.strip()))).resolve()
        if path not in excluded and path not in dirs:
            dirs.append(path)
    return dirs


def build_opencode_permissions(
    cwd: Path, external_dirs: list[Path], *, network: bool = False,
    writable: bool = True, write_dirs: list[Path] | None = None,
) -> dict:
    """Build least-privilege opencode permission block matching commandcode_guard intent."""
    cwd = cwd.resolve()
    wt = cwd.as_posix().rstrip("/")
    bash_rules = {
        "*": "allow",
        "git commit*": "deny",
        "*git commit*": "deny",
        "git push*": "deny",
        "*git push*": "deny",
        "git reset --hard*": "deny",
        "*git reset --hard*": "deny",
        "git clean*": "deny",
        "*git clean*": "deny",
        "git add*": "deny",
        "*git add*": "deny",
        "git branch -D*": "deny",
        "*git branch -D*": "deny",
        "git checkout -- *": "deny",
        "*git checkout -- *": "deny",
        "gh pr merge*": "deny",
        "*gh pr merge*": "deny",
        "sudo *": "deny",
        "*sudo *": "deny",
        "rm -rf /*": "deny",
        "*rm -rf /*": "deny",
        "rm -rf ~*": "deny",
        "*rm -rf ~*": "deny",
        "rm -rf ..*": "deny",
        "*rm -rf ..*": "deny",
        f"rm -rf {wt}/*": "allow",
        f"rm -rf {wt}/**": "allow",
    }
    if not network:
        bash_rules.update({"curl*": "deny", "*curl*": "deny", "wget*": "deny", "*wget*": "deny"})
    ext_rules = {"*": "deny"}
    for directory in external_dirs:
        p = directory.as_posix().rstrip("/")
        ext_rules[f"{p}/*"] = "allow"
        ext_rules[f"{p}/**"] = "allow"
    edit_rules = {
        "*": "allow",
        "/*": "deny",
        "/**": "deny",
        "../*": "deny",
        "../**": "deny",
        f"{wt}/*": "allow" if writable else "deny",
        f"{wt}/**": "allow" if writable else "deny",
    }
    if not writable:
        for directory in write_dirs or []:
            p = directory.as_posix().rstrip("/")
            edit_rules[f"{p}/*"] = "allow"
            edit_rules[f"{p}/**"] = "allow"
    return {
        "edit": edit_rules,
        "bash": bash_rules,
        "webfetch": "allow" if network else "deny",
        "external_directory": ext_rules,
    }


def _last_turn_command(turn_dir: Path) -> str:
    last = None
    try:
        lines = (Path(turn_dir) / "stream.ndjson").read_text(encoding="utf-8").splitlines()
    except OSError:
        lines = []
    for line in lines:
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if not isinstance(obj, dict) or obj.get("type") != "tool_use":
            continue
        part = obj.get("part") if isinstance(obj.get("part"), dict) else {}
        command = ((part.get("state") or {}).get("input") or {}).get("command")
        if command:
            last = " ".join(command) if isinstance(command, list) else command
    return " ".join(str(last or "未知").split())[:200]


def _classify_error_text(text: str) -> str | None:
    low = text.lower()
    if "upstream_error" in low:
        return "upstream rejected"
    if any(k in low for k in _CONCURRENCY_SIGNALS):
        return "busy"
    if any(k in low for k in _AUTH_SIGNALS):
        return "auth error"
    if any(k in low for k in _QUOTA_SPECIFIC_SIGNALS):
        return "quota exhausted"
    if any(k in low for k in _RATE_SIGNALS):
        return "rate limit exceeded"
    if any(k in low for k in _QUOTA_LIMIT_SIGNALS):
        return "quota exhausted"
    if any(k in low for k in _NETWORK_SIGNALS):
        return "network failure"
    return None


class _OpenCodeConfigGuard:
    active = False

    def __init__(self, config_path: Path):
        self.config_path = config_path

    def cleanup(self) -> None:
        self.config_path.unlink(missing_ok=True)


class OpenCodeBackend(WorkerBackend):
    def __init__(self):
        super().__init__("opencode")
        self.guard_enabled = True
        self.guard: _OpenCodeConfigGuard | None = None

    def setup_guard(self, cwd: Path, run_dir: Path, enabled: bool):
        self.guard_enabled = enabled
        cfg_path = (Path(run_dir) / "opencode-config.json").resolve()
        self.guard = _OpenCodeConfigGuard(cfg_path) if enabled else None
        return self.guard

    def get_env(self, cwd: Path, run_dir: Path, runs_dir: Path) -> dict:
        cfg_path = (Path(run_dir) / "opencode-config.json").resolve()
        return {
            "OPENCODE_CONFIG": str(cfg_path),
            "OPENCODE_DISABLE_EXTERNAL_SKILLS": "1",
            "OPENCODE_DISABLE_CLAUDE_CODE": "1",
            "OPENCODE_DISABLE_AUTOUPDATE": "1",
            "OPENCODE_DISABLE_LSP_DOWNLOAD": "1",
            "OPENCODE_DISABLE_MODELS_FETCH": "1",
            "OPENCODE_DISABLE_DEFAULT_PLUGINS": "1",
        }

    def build_cmd(
        self, prompt, current_cid, json_schema_file, timeout_sec,
        model, effort, cwd, run_dir, turn_dir, profile=None, network=False,
        permission_prompt=None, path_prompt=None,
    ):
        if not model:
            raise ValueError("opencode backend requires an explicit model")
        cwd_path = Path(cwd).resolve()
        if permission_prompt is None:
            permission_prompt = path_prompt if path_prompt is not None else prompt
        run_path = Path(run_dir).resolve()
        run_path.mkdir(parents=True, exist_ok=True)
        cfg: dict = {
            "autoupdate": False,
            "share": "disabled",
            "snapshot": False,
            "lsp": False,
            "mcp": {},
        }
        try:
            read_only_dirs, warnings = load_read_only_dirs(cwd_path)
        except ValueError as exc:
            if not current_cid and self.guard_enabled:
                raise
            read_only_dirs = {}
            warnings = [f"跳过 read_only_dirs（{' '.join(str(exc).splitlines())}）"]
        sandbox = []
        if read_only_dirs:
            bwrap = shutil.which("bwrap") if sys.platform.startswith("linux") else None
            if bwrap:
                # The PID namespace also ends OpenCode's tools when the wrapper dies.
                sandbox = [bwrap, "--die-with-parent", "--unshare-pid", "--dev-bind", "/", "/", "--proc", "/proc"]
                for directory in dict.fromkeys(read_only_dirs.values()):
                    sandbox.extend(("--ro-bind", str(directory), str(directory)))
                sandbox.append("--")
            else:
                warnings.extend(f"无法强制只读，未放行 {str(path)!r}" for path in read_only_dirs)
                read_only_dirs = {}
        for warning in warnings:
            sys.stderr.write(f"Warning: {warning}\n")
        if self.guard_enabled:
            run_data = _read_run_record(run_path)
            writable = auto_commit_skip_reason(run_data.get("group"), run_data.get("task_role")) is None
            external_dirs = _extract_allowed_temp_dirs(permission_prompt, cwd_path, run_data)
            card_dir = _ticket_card_dir(run_data, run_path.name)
            if card_dir is not None and card_dir not in external_dirs:
                external_dirs.append(card_dir)
            external_dirs.extend(_explicit_allow_dirs(run_path))
            write_dirs = list(external_dirs)
            external_dirs.extend(dict.fromkeys((*read_only_dirs, *read_only_dirs.values())))
            cfg["permission"] = build_opencode_permissions(
                cwd_path, external_dirs, network=bool(network), writable=writable, write_dirs=write_dirs,
            )
        key_file = _pick_odkey(run_path)
        if key_file:
            cfg["provider"] = {"relay": {"options": {"apiKey": f"{{file:{key_file}}}"}}}
        (run_path / "opencode-config.json").write_text(
            json.dumps(cfg, indent=2), encoding="utf-8",
        )
        instruction = "do not run git commit; agy-task commits your changes after the turn"
        full_prompt = prompt if instruction in prompt else f"{instruction}\n\n{prompt}"
        effort = {"medium": "high", "xhigh": "max"}.get(effort, effort) or "high"
        self.stdin_path = None
        use_stdin = len(full_prompt.encode("utf-8")) > ARGV_PROMPT_LIMIT
        if use_stdin:
            self.stdin_path = write_stdin_prompt(turn_dir, "stdin-prompt.txt", full_prompt)
        cmd = _locate_opencode_cmd() + [
            "run",
            *([] if use_stdin else [full_prompt]),
            "-m", model,
            "--format", "json",
            "--dir", str(cwd_path),
            "--auto", "--pure",
        ]
        if current_cid:
            cmd += ["-s", current_cid]
        cmd += ["--variant", effort]
        return sandbox + cmd

    def feed_stream_line(self, line, processor):
        try:
            obj = json.loads(line)
        except ValueError:
            return
        if not isinstance(obj, dict):
            return
        part = obj.get("part") if isinstance(obj.get("part"), dict) else {}
        processor.conversation_id = obj.get("sessionID") or part.get("sessionID") or processor.conversation_id
        kind = obj.get("type")
        if kind == "step_start":
            processor.turn_count += 1
        elif kind == "tool_use":
            if not hasattr(processor, "opencode_steps"):
                processor.opencode_steps = {}
                processor.tool_names = []
            key = part.get("callID") or part.get("id")
            if key:
                processor.opencode_steps.setdefault(key, {}).update(part)
                processor.step_count = len(processor.opencode_steps)
            name = part.get("tool")
            if name and name not in processor.tool_names:
                processor.tool_names.append(name)
            inp = (part.get("state") or {}).get("input") or {}
            if name == "bash" and isinstance(inp, dict) and "unittest discover" in str(inp.get("command", "")):
                seen = getattr(processor, "opencode_suite_calls", set())
                if key not in seen:
                    seen.add(key)
                    processor.opencode_suite_calls = seen
                    processor.opencode_full_suite_runs = getattr(processor, "opencode_full_suite_runs", 0) + 1
            processor.opencode_clear_on_next_text = True
        elif kind == "text":
            text = part.get("text") or ""
            if text:
                if getattr(processor, "opencode_clear_on_next_text", False):
                    processor.last_response_text = ""
                    processor.opencode_clear_on_next_text = False
                prev = processor.last_response_text
                processor.last_response_text = f"{prev}\n\n{text}" if prev else text
        elif kind == "step_finish":
            tokens = part.get("tokens")
            if isinstance(tokens, dict):
                cache_read = (tokens.get("cache") or {}).get("read", 0) or 0
                inp = (tokens.get("input", 0) or 0) + cache_read
                out = (tokens.get("output", 0) or 0) + (tokens.get("reasoning", 0) or 0)
                prev = processor.usage or {"input_tokens": 0, "output_tokens": 0, "cached_input_tokens": 0}
                processor.usage = {
                    "input_tokens": prev["input_tokens"] + inp,
                    "output_tokens": prev["output_tokens"] + out,
                    "cached_input_tokens": prev["cached_input_tokens"] + cache_read,
                }
        elif kind == "error":
            err = obj.get("error")
            if isinstance(err, dict):
                name = err.get("name") or "error"
                data = err.get("data") if isinstance(err.get("data"), dict) else {}
                sc = data.get("statusCode")
                msg = data.get("message") or err.get("message") or ""
                detail = f"{name} ({sc}): {msg}" if sc and msg else (f"{name}: {msg}" if msg else str(name))
            else:
                detail = str(err or "error")
            processor.result_data = {"status": "ERROR", "error": detail}
            if _classify_error_text(detail):
                processor.quota_detected = True

    def finalize_stream(self, processor):
        if hasattr(processor, "opencode_full_suite_runs"):
            processor.full_suite_runs_observed = processor.opencode_full_suite_runs

    def post_turn(self, cwd, run_dir, turn_dir, result_payload, task_id, title):
        code = result_payload.get("exit_code", 0)
        if code and result_payload.get("status") != "BLOCKED":
            detail = result_payload.get("error") or ""
            try:
                stderr = (Path(turn_dir) / "stderr.txt").read_text(encoding="utf-8", errors="replace")
                lines = [ln.strip() for ln in stderr.splitlines() if ln.strip()]
                first_line = next((ln for ln in lines if re.search(r"error|warning|failed|denied|401|402|429|quota|concurrency", ln, re.IGNORECASE)),
                                  lines[0] if lines else "")
            except OSError:
                first_line = ""
            if first_line and first_line not in detail:
                detail = f"{detail}: {first_line}" if detail else first_line
            meaning = "interrupted" if code == 130 else (_classify_error_text(detail) or f"exit {code}")
            if meaning == "upstream rejected":
                result_payload.update(
                    status="ERROR",
                    error=f"转发服务按内容拒收（upstream_error）；最后一条命令：{_last_turn_command(turn_dir)}",
                )
            else:
                result_payload.update(
                    status="ERROR",
                    error=f"opencode: {meaning}" + (f": {detail}" if detail else ""),
                )
        if self.guard is None:
            (Path(run_dir) / "opencode-config.json").unlink(missing_ok=True)
        auto_commit(cwd, run_dir, turn_dir, result_payload, task_id, title)

    def is_quota_exhausted(self, status, exit_code, error_msg=None, stderr_text=None, result_payload=None):
        if exit_code == 130:
            return False
        if exit_code == 0 and status == "SUCCESS":
            return False
        if status == "TIMEOUT" or (result_payload or {}).get("timed_out"):
            return False
        if (error_msg or "").startswith("bwrap:"):
            return False
        signals = f"{stderr_text or ''} {error_msg or ''} {(result_payload or {}).get('error') or ''}"
        kind = _classify_error_text(signals)
        return kind is not None and kind != "upstream rejected"
