"""Second review regressions through compass execution."""
import contextlib
import io
import json
import os
from pathlib import Path
import sys
import time
import unittest
from unittest import mock
sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_codex_failover as fixture

codex_failover = fixture.codex_failover


class AdapterRegressionTest(unittest.TestCase):
    setUp = fixture.CodexFailoverTest.setUp
    tearDown = fixture.CodexFailoverTest.tearDown
    _accounts = fixture.CodexFailoverTest._accounts
    _env = fixture.CodexFailoverTest._env
    _execute = fixture.CodexFailoverTest._execute
    _records = fixture.CodexFailoverTest._records
    _running = fixture.CodexFailoverTest._running

    def test_preparation_error_survives_relay_through_public_runner(self):
        self._accounts([('a@example.com', 'ws', 10, None)])
        from codex_pick import homes
        self.fake_codex.write_text(fixture.FAKE_CODEX.replace(
            'sys.exit(0)', 'sys.exit(int(os.environ.get("FAKE_EXIT", "0")))'), encoding='utf-8')
        for child_code in (0, 7):
            with self.subTest(child_code=child_code):
                error = PermissionError(13, 'sensitive@example.com token-secret', '/private/path')
                error.winerror = 5
                task = f'prepare-{child_code}'
                before = len(self._records())
                with mock.patch.dict(os.environ, self._env(FAKE_EXIT=str(child_code))), mock.patch.object(
                        homes, 'prepare_home', side_effect=error) as prepare:
                    code = fixture.runner.run_headless_agy(
                        task, '中文任务', self.workspace, runs_dir=self.runs,
                        events_path=self.tmp / 'events.jsonl', guard=False,
                        no_account_check=True, agent='codex', model='gpt-6.1-sol')
                prepare.assert_called_once()
                self.assertEqual(code, 0 if child_code == 0 else 1)
                self.assertEqual(len(self._records()) - before, 1)
                root = self.runs / task
                result = json.loads((root / 'result.json').read_text(encoding='utf-8'))
                archived = json.loads((root / 'turns/001/result.json').read_text(encoding='utf-8'))
                self.assertEqual(result, archived)
                self.assertEqual(result['status'], 'SUCCESS' if child_code == 0 else 'ERROR')
                self.assertEqual(result['exit_code'], child_code)
                self.assertEqual(result.get('error_details'), None if child_code == 0 else {'stage': 'child_exit'})
                self.assertEqual(result['recovered_errors'], [
                    {'stage': 'launch', 'exception_type': 'PermissionError', 'errno': 13, 'winerror': 5}])
                for secret in ('sensitive@example.com', 'token-secret', '/private/path'):
                    self.assertNotIn(secret, json.dumps(result))

    def test_b11_stream_and_metadata_use_selected_account(self):
        self._accounts([('a@example.com', 'ws', 10, None)])
        outcome, processor = self._execute(self._env())
        self.assertEqual(processor.account, outcome.account)
        self.assertTrue(processor.account.startswith('acct_'))
    def test_b08_relay_reservation_prevents_parallel_overbooking(self):
        from agy_task.concurrency import RelayReservation
        first = RelayReservation(self.runs, 'first')
        second = RelayReservation(self.runs, 'second')
        self.addCleanup(first.release)
        self.addCleanup(second.release)
        with mock.patch('agy_task.agent_config.get_agent_limits',
                        return_value={'profiles': ['p1'], 'max_per_profile': 1}):
            self.assertEqual(first.pick(), 'p1')
            self.assertIsNone(second.pick())
            first.release()
            self.assertEqual(second.pick(), 'p1')

    def test_b08_full_relay_profiles_do_not_start_a_child(self):
        self._accounts([('a@example.com', 'ws', 100, None)])
        limits = {'profiles': ['only-existing'], 'max_per_profile': 1}
        self._running('other', 'only-existing')
        with mock.patch('agy_task.agent_config.get_agent_limits', return_value=limits):
            outcome, _ = self._execute(self._env())
        self.assertNotEqual(outcome.exit_code, 0)
        self.assertEqual(self._records(), [])

    def test_b08_relay_uses_compass_configured_profiles(self):
        self._accounts([('a@example.com', 'ws', 100, None)])
        limits = {'profiles': ['only-existing'], 'max_per_profile': 1}
        with mock.patch('agy_task.agent_config.get_agent_limits', return_value=limits):
            outcome, _ = self._execute(self._env())
        self.assertEqual(outcome.profile, 'only-existing')
        self.assertEqual(self._records()[0]['args'][:2], ['-p', 'only-existing'])

    def test_b10_forced_refresh_keeps_cache_interval(self):
        reset = (fixture.datetime.now(fixture.timezone.utc) + fixture.timedelta(seconds=10)).isoformat()
        self._accounts([('a@example.com', 'ws', 100, reset)])
        source = (fixture.FIXTURES_DIR / 'fake_codex_auth.py').read_text(encoding='utf-8')
        counter = self.tmp / 'queries.txt'
        probe = self.tmp / 'query_probe.py'
        probe.write_text('from pathlib import Path\n'
            + 'with Path(' + repr(str(counter)) + ').open("a") as f: f.write("query\\n")\n'
            + source, encoding='utf-8')
        launcher = fixture.write_launcher(self.tmp / 'probe', 'codex-auth', probe)
        with mock.patch.object(codex_failover, '_sleep', lambda seconds, cancel=None: True):
            outcome, _ = self._execute(self._env(CODEX_PICK_CODEX_AUTH=str(launcher)))
        self.assertEqual(outcome.exit_code, 0)
        self.assertEqual(counter.read_text().splitlines(), ['query'])

    def test_b09_consumed_quota_signal_does_not_trigger_legacy_retry(self):
        self._accounts([('a@example.com', 'ws1', 10, None), ('b@example.com', 'ws2', 20, None)])
        source = fixture.FAKE_CODEX.replace(
            'thread = "thread-t5"',
            '''if count == 0:
    print(json.dumps({"type": "item.completed", "item": {"type": "error", "message": "rate_limit"}}), flush=True)
elif count == 1:
    sys.stderr.write("network unavailable")
    sys.exit(2)
thread = "thread-t5"''')
        self.fake_codex.write_text(source, encoding='utf-8')
        outcome, processor = self._execute(self._env(FAKE_CODEX_QUOTA_FIRST='1'))
        payload = processor.finalize(exit_code=outcome.exit_code, timed_out=False,
            error=outcome.error, started_at='', ended_at='')
        backend = fixture.runner.get_backend('codex')
        self.assertFalse(backend.is_quota_exhausted(status='ERROR', exit_code=outcome.exit_code,
            error_msg=outcome.error, stderr_text=outcome.stderr, result_payload=payload))
        self.assertFalse(getattr(processor, 'quota_detected', False))
        self.assertIn('usage_limit_reached', (self.turn / 'stderr.txt').read_text(encoding='utf-8'))

    def test_b07_quiet_child_stops_at_total_deadline(self):
        self._accounts([('a@example.com', 'ws', 10, None)])
        self.fake_codex.write_text('import time; time.sleep(1.5)', encoding='utf-8')
        env = self._env()
        processor = codex_failover._NullProcessor()
        started = time.monotonic()
        with mock.patch.dict(os.environ, env, clear=False):
            outcome = codex_failover.execute_turn(active=True, agent='codex',
                cmd=[sys.executable, str(self.fake_codex), 'exec', 'task'],
                cwd=self.workspace, env=env, processor=processor,
                stderr_file=self.turn / 'stderr.txt', timeout_sec=0.3, on_started=None,
                pid_file=None, resume_cid=None, legacy=lambda **kw: self.fail('legacy'))
        elapsed = time.monotonic() - started
        self.assertTrue(outcome.timed_out)
        self.assertLess(elapsed, 0.9)

    def test_b03_stream_failure_is_redacted_and_recovers_without_replay(self):
        self._accounts([('a@example.com', 'ws', 10, None)])
        env = self._env()
        processor = fixture.runner.StreamProcessor(task_id='t5', run_dir=self.tmp,
            output_dir=self.turn, cwd=self.workspace, backend=fixture.runner.get_backend('codex'))
        original = processor.backend.feed_stream_line
        failed = []
        def feed(line, consumer):
            original(line, consumer)
            if not failed:
                failed.append(True)
                raise OSError('sensitive@example.com token-secret')
        legacy = []
        captured = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=False), mock.patch.object(
                processor.backend, 'feed_stream_line', side_effect=feed), contextlib.redirect_stderr(captured):
            outcome = codex_failover.execute_turn(active=True, agent='codex',
                cmd=[sys.executable, str(self.fake_codex), 'exec', '--json', 'do the task'],
                cwd=self.workspace, env=env, processor=processor,
                stderr_file=self.turn / 'stderr.txt', timeout_sec=5, on_started=None,
                pid_file=None, resume_cid=None, legacy=lambda **kw: legacy.append(kw) or (99, False, None, ''))
        self.assertNotIn('token-secret', captured.getvalue())
        self.assertNotIn('sensitive@example.com', captured.getvalue())
        self.assertEqual(legacy, [])
        self.assertEqual(outcome.exit_code, 0)
        second = self._records()[1]['args']
        self.assertNotIn('resume', second)
        self.assertIn('交接摘要', second[-1])
        payload = processor.finalize(outcome.exit_code, error=outcome.error,
            error_details=outcome.error_details, recovered_errors=outcome.recovered_errors)
        archived = json.loads((self.turn / 'result.json').read_text(encoding='utf-8'))
        self.assertEqual(payload, archived)
        self.assertEqual(payload['status'], 'SUCCESS')
        self.assertEqual(len(payload['recovered_errors']), 1)
        self.assertEqual(payload['recovered_errors'][0]['stage'], 'runtime')
        self.assertEqual(payload['recovered_errors'][0]['exception_type'], 'OSError')
        self.assertIn('[REDACTED]', payload['recovered_errors'][0].get('message', ''))
        self.assertNotIn('token-secret', json.dumps(archived))
