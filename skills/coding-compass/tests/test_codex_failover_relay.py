"""Tests for codex-pick failover quota wait, relay, CLI spawn/resume, and concurrency."""

import json
import os
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Event
from unittest import mock

os.environ["CODING_COMPASS_TEST"] = "1"
os.environ.setdefault("AGY_TASK_BRIEF_CHECK", "0")

TESTS_DIR = Path(__file__).resolve().parent
SCRIPTS_DIR = TESTS_DIR.parent / "scripts"
for _path in (SCRIPTS_DIR, TESTS_DIR):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import test_codex_failover as fixture  # noqa: E402
from agy_task import cli, codex_failover, concurrency, runner  # noqa: E402
from helpers import slow  # noqa: E402
from test_codex_backend import create_fake_codex_script  # noqa: E402


class CodexFailoverRelayTest(unittest.TestCase):
    setUp = fixture.CodexFailoverTest.setUp
    tearDown = fixture.CodexFailoverTest.tearDown
    _accounts = fixture.CodexFailoverTest._accounts
    _env = fixture.CodexFailoverTest._env
    _execute = fixture.CodexFailoverTest._execute
    _records = fixture.CodexFailoverTest._records
    _running = fixture.CodexFailoverTest._running

    def test_relay_errors_do_not_cooldown_or_disable_profile(self):
        codex_failover._api()
        from codex_pick import config, launch, quota, relay_health, service

        data_dir = self.home / "failover" / "state"
        relay_health.record_outcome(
            data_dir,
            profile="p1",
            exit_code=1,
            stderr="HTTP 403: 预扣费额度失败，用户剩余额度 ¥0.05",
        )
        relay_health.record_outcome(
            data_dir,
            profile="p2",
            exit_code=1,
            stderr="2026-12-09T01:32:59Z ERROR rmcp::transport::worker: HTTP 401 invalidated oauth token",
        )
        self.assertEqual(relay_health.active_cooldowns(data_dir), {})
        self.assertFalse((data_dir / "relay-cooldowns.json").exists())
        cfg = config.FailoverConfig(enabled=True, fallback_profiles=("p1", "p2"))
        svc = service.FailoverService(
            cfg,
            launch.Scheduler(data_dir, self.home),
            lambda **kwargs: quota.QuotaState(accounts=(), reason="quota_exhausted"),
            {"CODEX_HOME": str(self.home)},
            data_dir=data_dir,
            base_home=self.home,
        )
        self.assertEqual([svc.pick_profile(), svc.pick_profile()], ["p1", "p2"])

    def test_balance_403_is_quota_but_auth_and_permission_403_are_not(self):
        codex_failover._api()
        from codex_pick import relay_health, supervise

        balance = "HTTP 403: 预扣费额度失败，用户剩余额度 ¥0.05"
        self.assertEqual(
            relay_health.classify_relay_outcome(exit_code=1, stderr=balance)[0], "quota",
        )
        english_balance = 'unexpected status 403 Forbidden: {"code":"INSUFFICIENT_BALANCE","message":"您的账户余额不足，当前账户余额为 $-0.00338964，请充值后再试。\\nYour account has an insufficient balance. ..."}'
        self.assertEqual(
            relay_health.classify_relay_outcome(exit_code=1, stderr=english_balance)[0], "quota",
        )
        for denied in ("HTTP 403: authentication failed", "HTTP 403: permission denied"):
            with self.subTest(denied=denied):
                self.assertEqual(
                    relay_health.classify_relay_outcome(exit_code=1, stderr=denied)[0], "invalid",
                )
        mcp_401 = 'ERROR rmcp::transport::worker: UnexpectedServerResponse("HTTP 401: invalidated oauth token")'
        self.assertEqual(
            relay_health.classify_relay_outcome(exit_code=1, stderr=mcp_401)[0], "error",
        )
        event = json.dumps(
            {"type": "item.completed", "item": {"type": "error", "message": balance}},
            ensure_ascii=False,
        ).encode("utf-8")
        self.assertEqual(supervise.quota_signal(b"", event), "codex_balance_exhausted")
        english_event = json.dumps(
            {"type": "item.completed", "item": {"type": "error", "message": english_balance}},
            ensure_ascii=False,
        ).encode("utf-8")
        self.assertEqual(supervise.quota_signal(b"", english_event), "codex_balance_exhausted")
        denied_event = json.dumps(
            {"type": "item.completed", "item": {"type": "error", "message": "HTTP 403: permission denied"}},
        ).encode("utf-8")
        self.assertIsNone(supervise.quota_signal(b"", denied_event))

    def _occupy_official(self, rows):
        from types import SimpleNamespace
        from codex_pick import events
        from codex_pick.leases import LeaseManager
        salt = events.load_or_create_salt(self.home / 'failover')
        refs = [events.redact_account(login, workspace, salt) for login, workspace, *_ in rows]
        manager = LeaseManager(self.home / 'failover' / 'state' / 'leases')
        held = [manager.acquire((SimpleNamespace(account_ref=ref),)).lease
                for ref in refs for _ in range(2)]
        self.assertTrue(all(held))
        self.addCleanup(lambda: [manager.release(lease) for lease in held])

        def release(seconds, cancel=None):
            for lease in held:
                manager.release(lease)
            return True
        return release

    @slow
    def test_quota_wait_then_relay(self):
        reset = (datetime.now(timezone.utc) + timedelta(seconds=10)).isoformat()
        self._accounts([("a@example.com", "ws-1", 100, reset), ("b@example.com", "ws-2", 100, reset)])
        waits = []
        states = []
        from agy_task.status import cmd_status
        from agy_task.wait import wait_for_runs
        import contextlib
        import io
        from argparse import Namespace
        run_dir = self.runs / "t5"
        turn = run_dir / "turns" / "001"
        turn.mkdir(parents=True)
        (turn / "brief.md").write_text("task", encoding="utf-8")
        import time
        stale = time.time() - 300
        os.utime(turn / "brief.md", (stale, stale))
        run_json = run_dir / "run.json"
        run_json.write_text(json.dumps({"turn_count": 1, "latest_status": "RUNNING",
                                        "host_pid": 123, "host_create_time": 456}), encoding="utf-8")

        def fake_sleep(seconds, cancel=None):
            waits.append(seconds)
            data = json.loads(run_json.read_text(encoding="utf-8"))
            states.append(data["latest_status"])
            self.assertEqual(data["latest_status"], "WAITING_QUOTA")
            self.assertGreater(datetime.fromisoformat(data["quota_wait_until"]), datetime.now(timezone.utc))
            self.assertFalse((turn / "pid").exists())
            with (mock.patch("agy_task.quota_wait.run_pid_alive", return_value=True),
                  mock.patch("platform_process.process_create_time", return_value=data["host_create_time"]),
                  contextlib.redirect_stdout(io.StringIO()) as output,
                  contextlib.redirect_stderr(io.StringIO())):
                cmd_status(Namespace(runs_dir=str(self.runs), id=["t5"]))
                self.assertIn("WAITING_QUOTA", output.getvalue())
                self.assertIn(data["quota_wait_until"], output.getvalue())
                self.assertEqual(wait_for_runs(["t5"], self.runs, timeout_sec=0, watch=True), 2)
                self.assertEqual([run["run_id"] for run in concurrency.get_running_runs(self.runs)], ["t5"])
            return True

        api = codex_failover._api()
        create_service = api.create_service
        gaps = []
        started = []

        def check_gap():
            if not waits:
                return
            gaps.append(True)
            self.assertFalse((turn / "pid").exists())
            self.assertEqual(json.loads(run_json.read_text())["latest_status"], "WAITING_QUOTA")
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(wait_for_runs(["t5"], self.runs, timeout_sec=0, watch=True), 2)

        def observed_service(*args, **kwargs):
            service = create_service(*args, **kwargs)
            load = service.quota_loader
            launch = service.runner.run

            def reload(*args, **kwargs):
                check_gap()
                return load(*args, **kwargs)

            def run(*args, **kwargs):
                check_gap()
                return launch(*args, **kwargs)

            service.quota_loader, service.runner.run = reload, run
            return service

        def on_started():
            self.assertGreater(int((turn / "pid").read_text()), 0)
            self.assertEqual(json.loads(run_json.read_text())["latest_status"], "RUNNING")
            started.append(True)

        with (mock.patch.object(codex_failover, "_sleep", fake_sleep),
              mock.patch.object(api, "create_service", observed_service)):
            outcome, _ = self._execute(self._env(CODEX_FAILOVER_WAIT_MINUTES="1"), run_json=run_json,
                                       pid_file=turn / "pid", on_started=on_started)
        self.assertGreaterEqual(len(gaps), 2)
        self.assertEqual(started, [True])
        self.assertEqual(outcome.exit_code, 0)
        self.assertEqual(states, ["WAITING_QUOTA", "WAITING_QUOTA"])
        self.assertEqual(len(waits), 2)
        self.assertTrue(all(second > 0 for second in waits))
        self.assertEqual(self._records()[-1]["args"][:2], ["-p", "p-test"])
        data = json.loads(run_json.read_text(encoding="utf-8"))
        self.assertEqual(data["latest_status"], "RUNNING")
        self.assertNotIn("quota_wait_until", data)

    def test_relay_profiles_prefer_spare_capacity(self):
        from types import SimpleNamespace
        settings = SimpleNamespace(fallback_profiles=("p1", "p2"))
        self._running("codex-a", "p1")
        self._running("codex-b", "p1")
        own = self.runs / "t5-self"
        own.mkdir()
        (own / "run.json").write_text(json.dumps({"agent": "codex", "latest_status": "RUNNING", "profile": "p1"}), encoding="utf-8")
        with mock.patch("agy_task.agent_config.get_agent_limits", return_value={"max_per_profile": 2, 'profiles': ['p1', 'p2']}):
            reservation = concurrency.RelayReservation(self.runs, 't5-self')
            self.addCleanup(reservation.release)
            ordered = (reservation.pick(),)
        self.assertEqual(ordered, ("p2",))

    def test_relay_reservation_rotates_round_robin_on_ties(self):
        picks = []
        with mock.patch("agy_task.agent_config.get_agent_limits", return_value={"max_per_profile": 2, "profiles": ["p1", "p2", "p3"]}):
            for idx in range(4):
                res = concurrency.RelayReservation(self.runs, f"rr-{idx}")
                picks.append(res.pick())
                res.release()
        self.assertEqual(picks, ["p1", "p2", "p3", "p1"])

    def test_concurrent_relay_picks_wait_for_allocation_lock(self):
        from agy_task.accounts import AccountLock
        reservations = [concurrency.RelayReservation(self.runs, f'parallel-{i}') for i in range(2)]
        for reservation in reservations:
            self.addCleanup(reservation.release)
        first_picking, second_contending = Event(), Event()
        real_changes = AccountLock._changes
        real_running = concurrency.get_running_runs

        @contextmanager
        def observed_changes(lock, **kwargs):
            with real_changes(lock, **kwargs) as changing:
                yield changing
                if lock.task_id == 'parallel-1':
                    second_contending.set()

        def held_scan(*args, **kwargs):
            if kwargs.get('exclude_run_id') == 'parallel-0':
                first_picking.set()
                self.assertTrue(second_contending.wait(2))
            return real_running(*args, **kwargs)

        with (mock.patch.object(AccountLock, '_changes', observed_changes),
              mock.patch.object(concurrency, 'get_running_runs', held_scan),
              ThreadPoolExecutor(max_workers=2) as pool):
            first = pool.submit(reservations[0].pick)
            self.assertTrue(first_picking.wait(2))
            second = pool.submit(reservations[1].pick)
            self.assertEqual([first.result(timeout=2), second.result(timeout=2)], ['p-test', 'p-test'])
        self.assertEqual(len(list((self.runs / '_relay' / 'slots').glob('*.json'))), 2)
        self.assertFalse((self.runs / '_relay' / '_locks' / 'account.lock').exists())

    def test_service_setup_failure_distinguishes_busy_lock_from_full_relay(self):
        from agy_task.accounts import AccountLock
        lock = AccountLock(self.runs / '_relay', 'existing-holder')
        self.assertTrue(lock.acquire(timeout=0))
        self.addCleanup(lock.release)
        with mock.patch.object(concurrency, 'RELAY_LOCK_TIMEOUT_SECONDS', 0.01):
            busy, _ = self._execute(self._env(), setup_failure=True)
        self.assertEqual((busy.exit_code, busy.error), (127, 'relay_lock_busy'))
        self.assertTrue(lock.lock_file.exists())
        lock.release()
        self._running('relay-a', 'p-test')
        self._running('relay-b', 'p-test')
        full, _ = self._execute(self._env(), setup_failure=True)
        self.assertEqual((full.exit_code, full.error), (127, 'relay_capacity_full'))
        self.assertEqual(self._records(), [])

    def test_service_setup_failure_does_not_report_allocation_exception_as_full(self):
        with mock.patch.object(concurrency.RelayReservation, 'pick', side_effect=OSError('pick failed')):
            outcome, _ = self._execute(self._env(), setup_failure=True)
        self.assertEqual((outcome.exit_code, outcome.error), (127, 'relay_allocation_failed'))
        self.assertEqual(self._records(), [])

    def test_relay_planners_distinguish_allocation_failures(self):
        codex_failover._api()
        from codex_pick import relay
        cases = ((concurrency.RelayLockBusy('busy'), 'relay_lock_busy'),
                 (OSError('pick failed'), 'relay_allocation_failed'),
                 (None, 'relay_capacity_full'))
        for planner in (relay.plan_relay, relay.plan_new_relay):
            for error, reason in cases:
                with self.subTest(planner=planner.__name__, reason=reason):
                    operation = mock.Mock(profile=None, mode='exec')
                    operation.service.pick_profile.side_effect = error
                    operation.service.pick_profile.return_value = None
                    self.assertIsNone(planner(operation, 'quota_exhausted'))
                    operation.fail.assert_called_once()
                    self.assertEqual(str(operation.fail.call_args.args[0]), reason)

    @slow
    def test_explicit_empty_profiles_wait_for_official_slot(self):
        rows = [('a@example.com', 'ws-1', 10, None), ('b@example.com', 'ws-2', 20, None)]
        self._accounts(rows)
        (self.home / 'failover.toml').write_text(
            'enabled = true\nwait_minutes = 0\nfallback_profiles = []\n', encoding='utf-8')
        env = self._env()
        env.pop('CODEX_FAILOVER_FALLBACK_PROFILES', None)
        run_json = self.tmp / 'run.json'
        run_json.write_text('{}', encoding='utf-8')
        release = self._occupy_official(rows)
        with mock.patch.object(codex_failover, '_sleep', release):
            outcome, _ = self._execute(env, run_json=run_json)
        self.assertEqual(outcome.exit_code, 0)
        records = self._records()
        self.assertEqual(len(records), 1)
        self.assertNotIn('-p', records[0]['args'])
        self.assertEqual(json.loads(run_json.read_text(encoding='utf-8')).get('provider'), 'openai')

    def _assert_relay_allocation_failure(self, outcome, processor, reason='relay_capacity_full'):
        self.assertEqual(outcome.exit_code, 127)
        self.assertEqual(outcome.error, reason)
        self.assertEqual(outcome.error_details, {'stage': 'relay_allocation'})
        payload = processor.finalize(
            outcome.exit_code, error=outcome.error, error_details=outcome.error_details,
            recovered_errors=outcome.recovered_errors)
        self.assertEqual(payload['error'], reason)
        self.assertEqual(payload['error_details'], {'stage': 'relay_allocation'})
        self.assertEqual(payload['exit_code'], 127)

    @slow
    def test_roundtable_sol_resume_relay_allocation_failure_does_not_switch_seat(self):
        self.doCleanups()
        rows = [('a@example.com', 'ws-1', 10, None), ('b@example.com', 'ws-2', 20, None)]
        self._accounts(rows)
        from types import SimpleNamespace
        from codex_pick import events
        from codex_pick.leases import LeaseManager
        from agy_task import fallback as fallback_module
        from agy_task.backends.codex import CodexBackend
        salt = events.load_or_create_salt(self.home / 'failover')
        peer_ref = events.redact_account('b@example.com', 'ws-2', salt)
        manager = LeaseManager(self.home / 'failover' / 'state' / 'leases')
        held = [manager.acquire((SimpleNamespace(account_ref=peer_ref),)).lease for _ in range(2)]
        self.assertTrue(all(held))
        self.addCleanup(lambda: [manager.release(lease) for lease in held])
        corrupt = self.runs / '_relay' / 'slots' / 'interrupted-write.json'
        corrupt.parent.mkdir(parents=True, exist_ok=True)
        corrupt.write_text('', encoding='utf-8')
        task = self.runs / 'task-roundtable-sol'
        task.mkdir()
        meta = task / 'run.json'
        meta.write_text(json.dumps({'group': 'roundtable'}), encoding='utf-8')
        transitions = []
        real_fallback = runner._apply_role_fallback

        def fallback(*args, **kwargs):
            transitions.append(kwargs.get('reason_code'))
            result = real_fallback(*args, **kwargs)
            if result[0]:
                for lease in held:
                    manager.release(lease)
                corrupt.unlink(missing_ok=True)
            return result

        env = self._env(FAKE_CODEX_QUOTA_FIRST='1', CODEX_FAILOVER_WAIT_MINUTES='0',
                        AGY_TASK_AUTO_COMMIT='0')
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(CodexBackend, 'post_turn', return_value=None), \
                mock.patch.object(runner, '_apply_role_fallback', fallback), \
                mock.patch.object(fallback_module, 'notify_if_enabled'):
            runner.run_headless_agy(
                task_id='task-roundtable-sol', prompt='probe', cwd=self.workspace,
                runs_dir=self.runs, timeout_sec=8, agent='codex', model='gpt-6.2-sol',
                group='roundtable', guard=False, resume_cid='thread-roundtable')
        records = self._records()
        self.assertEqual(len(records), 1)
        self.assertIn('gpt-6.2-sol', records[0]['args'])
        result = json.loads((task / 'result.json').read_text(encoding='utf-8'))
        self.assertEqual(result['status'], 'ERROR')
        self.assertEqual(result['exit_code'], 127)
        self.assertEqual(result['error'], 'relay_allocation_failed')
        self.assertEqual(result['error_details'], {'stage': 'relay_allocation'})
        run_data = json.loads(meta.read_text(encoding='utf-8'))
        self.assertEqual(run_data.get('model'), 'gpt-6.2-sol')
        self.assertFalse(run_data.get('quota_fallbacks'))
        self.assertEqual(transitions, [])

    @slow
    def test_started_task_relay_allocation_failure_is_persisted(self):
        rows = [('a@example.com', 'ws-1', 10, None), ('b@example.com', 'ws-2', 20, None)]
        self._accounts(rows)
        self._occupy_official([rows[1]])
        slot_dir = self.runs / '_relay' / 'slots'
        slot_dir.mkdir(parents=True, exist_ok=True)
        (slot_dir / 'interrupted-write.json').write_text('', encoding='utf-8')
        run_json = self.tmp / 'run.json'
        run_json.write_text('{}', encoding='utf-8')
        outcome, processor = self._execute(
            self._env(FAKE_CODEX_QUOTA_FIRST='1', CODEX_FAILOVER_WAIT_MINUTES='0'),
            run_json=run_json)
        self._assert_relay_allocation_failure(outcome, processor, 'relay_allocation_failed')
        self.assertEqual(len(self._records()), 1)

    @slow
    def test_resume_entry_relay_allocation_failure_is_persisted(self):
        rows = [('a@example.com', 'ws-1', 10, None), ('b@example.com', 'ws-2', 20, None)]
        self._accounts(rows)
        self._occupy_official(rows)
        slot_dir = self.runs / '_relay' / 'slots'
        slot_dir.mkdir(parents=True, exist_ok=True)
        (slot_dir / 'interrupted-write.json').write_text('', encoding='utf-8')
        outcome, processor = self._execute(
            self._env(CODEX_FAILOVER_WAIT_MINUTES='0'), resume_cid='thread-resume')
        self._assert_relay_allocation_failure(outcome, processor, 'relay_allocation_failed')
        self.assertEqual(self._records(), [])

    def test_started_task_with_full_relay_keeps_capacity_error(self):
        self._accounts([('a@example.com', 'ws-1', 10, None)])
        self._running('relay-a', 'p-test')
        self._running('relay-b', 'p-test')
        outcome, processor = self._execute(self._env(FAKE_CODEX_QUOTA_FIRST='1'))
        self._assert_relay_allocation_failure(outcome, processor)
        self.assertEqual(len(self._records()), 1)

    @slow
    def test_relay_slot_released_during_read_keeps_resume_reason(self):
        rows = [('a@example.com', 'ws-1', 10, None), ('b@example.com', 'ws-2', 20, None)]
        self._accounts(rows)
        run_json = self.tmp / 'run.json'
        run_json.write_text('{}', encoding='utf-8')
        from types import SimpleNamespace
        from codex_pick import events
        from codex_pick.leases import LeaseManager
        salt = events.load_or_create_salt(self.home / 'failover')
        other_ref = events.redact_account('b@example.com', 'ws-2', salt)
        manager = LeaseManager(self.home / 'failover' / 'state' / 'leases')
        held = [manager.acquire((SimpleNamespace(account_ref=other_ref),)).lease for _ in range(2)]
        self.assertTrue(all(held))
        self.addCleanup(lambda: [manager.release(lease) for lease in held])
        live = concurrency.RelayReservation(self.runs, 'existing')
        self.assertEqual(live.pick(), 'p-test')
        self.addCleanup(live.release)
        real_read = Path.read_text

        def read_after_release(path, *args, **kwargs):
            if live.marker is not None and path == live.marker:
                live.release()
            return real_read(path, *args, **kwargs)

        with mock.patch.object(Path, 'read_text', read_after_release):
            outcome, _ = self._execute(
                self._env(FAKE_CODEX_QUOTA_FIRST='1', CODEX_FAILOVER_WAIT_MINUTES='0'),
                run_json=run_json)
        self.assertEqual(outcome.exit_code, 0)
        records = self._records()
        self.assertEqual(len(records), 2)
        self.assertEqual(records[1]['args'][:2], ['-p', 'p-test'])
        self.assertNotIn('resume', records[1]['args'])
        handoff = bytes.fromhex(records[1]['stdin_hex']).decode('utf-8')
        self.assertTrue(handoff.startswith('请接手下面的任务。'))
        entries = [json.loads(line) for line in
                   (self.home / 'failover' / 'log.jsonl').read_text(encoding='utf-8').splitlines()
                   if line]
        reasons = [entry['reason'] for entry in entries]
        self.assertIn('capacity_full', reasons)
        self.assertNotIn('wrapper_error', reasons)

    @slow
    def test_midrun_quota_with_busy_relay_lock_stops_without_replay(self):
        self._accounts([('a@example.com', 'ws-1', 10, None)])
        run_json = self.tmp / 'run.json'
        run_json.write_text('{}', encoding='utf-8')
        from agy_task.accounts import AccountLock
        lock = AccountLock(self.runs / '_relay', 'existing-holder')
        self.assertTrue(lock.acquire(timeout=0))
        self.addCleanup(lock.release)
        with mock.patch.object(concurrency, 'RELAY_LOCK_TIMEOUT_SECONDS', 0.01):
            outcome, _ = self._execute(self._env(FAKE_CODEX_QUOTA_FIRST='1'), run_json=run_json)
        self.assertEqual(outcome.exit_code, 127)
        self.assertEqual(outcome.error, 'relay_lock_busy')
        self.assertEqual(outcome.error_details, {'stage': 'relay_allocation'})
        records = self._records()
        self.assertEqual(len(records), 1)
        self.assertNotIn('-p', records[0]['args'])

    def test_local_profiles_drive_fake_relay_launch(self):
        self.doCleanups()
        self._accounts([('a@example.com', 'ws-1', 10, None)])
        (self.home / 'failover.toml').write_text(
            'enabled = true\nwait_minutes = 0\nfallback_profiles = ["legacy-a"]\n', encoding='utf-8')
        config_dir = self.home / '.config' / 'compass'
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / 'local.json').write_text(json.dumps({
            'schema_version': 1,
            'agents': {'codex': {'profiles': ['local-a'], 'max_per_profile': 2}},
        }), encoding='utf-8')
        run_json = self.tmp / 'run.json'
        run_json.write_text('{}', encoding='utf-8')
        env = self._env(CODEX_FAILOVER_FALLBACK_PROFILES='')
        env['HOME'] = str(self.home)
        outcome, _ = self._execute(env, run_json=run_json)
        self.assertEqual(outcome.exit_code, 0)
        records = self._records()
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]['args'][:2], ['-p', 'local-a'])

    @slow
    def test_empty_env_profiles_launch_default_relay(self):
        self.doCleanups()
        self._accounts([('a@example.com', 'ws-1', 10, None)])
        (self.home / 'failover.toml').write_text(
            'enabled = true\nwait_minutes = 0\nfallback_profiles = []\n', encoding='utf-8')
        config_dir = self.home / '.config' / 'compass'
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / 'local.json').write_text(json.dumps({
            'schema_version': 1,
            'accounts': {'premium_accounts': []},
            'agents': {'codex': {'profiles': ['synthetic-p1']}},
        }), encoding='utf-8')
        run_json = self.tmp / 'run.json'
        run_json.write_text('{}', encoding='utf-8')
        env = self._env(CODEX_FAILOVER_FALLBACK_PROFILES='')
        env['HOME'] = str(self.home)
        env['USERPROFILE'] = str(self.home)
        outcome, _ = self._execute(env, run_json=run_json)
        self.assertEqual(outcome.exit_code, 0)
        records = self._records()
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]['args'][:2], ['-p', 'synthetic-p1'])

    @slow
    def test_relay_lock_busy_waits_for_official_slot(self):
        rows = [('a@example.com', 'ws-1', 10, None), ('b@example.com', 'ws-2', 20, None)]
        self._accounts(rows)
        (self.home / 'failover.toml').write_text(
            'enabled = true\nwait_minutes = 0\nfallback_profiles = ["p-test"]\n', encoding='utf-8')
        env = self._env(CODEX_FAILOVER_WAIT_MINUTES='0')
        run_json = self.tmp / 'run.json'
        run_json.write_text('{}', encoding='utf-8')
        release = self._occupy_official(rows)
        from agy_task.accounts import AccountLock
        lock = AccountLock(self.runs / '_relay', 'existing-holder')
        self.assertTrue(lock.acquire(timeout=0))
        self.addCleanup(lock.release)
        with (mock.patch.object(codex_failover, '_sleep', release),
              mock.patch.object(concurrency, 'RELAY_LOCK_TIMEOUT_SECONDS', 0.01)):
            outcome, _ = self._execute(env, run_json=run_json)
        self.assertEqual(outcome.exit_code, 0)
        records = self._records()
        self.assertEqual(len(records), 1)
        self.assertNotIn('-p', records[0]['args'])
        self.assertEqual(json.loads(run_json.read_text(encoding='utf-8')).get('provider'), 'openai')

    def test_relay_reservation_does_not_skip_stale_cooldown_profiles(self):
        import time as _time
        (self.home / "failover").mkdir(parents=True, exist_ok=True)
        (self.home / "failover" / "relay-cooldowns.json").write_text(json.dumps({
            "p1": {"until": _time.time() + 3600, "kind": "quota"},
        }), encoding="utf-8")
        picks = []
        with (mock.patch.dict(os.environ, {"CODEX_HOME": str(self.home)}, clear=False),
              mock.patch("agy_task.agent_config.get_agent_limits", return_value={"max_per_profile": 2, "profiles": ["p1", "p2", "p3"]})):
            for idx in range(3):
                res = concurrency.RelayReservation(self.runs, f"cd-{idx}")
                picks.append(res.pick())
                res.release()
        self.assertEqual(picks, ["p1", "p2", "p3"])

    @slow
    def test_preflight_smoke_uses_service(self):
        self._accounts([("a@example.com", "ws-1", 10, None)])
        env = self._env()
        with mock.patch.dict(os.environ, env, clear=False):
            code = codex_failover.smoke(
                [sys.executable, str(self.fake_codex), "exec", "--skip-git-repo-check", "Reply with exactly: SMOKE-OK"],
                cwd=self.workspace, env=env,
            )
        self.assertEqual(code, 0)
        records = self._records()
        self.assertEqual(len(records), 1)
        self.assertNotEqual(records[0]["env_codex_home"], str(self.home))

    def test_disabled_is_passthrough(self):
        (self.home / "failover.toml").write_text("enabled = true\n", encoding="utf-8")
        env = self._env(CODEX_FAILOVER="0")
        with mock.patch.dict(os.environ, env, clear=False):
            self.assertFalse(codex_failover.enabled(env))
            self.assertFalse((self.home / "failover").exists())
            self.assertEqual(codex_failover.build_targets("codex", env, "cid-1", "p1"), (False, "cid-1", "p1"))
            outcome = codex_failover.execute_turn(
                active=False, agent="codex", cmd=["codex"], cwd=self.workspace, env=env,
                processor=None, stderr_file=self.turn / "stderr.txt", timeout_sec=None,
                on_started=None, pid_file=None, resume_cid=None,
                legacy=lambda **kwargs: (7, False, "boom", "tail"),
            )
        self.assertEqual((outcome.exit_code, outcome.error, outcome.stderr), (7, "boom", "tail"))

    def test_enabled_requires_auth_source(self):
        (self.home / "failover.toml").write_text("enabled = true\n", encoding="utf-8")
        env = self._env()
        env.pop("CODEX_PICK_AUTH_DIR")
        env.pop("CODEX_PICK_CODEX_AUTH")
        self.assertFalse(codex_failover.enabled(env))
        self.assertTrue(codex_failover.enabled(self._env()))

    def test_concurrency_skips_profile_limit_when_enabled(self):
        self._running("codex-1", "p1")
        self._running("codex-2", "p1")
        limits = {"max_parallel": 4, "profiles": ["p1"], "max_per_profile": 1}
        with mock.patch("agy_task.concurrency.get_agent_limits", return_value=limits):
            with mock.patch.dict(os.environ, self._env(), clear=False):
                ok, value = concurrency.check_spawn_concurrency("codex", runs_dir=self.runs)
            with mock.patch.dict(os.environ, self._env(CODEX_FAILOVER="0"), clear=False):
                denied, message = concurrency.check_spawn_concurrency("codex", runs_dir=self.runs)
        self.assertEqual((ok, value), (True, ""))
        self.assertFalse(denied)
        self.assertIn("per-profile limit", message)

    def test_service_argv_uses_resume_safe_flags(self):
        backend = runner.get_backend("codex")
        with mock.patch.dict(os.environ, self._env(), clear=False):
            cmd = backend.build_cmd(
                prompt="do the task", current_cid=None, json_schema_file=None,
                timeout_sec=None, model="gpt-6.1-sol", effort=None,
                cwd=self.workspace, run_dir=self.tmp, turn_dir=self.turn, profile=None,
            )
            argv = codex_failover._service_argv(cmd)
        self.assertNotIn("-s", argv)
        self.assertNotIn("--sandbox", argv)
        self.assertNotIn("--add-dir", argv)
        self.assertNotIn("-C", argv)
        self.assertIn('sandbox_mode="workspace-write"', argv)
        self.assertTrue(any(str(item).startswith("sandbox_workspace_write.writable_roots=") for item in argv))
        self.assertIn("exec", argv)

    @slow
    def test_spawn_uses_service_and_records_account(self):
        fake = create_fake_codex_script(self.tmp / "spawn_bin" / "fake_codex.py")
        self._accounts([("a@example.com", "ws-1", 10, None), ("b@example.com", "ws-2", 20, None)])
        env = self._env()
        env.update({"CODEX_BIN": f"{sys.executable} {fake}", "FAKE_CODEX_MODE": "success"})
        parser = cli.build_parser()
        args = parser.parse_args([
            "spawn", "--id", "t5-spawn", "--brief", str(self.brief),
            "--cwd", str(self.workspace), "--why", "t5 failover spawn",
            "--runs-dir", str(self.runs), "--agent", "codex", "--group", "smoke",
            "--foreground",
        ])
        with mock.patch.dict(os.environ, env, clear=False):
            with self.assertRaises(SystemExit) as ctx:
                cli.cmd_spawn(args)
        self.assertEqual(ctx.exception.code, 0)
        data = json.loads((self.runs / "t5-spawn" / "run.json").read_text(encoding="utf-8"))
        self.assertTrue(data.get("account"))
        self.assertNotEqual(data.get("account"), "chatgpt")
        self.assertNotIn("profile", data)
        self.assertEqual(len(self._records()), 1)
        follow_up = "## Goal\ntest\n## Current state\n" + "中文续做" * 11000 + "\nB4-FINAL-SENTINEL"
        self.brief.write_bytes(follow_up.encode("utf-8"))
        resumed = parser.parse_args([
            "resume", "--id", "t5-spawn", "--brief", str(self.brief),
            "--why", "test explicit service resume", "--runs-dir", str(self.runs),
            "--foreground",
        ])
        with mock.patch.dict(os.environ, env, clear=False), self.assertRaises(SystemExit) as result:
            cli.cmd_resume(resumed)
        self.assertEqual(result.exception.code, 0)
        records = self._records()
        self.assertEqual(len(records), 2)
        sent = bytes.fromhex(records[-1]["stdin_hex"])
        self.assertEqual(sent, (self.runs / "t5-spawn/turns/002/brief.md").read_bytes())
        self.assertIn(follow_up.encode("utf-8"), sent)
        self.assertEqual(sent.count(b"B4-FINAL-SENTINEL"), 1)
        self.assertEqual(records[-1]["args"][-1], "-")
        self.assertIn(data["conversation_id"], records[-1]["args"])
        self.assertEqual(records[-1]["cwd"], str(self.workspace))
        self.assertEqual(records[-1]["run_id"], "t5-spawn")
        result = json.loads((self.runs / "t5-spawn/turns/002/result.json").read_text(encoding="utf-8"))
        reply = (self.runs / "t5-spawn/turns/002/last_message.txt").read_text(encoding="utf-8")
        self.assertIn("创建中文文件 空格", reply)
        self.assertEqual(result["response"], reply)
        stream = (self.runs / "t5-spawn/turns/002/stream.ndjson").read_text(encoding="utf-8")
        event = next(json.loads(line) for line in stream.splitlines() if "创建中文文件" in line)
        self.assertEqual(event["item"]["text"], reply)

    def test_child_stderr_keeps_unicode_and_failure_exit_code(self):
        self._accounts([("a@example.com", "ws-1", 10, None)])
        for mode in ("chinese_error", "invalid_bytes"):
            for cid in (None, "thread-b8-resume"):
                with self.subTest(mode=mode, cid=cid):
                    self.record.unlink(missing_ok=True)
                    outcome, _ = self._execute(self._env(FAKE_CODEX_MODE=mode), resume_cid=cid)
                    self.assertEqual(outcome.exit_code, 23)
                    expected = "中文错误：无法读取文件 空格。" + ("\ufffd" if mode == "invalid_bytes" else "")
                    self.assertEqual(outcome.stderr, expected)
                    raw = (self.turn / "stderr.txt").read_bytes()
                    self.assertTrue(raw.endswith(expected.replace("\ufffd", "").encode("utf-8") + (b"\xff" if mode == "invalid_bytes" else b"")))
                    self.assertEqual(len(self._records()), 1)

    def test_resume_pins_previous_profile_and_refuses_rotation_when_unavailable(self):
        import contextlib
        import io
        fake = create_fake_codex_script(self.tmp / "pin_bin" / "fake_codex.py")
        # Turn 1 ran on synthetic-p3; now official accounts and synthetic-p1 have plenty of quota.
        self._accounts([("a@example.com", "ws-1", 10, None), ("b@example.com", "ws-2", 20, None)])
        self._running("other-t2-3", "synthetic-p3")
        run_dir = self.runs / "pin-profile"
        (run_dir / "turns" / "001").mkdir(parents=True)
        (run_dir / "run.json").write_text(json.dumps({
            "run_id": "pin-profile",
            "agent": "codex",
            "backend": "codex",
            "model": "gpt-6.2-sol",
            "cwd": str(self.workspace),
            "conversation_id": "thread-pin-t2-3",
            "profile": "synthetic-p3",
            "account": "synthetic-p3",
            "provider": "custom",
            "selected_login": "acct_stale_from_earlier",
            "group": "review",
            "latest_status": "SUCCESS",
            "turn_count": 1,
        }), encoding="utf-8")
        env = self._env(
            CODEX_BIN=f"{sys.executable} {fake}",
            FAKE_CODEX_MODE="success",
            CODEX_FAILOVER_FALLBACK_PROFILES="synthetic-p1,synthetic-p2,synthetic-p3,synthetic-p4",
        )
        limits = {"profiles": ["synthetic-p1", "synthetic-p2", "synthetic-p3", "synthetic-p4"], "max_per_profile": 2}
        parser = cli.build_parser()
        follow_up = "## Why\n续审：上一轮的结论不算数\n## Current state\ncontinue review"
        self.brief.write_text(follow_up, encoding="utf-8")
        resumed = parser.parse_args([
            "resume", "--id", "pin-profile", "--brief", str(self.brief),
            "--why", "resume pinned profile", "--runs-dir", str(self.runs),
            "--foreground",
        ])
        with (mock.patch("agy_task.agent_config.get_agent_limits", return_value=limits),
              mock.patch.dict(os.environ, env, clear=False),
              self.assertRaises(SystemExit) as ok_exit):
            cli.cmd_resume(resumed)
        self.assertEqual(ok_exit.exception.code, 0)
        records = self._records()
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["args"][:2], ["-p", "synthetic-p3"])
        self.assertNotIn("thread-pin-t2-3", records[0]["args"])
        self.assertNotIn("model_provider=openai", records[0]["args"])
        self.assertEqual(records[0]["env_codex_home"], str(self.home))
        meta = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(meta.get("profile"), "synthetic-p3")
        self.assertEqual(meta.get("account"), "synthetic-p3")

        # When synthetic-p3 hits quota/unavailable, hand off once to a free pick instead of pinning it again.
        self.record.unlink(missing_ok=True)
        err_buf = io.StringIO()
        with (mock.patch("agy_task.agent_config.get_agent_limits", return_value=limits),
              mock.patch.dict(os.environ, {**env, "FAKE_CODEX_MODE": "quota"}, clear=False),
              contextlib.redirect_stderr(err_buf),
              self.assertRaises(SystemExit) as fail_exit):
            cli.cmd_resume(resumed)
        self.assertEqual(fail_exit.exception.code, 1)
        fail_records = self._records()
        self.assertEqual(len(fail_records), 2)
        self.assertEqual(fail_records[0]["args"][:2], ["-p", "synthetic-p3"])
        turn4_res = json.loads((run_dir / "turns" / "004" / "result.json").read_text(encoding="utf-8"))
        self.assertEqual(turn4_res["status"], "ERROR")
        meta = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(len(meta["seat_handoffs"]), 1)
        self.assertEqual(meta["seat_handoffs"][0]["from"], "synthetic-p3")
        self.assertEqual(meta["seat_handoffs"][0]["turn"], 4)
        self.assertIn("原号不可用，请新开一席（spawn）", err_buf.getvalue())

        # Quota error reported only in stdout JSON events (error / turn.failed out of credits), empty stderr.
        fake_json_quota = self.tmp / "pin_bin" / "fake_codex_json_quota.py"
        fake_json_quota.write_text(
            "#!/usr/bin/env python3\nimport json, os, sys\n"
            "sys.stdin.buffer.read()\n"
            "with open(os.environ['FAKE_CODEX_RECORD'], 'a', encoding='utf-8') as f:\n"
            "    f.write(json.dumps({'args': sys.argv[1:]}) + '\\n')\n"
            "print(json.dumps({'type': 'error', 'message': 'out of credits'}))\n"
            "print(json.dumps({'type': 'turn.failed', 'error': {'message': 'out of credits'}}))\n"
            "sys.exit(1)\n",
            encoding="utf-8",
        )
        meta.update({
            "conversation_id": "thread-pin-t2-3", "profile": "synthetic-p3",
            "account": "synthetic-p3", "provider": "custom",
            "selected_login": "acct_stale_from_earlier", "latest_status": "SUCCESS",
        })
        (run_dir / "run.json").write_text(json.dumps(meta), encoding="utf-8")
        self.record.unlink(missing_ok=True)
        err_json_buf = io.StringIO()
        with (mock.patch("agy_task.agent_config.get_agent_limits", return_value=limits),
              mock.patch.dict(os.environ, {**env, "CODEX_BIN": f"{sys.executable} {fake_json_quota}",
                                           "FAKE_CODEX_MODE": "success"}, clear=False),
              contextlib.redirect_stderr(err_json_buf),
              self.assertRaises(SystemExit) as json_fail_exit):
            cli.cmd_resume(resumed)
        self.assertEqual(json_fail_exit.exception.code, 1)
        json_records = self._records()
        self.assertGreaterEqual(len(json_records), 2)
        self.assertEqual(json_records[0]["args"][:2], ["-p", "synthetic-p3"])
        turn6_res = json.loads((run_dir / "turns" / "006" / "result.json").read_text(encoding="utf-8"))
        self.assertEqual(turn6_res["status"], "ERROR")
        meta = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(len(meta["seat_handoffs"]), 2)
        self.assertEqual(meta["seat_handoffs"][-1]["turn"], 6)
        self.assertIn("原号不可用，请新开一席（spawn）", err_json_buf.getvalue())

    def test_resume_pins_official_account_and_spawn_still_rotates(self):
        import contextlib
        import io
        fake = create_fake_codex_script(self.tmp / "pin_acct_bin" / "fake_codex.py")
        self._accounts([("a@example.com", "ws-1", 10, None), ("b@example.com", "ws-2", 50, None)])
        env = self._env(CODEX_BIN=f"{sys.executable} {fake}", FAKE_CODEX_MODE="success")
        parser = cli.build_parser()
        spawn_args = parser.parse_args([
            "spawn", "--id", "pin-acct", "--brief", str(self.brief),
            "--cwd", str(self.workspace), "--why", "spawn official",
            "--runs-dir", str(self.runs), "--agent", "codex", "--group", "smoke",
            "--foreground",
        ])
        with mock.patch.dict(os.environ, env, clear=False), self.assertRaises(SystemExit) as spawned:
            cli.cmd_spawn(spawn_args)
        self.assertEqual(spawned.exception.code, 0)

        original_account = json.loads((self.runs / "pin-acct" / "run.json").read_text(encoding="utf-8"))["account"]
        # Exhaust a@example.com; resume keeps the run/model, hands off to a free pick on b@example.com.
        self._accounts([("a@example.com", "ws-1", 100, None), ("b@example.com", "ws-2", 10, None)])
        self.record.unlink(missing_ok=True)
        self.brief.write_text("## Current state\ncontinue official", encoding="utf-8")
        resumed = parser.parse_args([
            "resume", "--id", "pin-acct", "--brief", str(self.brief),
            "--why", "resume exhausted official", "--runs-dir", str(self.runs),
            "--foreground",
        ])
        err_buf = io.StringIO()
        with (mock.patch.dict(os.environ, {**env, "CODEX_FAILOVER_CACHE_SECONDS": "0"}, clear=False),
              contextlib.redirect_stderr(err_buf),
              self.assertRaises(SystemExit) as handoff_exit):
            cli.cmd_resume(resumed)
        self.assertEqual(handoff_exit.exception.code, 0)
        self.assertEqual(len(self._records()), 1)
        turn2_res = json.loads((self.runs / "pin-acct" / "turns" / "002" / "result.json").read_text(encoding="utf-8"))
        self.assertIn("原号不可用，请新开一席（spawn）", turn2_res["error"])
        turn3_res = json.loads((self.runs / "pin-acct" / "turns" / "003" / "result.json").read_text(encoding="utf-8"))
        self.assertEqual(turn3_res["status"], "SUCCESS")
        meta = json.loads((self.runs / "pin-acct" / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(len(meta["seat_handoffs"]), 1)
        self.assertEqual(meta["seat_handoffs"][0]["from"], original_account)
        self.assertEqual(meta["seat_handoffs"][0]["turn"], 3)
        self.assertNotEqual(meta["account"], original_account)

        # New spawn still rotates to b@example.com normally.
        self.record.unlink(missing_ok=True)
        self.brief.write_text("## Goal\nfresh seat", encoding="utf-8")
        fresh_spawn = parser.parse_args([
            "spawn", "--id", "fresh-after-exhaust", "--brief", str(self.brief),
            "--cwd", str(self.workspace), "--why", "fresh spawn rotates",
            "--runs-dir", str(self.runs), "--agent", "codex", "--group", "smoke",
            "--foreground",
        ])
        with (mock.patch.dict(os.environ, {**env, "CODEX_FAILOVER_CACHE_SECONDS": "0"}, clear=False),
              self.assertRaises(SystemExit) as fresh_exit):
            cli.cmd_spawn(fresh_spawn)
        self.assertEqual(fresh_exit.exception.code, 0)
        self.assertEqual(len(self._records()), 1)

    def _write_seat_probe(self, name):
        fake = self.tmp / name / "fake_codex.py"
        fake.parent.mkdir(parents=True, exist_ok=True)
        fake.write_text("""#!/usr/bin/env python3
import json, os, sys, time
from pathlib import Path
args = sys.argv[1:]
raw = sys.stdin.buffer.read()
resume = "resume" in args
profile = args[args.index("-p") + 1] if "-p" in args else None
seat = profile or "relay"
home = os.environ.get("CODEX_HOME")
if not profile and home and (Path(home) / "auth.json").is_file():
    try:
        seat = json.loads((Path(home) / "auth.json").read_text()).get("seat", seat)
    except Exception:
        pass
out = None
for flag in ("-o", "--output-last-message"):
    if flag in args and args.index(flag) + 1 < len(args):
        out = Path(args[args.index(flag) + 1])
        break
turn = int(out.parent.name) if out else 0
rec = os.environ.get("FAKE_CODEX_RECORD")
if rec:
    with open(rec, "a", encoding="utf-8") as f:
        f.write(json.dumps({"args": args, "stdin_hex": raw.hex(), "seat": seat,
                            "profile": profile, "resume": resume, "turn": turn}) + "\\n")
cid = args[args.index("resume") + 1] if resume else f"cid-{os.environ['AGY_TASK_RUN_ID']}-{turn}"
print(json.dumps({"type": "thread.started", "thread_id": cid}), flush=True)

def names(key):
    return {item for item in os.environ.get(key, "").split(",") if item}

min_turn = int(os.environ.get("PROBE_FAIL_TURN_MIN", "0") or 0)
fail_resume = resume and (seat in names("PROBE_FAIL_RESUME_SEATS") or profile in names("PROBE_FAIL_RESUME_PROFILES"))
fail_always = seat in names("PROBE_FAIL_ALWAYS_SEATS") or profile in names("PROBE_FAIL_ALWAYS_PROFILES")
if turn >= min_turn and (fail_resume or fail_always):
    sys.stderr.write(os.environ.get("PROBE_ERROR", "Error: usage_limit_reached") + "\\n")
    if seat in names("PROBE_SLEEP_SEATS"):
        time.sleep(float(os.environ.get("PROBE_SLEEP_SEC", "0") or 0))
    sys.exit(1)
response = f"Executing: probe turn {turn}\\n\\n## Receipt\\n- Conclusion: completed\\n\\nProbe turn {turn} original response.\\n\\nVERDICT: PASS"
print(json.dumps({"type": "item.completed", "item": {"id": "m", "type": "agent_message", "text": response}}, ensure_ascii=False), flush=True)
if out:
    out.write_text(response, encoding="utf-8")
""", encoding="utf-8")
        return fake

    def _probe_env(self, fake, **extra):
        return self._env(
            CODEX_BIN=f"{sys.executable} {fake}", CODEX_FAILOVER="1",
            CODEX_FAILOVER_CACHE_SECONDS="0", AGY_TASK_NO_AUTO_COMMIT="1", **extra,
        )

    def _seat_refs(self, rows):
        codex_failover._api()
        from codex_pick import events
        salt = events.load_or_create_salt(self.home / "failover")
        refs = {}
        for login, workspace, label in rows:
            reference = events.redact_account(login, workspace, salt)
            refs[label] = reference
            (self.auth_dir / (reference + ".json")).write_text(
                json.dumps({"tokens": {}, "seat": label}), encoding="utf-8")
        return refs

    def _spawn_and_resume(self, run_id, fake, env, *, accounts, limits=None, extra_args=None,
                          warmup=False, group="smoke", timeout=None):
        if accounts:
            self._accounts(accounts)
        parser = cli.build_parser()
        self.brief.write_text(
            "## Goal\nProbe\n## Why\nBRIEF_ONE\n## Current state\nprobe\n## Validation\nbreadth: smallest\n",
            encoding="utf-8",
        )
        spawn_argv = [
            "spawn", "--id", run_id, "--brief", str(self.brief),
            "--cwd", str(self.workspace), "--why", "seat probe",
            "--runs-dir", str(self.runs), "--agent", "codex", "--model", "gpt-6.1-sol",
            "--group", group, "--title", "Probe", "--no-guard", "--no-reply-contract",
            "--foreground",
        ]
        spawn_argv.extend(["--ticket", "example/repo#377"])
        if group == "review":
            spawn_argv.extend(["--review", "1/1"])
        if timeout:
            spawn_argv.extend(["--timeout", timeout])
        spawn = parser.parse_args(spawn_argv)
        limits = limits or {"profiles": ["synthetic-p1", "synthetic-p2", "synthetic-p3"], "max_per_profile": 2}
        with (mock.patch.dict(os.environ, env, clear=False),
              mock.patch("agy_task.agent_config.get_agent_limits", return_value=limits),
              self.assertRaises(SystemExit) as spawned):
            cli.cmd_spawn(spawn)
        self.assertEqual(spawned.exception.code, 0)
        self.brief.write_text("## Why\nRESUME_ONE\n", encoding="utf-8")
        resume_argv = [
            "resume", "--id", run_id, "--brief", str(self.brief),
            "--runs-dir", str(self.runs), "--why", "seat probe resume",
            "--no-guard", "--no-reply-contract", "--foreground",
        ]
        if timeout:
            resume_argv.extend(["--timeout", timeout])
        resumed = parser.parse_args(resume_argv)
        if warmup:
            with (mock.patch.dict(os.environ, env, clear=False),
                  mock.patch("agy_task.agent_config.get_agent_limits", return_value=limits),
                  self.assertRaises(SystemExit) as warmed):
                cli.cmd_resume(resumed)
            self.assertEqual(warmed.exception.code, 0)
        self.record.unlink(missing_ok=True)
        with (mock.patch.dict(os.environ, env, clear=False),
              mock.patch("agy_task.agent_config.get_agent_limits", return_value=limits),
              self.assertRaises(SystemExit) as resumed_exit):
            cli.cmd_resume(resumed)
        records = [json.loads(line) for line in self.record.read_text(encoding="utf-8").splitlines()]
        return resumed_exit.exception.code, self.runs / run_id, records

    def test_handoff_round_failure_does_not_start_next_account(self):
        fake = self._write_seat_probe("handoff_stop")
        accounts = [("a@example.com", "ws-1", 10, None), ("b@example.com", "ws-2", 20, None),
                    ("c@example.com", "ws-3", 30, None)]
        self._accounts(accounts)
        refs = self._seat_refs([
            ("a@example.com", "ws-1", "A"), ("b@example.com", "ws-2", "B"),
            ("c@example.com", "ws-3", "C"),
        ])
        env = self._probe_env(
            fake, PROBE_FAIL_RESUME_SEATS="A", PROBE_FAIL_ALWAYS_SEATS="B",
        )
        code, run_dir, records = self._spawn_and_resume(
            "handoff-stop", fake, env, accounts=None,
        )
        self.assertEqual(code, 1)
        self.assertEqual([item["seat"] for item in records], ["A", "B"])
        meta = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["latest_status"], "ERROR")
        self.assertEqual(meta["turn_count"], 3)
        self.assertEqual(len(meta["seat_handoffs"]), 1)
        self.assertNotEqual(meta["account"], refs["C"])
        self.assertFalse((run_dir / "turns" / "004").exists())

    def test_relay_handoff_round_failure_does_not_start_next_profile(self):
        fake = self._write_seat_probe("handoff_relay_stop")
        env = self._probe_env(
            fake, PROBE_FAIL_RESUME_PROFILES="synthetic-p1",
            PROBE_FAIL_ALWAYS_PROFILES="synthetic-p2",
            CODEX_FAILOVER_FALLBACK_PROFILES="synthetic-p1,synthetic-p2,synthetic-p3",
        )
        limits = {"profiles": ["synthetic-p1", "synthetic-p2", "synthetic-p3"], "max_per_profile": 2}
        code, run_dir, records = self._spawn_and_resume(
            "relay-handoff-stop", fake, env,
            accounts=[("a@example.com", "ws-1", 100, None), ("b@example.com", "ws-2", 100, None)],
            limits=limits,
        )
        self.assertEqual(code, 1)
        self.assertEqual([item["profile"] for item in records], ["synthetic-p1", "synthetic-p2"])
        meta = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["latest_status"], "ERROR")
        self.assertEqual(meta["turn_count"], 3)
        self.assertEqual(len(meta["seat_handoffs"]), 1)
        self.assertFalse((run_dir / "turns" / "004").exists())

    def test_roundtable_handoff_timeout_does_not_fallback_model(self):
        fake = self._write_seat_probe("roundtable_timeout")
        accounts = [("a@example.com", "ws-1", 10, None), ("b@example.com", "ws-2", 20, None)]
        self._accounts(accounts)
        refs = self._seat_refs([("a@example.com", "ws-1", "A"), ("b@example.com", "ws-2", "B")])
        env = self._probe_env(
            fake, PROBE_FAIL_RESUME_SEATS="A", PROBE_FAIL_ALWAYS_SEATS="B",
            PROBE_SLEEP_SEATS="B", PROBE_SLEEP_SEC="5",
            PROBE_ERROR="unexpected status 429 Too Many Requests",
        )
        code, run_dir, records = self._spawn_and_resume(
            "roundtable-handoff-timeout", fake, env, accounts=None,
            group="roundtable", timeout="1s",
        )
        self.assertEqual(code, 1)
        self.assertEqual([item["seat"] for item in records], ["A", "B"])
        meta = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["latest_status"], "ERROR")
        self.assertEqual(meta["model"], "gpt-6.1-sol")
        self.assertEqual(meta["turn_count"], 3)
        self.assertEqual(len(meta["seat_handoffs"]), 1)
        self.assertFalse(meta.get("quota_fallbacks"))
        self.assertFalse((run_dir / "turns" / "004").exists())
        turn3 = json.loads((run_dir / "turns" / "003" / "result.json").read_text(encoding="utf-8"))
        self.assertEqual(turn3["status"], "ERROR")

    def test_request_id_429_is_not_treated_as_quota(self):
        fake = self._write_seat_probe("request_id")
        for label in ("429", "428"):
            with self.subTest(label=label):
                env = self._probe_env(
                    fake,
                    PROBE_FAIL_RESUME_PROFILES="synthetic-p1,synthetic-p2",
                    PROBE_FAIL_TURN_MIN="3",
                    PROBE_ERROR=f"unexpected status 503 Service Unavailable: An error occurred while processing your request, request id: e9d40f3b-818b-4c1e-9{label}-951f3bf8178e",
                    CODEX_FAILOVER_FALLBACK_PROFILES="synthetic-p1,synthetic-p2",
                )
                limits = {"profiles": ["synthetic-p1", "synthetic-p2"], "max_per_profile": 2}
                code, run_dir, records = self._spawn_and_resume(
                    f"request-id-{label}", fake, env,
                    accounts=[("a@example.com", "ws-1", 100, None), ("b@example.com", "ws-2", 100, None)],
                    limits=limits, warmup=True,
                )
                self.assertEqual(code, 1)
                self.assertEqual(len(records), 1)
                meta = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
                self.assertEqual(meta["latest_status"], "ERROR")
                self.assertEqual(meta["turn_count"], 3)
                self.assertFalse(meta.get("seat_handoffs"))
                self.assertFalse((run_dir / "turns" / "004").exists())

    def test_handoff_excludes_original_account_after_thread_started_quota(self):
        fake = self._write_seat_probe("handoff_seat")
        self._accounts([("a@example.com", "ws-1", 10, None), ("b@example.com", "ws-2", 20, None)])
        refs = self._seat_refs([("a@example.com", "ws-1", "A"), ("b@example.com", "ws-2", "B")])
        env = self._probe_env(fake, PROBE_FAIL_RESUME_SEATS="A")
        limits = {"profiles": ["synthetic-p1", "synthetic-p2"], "max_per_profile": 2}
        parser = cli.build_parser()
        self.brief.write_text(
            "## Goal\nProbe\n## Why\nBRIEF_ONE\n## Current state\nprobe\n## Validation\nbreadth: smallest\n",
            encoding="utf-8",
        )
        spawn = parser.parse_args([
            "spawn", "--id", "seat-handoff", "--brief", str(self.brief),
            "--cwd", str(self.workspace), "--why", "seat handoff probe",
            "--runs-dir", str(self.runs), "--agent", "codex", "--model", "gpt-6.1-sol",
            "--group", "smoke", "--ticket", "example/repo#377",
            "--title", "Probe", "--no-guard", "--no-reply-contract", "--foreground",
        ])
        with (mock.patch.dict(os.environ, env, clear=False),
              mock.patch("agy_task.agent_config.get_agent_limits", return_value=limits),
              self.assertRaises(SystemExit) as spawned):
            cli.cmd_spawn(spawn)
        self.assertEqual(spawned.exception.code, 0)
        run_json = self.runs / "seat-handoff" / "run.json"
        self.assertEqual(json.loads(run_json.read_text(encoding="utf-8"))["account"], refs["A"])
        self.record.unlink(missing_ok=True)
        self.brief.write_text("## Why\nRESUME_ONE\n", encoding="utf-8")
        resumed = parser.parse_args([
            "resume", "--id", "seat-handoff", "--brief", str(self.brief),
            "--runs-dir", str(self.runs), "--why", "seat handoff resume",
            "--no-guard", "--no-reply-contract", "--foreground",
        ])
        with (mock.patch.dict(os.environ, env, clear=False),
              mock.patch("agy_task.agent_config.get_agent_limits", return_value=limits),
              self.assertRaises(SystemExit) as handoff_exit):
            cli.cmd_resume(resumed)
        self.assertEqual(handoff_exit.exception.code, 0)
        meta = json.loads(run_json.read_text(encoding="utf-8"))
        self.assertEqual(meta["account"], refs["B"])
        self.assertEqual(len(meta["seat_handoffs"]), 1)
        self.assertEqual(meta["seat_handoffs"][0]["from"], refs["A"])
        self.assertEqual(meta["seat_handoffs"][0]["to"], refs["B"])
        records = [json.loads(line) for line in self.record.read_text(encoding="utf-8").splitlines()]
        self.assertEqual([item["seat"] for item in records], ["A", "B"])
        self.assertTrue(records[0]["resume"])
        self.assertFalse(records[1]["resume"])
        prompt = bytes.fromhex(records[1]["stdin_hex"]).decode("utf-8")
        self.assertIn("BRIEF_ONE", prompt)
        self.assertIn("上一轮出错且没有回复", prompt)
        self.assertIn("RESUME_ONE", prompt)

    def test_spawn_tier_light_relay_retry_keeps_profile_and_session(self):
        fake = create_fake_codex_script(self.tmp / "tier_bin" / "fake_codex.py")
        fake.write_text(fake.read_text(encoding="utf-8").replace(
            'if os.environ.get("FAKE_CODEX_QUOTA_FIRST")',
            'if mode == "tier_retry" and count == 0:\n'
            '    print(json.dumps({"type": "thread.started", "thread_id": thread_id}), flush=True)\n'
            '    print(json.dumps({"type": "item.completed", "item": {"id": "i1", "type": "agent_message", "text": "step 1"}}), flush=True)\n'
            '    sys.stderr.write("transient error\\n")\n'
            '    sys.exit(23)\n'
            'if mode == "tier_retry" and "resume" not in args:\n'
            '    sys.stderr.write("must resume prior session\\n")\n'
            '    sys.exit(23)\n'
            'if os.environ.get("FAKE_CODEX_QUOTA_FIRST")',
            1,
        ), encoding="utf-8")
        self._accounts([("a@example.com", "ws-1", 100, None)])
        env = self._env(CODEX_BIN=f"{sys.executable} {fake}", FAKE_CODEX_MODE="tier_retry")
        parser = cli.build_parser()
        args = parser.parse_args([
            "spawn", "--id", "tier-relay-retry", "--brief", str(self.brief),
            "--cwd", str(self.workspace), "--why", "tier retry keeps relay profile",
            "--runs-dir", str(self.runs), "--agent", "codex", "--group", "smoke", "--tier", "轻",
            "--foreground",
        ])
        with mock.patch.dict(os.environ, env, clear=False), self.assertRaises(SystemExit) as exited:
            cli.cmd_spawn(args)
        self.assertEqual(exited.exception.code, 0)
        records = self._records()
        self.assertEqual(len(records), 2)
        self.assertEqual(records[0]["args"][:2], ["-p", "p-test"])
        self.assertEqual(records[1]["args"][:2], ["-p", "p-test"])
        self.assertIn("resume", records[1]["args"])
        self.assertIn("thread-t5", records[1]["args"])


