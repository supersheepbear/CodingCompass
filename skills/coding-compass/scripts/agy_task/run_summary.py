"""Small atomic run-summary snapshots built while the runner consumes events."""
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
import time
from run_history.tickets import _write_atomic_json

UPDATE_INTERVAL = 10


class RunSummary:
    def __init__(self, processor, data, profile=None, **selection):
        self.processor, self.data = processor, {**data, **{k: v for k, v in selection.items() if v is not None}}
        self.path = processor.run_dir / 'summary.json'
        try:
            previous = json.loads(self.path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            previous = {}
        self.steps = previous.get('steps', 0)
        self.tokens = previous.get('tokens') or {}
        self.last_command = previous.get('last_command')
        self.seen = set()
        self.profile = profile or data.get('profile')
        original = processor.feed_line
        def feed(line):
            if not line.strip():
                return
            original(line)
            self.observe(line)
            if time.monotonic() - self.updated >= UPDATE_INTERVAL:
                self.write()
        processor.feed_line = feed
        self.write()

    def observe(self, line):
        # Consume the live event only; never scan stream.ndjson for snapshots.
        try:
            event = json.loads(line)
        except ValueError:
            return
        kind = event.get('type') or event.get('event')
        step = event.get('step_update') or event.get('item') or {}
        if kind == 'step_update':
            key = step.get('step_index')
            params = (step.get('tool_info') or {}).get('parameters') or {}
            command = (params.get('command') or params.get('CommandLine') or params.get('cmd')) if isinstance(params, dict) else params
        elif kind in ('item.started', 'item.completed'):
            key, command = step.get('id'), step.get('command')
        elif kind == 'tool_execution_start':
            key, command = event.get('toolCallId'), (event.get('input') or {}).get('command')
        elif kind == 'assistant' and isinstance(event.get('message'), dict):
            # Claude Code: tool_use blocks inside assistant messages.
            for block in event['message'].get('content') or []:
                if isinstance(block, dict) and block.get('type') == 'tool_use' and ('tool', block.get('id')) not in self.seen:
                    self.steps += 1
                    self.seen.add(('tool', block.get('id')))
                    self.last_command = (block.get('input') or {}).get('command') or self.last_command
            return
        elif kind == 'tool_use':
            part = event.get('part') or {}
            key = part.get('callID') or part.get('id')
            command = ((part.get('state') or {}).get('input') or {}).get('command')
        else:
            return
        key = (kind if kind == 'step_update' else 'tool', key)
        if key[1] is None or key not in self.seen:
            self.steps += 1
            self.seen.add(key)
        if command:
            self.last_command = ' '.join(command) if isinstance(command, list) else command

    def write(self, result=None):
        data, result = self.data, result or {}
        link = lambda t: f"{t['repo']}#{t['number']}" if isinstance(t, dict) else t
        usage = result.get('usage') or self.processor.usage or {}
        token_keys = {'input': ('input_tokens', 'input'), 'output': ('output_tokens', 'output'),
                      'cache': ('cached_input_tokens', 'cache_read_input_tokens', 'cache')}
        tokens = {key: self.tokens.get(key, 0) + next((usage[k] for k in aliases if k in usage), 0)
                  for key, aliases in token_keys.items()}
        snapshot = {key: data.get(key) for key in ('run_id', 'title', 'agent', 'model', 'effort', 'group')}
        snapshot.update(schema=1, status=result.get('status', 'RUNNING'), profile=self.profile,
                        tickets=[link(t) for t in data.get('ticket_links', [])],
                        spec=link(data['spec']) if data.get('spec') else None,
                        session=data.get('parent_session_id'), parent=data.get('parent_run_id'),
                        started_at=data.get('created_at'), ended_at=(result.get('ended_at') or datetime.now(timezone.utc).isoformat()) if result else None,
                        updated_at=datetime.now(timezone.utc).isoformat(), turns=data.get('turn_count'),
                        steps=self.steps, last_command=self.last_command, error=result.get('error'),
                        tokens=tokens)
        _write_atomic_json(self.path, snapshot)
        preserve_stopped_summary(self.processor.run_dir, self.processor.output_dir)
        self.updated = time.monotonic()


def sync_repo_warning(repo, runs_dir):
    import sys
    from run_history.ticket_sync import sync_repo_and_record
    try:
        status = sync_repo_and_record(repo, runs_dir) if repo else {'last_error': 'repository could not be resolved'}
        if status.get('last_error'):
            raise RuntimeError(status['last_error'])
    except Exception as exc:
        sys.stderr.write(f'Warning: ticket sync failed: {exc}\n')


def preserve_stopped_summary(run_dir, turn_dir, stopped=None):
    """Reapply a turn's durable stop after any concurrent snapshot publication."""
    if stopped is not None:
        _write_atomic_json(turn_dir / 'stop.json', stopped)
    try:
        stopped = json.loads((turn_dir / 'stop.json').read_text(encoding='utf-8'))
        snapshot = json.loads((run_dir / 'summary.json').read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return
    snapshot.update({key: stopped.get(key) for key in ('status', 'error', 'ended_at')}, updated_at=stopped['ended_at'])
    _write_atomic_json(run_dir / 'summary.json', snapshot)


def _write_review_handoff(run_json_path: Path, activity_id: str, k: int, new_run_id: str | None, state: str, reason: str | None = None) -> None:
    try:
        data = json.loads(run_json_path.read_text(encoding="utf-8")) if run_json_path.is_file() else {}
        if not isinstance(data, dict):
            data = {}
        handoff = {"activity_id": activity_id, "k": k, "state": state}
        if new_run_id:
            handoff["new_run_id"] = new_run_id
        if reason:
            handoff["reason"] = reason
        data["review_handoff"] = handoff
        run_json_path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    except Exception as error:
        sys.stderr.write(f"failed to write review handoff: {error}\n")
