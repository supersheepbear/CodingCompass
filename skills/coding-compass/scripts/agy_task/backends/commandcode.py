"""Command Code headless worker backend."""
from contextlib import nullcontext
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile

import platform_ops
from ..agent_config import get_agents_json_path, load_agent_config
from .base import WorkerBackend
from .codex_paths import extract_report_dir
from .commandcode_guard import CommandCodeGuard
from .commit import auto_commit

# CLI 默认在 100 轮停止（退出码 8）；已测长任务需要 150-225 轮。时间预算不终止进程，因此轮数是唯一停止限制。
MAX_TURNS = 300


def _locate_commandcode_cmd():
    override = os.environ.get('COMMANDCODE_BIN')
    if override:
        return override.strip().split()
    config_path = get_agents_json_path()
    config = load_agent_config(config_path) if config_path.exists() else {}
    command = config.get('agents', {}).get('commandcode', {}).get('command')
    if sys.platform != 'win32':
        return platform_ops.which_launcher(command or 'command-code')
    command_name = command or 'command-code'
    launcher = Path(command).expanduser() if command else Path.home() / '.local/bin/command-code'
    if not launcher.is_file():
        found = shutil.which(command_name)
        if found:
            launcher = Path(found)
        elif os.path.dirname(command_name):
            raise FileNotFoundError(
                f"Command Code launcher not found: {command_name} (not on PATH)")
        else:
            launcher = Path.home() / '.local/bin' / command_name
            if not launcher.is_file():
                raise FileNotFoundError(
                    f"Command Code launcher not found: {command_name} (not on PATH)")
    if launcher.suffix.lower() == '.exe':
        return [str(launcher)]
    # Parse the quoted exec pair, never execute a shell or .cmd wrapper: those
    # reinterpret quotes/newlines in prompts on Windows.
    match = re.search(r'^\s*(?:exec\s+|@?)"([^"\r\n]*node\.exe)"\s+"([^"\r\n]+\.mjs)"(?:\s|$)',
                      launcher.read_text(encoding='utf-8-sig'), re.MULTILINE | re.IGNORECASE)
    if not match:
        raise ValueError(f'Cannot resolve Command Code launcher {launcher}: expected quoted node.exe and index.mjs')
    return [str(Path(value)) for value in match.groups()]


class CommandCodeBackend(WorkerBackend):
    def __init__(self):
        super().__init__('commandcode')

    def setup_guard(self, cwd, run_dir, enabled):
        self.guard = CommandCodeGuard(cwd, run_dir) if enabled else None
        return self.guard

    def build_cmd(self, prompt, current_cid, json_schema_file, timeout_sec,
                  model, effort, cwd, run_dir, turn_dir, profile=None, path_prompt=None):
        if not model:
            raise ValueError('commandcode backend requires an explicit model')
        cmd = _locate_commandcode_cmd() + ['-p']
        if current_cid:
            cmd += ['--resume', current_cid]
        # Shared runner tiers use Codex names that Command Code rejects.
        effort = {'medium': 'high', 'xhigh': 'max'}.get(effort, effort) or 'high'
        cmd += ['-m', model, '--effort', effort,
                '--yolo', '--trust', '--skip-onboarding',
                '--no-auto-update', '--max-turns', str(MAX_TURNS), '--output-format', 'json']
        for directory in (Path(os.environ.get('TEMP', tempfile.gettempdir())).resolve(),
                          extract_report_dir(path_prompt or prompt, cwd)):
            cmd += ['--add-dir', str(directory)]
        instruction = 'do not run git commit; agy-task commits your changes after the turn'
        cmd.append(prompt if instruction in prompt else f'{instruction}\n\n{prompt}')
        return cmd

    def feed_stream_line(self, line, processor):
        try:
            obj = json.loads(line)
        except ValueError:
            return
        if not isinstance(obj, dict):
            return
        event = obj.get('event') if obj.get('type') == 'event' else obj
        if not isinstance(event, dict):
            return
        processor.conversation_id = obj.get('sessionId') or event.get('sessionId') or processor.conversation_id
        kind = event.get('type')
        if kind == 'turn_start':
            processor.turn_count += 1
        elif kind in ('tool_queued', 'tool_running', 'tool_completed'):
            if not hasattr(processor, 'commandcode_steps'):
                processor.commandcode_steps = {}
                processor.tool_names = []
            key = event.get('toolCallId')
            if key:
                processor.commandcode_steps.setdefault(key, {}).update(event)
                processor.step_count = len(processor.commandcode_steps)
            name = event.get('toolName')
            if name and name not in processor.tool_names:
                processor.tool_names.append(name)
        elif kind == 'text_delta':
            processor.last_response_text += event.get('delta') or ''
        elif kind == 'result':
            usage = obj.get('usage') or {}
            processor.usage = dict(zip(('input_tokens', 'output_tokens', 'cached_input_tokens'),
                                      (usage.get(k, 0) for k in ('inputTokens', 'outputTokens', 'cacheReadTokens'))))
            processor.last_response_text = obj.get('finalText') or processor.last_response_text
            processor.result_data = {'duration_seconds': obj.get('durationMs', 0) / 1000}
            if obj.get('subtype') != 'success':
                processor.result_data.update(status='ERROR', error=obj.get('error') or obj.get('subtype'))

    def post_turn(self, cwd, run_dir, turn_dir, result_payload, task_id, title):
        code = result_payload.get('exit_code', 0)
        if code and result_payload.get('status') != 'BLOCKED':
            meanings = {1: 'general error', 3: 'not logged in', 4: 'permission denied',
                        5: 'rate limit exceeded', 6: 'network failure', 7: 'server 5xx',
                        8: 'max turns', 9: 'no answer', 10: 'quota exhausted', 130: 'interrupted'}
            detail = result_payload.get('error') or ''
            try:
                stderr = (turn_dir / 'stderr.txt').read_text(encoding='utf-8', errors='replace')
                lines = [line.strip() for line in stderr.splitlines() if line.strip()]
                # The first line is often a banner ("Reasoning effort set to ..."); prefer the line that says why it stopped.
                first_line = next((line for line in lines if re.search(r'error|warning|reached|failed', line, re.I)),
                                  lines[0] if lines else '')
            except OSError:
                first_line = ''
            if first_line and first_line not in detail:
                detail = f'{detail}: {first_line}' if detail else first_line
            result_payload.update(status='ERROR', error=f"Command Code: {meanings.get(code, f'exit {code}')}"
                                  + (f': {detail}' if detail else ''))
        guard = getattr(self, 'guard', None)
        with guard.original_settings_for_commit() if guard and guard.active else nullcontext():
            auto_commit(cwd, run_dir, turn_dir, result_payload, task_id, title)

    def is_quota_exhausted(self, status, exit_code, error_msg=None, stderr_text=None, result_payload=None):
        return exit_code in (5, 10)
