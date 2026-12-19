"""Incremental summary reader; compatibility caches live outside run folders."""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import tempfile
import time

from .timing import derive_run_status, derive_turn_status

_MEMORY = {}


def source_files(folder, detail=False):
    with os.scandir(folder) as entries:
        files = {e.name: Path(e.path) for e in entries if e.is_file()}
    if 'summary.json' in files and not detail: return [files['summary.json']]
    selected = [p for n, p in files.items() if n in {
        'run.json', 'result.json', 'stream.ndjson', 'approval_request.json',
        'brief.md', 'brief.txt', 'state.json', 'pid'}]
    turns = folder / 'turns'
    if 'turns' not in files and os.path.isdir(turns): selected.extend(turns.glob('*/*'))
    return sorted(selected)


def signature(files):
    result = []
    for path in files:
        try:
            st = path.stat()
            result.append((str(path), st.st_size, st.st_mtime_ns))
        except OSError:
            pass
    return result


def _read(path):
    try:
        value = json.loads(path.read_text(encoding='utf-8'))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def _stream_totals(files):
    steps, command = 0, None
    tokens = dict(input=0, output=0, cache=0)
    seen = set()
    for path in files:
        if path.name != 'stream.ndjson': continue
        if not path.is_file(): continue
        with path.open(encoding='utf-8', errors='replace') as stream:
            for line in stream:
                try: event = json.loads(line)
                except ValueError: continue
                if not isinstance(event, dict): continue
                item = event.get('item') or event.get('step_update') or event
                message = event.get('message') or {}
                if not isinstance(message, dict): message = {}
                for block in message.get('content', []) if isinstance(message.get('content'), list) else []:
                    if isinstance(block, dict) and block.get('type') == 'tool_use':
                        steps += 1
                        command = (block.get('input') or {}).get('command') or command
                if event.get('type') == 'tool_execution_start':
                    steps += 1
                    command = (event.get('args') or {}).get('command') or command
                if isinstance(item, dict) and item.get('step_type') == 'tool':
                    key = (str(path), item.get('step_index'))
                    if key not in seen: steps += 1
                    seen.add(key)
                    params = (item.get('tool_info') or {}).get('parameters') or {}
                    command = params.get('CommandLine') or params.get('command') or command
                if not isinstance(item, dict): continue
                if item.get('type') in ('command_execution', 'tool_use') or event.get('type') == 'tool_use':
                    if event.get('type') != 'item.started':
                        steps += 1
                    command = item.get('command') or (item.get('input') or {}).get('command') or command
                usage = event.get('usage') or message.get('usage') or {}
                if isinstance(usage, dict):
                    for key, source in (('input', 'input_tokens'), ('output', 'output_tokens'), ('cache', 'cached_input_tokens')):
                        tokens[key] += usage.get(source, 0) or 0
    if not any(tokens.values()):
        for path in files:
            if path.name != 'result.json': continue
            usage = _read(path).get('usage') or {}
            if not isinstance(usage, dict): continue
            for key in tokens: tokens[key] += usage.get(key + '_tokens', 0) or 0
    return steps, command, tokens