class RelayLocalConfigTest(unittest.TestCase):
    """RelayReservation.pick uses the real profile resolver, not a second fallback."""

    def setUp(self):
        import tempfile
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.root = Path(holder.name)
        self.runs = self.root / "runs"
        self.runs.mkdir()
        self.home = self.root / "home"
        self.home.mkdir()
        self.codex_home = self.root / "codex"
        self.codex_home.mkdir()

    def local(self, profiles):
        config_dir = self.home / ".config" / "compass"
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / "local.json").write_text(json.dumps({
            "schema_version": 1,
            "agents": {"codex": {"profiles": profiles, "max_per_profile": 2}},
        }), encoding="utf-8")

    def legacy(self, profiles):
        (self.codex_home / "failover.toml").write_text(
            f"fallback_profiles = {json.dumps(profiles)}\n", encoding="utf-8")

    def pick(self, **env):
        base = {"HOME": str(self.home), "CODEX_HOME": str(self.codex_home),
                "CODING_COMPASS_TEST": "1", "CODEX_FAILOVER": "0"}
        base.update(env)
        with mock.patch.dict(os.environ, base, clear=False):
            if "CODEX_FAILOVER_FALLBACK_PROFILES" not in env:
                os.environ.pop("CODEX_FAILOVER_FALLBACK_PROFILES", None)
            return concurrency.RelayReservation(self.runs, "relay-test").pick()

    def test_local_list_beats_legacy_file(self):
        self.local(["local-a"])
        self.legacy(["legacy-a"])
        self.assertEqual(self.pick(), "local-a")

    def test_explicit_empty_local_list_never_picks_legacy_profile(self):
        self.local([])
        self.legacy(["legacy-a"])
        self.assertIsNone(self.pick())

    def test_legacy_list_is_used_only_without_local_declaration(self):
        self.legacy(["legacy-a"])
        self.assertEqual(self.pick(), "legacy-a")

    def test_environment_override_reaches_relay_picker(self):
        self.local(["local-a"])
        self.assertEqual(self.pick(CODEX_FAILOVER_FALLBACK_PROFILES="env-a"), "env-a")

    def test_relay_reservation_reads_profile_weights_from_failover_toml(self):
        from collections import Counter

        (self.codex_home / "failover.toml").write_text(
            'enabled = true\n'
            'fallback_profiles = ["t1", "t2", "s1", "s2"]\n'
            '[profile_weights]\n'
            's1 = 2\n'
            's2 = 2\n',
            encoding="utf-8",
        )
        picks = []
        base = {"HOME": str(self.home), "CODEX_HOME": str(self.codex_home),
                "CODING_COMPASS_TEST": "1", "CODEX_FAILOVER": "0"}
        with mock.patch.dict(os.environ, base, clear=False):
            os.environ.pop("CODEX_FAILOVER_FALLBACK_PROFILES", None)
            for idx in range(6):
                res = concurrency.RelayReservation(self.runs, f"wt-{idx}")
                picks.append(res.pick())
                res.release()
        self.assertEqual(Counter(picks), Counter({"t1": 1, "t2": 1, "s1": 2, "s2": 2}))


if __name__ == "__main__":
    unittest.main()
