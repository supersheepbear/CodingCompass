"""Tests for running-state checks and edge cases during tier retries."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

try:
    from .helpers import spawn_cmd, slow
except ImportError:
    from helpers import spawn_cmd, slow

AGY_TASK_PY = SCRIPTS_DIR / "agy-task.py"

FAKE_AGY_OBSERVER_SCRIPT = """import json
import os
from pathlib import Path
import sys

args = sys.argv[1:]
conv_id = None
if "--conversation" in args:
    idx = args.index("--conversation")
    if idx + 1 < len(args):
        conv_id = args[idx + 1]

prompt = ""
if "-p" in args:
    idx = args.index("-p")
    if idx + 1 < len(args):
        prompt = args[idx + 1]

effort = None
if "--effort" in args:
    idx = args.index("--effort")
    if idx + 1 < len(args):
        effort = args[idx + 1]

log_file = Path(os.environ["FAKE_AGY_LOG"])
entries = []
if log_file.is_file():
    try:
        entries = json.loads(log_file.read_text(encoding="utf-8"))
    except Exception:
        entries = []

call_index = len(entries) + 1

# If running state check requested, inspect run.json during execution
run_json_path = os.environ.get("TARGET_RUN_JSON")
run_json_state = None
if run_json_path and Path(run_json_path).is_file():
    try:
        run_json_state = json.loads(Path(run_json_path).read_text(encoding="utf-8"))
    except Exception:
        pass

assigned_cid = conv_id or f"conv-obs-{call_index}"
# Check if call 1 should withhold conversation_id
withhold_cid = os.environ.get("WITHHOLD_CID_CALL_1") == "1" and call_index == 1
if withhold_cid:
    assigned_cid = None

entries.append({
    "call_index": call_index,
    "effort": effort,
    "prompt": prompt,
    "conversation_id": assigned_cid,
    "run_json_snapshot": run_json_state,
})
log_file.write_text(json.dumps(entries, indent=2), encoding="utf-8")

if assigned_cid:
    print(json.dumps({"event": "init", "conversation_id": assigned_cid}))

fail_on_call = os.environ.get("FAIL_ON_CALL", "1").split(",")
if str(call_index) in fail_on_call:
    print(json.dumps({
        "event": "result",
        "result": {
            "conversation_id": assigned_cid,
            "status": "FAILED",
            "response": f"Call {call_index} failed",
            "duration_seconds": 0.1,
            "num_turns": 1,
            "usage": {"total_tokens": 10}
        }
    }))
    sys.exit(1)
else:
    print(json.dumps({
        "event": "result",
        "result": {
            "conversation_id": assigned_cid,
            "status": "SUCCESS",
            "response": f"Call {call_index} succeeded",
            "duration_seconds": 0.1,
            "num_turns": 1,
            "usage": {"total_tokens": 10}
        }
    }))
    sys.exit(0)
