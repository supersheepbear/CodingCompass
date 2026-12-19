"""Command Code backend contract tests; all mutable state lives in TEMP."""
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from agy_task.backends import get_backend
from agy_task.stream import StreamProcessor

try:
    from .helpers import slow
except ImportError:
    from helpers import slow

class CommandCodeBackendTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve() / 'workspace'
        self.root.mkdir()
        self.runs = self.root.parent / 'runs'
        self.runs.mkdir()
        env = mock.patch.dict(os.environ, COMMANDCODE_BIN='command-code')
        env.start()
        self.addCleanup(env.stop)
        transcript = mock.patch('agy_task.stream.read_last_assistant_message', return_value=None)
        transcript.start()
        self.addCleanup(transcript.stop)

    @slow
    def test_non_quota_startup_failure_calls_command_code_once(self):
        from agy_task.runner import run_headless_agy
        for failure in ('exit', 'exception', 'error-result'):
            with self.subTest(failure=failure):
                run_id = 'startup-' + failure

                def failed_execute(**kwargs):
                    if failure == 'exception':
                        raise OSError('[WinError 193] invalid application')
                    if failure == 'error-result':
                        kwargs['processor'].feed_line(json.dumps({
                            'type': 'result', 'subtype': 'error', 'error': 'Unknown effort'}))
                    return 1, False, None, 'Unknown effort'

                with mock.patch('agy_task.runner._execute_turn_proc', side_effect=failed_execute) as execute, \
                     mock.patch('agy_task.runner.get_git_info', return_value=(None, None, None)), \
                     mock.patch('agy_task.runner.handle_quota_exhaustion') as fallback, \
                     mock.patch('agy_task.backends.commandcode.auto_commit'):
                    rc = run_headless_agy(run_id, 'prompt', self.root, runs_dir=self.runs,
                                          agent='commandcode', model='deepseek/deepseek-v4.1-flash',
                                          tier='轻', effort='high', guard=False, no_account_check=True)
                self.assertEqual(rc, 1)
                self.assertEqual(execute.call_count, 1)
                fallback.assert_not_called()
                data = json.loads((self.runs / run_id / 'run.json').read_text(encoding='utf-8'))
                self.assertEqual(data['latest_status'], 'ERROR')
                self.assertEqual(data['turn_count'], 1)
                self.assertFalse(data.get('tier_retried'))

    @slow
    def test_runner_preserves_timeout_and_approval_status(self):
        from agy_task.runner import run_headless_agy
        for status in ('TIMEOUT', 'NEEDS_APPROVAL'):
            run_id = status.lower()

            def execute(**kwargs):
                kwargs['on_started']()
                processor = kwargs['processor']
                processor.last_response_text = '## Receipt\nConclusion: completed\n'
                processor.result_data = {'status': 'SUCCESS' if status == 'TIMEOUT' else status}
                return 1, status == 'TIMEOUT', 'execution stopped', ''

            with self.subTest(status=status), \
                 mock.patch('agy_task.runner._execute_turn_proc', side_effect=execute) as proc, \
                 mock.patch('agy_task.runner.get_git_info', return_value=(None, None, None)), \
                 mock.patch('agy_task.backends.commandcode.auto_commit'):
                self.assertEqual(run_headless_agy(run_id, 'prompt', self.root, runs_dir=self.runs,
                                                 agent='commandcode', model='deepseek/deepseek-v4.1-flash',
                                                 tier='轻', effort='high', guard=False, no_account_check=True), 1)
            self.assertEqual(proc.call_count, 1)
            data = json.loads((self.runs / run_id / 'run.json').read_text(encoding='utf-8'))
            self.assertEqual(data['latest_status'], status)
    def test_fresh_and_resume_command(self):
        backend = get_backend('commandcode')
        prompt = 'one argument\nwith "quotes" and $variables'
        for cid in (None, 'session-123'):
            cmd = backend.build_cmd(prompt, cid, None, None, 'deepseek/deepseek-v4.1-flash', None,
                                    self.root, self.root, self.root)
            self.assertEqual(Path(cmd[0]).name, 'command-code')
            prefix = ['-p'] + (['--resume', cid] if cid else [])
            self.assertEqual(cmd[1:1 + len(prefix)], prefix)
            self.assertIn(prompt, cmd[-1])
            self.assertIn('do not run git commit', cmd[-1])
            self.assertEqual(cmd[1 + len(prefix):-1], [
                '-m', 'deepseek/deepseek-v4.1-flash', '--effort', 'high',
                '--yolo', '--trust', '--skip-onboarding',
                '--no-auto-update', '--max-turns', '300', '--output-format', 'json', '--add-dir',
                str(Path(os.environ.get('TEMP', tempfile.gettempdir())).resolve()),
                '--add-dir', str(self.root / 'receipts')])
    def test_shared_efforts_translate_to_cli_supported_values(self):
        backend = get_backend('commandcode')
        for effort, expected in ((None, 'high'), ('', 'high'), ('medium', 'high'),
                                 ('xhigh', 'max'), ('off', 'off'), ('low', 'low'),
                                 ('high', 'high'), ('max', 'max')):
            with self.subTest(effort=effort):
                cmd = backend.build_cmd('prompt', None, None, None, 'm', effort,
                                        self.root, self.runs, self.runs)
                self.assertEqual(cmd[cmd.index('--effort') + 1], expected)
    def test_cli_stderr_survives_general_error(self):
        backend = get_backend('commandcode')
        stderr = 'Unknown effort "medium". Supported: off, low, high, max.'
        (self.runs / 'stderr.txt').write_text('\n' + stderr + '\nmore details\n', encoding='utf-8')
        for error in (None, 'error', 'API request failed'):
            with self.subTest(error=error):
                payload = {'exit_code': 1, 'status': 'ERROR', 'error': error}
                backend.post_turn(self.root, self.runs, self.runs, payload, 'test', None)
                self.assertEqual(payload['status'], 'ERROR')
                self.assertIn(stderr, payload['error'])
                if error:
                    self.assertIn(error, payload['error'])
    def test_max_turns_error_quotes_the_reason_not_the_banner(self):
        reason = 'Warning: Reached maximum conversation turns (100).'
        (self.runs / 'stderr.txt').write_text('Reasoning effort set to high.' + chr(10) + reason, encoding='utf-8')
        get_backend('commandcode').post_turn(self.root, self.runs, self.runs, payload := {'exit_code': 8}, 'test', None)
        self.assertEqual(payload['error'], 'Command Code: max turns: ' + reason)
    def test_unreadable_stderr_keeps_exit_meaning(self):
        backend = get_backend('commandcode')
        with mock.patch.object(Path, 'read_text', side_effect=OSError('unavailable')):
            payload = {'exit_code': 1, 'status': 'ERROR'}
            backend.post_turn(self.root, self.runs, self.runs, payload, 'test', None)
        self.assertEqual(payload['error'], 'Command Code: general error')
    def test_launch_failure_is_not_quota(self):
        error = '[WinError 193] %1 is not a valid Win32 application'
        backend = get_backend('commandcode')
        payload = {'exit_code': 1, 'status': 'ERROR', 'error': error}
        backend.post_turn(self.root, self.runs, self.runs, payload, 'test', None)
        self.assertEqual(payload['status'], 'ERROR')
        self.assertIn(error, payload['error'])
        self.assertFalse(backend.is_quota_exhausted('ERROR', 1, error, '', payload))
    def test_blocked_receipt_survives_post_turn(self):
        backend = get_backend('commandcode')
        processor = StreamProcessor('blocked', self.runs, cwd=self.root, backend=backend)
        processor.feed_line(json.dumps({'type': 'result', 'subtype': 'success',
                            'finalText': '## Receipt\nConclusion: blocked\n'}))
        payload = processor.finalize(exit_code=0)
        self.assertEqual(payload['status'], 'BLOCKED')
        self.assertEqual(payload['exit_code'], 6)
        backend.post_turn(self.root, self.runs, self.runs, payload, 'blocked', None)
        self.assertEqual(payload['status'], 'BLOCKED')
        self.assertIsNone(payload['error'])
    def test_real_stream_and_interrupted_session(self):
        backend = get_backend('commandcode')
        processor = StreamProcessor('sample', self.root, cwd=self.root, backend=backend)
        fixture = Path(__file__).parent / 'fixtures/commandcode/book-store.ndjson'
        lines = fixture.read_text(encoding='utf-8').splitlines()
        processor.feed_line(lines[0])
        self.assertEqual(processor.conversation_id, '4cb306d1-cd73-40cc-9ce3-d00a937d3514')
        for line in lines[1:]:
            processor.feed_line(line)
        result = processor.finalize(0)
        self.assertEqual(result['status'], 'SUCCESS')
        self.assertEqual(result['usage'], {'input_tokens': 201675,
                         'output_tokens': 2542, 'cached_input_tokens': 183040})
        self.assertEqual(result['response'], json.loads(lines[-1])['finalText'])
        self.assertEqual(processor.step_count, 1)
        self.assertEqual(processor.tool_names, ['read_file'])
        self.assertEqual(result['duration'], 40.814)
        for line in ('not json', '[]', '{"type":"future_event"}'):
            processor.feed_line(line)
    def test_exit_meanings_and_quota(self):
        backend = get_backend('commandcode')
        meanings = {1: 'general error', 3: 'not logged in', 4: 'permission denied',
                    5: 'rate limit', 6: 'network', 7: 'server', 8: 'max turns',
                    9: 'no answer', 10: 'quota', 130: 'interrupted'}
        for code, meaning in meanings.items():
            payload = {'exit_code': code, 'status': 'SUCCESS'}
            backend.post_turn(self.root, self.root, self.root, payload, 'test', None)
            self.assertEqual(payload['status'], 'ERROR')
            self.assertIn(meaning, payload['error'])
            self.assertEqual(backend.is_quota_exhausted('ERROR', code), code in (5, 10))
        self.assertFalse(backend.is_quota_exhausted('SUCCESS', 0))
    def git(self, *args):
        return subprocess.run(['git', *args], cwd=self.root, check=True,
                              capture_output=True, text=True).stdout.strip()

    @slow
    def test_guard_restores_existing_and_absent_files(self):
        self.git('init')
        settings = self.root / '.commandcode/settings.local.json'
        exclude = self.root / self.git('rev-parse', '--git-path', 'info/exclude')
        for existing in (False, True):
            with self.subTest(existing=existing):
                if existing:
                    settings.parent.mkdir(exist_ok=True)
                    settings.write_bytes(b'{"original":true}\r\n')
                    exclude.write_bytes(b'# existing\r\n')
                else:
                    settings.unlink(missing_ok=True)
                    exclude.unlink(missing_ok=True)
                backend = get_backend('commandcode')
                guard = backend.setup_guard(self.root, self.runs, True)
                self.addCleanup(guard.cleanup)
                rules = json.loads(settings.read_text())['permissions']
                self.assertNotIn('disableBypass', rules)
                self.assertEqual(rules['defaultMode'], 'dont-ask')
                for command in ('git push*', 'git reset --hard*', 'git clean*',
                                'git branch -D*', 'git commit*', 'git add*', 'rm -rf*',
                                'rm *', 'del *', 'Remove-Item*', 'rmdir*', 'curl*', 'wget*',
                                'Invoke-WebRequest*', 'iwr*', 'git checkout -- *', 'gh pr merge*'):
                    self.assertIn(f'Shell({command})', rules['deny'])
                for tool in ('Edit', 'Write'):
                    self.assertIn(f'{tool}(../**)', rules['deny'])
                for tool in ('Read', 'Edit', 'Write'):
                    self.assertIn(f'{tool}(/**)', rules['allow'])
                for command in ('python *', 'py *', 'git status*', 'git diff*',
                                'git log*', 'git show*', 'gh issue view*', 'rg *', 'ls *', 'cat *'):
                    self.assertIn(f'Shell({command})', rules['allow'])
                self.assertIn('.commandcode/', exclude.read_text())
                self.assertFalse(self.git('status', '--porcelain'))
                guard.cleanup()
                if existing:
                    self.assertEqual(settings.read_bytes(), b'{"original":true}\r\n')
                    self.assertEqual(exclude.read_bytes(), b'# existing\r\n.commandcode/\n')
                else:
                    self.assertFalse(settings.exists())
                    self.assertFalse(settings.parent.exists())
                    self.assertEqual(exclude.read_bytes(), b'.commandcode/\n')
                self.assertIsNone(backend.setup_guard(self.root, self.root, False))

    @slow
    def test_auto_commit_and_line_limit(self):
        self.git('init')
        self.git('config', 'user.name', 'Backend Test')
        self.git('config', 'user.email', 'test@example.invalid')
        (self.runs / 'run.json').write_text('{"group":"implementation"}')
        backend = get_backend('commandcode')
        guard = backend.setup_guard(self.root, self.runs, True)
        self.addCleanup(guard.cleanup)
        temporary = guard.settings.read_bytes()
        (self.root / 'small.py').write_text('pass\n')
        payload = {'exit_code': 0, 'status': 'SUCCESS',
                   'response': '## Receipt\nCommit: feat: add small file'}
        backend.post_turn(self.root, self.runs, self.runs, payload, 'task', None)
        self.assertEqual(payload.get('auto_commit'), self.git('rev-parse', 'HEAD'))
        self.assertEqual(self.git('log', '-1', '--format=%s'), 'feat: add small file')
        self.assertFalse(self.git('status', '--porcelain'))
        before = self.git('rev-parse', 'HEAD')
        __import__('line_limit').install_hook(self.root)
        (self.root / 'big.py').write_text('pass\n' * 601)
        payload = {'exit_code': 0, 'status': 'SUCCESS'}
        with mock.patch('sys.stdout', new_callable=io.StringIO) as output:
            backend.post_turn(self.root, self.runs, self.runs, payload, 'task', None)
        self.assertEqual(payload['status'], 'SUCCESS')
        self.assertNotIn('error', payload)
        self.assertEqual(len(output.getvalue().splitlines()), 1)
        self.assertIn('Warning: line-limit', output.getvalue())
        self.assertNotEqual(self.git('rev-parse', 'HEAD'), before)
        self.assertEqual(self.git('show', 'HEAD:big.py').splitlines(), ['pass'] * 601)
        self.assertFalse(self.git('diff', '--cached', '--name-only'))
        self.assertEqual(guard.settings.read_bytes(), temporary)

    @slow
    def test_tracked_guard_settings_stay_out_of_auto_commit(self):
        self.git('init')
        self.git('config', 'user.name', 'Backend Test')
        self.git('config', 'user.email', 'test@example.invalid')
        (self.runs / 'run.json').write_text('{"group":"implementation"}')
        settings = self.root / '.commandcode/settings.local.json'
        settings.parent.mkdir()
        original = '{"original":true}\n'
        settings.write_text(original)
        backend = get_backend('commandcode')
        backend.post_turn(self.root, self.runs, self.runs,
                          {'exit_code': 0, 'status': 'SUCCESS'}, 'setup', None)
        for change in (True, False):
            with self.subTest(change=change):
                before = self.git('rev-parse', 'HEAD')
                guard = backend.setup_guard(self.root, self.runs, True)
                self.addCleanup(guard.cleanup)
                temporary = settings.read_bytes()
                if change:
                    (self.root / 'change.py').write_text('pass\n')
                payload = {'exit_code': 0, 'status': 'SUCCESS'}
                try:
                    backend.post_turn(self.root, self.runs, self.runs, payload, 'test', None)
                    self.assertEqual(payload['status'], 'SUCCESS', payload)
                    self.assertEqual(self.git('show', 'HEAD:.commandcode/settings.local.json'), original.strip())
                    self.assertEqual('auto_commit' in payload, change)
                    self.assertEqual(self.git('rev-parse', 'HEAD') != before, change)
                    if change:
                        self.assertEqual(self.git('show', 'HEAD:change.py'), 'pass')
                    self.assertEqual(settings.read_bytes(), temporary)
                finally:
                    guard.cleanup()
                self.assertEqual(settings.read_text(), original)
                self.assertFalse(self.git('status', '--porcelain'))
    def test_auto_commit_skips_review(self):
        for backend in ('codex', 'commandcode', 'agy'):
            for group in ('review', 'roundtable', 'investigation'):
                (self.runs / 'run.json').write_text(json.dumps({'group': group}))
                payload = {'exit_code': 0, 'status': 'SUCCESS'}
                with mock.patch('agy_task.backends.codex.subprocess.run') as git:
                    get_backend(backend).post_turn(self.root, self.runs, self.runs, payload, 'task', None)
                    git.assert_not_called()
                self.assertNotIn('auto_commit', payload)
if __name__ == '__main__':
    unittest.main()


class ExplicitModelGuardTest(unittest.TestCase):
    def test_backend_refuses_missing_model(self):
        from agy_task import runner
        backend = runner.get_backend("commandcode")
        with self.assertRaises(ValueError):
            backend.build_cmd("p", None, None, None, None, None, Path("."), Path("."), Path("."))
