"""Third review regressions at the compass execution boundary."""
import json
import os
import sys
import contextlib
import io
import itertools
import subprocess
from pathlib import Path
from unittest import mock
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_codex_failover_review2 as fixture
from test_codex_failover import codex_failover

runner = fixture.fixture.runner

class Review3Test(unittest.TestCase):
    setUp = fixture.AdapterRegressionTest.setUp
    tearDown = fixture.AdapterRegressionTest.tearDown
    _accounts = fixture.AdapterRegressionTest._accounts
    _env = fixture.AdapterRegressionTest._env
    _execute = fixture.AdapterRegressionTest._execute
    _running = fixture.AdapterRegressionTest._running

    def test_launch_errors_keep_codes_without_claiming_child_exit(self) -> None:
        self._accounts([('a@example.com', 'ws', 10, None)])
        windows_error = OSError('secret@example.com token-secret')
        windows_error.winerror = 206
        errors = (FileNotFoundError(2, 'token-secret'), PermissionError(13, 'token-secret'), windows_error)
        actual_popen = subprocess.Popen
        for error, active, cid in itertools.product(errors, ('0', '1'), (None, 'thread-b5')):
            with self.subTest(error=type(error).__name__, failover=active, cid=cid):
                backend = runner.get_backend('codex')
                inputs = []
                def launch(command, *args, error=error, inputs=inputs, **kwargs):
                    if command[-1] == '-':
                        self.assertTrue(kwargs['stdin'].readable())
                        inputs.append(kwargs['stdin'])
                        raise error
                    return actual_popen(command, *args, **kwargs)
                with mock.patch.dict(os.environ, self._env(CODEX_FAILOVER=active)), mock.patch(
                    'agy_task.runner.get_backend', return_value=backend
                ), mock.patch(
                    'agy_task.runner.get_git_info', return_value=('', '', '')
                ), mock.patch('subprocess.Popen', side_effect=launch), mock.patch.object(
                    backend, 'post_turn'
                ), contextlib.redirect_stderr(io.StringIO()) as stderr:
                    code = runner.run_headless_agy(
                        'launch-error', 'task', self.workspace, agent='codex',
                        runs_dir=self.runs, no_account_check=True, resume_cid=cid,
                        model='gpt-6.1-sol')
                self.assertEqual(code, 1)
                self.assertEqual(len(inputs), 1)
                self.assertTrue(inputs[0].closed)
                latest = json.loads((self.runs / 'launch-error/result.json').read_text(encoding='utf-8'))
                archived = json.loads((self.runs / 'launch-error/turns/001/result.json').read_text(encoding='utf-8'))
                self.assertEqual(latest, archived)
                self.assertEqual(latest['status'], 'ERROR')
                self.assertIsNone(latest['exit_code'])
                details = latest['error_details']
                self.assertEqual(details['stage'], 'launch')
                self.assertEqual(details['exception_type'], type(error).__name__)
                for key in ('errno', 'winerror'):
                    self.assertEqual(details.get(key), getattr(error, key, None))
                    if getattr(error, key, None) is None:
                        self.assertNotIn(key, details)
                self.assertNotIn('token-secret', json.dumps(latest) + stderr.getvalue())
                self.assertTrue(details.get('message'))
                child_stderr = (self.runs / 'launch-error/turns/001/stderr.txt').read_text(encoding='utf-8')
                self.assertNotIn('token-secret', child_stderr)
                self.assertNotIn('secret@example.com', child_stderr)

    def test_child_exit_and_post_start_stream_error_have_distinct_stages(self) -> None:
        for failure in ('127', '2', 'stream'):
            with self.subTest(failure=failure):
                self.fake_codex.write_text(
                    'import sys; sys.stdin.buffer.read(); '
                    + ('print("{}", flush=True)' if failure == 'stream' else
                       f'sys.stderr.write("child failure"); sys.exit({failure})'), encoding='utf-8')
                backend = runner.get_backend('codex')
                with mock.patch.dict(os.environ, self._env(CODEX_FAILOVER='0')), mock.patch.object(
                    backend, 'feed_stream_line', side_effect=PermissionError(13, 'token-secret')
                ), mock.patch('agy_task.runner.get_backend', return_value=backend), contextlib.redirect_stderr(io.StringIO()) as stderr:
                    code = runner.run_headless_agy(
                        f'child-{failure}', 'task', self.workspace, agent='codex',
                        runs_dir=self.runs, no_account_check=True, model='gpt-6.1-sol')
                self.assertEqual(code, 1)
                result = json.loads((self.runs / f'child-{failure}/result.json').read_text(encoding='utf-8'))
                self.assertEqual(result['status'], 'ERROR')
                self.assertEqual(result['error_details']['stage'], 'runtime' if failure == 'stream' else 'child_exit')
                if failure == 'stream':
                    self.assertEqual(result['error_details']['exception_type'], 'PermissionError')
                    self.assertEqual(result['error_details']['errno'], 13)
                    self.assertNotIn('token-secret', json.dumps(result) + stderr.getvalue())
                else:
                    self.assertEqual(result['exit_code'], int(failure))
                    self.assertEqual((self.runs / f'child-{failure}/turns/001/stderr.txt').read_text(), 'child failure')

    def test_service_recovery_preserves_original_launch_exception(self) -> None:
        self._accounts([('a@example.com', 'ws', 10, None)])
        actual_popen = subprocess.Popen
        for error_type, later_failure in itertools.product((ValueError, RuntimeError), (False, True)):
            with self.subTest(error_type=error_type.__name__, later_failure=later_failure):
                backend = runner.get_backend('codex')
                inputs = []

                def launch(command, *args, **kwargs):
                    if command[-1] == '-':
                        inputs.append(kwargs['stdin'])
                        if len(inputs) == 1:
                            raise error_type('secret@example.com token-secret')
                        if later_failure:
                            raise PermissionError(13, 'secret@example.com token-secret')
                    return actual_popen(command, *args, **kwargs)

                with mock.patch.dict(os.environ, self._env()), mock.patch(
                    'subprocess.Popen', side_effect=launch
                ), mock.patch('agy_task.runner.get_backend', return_value=backend), mock.patch.object(
                    backend, 'post_turn'
                ), contextlib.redirect_stderr(io.StringIO()) as stderr:
                    code = runner.run_headless_agy(
                        'recovered-launch', 'task', self.workspace, agent='codex',
                        runs_dir=self.runs, no_account_check=True, model='gpt-6.1-sol')
                self.assertEqual(code, 1 if later_failure else 0)
                self.assertEqual(len(inputs), 2)
                self.assertTrue(all(source.closed for source in inputs))
                latest = json.loads((self.runs / 'recovered-launch/result.json').read_text(encoding='utf-8'))
                archived = json.loads((self.runs / 'recovered-launch/turns/001/result.json').read_text(encoding='utf-8'))
                self.assertEqual(latest, archived)
                self.assertEqual(len(latest['recovered_errors']), 1)
                self.assertEqual(latest['recovered_errors'][0]['stage'], 'launch')
                self.assertEqual(latest['recovered_errors'][0]['exception_type'], error_type.__name__)
                self.assertTrue(latest['recovered_errors'][0].get('message'))
                self.assertEqual(latest['status'], 'ERROR' if later_failure else 'SUCCESS')
                if later_failure:
                    self.assertIsNone(latest['exit_code'])
                    self.assertEqual(latest['error_details']['stage'], 'launch')
                    self.assertEqual(latest['error_details']['exception_type'], 'PermissionError')
                    self.assertEqual(latest['error_details']['errno'], 13)
                    self.assertTrue(latest['error_details'].get('message'))
                else:
                    self.assertEqual(latest['exit_code'], 0)
                    self.assertNotIn('error_details', latest)
                self.assertNotIn('token-secret', json.dumps(latest) + stderr.getvalue())

    def test_later_launch_failure_overrides_earlier_partial_receipt(self) -> None:
        self._accounts([('a@example.com', 'ws-a', 10, None), ('b@example.com', 'ws-b', 20, None)])
        actual_popen = subprocess.Popen
        for conclusion in ('partial', 'blocked'):
            with self.subTest(conclusion=conclusion):
                receipt = f'## Receipt\nConclusion: {conclusion}\n'
                self.fake_codex.write_text(
                    'import json, sys\nfrom pathlib import Path\n'
                    'sys.stdin.buffer.read()\n'
                    'print(json.dumps({"type": "thread.started", "thread_id": "thread-prior"}))\n'
                    f'text = {receipt!r}\n'
                    'print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": text}}), flush=True)\n'
                    'Path(sys.argv[sys.argv.index("--output-last-message") + 1]).write_text(text, encoding="utf-8")\n'
                    'sys.stderr.write("usage_limit_reached")\nsys.exit(1)\n', encoding='utf-8')
                inputs = []
                error = OSError('secret@example.com token-secret')
                error.winerror = 206

                def launch(command, *args, **kwargs):
                    if command[-1] == '-':
                        inputs.append(kwargs['stdin'])
                        if len(inputs) == 2:
                            raise error
                    return actual_popen(command, *args, **kwargs)

                backend = runner.get_backend('codex')
                with mock.patch.dict(os.environ, self._env()), mock.patch(
                    'subprocess.Popen', side_effect=launch
                ), mock.patch('agy_task.runner.get_backend', return_value=backend), mock.patch.object(
                    backend, 'post_turn'
                ), contextlib.redirect_stderr(io.StringIO()) as stderr:
                    code = runner.run_headless_agy(
                        'later-launch', 'task', self.workspace, agent='codex',
                        runs_dir=self.runs, no_account_check=True, model='gpt-6.1-sol')
                self.assertEqual(code, 1)
                self.assertEqual(len(inputs), 2)
                self.assertTrue(all(source.closed for source in inputs))
                latest = json.loads((self.runs / 'later-launch/result.json').read_text(encoding='utf-8'))
                archived = json.loads((self.runs / 'later-launch/turns/001/result.json').read_text(encoding='utf-8'))
                self.assertEqual(latest, archived)
                self.assertEqual(latest['status'], 'ERROR')
                self.assertIsNone(latest['exit_code'])
                self.assertEqual(latest['error_details']['stage'], 'launch')
                self.assertEqual(latest['error_details']['exception_type'], 'OSError')
                self.assertEqual(latest['error_details']['winerror'], 206)
                self.assertTrue(latest['error_details'].get('message'))
                self.assertEqual(latest['receipt']['conclusion'], conclusion)
                self.assertEqual(latest['error'], 'stdin_transport_failed')
                self.assertNotIn('token-secret', json.dumps(latest) + stderr.getvalue())

    def test_b12_new_service_each_turn_prefers_last_selected_login(self):
        state = self.tmp / 'run.json'
        state.write_text('{}', encoding='utf-8')
        env = self._env(CODEX_FAILOVER_CACHE_SECONDS='0')
        self._accounts([('a@example.com', 'ws-a', 50, None), ('b@example.com', 'ws-b', 10, None)])
        from codex_pick import events
        salt = events.load_or_create_salt(self.home / 'failover')
        identities = sorted([('a@example.com', 'ws-a'), ('b@example.com', 'ws-b')],
                            key=lambda item: events.redact_account(*item, salt))
        self._accounts([(*identities[0], 50, None), (*identities[1], 10, None)])
        first, _ = self._execute(env, run_json=state)
        self.assertEqual(first.exit_code, 0)
        self._accounts([('a@example.com', 'ws-a', 10, None), ('b@example.com', 'ws-b', 10, None)])
        second, _ = self._execute(env, resume_cid='thread-t5', run_json=state)
        self.assertEqual(second.exit_code, 0)
        self.assertEqual(second.account, first.account)
        self.assertTrue(json.loads(state.read_text(encoding='utf-8'))['selected_login'].startswith('acct_'))

    def test_spec3_setup_failure_runs_full_relay_command(self):
        self._accounts([('a@example.com', 'ws', 10, None)])
        env = self._env()
        calls = []
        cmd = [sys.executable, str(self.fake_codex), 'exec', '--json', 'original task']
        api = codex_failover._api()
        with mock.patch.dict(os.environ, env), mock.patch.object(
                api, 'create_service', side_effect=OSError('secret@example.com token-secret')):
            outcome = codex_failover.execute_turn(
                active=True, agent='codex', cmd=cmd, cwd=self.workspace, env=env,
                processor=codex_failover._NullProcessor(), stderr_file=self.turn / 'stderr',
                timeout_sec=5, on_started=None, pid_file=None, resume_cid=None,
                runs_dir=self.runs, task_id='t5',
                legacy=lambda **kwargs: calls.append(kwargs) or (0, False, None, ''))
        self.assertEqual(outcome.exit_code, 0)
        self.assertEqual(calls[0]['cmd'], cmd[:2] + ['-p', 'p-test'] + cmd[2:])
        self.assertNotIn('token-secret', repr(outcome))
        self.assertEqual(len(outcome.recovered_errors), 1)
        self.assertEqual(outcome.recovered_errors[0]['stage'], 'launch')
        self.assertEqual(outcome.recovered_errors[0]['exception_type'], 'OSError')
        self.assertIn('[REDACTED]', outcome.recovered_errors[0].get('message', ''))
        processor = runner.StreamProcessor(task_id='recovered', run_dir=self.tmp,
            output_dir=self.turn, cwd=self.workspace)
        result = processor.finalize(outcome.exit_code, error=outcome.error,
            error_details=outcome.error_details, recovered_errors=outcome.recovered_errors)
        self.assertEqual(result['status'], 'SUCCESS')
        self.assertEqual(result['exit_code'], 0)
        self.assertEqual(result['recovered_errors'][0]['exception_type'], 'OSError')
        self.assertNotIn('token-secret', json.dumps(result))

    def test_spec1_pending_profile_reservation_counts_running_task(self):
        from agy_task.concurrency import RelayReservation
        first = RelayReservation(self.runs, 'first')
        second = RelayReservation(self.runs, 'second')
        self.addCleanup(first.release)
        self.addCleanup(second.release)
        self._running('first', None)
        with mock.patch('agy_task.agent_config.get_agent_limits',
                        return_value={'profiles': ['p1'], 'max_per_profile': 1}):
            self.assertEqual(first.pick(), 'p1')
            self.assertIsNone(second.pick())
            data_path = self.runs / 'first' / 'run.json'
            data = json.loads(data_path.read_text(encoding='utf-8'))
            data['profile'] = 'p1'
            data_path.write_text(json.dumps(data), encoding='utf-8')
            self.assertIsNone(second.pick())
            with mock.patch('agy_task.agent_config.get_agent_limits',
                            return_value={'profiles': ['p1'], 'max_per_profile': 2}):
                self.assertEqual(second.pick(), 'p1')
