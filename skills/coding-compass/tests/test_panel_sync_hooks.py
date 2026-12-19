"""Ticket creation and successful merge trigger one best-effort cache refresh."""
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'scripts'))
from agy_task.ticket_rule import create_new_ticket_if_requested
from agy_task.ship import ship_commit
from run_history.ticket_sync import read_sync_status
from test_ship import write_review_lineup, write_review_pass


try:
    from .helpers import slow
except ImportError:
    from helpers import slow


class TestPanelSyncHooks(unittest.TestCase):
    @slow
    def test_new_ticket_and_ship_sync_once_even_when_github_sync_fails(self):
        head_sha = 'a' * 40
        for action in ('spawn', 'ship'):
            for fail in (False, True):
                with self.subTest(action=action, fail=fail), tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    fake = root / 'gh.py'
                    fake.write_text('''import json, sys
from pathlib import Path
p=Path(__file__).with_name('calls')
with p.open('a') as f: f.write(json.dumps(sys.argv[1:])+'\\n')
a=sys.argv[1:]
if a[:2]==['issue','create']: print('https://github.com/owner/repo/issues/94')
elif a[:2]==['pr','view']: print(json.dumps({'number':95, 'url':'https://github.com/owner/repo/pull/95'}))
elif a[:2] in (['pr','edit'], ['pr','merge']): pass
elif a[:2]==['api','graphql']:
 if Path(__file__).with_name('fail').exists(): print('offline', file=sys.stderr); sys.exit(1)
 print(json.dumps({'data':{'repository':{'issues':{'nodes':[], 'pageInfo':{}}}}}))
''', encoding='utf-8')
                    if fail:
                        (root / 'fail').touch()
                    original = subprocess.run
                    def run(cmd, **kwargs):
                        if cmd[0] == 'git':
                            if '--git-common-dir' in cmd:
                                return subprocess.CompletedProcess(cmd, 0, '.git\n', '')
                            if 'rev-parse' in cmd:
                                return subprocess.CompletedProcess(cmd, 0, f'{head_sha}\n', '')
                            if 'ls-remote' in cmd:
                                return subprocess.CompletedProcess(
                                    cmd, 0, f'{head_sha}\trefs/heads/main\n', '')
                            if 'get-url' in cmd:
                                return subprocess.CompletedProcess(cmd, 0, 'https://github.com/owner/repo.git\n', '')
                            if 'diff' in cmd:
                                return subprocess.CompletedProcess(cmd, 0, '1\t0\tfile.py\n', '')
                            if 'show' in cmd:
                                return subprocess.CompletedProcess(cmd, 1, '', '')
                            return subprocess.CompletedProcess(cmd, 0, 'title\n', '')
                        return original(cmd, **kwargs)
                    record = root / '.git/compass/full-suite' / f'{head_sha}.json'
                    record.parent.mkdir(parents=True)
                    record.write_text(json.dumps({'commit':head_sha, 'ran':1, 'failures':0, 'errors':0, 'skipped':0, 'allowed_skips':[], 'ok':True, 'finished_at':'2026-10-19', 'duration_s':1}))
                    stderr = io.StringIO()
                    with patch.dict(os.environ, {'AGY_TASK_GH':str(fake), 'RUN_HISTORY_GH':str(fake), 'AGY_TASK_GH_BIN':str(fake)}), patch('subprocess.run', run), contextlib.redirect_stderr(stderr):
                        if action == 'spawn':
                            brief = root / 'brief.md'
                            brief.write_text('## Goal\n刷新工单缓存\n## Why\n面板需要最新工单\n## Completion criteria\n- 创建后刷新一次\n', encoding='utf-8')
                            ticket = root / 'ticket.md'
                            ticket.write_text('## 大白话\n创建后刷新工单缓存。\n', encoding='utf-8')
                            args = SimpleNamespace(new_ticket='Ticket', ticket_body=str(ticket), runs_dir=str(root), brief=str(brief))
                            links = create_new_ticket_if_requested(args, {'repo':'owner/repo', 'number':88, 'title':'Spec'}, [])
                            self.assertEqual(links, [{'repo':'owner/repo', 'number':94}])
                        else:
                            write_review_pass(root, head_sha, ticket=("owner/repo", 94))
                            reviews = write_review_lineup(root, head_sha, ticket=("owner/repo", 94))
                            body = '## Plain Language\nExplain\n## Summary\nChange\n## Evidence\nBefore and after\n## Merge Danger\nDoor: two-way\nBlast Radius: local\nCloses #88\nCloses #94\n'
                            rc, msg = ship_commit(root, body, spec='88', tickets=['94'], title='Ship', head_branch='task/test', runs_dir=root, reviews=reviews, merge=True)
                            self.assertEqual(rc, 0, msg)
                    calls = [json.loads(line) for line in (root / 'calls').read_text().splitlines()]
                    self.assertEqual(sum(c[:2] == ['pr','merge'] for c in calls), int(action == 'ship'))
                    self.assertEqual(sum(c[:2] == ['api','graphql'] for c in calls), 1)
                    status = read_sync_status(root)
                    self.assertEqual(bool(status['last_error']), fail)
                    if fail:
                        self.assertIn('Warning:', stderr.getvalue())


if __name__ == '__main__':
    unittest.main()
