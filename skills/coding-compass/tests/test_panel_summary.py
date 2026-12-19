import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'scripts'))
from agy_task.runner import run_headless_agy
from agy_task.stop import stop_worker


try:
    from .helpers import slow
except ImportError:
    from helpers import slow


class TestPanelSummary(unittest.TestCase):
    @slow
    def test_fake_run_publishes_live_and_final_atomic_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake = root / 'fake.py'
            fake.write_text('''import json, os, time
from pathlib import Path
p = Path(os.environ['AGY_TASK_RUNS_DIR']) / 'summary-run' / 'summary.json'
start = json.loads(p.read_text())
for i in range(2):
    time.sleep(.1)
    line = json.dumps({'event':'step_update', 'step_update':{'step_index':i, 'tool_name':'run_command', 'tool_info':{'parameters':{'command':'python check.py'}}}})
    print(line, flush=True)
    deadline = time.monotonic() + 10
    while True:
        live = json.loads(p.read_text())
        if i == 1:
            if live['status'] == 'RUNNING' and live['steps'] >= 2 and live['last_command'] == 'python check.py':
                break
        elif live['steps'] >= 1 and live['last_command'] == 'python check.py':
            break
        if time.monotonic() >= deadline:
            break
        print(line, flush=True)
        time.sleep(.02)
Path(os.environ['AGY_TASK_RUNS_DIR'], 'observed.json').write_text(json.dumps([start, live]))
print(json.dumps({'event':'result','result':{'status':'SUCCESS','usage':{'input_tokens':12,'output_tokens':3,'cached_input_tokens':4}}}), flush=True)
''', encoding='utf-8')
            run = root / 'summary-run'
            run.mkdir()
            (run / 'run.json').write_text(json.dumps({'group':'batch', 'spec':{'repo':'owner/repo','number':88}, 'profile':'saved'}))
            replacements = []
            original = os.replace
            def replace(src, dst):
                if Path(dst).name == 'summary.json':
                    replacements.append(json.loads(Path(src).read_text(encoding='utf-8')))
                return original(src, dst)
            with patch.dict(os.environ, {'AGY_BIN': str(fake), 'AGY_TASK_AUTO_COMMIT':'0'}), patch('agy_task.run_summary.UPDATE_INTERVAL', .05), patch('os.replace', replace):
                rc = run_headless_agy('summary-run', 'test', root, runs_dir=root, guard=False, no_account_check=True, model='gemini-4-hydrogen-high')
            self.assertEqual(rc, 0)
            start, live = json.loads((root / 'observed.json').read_text())
            self.assertEqual((start['status'], start['steps'], start['ended_at']), ('RUNNING', 0, None))
            self.assertEqual((live['status'], live['steps'], live['last_command']), ('RUNNING', 2, 'python check.py'))
            final = json.loads((root / 'summary-run' / 'summary.json').read_text())
            self.assertEqual(set(final), set('schema run_id title status agent model effort profile group tickets spec session parent started_at ended_at updated_at turns steps tokens last_command error'.split()))
            self.assertEqual(final['status'], 'SUCCESS')
            self.assertEqual(final['group'], 'batch')
            self.assertEqual(final['spec'], 'owner/repo#88')
            self.assertEqual(final['profile'], 'saved')
            self.assertTrue(final['ended_at'])
            self.assertEqual(final['tokens'], {'input':12, 'output':3, 'cache':4})
            self.assertGreaterEqual(len(replacements), 3)


    @slow
    def test_stop_wins_when_runner_already_passed_its_stop_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake = root / 'fake.py'
            fake.write_text("import json\nprint(json.dumps({'event':'result','result':{'status':'SUCCESS','usage':{'input_tokens':12}}}))\n")
            run = root / 'stopped-run'
            original = os.replace
            stopped = []
            def replace(src, dst):
                if Path(dst).name == 'summary.json':
                    pending = json.loads(Path(src).read_text(encoding='utf-8'))
                    if pending['status'] == 'SUCCESS' and not stopped:
                        stopped.append(True)
                        self.assertTrue(stop_worker('stopped-run', root, 'Cancelled by test'))
                        observed = json.loads((run / 'summary.json').read_text())
                        self.assertEqual(observed['status'], 'STOPPED')
                return original(src, dst)
            with patch.dict(os.environ, {'AGY_BIN':str(fake)}), patch('os.replace', replace):
                run_headless_agy('stopped-run', 'test', root, runs_dir=root, guard=False, no_account_check=True, model='gemini-4-hydrogen-high')
            summary = json.loads((run / 'summary.json').read_text())
            self.assertTrue(stopped)
            self.assertEqual(summary['status'], 'STOPPED')
            self.assertEqual(summary['error'], 'Cancelled by test')
            self.assertTrue(summary['ended_at'])
            self.assertEqual(summary['tokens']['input'], 12)
            with patch.dict(os.environ, {'AGY_BIN':str(fake)}):
                run_headless_agy('stopped-run', 'resume', root, runs_dir=root, turn_num=2, guard=False, no_account_check=True, model='gemini-4-hydrogen-high')
            self.assertEqual(json.loads((run / 'summary.json').read_text())['status'], 'SUCCESS')


if __name__ == '__main__':
    unittest.main()