def _contract(data, folder):
    """Adapt the writer's compact schema to the shared run-history model."""
    status = str(data.get('status') or 'UNKNOWN').lower()
    status = {'success': 'done', 'error': 'failed', 'stopped': 'interrupted'}.get(status, status)
    start, end = data.get('started_at') or data.get('created_at'), data.get('ended_at')
    parent = data.get('parent') or data.get('parent_run_id')
    try:
        duration = max(0.0, (datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds())
    except (TypeError, ValueError):
        duration = 0.0
    count = data.get('turns') or 0
    turn = dict(turn_num=count, status=status, started_at=start, ended_at=end,
                duration=duration, open=status in ('running', 'waiting'), tool_steps=[])
    links = []
    for ticket in data.get('tickets') or []:
        if isinstance(ticket, dict): links.append(ticket)
        elif '#' in ticket:
            repo, number = ticket.rsplit('#', 1)
            if number.isdigit(): links.append(dict(repo=repo, number=int(number), url=f'https://github.com/{ticket.replace("#", "/issues/")}'))
    return dict(data, run_id=data.get('run_id') or folder.name, kind='nested' if parent else 'worker',
                backend=data.get('agent'), tool=data.get('agent'), status=status,
                created_at=start, parent_session_id=data.get('session') or data.get('parent_session_id'),
                parent_run_id=parent,
                ticket_links=links, turn_count=count, turns=[turn] if count else [])


def read_run_summary(folder, stall_threshold_seconds=600):
    files = source_files(folder)
    fp = signature(files)
    key = str(folder)
    cached = _MEMORY.get(key)
    if cached and cached[0] == fp:
        data = cached[1]
    elif files == [folder / 'summary.json'] and (raw := _read(files[0])):
        data = _contract(raw, folder)
        _MEMORY[key] = (fp, data)
    else:
        if files == [folder / 'summary.json']:
            files = source_files(folder, detail=True)
            fp = signature(files)
        target = folder.parent / '_panel' / 'summaries' / (folder.name + '.json')
        stored = _read(target)
        if stored.get('signature') == [list(row) for row in fp]:
            data = stored['summary']
        else:
            data = _legacy(folder, files, stall_threshold_seconds)
            if data is None: return None
            data['steps'], data['last_command'], data['tokens'] = _stream_totals(files)
            target.parent.mkdir(parents=True, exist_ok=True)
            fd, name = tempfile.mkstemp(dir=target.parent, suffix='.tmp')
            try:
                with os.fdopen(fd, 'w', encoding='utf-8') as out:
                    json.dump(dict(signature=fp, summary=data), out, ensure_ascii=False)
                os.replace(name, target)
            finally:
                if os.path.exists(name): os.unlink(name)
        _MEMORY[key] = (fp, data)
    result = dict(data)
    # run.json owns the dismissal marker; compact summary.json snapshots do not
    # carry it, so merge it in after any cache lookup.
    dismissed = _read(folder / 'run.json').get('dismissed')
    if dismissed:
        result['dismissed'] = dismissed
    if result.get('status') in ('running', 'waiting', 'stalled'):
        if files == [folder / 'summary.json']:
            turn_dirs = [p for p in (folder / 'turns').glob('*') if p.name.isdigit() and p.is_dir()]
            latest = max(turn_dirs, key=lambda p: int(p.name)) if turn_dirs else folder
            result['status'] = derive_turn_status(latest, run_folder=folder, stall_threshold_seconds=stall_threshold_seconds)
        else:
            result['status'] = derive_run_status(folder, stall_threshold_seconds=stall_threshold_seconds)
        result['turns'] = [dict(turn) for turn in data.get('turns', [])]
        if result['turns']:
            turn = result['turns'][-1]
            turn.update(status=result['status'], open=result['status'] in ('running', 'waiting', 'stalled'))
            if turn['open'] and not turn.get('ended_at'):
                turn['ended_at'] = datetime.fromtimestamp(time.time(), timezone.utc).isoformat()
    return result


def _legacy(folder, files, stall):
    from .runs import parse_worker_run
    data = parse_worker_run(folder, include_steps=False, stall_threshold_seconds=stall)
    if data:
        for turn in data.get('turns', []):
            turn.pop('brief', None)
            turn.pop('reply', None)
        data.pop('timeline', None)
    return data


def run_signature(folder):
    entries = list(os.scandir(folder))
    summary = next((e for e in entries if e.name == 'summary.json'), None)
    if summary:
        run_json = next((e for e in entries if e.name == 'run.json'), None)
        entries = [summary] + ([run_json] if run_json else [])
    else:
        for entry in list(entries):
            if entry.name == 'turns' and entry.is_dir():
                for turn in os.scandir(entry.path):
                    if turn.is_dir(): entries.extend(os.scandir(turn.path))
    result = []
    for entry in entries:
        if entry.is_file():
            st = entry.stat()
            result.append((entry.path, st.st_size, st.st_mtime_ns))
    return sorted(result)