"""


class TestTierLaunchFailures(unittest.TestCase):
    @slow
    def test_launch_errors_stop_once_and_leave_recoverable_error_state(self):
        from agy_task.backends.agy import AgyBackend
        from agy_task.runner import run_headless_agy

        for failure in ("build", "process", "cli"):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                backend = AgyBackend()
                build_error = ValueError("cannot resolve launcher") if failure == "build" else None
                process_error = OSError("[WinError 193] invalid application") if failure == "process" else None
                with mock.patch("agy_task.runner.get_backend", return_value=backend), \
                     mock.patch.object(backend, "build_cmd", side_effect=build_error, return_value=["fake-agy"]) as build, \
                     mock.patch("agy_task.runner._execute_turn_proc", side_effect=process_error,
                                return_value=(1, False, None, "unknown option")) as execute, \
                     mock.patch("agy_task.runner.get_git_info", return_value=(None, None, None)), \
                     mock.patch("agy_task.runner.handle_quota_exhaustion") as fallback:
                    rc = run_headless_agy("launch", "original prompt", root, runs_dir=root / "runs",
                                          agent="agy", tier="轻", effort="medium", guard=False,
                                          no_account_check=True)
                self.assertEqual(rc, 1)
                self.assertEqual(build.call_count, 1)
                self.assertEqual(execute.call_count, 0 if failure == "build" else 1)
                fallback.assert_not_called()
                run_dir = root / "runs/launch"
                data = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
                result = json.loads((run_dir / "result.json").read_text(encoding="utf-8"))
                summary = json.loads((run_dir / "summary.json").read_text(encoding="utf-8"))
                self.assertEqual(data["latest_status"], "ERROR")
                self.assertEqual(result["status"], "ERROR")
                self.assertEqual(summary["status"], "ERROR")
                self.assertEqual(data["turn_count"], 1)
                self.assertFalse(data.get("tier_retried"))
                self.assertFalse((run_dir / "turns/002").exists())


@slow
class TestTierRetryRunningState(unittest.TestCase):
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_tier_obs_"))
        self.runs_dir = self.temp_dir / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.workspace = self.temp_dir / "workspace"
        self.workspace.mkdir(parents=True, exist_ok=True)

        self.fake_agy = self.temp_dir / "fake_agy.py"
        self.fake_agy.write_text(FAKE_AGY_OBSERVER_SCRIPT, encoding="utf-8")
        self.log_file = self.temp_dir / "fake_agy_obs_log.json"

        self.orig_env = os.environ.copy()
        os.environ["AGY_BIN"] = str(self.fake_agy)
        os.environ["FAKE_AGY_LOG"] = str(self.log_file)
        os.environ["CODING_COMPASS_TEST"] = "1"
        os.environ["AGY_TASK_BRIEF_CHECK"] = "1"

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.orig_env)
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def _write_brief(self, extra: str = "") -> Path:
        p = self.workspace / "brief.md"
        content = (
            "## Goal\nDo running state task\n"
            "## Why\nTesting running state and size small mapping\n"
            "## Current state\nStarting from commit 463fb7b\n"
            + (f"{extra}\n" if extra else "")
            + "## Completion criteria\n- [ ] done\n"
            "## Validation\nbreadth: smallest\n"
        )
        p.write_text(content, encoding="utf-8")
        return p

    def test_size_small_alone_maps_to_qing_tier_and_medium_effort(self):
        """Specifying --size small without --tier or Tier: line maps to tier 轻 with medium effort."""
        brief_file = self._write_brief()
        os.environ["FAIL_ON_CALL"] = "1"  # Fail turn 1 to verify high retry

        run_id = "run-size-small-test"
        cmd = spawn_cmd(
                model="gemini-3.8-flash-medium",
            id=run_id,
            brief=brief_file,
            cwd=self.workspace,
            runs_dir=self.runs_dir,
            why='test size small alone mapping',
            size='small',
            no_account_check=True,
            no_guard=True,
            group='smoke',
        )
        res = subprocess.run(cmd, capture_output=True, text=True, env=os.environ.copy())
        self.assertEqual(res.returncode, 0, f"Spawn failed: {res.stderr}\n{res.stdout}")

        # Verify fake agy had 2 calls: call 1 with medium effort, call 2 with high effort
        calls = json.loads(self.log_file.read_text(encoding="utf-8"))
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]["effort"], "medium")
        self.assertEqual(calls[1]["effort"], "high")

        # Verify final run.json
        data = json.loads((self.runs_dir / run_id / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(data.get("tier"), "轻")
        self.assertEqual(data.get("effort"), "high")
        self.assertEqual(data.get("budget_sec"), 600)
        self.assertTrue(data.get("tier_retried"))

    def test_retry_preserves_conversation_id_in_running_state(self):
        """When turn 1 fails, turn 2 running state in run.json must preserve conversation_id."""
        brief_file = self._write_brief("Tier: 轻")
        run_id = "run-preserves-cid"
        os.environ["FAIL_ON_CALL"] = "1"
        os.environ["TARGET_RUN_JSON"] = str(self.runs_dir / run_id / "run.json")

        cmd = spawn_cmd(
                model="gemini-3.8-flash-medium",
            id=run_id,
            brief=brief_file,
            cwd=self.workspace,
            runs_dir=self.runs_dir,
            why='test running state cid preservation',
            no_account_check=True,
            no_guard=True,
            group='smoke',
        )
        res = subprocess.run(cmd, capture_output=True, text=True, env=os.environ.copy())
        self.assertEqual(res.returncode, 0, f"Spawn failed: {res.stderr}\n{res.stdout}")

        calls = json.loads(self.log_file.read_text(encoding="utf-8"))
        self.assertEqual(len(calls), 2)
        call2_snapshot = calls[1]["run_json_snapshot"]
        self.assertIsNotNone(call2_snapshot)
        # Verify run.json during turn 2 execution preserved conversation_id
        self.assertEqual(call2_snapshot.get("conversation_id"), "conv-obs-1")
        self.assertEqual(call2_snapshot.get("latest_status"), "RUNNING")
        self.assertEqual(call2_snapshot.get("effort"), "high")
        self.assertTrue(call2_snapshot.get("tier_retried"))

    def test_retry_without_conv_id_resends_original_task_prompt(self):
        """When turn 1 fails before producing a conversation_id, turn 2 receives original prompt."""
        brief_file = self._write_brief("Tier: 轻")
        run_id = "run-no-cid-retry"
        os.environ["FAIL_ON_CALL"] = "1"
        os.environ["WITHHOLD_CID_CALL_1"] = "1"

        cmd = spawn_cmd(
                model="gemini-3.8-flash-medium",
            id=run_id,
            brief=brief_file,
            cwd=self.workspace,
            runs_dir=self.runs_dir,
            why='test retry without cid prompt',
            no_account_check=True,
            no_guard=True,
            group='smoke',
        )
        res = subprocess.run(cmd, capture_output=True, text=True, env=os.environ.copy())
        self.assertEqual(res.returncode, 0, f"Spawn failed: {res.stderr}\n{res.stdout}")

        calls = json.loads(self.log_file.read_text(encoding="utf-8"))
        self.assertEqual(len(calls), 2)
        # Call 2 was started without conversation_id
        # Call 2 prompt should contain the full original task brief, NOT just generic continuation text
        call2_prompt = calls[1]["prompt"]
        self.assertIn("## Goal", call2_prompt)
        self.assertIn("Do running state task", call2_prompt)
        self.assertIn("463fb7b", call2_prompt)


class TestCommandCodeQuotaFallback(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / 'workspace'
        self.root.mkdir()
        self.runs = self.root.parent / 'runs'
        self.runs.mkdir()
        env = mock.patch.dict(os.environ, COMMANDCODE_BIN='fake-command-code')
        env.start()
        self.addCleanup(env.stop)

    @slow
    def test_quota_and_rate_limit_still_fall_back_without_task_output(self):
        from agy_task.runner import run_headless_agy
        for code in (5, 10):
            snapshots = []
            run_id = f'quota-{code}'

            def execute(**kwargs):
                processor = kwargs['processor']
                snapshots.append(json.loads((processor.run_dir / 'run.json').read_text(encoding='utf-8')))
                if len(snapshots) == 1:
                    return code, False, None, ''
                processor.result_data = {'status': 'SUCCESS', 'response': '## Receipt\nConclusion: completed\n'}
                return 0, False, None, ''

            with self.subTest(code=code), \
                 mock.patch('agy_task.runner._execute_turn_proc', side_effect=execute) as proc, \
                 mock.patch('agy_task.runner.get_git_info', return_value=(None, None, None)), \
                 mock.patch('agy_task.backends.commandcode.auto_commit'), \
                 mock.patch('agy_task.backends.agy._locate_agy_cmd', return_value=['fake-agy']), \
                 mock.patch('agy_task.fallback.iter_fallback_models',
                            side_effect=lambda *a, **kw: iter([('agy', 'fake-model', {'effort': ''})])), \
                 mock.patch('agy_task.fallback.record_decision'), \
                 mock.patch('agy_task.fallback.notify_if_enabled'):
                rc = run_headless_agy(run_id, 'prompt', self.root, runs_dir=self.runs,
                                      agent='commandcode', model='deepseek/deepseek-v4.1-flash',
                                      tier='轻', effort='high',
                                      guard=False, no_account_check=True)
            self.assertEqual(rc, 0)
            self.assertEqual(proc.call_count, 2)
            self.assertEqual([s['latest_status'] for s in snapshots], ['RUNNING', 'RUNNING'])
            self.assertEqual([s['agent'] for s in snapshots], ['commandcode', 'agy'])
            self.assertEqual(snapshots[1]['effort'], '')
            data = json.loads((self.runs / run_id / 'run.json').read_text(encoding='utf-8'))
            self.assertEqual(data['latest_status'], 'SUCCESS')
            self.assertEqual(data['turn_count'], 2)
            self.assertFalse(data.get('tier_retried'))
            self.assertEqual(len(data['quota_fallbacks']), 1)



if __name__ == "__main__":
    unittest.main()
