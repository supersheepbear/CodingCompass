"""Claude Code CLI worker backend: `claude -p` with stream-json output and an OS sandbox."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

import platform_ops

from ..agent_config import get_agents_json_path, load_agent_config
from .base import WorkerBackend, write_stdin_prompt
from .codex_paths import extract_report_dir
from .commit import READ_ONLY_GROUPS, auto_commit

_EFFORTS = {"low", "medium", "high", "xhigh", "max"}
# Interactive/scheduling tools that make no sense in a one-shot headless worker.
_DISALLOWED_TOOLS = (
    "CronCreate", "CronDelete", "EnterWorktree", "ExitWorktree", "PushNotification",
    "RemoteTrigger", "ScheduleWakeup", "DesignSync", "Workflow",
)
_GIT_DENY = (
    "git commit", "git push", "git reset --hard", "git clean", "git add", "git stash",
    "git branch -D", "git checkout --", "gh pr merge", "sudo",
)
_QUOTA_SIGNALS = (
    "usage limit", "hit your limit", "rate limit", "rate_limit", "429", "quota", "credit balance",
)


def _locate_claude_cmd() -> list[str]:
    override = os.environ.get("CLAUDE_BIN")
    if override:
        return override.strip().split()
    config_path = get_agents_json_path()
    config = load_agent_config(config_path) if config_path.exists() else {}
    name = os.path.expanduser(config.get("agents", {}).get("claude", {}).get("command") or "claude")
    found = shutil.which(name)
    if found:
        return [found]
    local = Path.home() / ".local" / "bin" / "claude"
    return [str(local)] if local.is_file() else [name]


def _writable_dirs(prompt: str, cwd: Path, run_dir: Path, run_data: dict) -> list[Path]:
    """This seat's own temp dir (brief line, else run.json, else a fresh per-run dir) plus a receipt dir the brief names."""
    from ..spawn_checks import extract_assigned_temp_dir  # lazy: spawn_checks imports the backends package
    from ..ticket_temp import run_temp_dir
    assigned = extract_assigned_temp_dir(prompt, "claude") or run_data.get("temp_dir")
    temp = Path(assigned) if assigned else run_temp_dir(
        run_dir.name, ticket_links=run_data.get("ticket_links"), temp_root=platform_ops.temp_dir())
    temp.mkdir(parents=True, exist_ok=True)
    dirs = [temp.resolve()]
    report = extract_report_dir(prompt, cwd)
    if report != extract_report_dir("", cwd) and report.is_dir() and not report.is_relative_to(cwd):
        dirs.append(report)
    return list(dict.fromkeys(dirs))


def _git_dirs(cwd: Path) -> list[str]:
    """Real Git metadata (a linked worktree's .git points into the main repo); no Claude seat may write it."""
    found = [f"{cwd.as_posix()}/.git"] if (cwd / ".git").exists() else []
    for flag in ("--git-common-dir", "--git-dir"):
        try:
            out = subprocess.run(["git", "rev-parse", "--path-format=absolute", flag], cwd=cwd,
                                 capture_output=True, text=True, timeout=10, check=False)
        except (OSError, subprocess.SubprocessError):
            continue
        if out.returncode == 0 and out.stdout.strip():
            found.append(Path(out.stdout.strip()).resolve().as_posix())
    return list(dict.fromkeys(found))


def _uv_cache_dir() -> Path:
    return Path(tempfile.gettempdir()).resolve() / "coding-compass-uv-cache"


def build_claude_settings(cwd: Path, temp_dirs: list[Path], *, read_only: bool, network: bool) -> dict:
    """Least-privilege settings: sandboxed Bash writes only the worktree (writers) and temp dirs, never /data."""
    wt = cwd.resolve().as_posix().rstrip("/")
    writable = [p.resolve().as_posix() for p in temp_dirs] + [_uv_cache_dir().as_posix()]
    deny_write = ["/data", *_git_dirs(cwd.resolve())] + ([wt] if read_only else [])
    deny = [f"Edit(/{p}/**)" for p in deny_write]
    deny += [f"Bash({c}:*)" for c in _GIT_DENY]
    web = ["WebFetch", "WebSearch"]
    return {
        # Bash and Read are allowed outright: the OS sandbox and the deny rules still bound every write.
        "permissions": {"allow": ["Bash", "Read", *(web if network else [])],
                        "deny": deny + ([] if network else web), "additionalDirectories": writable},
        "sandbox": {
            "enabled": True,
            "failIfUnavailable": True,
            "autoAllowBashIfSandboxed": True,
            "allowUnsandboxedCommands": False,
            "filesystem": {"allowWrite": writable, "denyWrite": deny_write},
        },
    }


class ClaudeBackend(WorkerBackend):
    def __init__(self):
        super().__init__("claude")
        self.denials: list[str] = []

    def get_env(self, cwd: Path, run_dir: Path, runs_dir: Path) -> dict:
        return {"UV_CACHE_DIR": str(_uv_cache_dir()), "POLARS_SKIP_CPU_CHECK": "1"}

    def build_cmd(
        self, prompt, current_cid, json_schema_file, timeout_sec,
        model, effort, cwd, run_dir, turn_dir, profile=None, network=False,
        path_prompt=None,
    ):
        if not model:
            raise ValueError("claude backend requires an explicit model")
        cwd_path = Path(cwd).resolve()
        run_path = Path(run_dir).resolve()
        run_path.mkdir(parents=True, exist_ok=True)
        try:
            run_data = json.loads((run_path / "run.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            run_data = {}
        temp_dirs = _writable_dirs(path_prompt or prompt, cwd_path, run_path, run_data)
        read_only = str(run_data.get("group") or "").strip().lower() in READ_ONLY_GROUPS
        settings = build_claude_settings(cwd_path, temp_dirs, read_only=read_only, network=bool(network))
        settings_path = run_path / "claude-settings.json"
        settings_path.write_text(json.dumps(settings, indent=2), encoding="utf-8")
        _uv_cache_dir().mkdir(parents=True, exist_ok=True)
        instruction = "do not run git commit; agy-task commits your changes after the turn"
        full_prompt = prompt if instruction in prompt else f"{instruction}\n\n{prompt}"
        self.stdin_path = write_stdin_prompt(turn_dir, "stdin-prompt.txt", full_prompt)
        self.denials = []
        cmd = _locate_claude_cmd() + [
            "-p", "--output-format", "stream-json", "--verbose",
            "--model", model,
            "--setting-sources", "project,local",
            "--settings", str(settings_path),
            "--permission-mode", "acceptEdits", "--permission-prompts", "none",
            "--disallowedTools", ",".join(_DISALLOWED_TOOLS),
        ]
        if effort in _EFFORTS:
            cmd += ["--effort", effort]
        if current_cid:
            cmd += ["--resume", current_cid]
        cmd += ["--add-dir", *settings["permissions"]["additionalDirectories"]]
        return cmd

    def feed_stream_line(self, line, processor):
        try:
            ev = json.loads(line)
        except ValueError:
            return
        if not isinstance(ev, dict):
            return
        if ev.get("session_id"):
            processor.conversation_id = ev["session_id"]
        kind = ev.get("type")
        if kind == "rate_limit_event":
            if (ev.get("rate_limit_info") or {}).get("status") == "rejected":
                processor.quota_detected = True
        elif kind == "assistant" and not ev.get("parent_tool_use_id"):
            msg = ev.get("message") if isinstance(ev.get("message"), dict) else {}
            for block in msg.get("content") or []:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "tool_use":
                    cmd = str((block.get("input") or {}).get("command") or "")
                    if block.get("name") == "Bash" and "unittest discover" in cmd:
                        processor.full_suite_runs_observed += 1
                    processor.claude_clear_on_next_text = True
                elif block.get("type") == "text" and block.get("text"):
                    if getattr(processor, "claude_clear_on_next_text", False):
                        processor.last_response_text = ""
                        processor.claude_clear_on_next_text = False
                    prev = processor.last_response_text
                    processor.last_response_text = f"{prev}\n\n{block['text']}" if prev else block["text"]
        elif kind == "result":
            if isinstance(ev.get("result"), str) and ev["result"].strip():
                processor.last_response_text = ev["result"]
            if isinstance(ev.get("num_turns"), int):
                processor.turn_count = ev["num_turns"]
            usage = ev.get("usage")
            if isinstance(usage, dict):
                cache_read = usage.get("cache_read_input_tokens", 0) or 0
                processor.usage = {
                    "input_tokens": (usage.get("input_tokens", 0) or 0) + cache_read
                    + (usage.get("cache_creation_input_tokens", 0) or 0),
                    "output_tokens": usage.get("output_tokens", 0) or 0,
                    "cached_input_tokens": cache_read,
                }
            for d in ev.get("permission_denials") or []:
                if isinstance(d, dict):
                    inp = d.get("tool_input") or {}
                    target = inp.get("file_path") or inp.get("command") or ""
                    self.denials.append(f"{d.get('tool_name')} {target}".strip())
            if ev.get("is_error"):
                detail = ev.get("result") if isinstance(ev.get("result"), str) else ""
                errs = " ".join(str(e) for e in ev.get("errors") or [] if e)
                detail = " ".join(x for x in (detail, errs) if x) or str(ev.get("subtype") or "error")
                if ev.get("api_error_status"):
                    detail = f"{detail} (api {ev['api_error_status']})"
                processor.result_data = {"status": "ERROR", "error": f"claude: {detail}"}
                if any(k in detail.lower() for k in _QUOTA_SIGNALS):
                    processor.quota_detected = True

    def post_turn(self, cwd, run_dir, turn_dir, result_payload, task_id, title):
        code = result_payload.get("exit_code", 0)
        if code and result_payload.get("status") != "BLOCKED" and not result_payload.get("error"):
            try:
                stderr = (Path(turn_dir) / "stderr.txt").read_text(encoding="utf-8", errors="replace")
            except OSError:
                stderr = ""
            first = next((ln.strip() for ln in stderr.splitlines() if ln.strip()), "")
            result_payload.update(status="ERROR", error=f"claude: exit {code}" + (f": {first}" if first else ""))
        if self.denials:
            shown = "; ".join(self.denials[:3]) + (" ..." if len(self.denials) > 3 else "")
            result_payload["warning"] = f"claude denied {len(self.denials)} tool call(s): {shown}"
        auto_commit(cwd, run_dir, turn_dir, result_payload, task_id, title)

    def is_quota_exhausted(self, status, exit_code, error_msg=None, stderr_text=None, result_payload=None):
        if exit_code == 130 or (exit_code == 0 and status == "SUCCESS"):
            return False
        signals = f"{stderr_text or ''} {error_msg or ''} {(result_payload or {}).get('error') or ''}".lower()
        return any(k in signals for k in _QUOTA_SIGNALS)
