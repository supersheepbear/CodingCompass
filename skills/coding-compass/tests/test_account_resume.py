import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

try:
    from .helpers import spawn_cmd
except ImportError:
    from helpers import spawn_cmd

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
TESTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from agy_task.accounts import is_quota_exhausted
from helpers import create_fake_agy, create_fake_aswap, enable_aswap_config, with_model_pins, slow
from model_config_fixtures import build_model_config

VALID_BRIEF = (
    "## Goal\nResume Quota Test\n## Current state\nInit\n"
    "## Completion criteria\n- ok\n## Validation\nbreadth: smallest\n"
)


class TestQuotaExhaustedSignals(unittest.TestCase):
    def test_exit_0_with_stale_result_error_is_not_exhausted(self):
        # Even if result_payload has quota error, exit 0 + empty stderr -> False
        exhausted = is_quota_exhausted(
            status="ERROR",
            exit_code=0,
            error_msg=None,
            stderr_text="",
            result_payload={"error": "Individual quota reached. Resets in 29m."},
        )
        self.assertFalse(exhausted)

    def test_exit_1_with_stderr_quota_is_exhausted(self):
        exhausted = is_quota_exhausted(
            status="ERROR",
            exit_code=1,
            error_msg=None,
            stderr_text="429 RESOURCE_EXHAUSTED: quota exceeded for model",
            result_payload={"error": "RESOURCE_EXHAUSTED"},
        )
        self.assertTrue(exhausted)

    def test_exit_1_with_bare_429_is_not_exhausted(self):
        exhausted = is_quota_exhausted(
            status="ERROR",
            exit_code=1,
            error_msg=None,
            stderr_text="HTTP 429 Too Many Requests: rate limit",
            result_payload={"error": "HTTP 429 Too Many Requests"},
        )
        self.assertFalse(exhausted)

    def test_exit_1_uses_current_structured_quota_error_without_stderr_quota(self):
        # result_payload belongs to this turn; explicit diagnostics are quota evidence.
        exhausted = is_quota_exhausted(
            status="ERROR",
            exit_code=1,
            error_msg=None,
            stderr_text="SyntaxError: invalid syntax",
            result_payload={"error": "Individual quota reached"},
        )
        self.assertTrue(exhausted)


@slow
class TestResumedTurnAccountFailover(unittest.TestCase):
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_resume_quota_"))
        self.runs_dir = self.temp_dir / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.workspace = self.temp_dir / "workspace"
        self.workspace.mkdir(parents=True, exist_ok=True)
        self.orig_env = os.environ.copy()

        self.home = self.temp_dir / "home"
        (self.home / ".config" / "compass").mkdir(parents=True, exist_ok=True)
        (self.home / ".config" / "compass" / "local.json").write_text(json.dumps({
            "schema_version": 1,
            "accounts": {"premium_accounts": ["paid-main@example.test", "paid-alt@example.test"]},
        }), encoding="utf-8")
        os.environ["HOME"] = str(self.home)

        self.aswap_state_file = self.temp_dir / "aswap_state.json"
        self.aswap_log_file = self.temp_dir / "aswap_log.json"
        self.agy_log_file = self.temp_dir / "agy_log.json"

        self._set_aswap_state(
            managed=True,
            email="acct1@example.com",
            next_email="acct2@example.com",
            next_managed=True,
        )

        self.fake_aswap = create_fake_aswap(
            self.temp_dir / "fake_aswap.py",
            self.aswap_state_file,
            self.aswap_log_file,
        )
        self.fake_agy = self._create_custom_fake_agy(self.temp_dir / "fake_agy.py")

        os.environ["AGY_TASK_AGENTS_CONFIG"] = str(enable_aswap_config(self.temp_dir))
        os.environ["AGY_TASK_ASWAP"] = str(self.fake_aswap)
        os.environ["AGY_BIN"] = str(self.fake_agy)
        os.environ["FAKE_AGY_LOG_FILE"] = str(self.agy_log_file)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.orig_env)
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def _set_aswap_state(self, **kwargs):
        data = {}
        if self.aswap_state_file.exists():
            try:
                data = json.loads(self.aswap_state_file.read_text(encoding="utf-8"))
            except Exception:
                pass
        data.update(kwargs)
        if "accounts" not in kwargs:
            emails = [data.get(key) for key in ("email", "next_email", "next_next_email")]
            data["accounts"] = [{"email": email, "managed": True, "usageStatus": "ok"}
                                for email in dict.fromkeys(emails) if email]
        self.aswap_state_file.write_text(json.dumps({**data, "accounts": with_model_pins(data["accounts"])}), encoding="utf-8")

    def _create_custom_fake_agy(self, dest: Path) -> Path:
        # Turn 1: exit 1, quota error in stderr and result
        # Turn 2: exit 0, empty stderr, but result repeats old quota error
        script = """import sys, json, os
from pathlib import Path

args = sys.argv[1:]
conv_id = "conv-custom-1"
for i, a in enumerate(args):
    if a == "--conversation" and i + 1 < len(args):
        conv_id = args[i + 1]

env_log = os.environ.get("FAKE_AGY_LOG_FILE")
logs = []
if env_log and Path(env_log).exists():
    try:
        logs = json.loads(Path(env_log).read_text(encoding="utf-8"))
    except Exception:
        pass
logs.append(args)
if env_log:
    Path(env_log).write_text(json.dumps(logs), encoding="utf-8")

call_count = len(logs)
print(json.dumps({"event": "init", "conversation_id": conv_id}))

if call_count == 1:
    sys.stderr.write("429 RESOURCE_EXHAUSTED: Individual quota reached\\n")
    print(json.dumps({
        "event": "result",
        "result": {
            "conversation_id": conv_id,
            "status": "ERROR",
            "error": "Individual quota reached. Resets in 29m.",
        }
    }))
    sys.exit(1)
else:
    # Resumed turn: exit 0, empty stderr, repeating stale error in result event
    print(json.dumps({
        "event": "result",
        "result": {
            "conversation_id": conv_id,
            "status": "ERROR",
            "error": "Individual quota reached. Resets in 29m.",
            "response": "## Receipt\\nCompleted\\n## Summary for humans\\nAsked: x\\nDid: y\\nResult: z\\nLeft: none",
        }
    }))
    sys.exit(0)
"""
        dest.write_text(script, encoding="utf-8")
        return dest

    def test_resumed_turn_repeating_quota_does_not_switch(self):
        brief = self.workspace / "brief.md"
        brief.write_text(VALID_BRIEF, encoding="utf-8")

        res = subprocess.run(
            spawn_cmd(
                model="gemini-3.8-flash-medium",
                id='worker-resume-repeat-quota',
                brief=brief,
                cwd=self.workspace,
                runs_dir=self.runs_dir,
                why='test repeat quota resume',
                group='smoke',
            ),
            capture_output=True,
            text=True,
            env=os.environ,
        )
        self.assertEqual(res.returncode, 0, f"Expected returncode 0, got {res.returncode}: {res.stderr}\n{res.stdout}")

        # Check aswap switches: only 1 switch (after turn 1)
        aswap_logs = json.loads(self.aswap_log_file.read_text(encoding="utf-8"))
        switch_cmds = [cmd for cmd in aswap_logs if cmd[0] == ("switch" if os.name == "nt" else "run")]
        if os.name != "nt":
            switch_cmds = switch_cmds[1:]
        self.assertEqual(len(switch_cmds), 1, f"Expected 1 switch, got {len(switch_cmds)}")

        # Check turns: only 2 turns (turn 1 error, turn 2 success)
        run_folder = self.runs_dir / "worker-resume-repeat-quota"
        t1_res = json.loads((run_folder / "turns" / "001" / "result.json").read_text(encoding="utf-8"))
        t2_res = json.loads((run_folder / "turns" / "002" / "result.json").read_text(encoding="utf-8"))
        top_res = json.loads((run_folder / "result.json").read_text(encoding="utf-8"))

        self.assertEqual(t1_res.get("status"), "ERROR")
        self.assertEqual(t2_res.get("status"), "SUCCESS")
        self.assertEqual(top_res.get("status"), "SUCCESS")


@slow
class TestAgyDirectExecution(unittest.TestCase):
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_agy_direct_"))
        self.runs_dir = self.temp_dir / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.workspace = self.temp_dir / "workspace"
        self.workspace.mkdir(parents=True, exist_ok=True)
        self.home = self.temp_dir / "home"
        (self.home / ".config" / "compass").mkdir(parents=True, exist_ok=True)
        (self.home / ".config" / "compass" / "local.json").write_text(json.dumps({
            "schema_version": 1,
            "accounts": {"premium_accounts": ["paid-main@example.test", "paid-alt@example.test"]},
        }), encoding="utf-8")
        self.orig_env = os.environ.copy()
        os.environ["HOME"] = str(self.home)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.orig_env)
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_agy_runs_directly_and_falls_back_on_quota_without_aswap(self):
        fake_agy = self.temp_dir / "fake_agy.py"
        fake_agy.write_text(
            "import json, sys\n"
            "args = sys.argv[1:]\n"
            "model = args[args.index('--model') + 1]\n"
            "print(json.dumps({'event': 'init', 'conversation_id': 'cid-' + model}))\n"
            "if model == 'primary-high':\n"
            "    print(json.dumps({'event': 'result', 'result': {'status': 'ERROR', 'error': 'quota exceeded'}}))\n"
            "    sys.exit(1)\n"
            "print(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'response': 'done'}}))\n"
            "sys.exit(0)\n",
            encoding="utf-8",
        )
        config = build_model_config()
        m = {
            "channel": "test", "effort": "high", "role": "worker", "bench": "test",
            "task_roles": ["worker", "worker_hard"], "review_class": "none",
            "review_identity": None, "executor_note_roles": [], "network": True,
            "account_tier": "cheap", "anonymous_tokens": ["test"],
        }
        config["roles"]["worker"] = "agy/primary-high"
        config["roles"]["fallback_workers"] = ["agy/backup-high"]
        config["task_fallbacks"]["worker"] = ["agy/backup-high"]
        config["task_fallbacks"]["worker_hard"] = ["agy/backup-high"]
        config["agents"]["agy"].update(max_parallel=12, max_per_account=3)
        config["agents"]["agy"]["models"].update(
            {"primary-high": dict(m), "backup-high": dict(m)}
        )
        cfg = self.temp_dir / "agents.json"
        cfg.write_text(json.dumps(config), encoding="utf-8")

        brief = self.workspace / "brief.md"
        brief.write_text(VALID_BRIEF, encoding="utf-8")
        env = {**os.environ, "AGY_BIN": str(fake_agy), "AGY_TASK_AGENTS_CONFIG": str(cfg), "AGY_TASK_ASWAP": "/nonexistent/aswap"}
        res = subprocess.run(
            spawn_cmd(model="primary-high", id="direct-fb", brief=brief, cwd=self.workspace,
                      runs_dir=self.runs_dir, why="test direct agy fallback", group="smoke", task_role="worker"),
            capture_output=True, text=True, env=env,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        run_data = json.loads((self.runs_dir / "direct-fb" / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(run_data["model"], "backup-high")
        self.assertEqual(run_data["quota_fallbacks"][0]["from_model"], "primary-high")

    def test_default_use_aswap_false_only_picks_best_account(self):
        aswap_state = self.temp_dir / "aswap_state.json"
        aswap_log = self.temp_dir / "aswap_log.json"
        acct = "paid-main@example.test"
        aswap_state.write_text(json.dumps({"managed": True, "email": acct, "accounts": [
            {"number": 1, "email": acct, "active": True, "usage": {"gemini-5h": {"usedPct": 0}}}]}), encoding="utf-8")
        fake_aswap = create_fake_aswap(self.temp_dir / "fake_aswap.py", aswap_state, aswap_log)
        fake_agy = create_fake_agy(self.temp_dir / "fake_agy.py")
        brief = self.workspace / "brief.md"
        brief.write_text(VALID_BRIEF, encoding="utf-8")
        env = {**os.environ, "AGY_BIN": str(fake_agy), "AGY_TASK_ASWAP": str(fake_aswap)}
        env.pop("AGY_TASK_AGENTS_CONFIG", None)

        pref = subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "agy-task.py"), "preflight", "--runs-dir", str(self.runs_dir)],
            capture_output=True, text=True, env=env,
        )
        self.assertEqual(pref.returncode, 0, pref.stderr)
        res = subprocess.run(
            spawn_cmd(id="default-direct", brief=brief, cwd=self.workspace,
                      runs_dir=self.runs_dir, why="guard default direct agy", group="smoke"),
            capture_output=True, text=True, env=env,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn(f"pick-best: using {acct}", res.stderr)
        run_folder = self.runs_dir / "default-direct"
        self.assertEqual(json.loads((run_folder / "run.json").read_text(encoding="utf-8")).get("account"), acct)
        self.assertEqual(json.loads((run_folder / "result.json").read_text(encoding="utf-8")).get("account"), acct)
        self.assertEqual(
            json.loads((run_folder / "turns" / "001" / "result.json").read_text(encoding="utf-8")).get("account"),
            acct,
        )
        calls = json.loads(aswap_log.read_text(encoding="utf-8")) if aswap_log.exists() else []
        self.assertTrue(all(c[0] == "list" for c in calls), f"use_aswap false may only list accounts: {calls}")

    def test_two_running_agy_tasks_spread_new_spawn_to_other_account_and_record_account(self):
        for rid in ("busy-run-1", "busy-run-2"):
            rdir = self.runs_dir / rid
            tdir = rdir / "turns" / "001"
            tdir.mkdir(parents=True, exist_ok=True)
            (rdir / "run.json").write_text(json.dumps({
                "run_id": rid, "agent": "agy", "backend": "agy",
                "latest_status": "RUNNING", "turn_count": 1, "account": "cheap-a@x",
            }), encoding="utf-8")
            (tdir / "pid").write_text(f"{os.getpid()}\n", encoding="utf-8")

        aswap_state = self.temp_dir / "aswap_spread_state.json"
        aswap_log = self.temp_dir / "aswap_spread_log.json"
        aswap_state.write_text(json.dumps({
            "managed": True,
            "email": "cheap-a@x",
            "accounts": [
                {"number": 1, "email": "cheap-a@x", "active": True,
                 "usage": {"gemini-5h": {"usedPct": 0}, "gemini-weekly": {"usedPct": 0}}},
                {"number": 2, "email": "cheap-b@x", "active": False,
                 "usage": {"gemini-5h": {"usedPct": 10}, "gemini-weekly": {"usedPct": 0}}},
            ],
        }), encoding="utf-8")
        fake_aswap = self.temp_dir / "fake_aswap_num.py"
        fake_aswap.write_text(
            "import json, sys\n"
            "from pathlib import Path\n"
            f"state_file = Path(r'{aswap_state.resolve()}')\n"
            f"log_file = Path(r'{aswap_log.resolve()}')\n"
            "args = sys.argv[1:]\n"
            "logs = json.loads(log_file.read_text(encoding='utf-8')) if log_file.exists() else []\n"
            "logs.append(args)\n"
            "log_file.write_text(json.dumps(logs), encoding='utf-8')\n"
            "state = json.loads(state_file.read_text(encoding='utf-8'))\n"
            "if args and args[0] == 'list':\n"
            "    print(json.dumps({'accounts': state['accounts']}))\n"
            "elif args and args[0] == 'status':\n"
            "    print(json.dumps({'managed': state['managed'], 'email': state['email']}))\n"
            "elif args and args[0] == 'switch':\n"
            "    target = next(a for a in state['accounts'] if str(a['number']) == str(args[1]))\n"
            "    for a in state['accounts']:\n"
            "        a['active'] = (a['number'] == target['number'])\n"
            "    state['email'] = target['email']\n"
            "    state_file.write_text(json.dumps(state), encoding='utf-8')\n",
            encoding="utf-8",
        )
        fake_agy = create_fake_agy(self.temp_dir / "fake_agy.py")
        brief = self.workspace / "brief.md"
        brief.write_text(VALID_BRIEF, encoding="utf-8")
        env = {**os.environ, "AGY_BIN": str(fake_agy), "AGY_TASK_ASWAP": str(fake_aswap)}
        env.pop("AGY_TASK_AGENTS_CONFIG", None)

        res = subprocess.run(
            spawn_cmd(model="gemini-4-hydrogen-high", id="spread-new", brief=brief, cwd=self.workspace,
                      runs_dir=self.runs_dir, why="test running agy spread", group="smoke"),
            capture_output=True, text=True, env=env,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("pick-best: using cheap-b@x", res.stderr)
        run_folder = self.runs_dir / "spread-new"
        self.assertEqual(json.loads((run_folder / "run.json").read_text(encoding="utf-8")).get("account"), "cheap-b@x")
        self.assertEqual(json.loads((run_folder / "result.json").read_text(encoding="utf-8")).get("account"), "cheap-b@x")
        self.assertEqual(
            json.loads((run_folder / "turns" / "001" / "result.json").read_text(encoding="utf-8")).get("account"),
            "cheap-b@x",
        )
        calls = json.loads(aswap_log.read_text(encoding="utf-8"))
        self.assertIn(["switch", "2"], calls)

    def test_agy_build_cmd_picks_account_on_every_start_with_aswap_off(self):
        from unittest import mock
        from agy_task.backends.agy import AgyBackend
        be = AgyBackend()
        be.no_account_check = True  # what runner sets whenever use_aswap is off
        args = dict(prompt="p", json_schema_file=None, timeout_sec=None, model="m", effort=None,
                    cwd=self.workspace, run_dir=self.runs_dir, turn_dir=self.runs_dir)
        with mock.patch("agy_task.backends.agy.is_aswap_enabled", return_value=False), \
                mock.patch("agy_task.accounts.pick_best_account") as pick:
            be.build_cmd(current_cid=None, **args)
            pick.assert_called_once()
            be.build_cmd(current_cid="abc", **args)  # resume re-picks within the model's tier
            self.assertEqual(pick.call_args_list, [mock.call("m"), mock.call("m")])

    def test_pick_best_account_switches_to_most_quota_and_skips_held_out(self):
        import io
        from unittest import mock
        from agy_task import accounts

        def row(n, email, g5, active=False, g7=0, **extra):
            return {"number": n, "email": email, "active": active, **extra,
                    "usage": {"gemini-5h": {"usedPct": g5}, "gemini-weekly": {"usedPct": g7}, "3p-5h": {"usedPct": 0}}}

        listing = {"accounts": [row(2, "paid-main@example.test", 19, active=True),
                                row(13, "paid-alt@example.test", 5), row(3, "cheap-a@x", 40),
                                row(4, "cheap-b@x", 10), row(5, "cheap-c@x", 0, disabled=True),
                                row(6, "cheap-d@x", 0, limitedUntil="2099-01-01T00:00:00Z")]}

        def pick(model, data=listing, ok=True, runs_dir=None, exclude_run_id=None):
            runs_dir = self.runs_dir if runs_dir is None else runs_dir
            err_buf = io.StringIO()
            with mock.patch.object(accounts, "get_aswap_cmd", return_value=["aswap"]), \
                    mock.patch.object(accounts, "query_aswap_list", return_value=(ok, data, "boom")), \
                    mock.patch.object(accounts, "perform_aswap_switch", return_value=(True, "x@y")) as sw, \
                    mock.patch("sys.stderr", err_buf):
                chosen = accounts.pick_best_account(model, runs_dir=runs_dir, exclude_run_id=exclude_run_id)
            return [c.args[0] for c in sw.call_args_list], err_buf.getvalue(), chosen

        self.assertEqual(pick("gemini-4-neon-high")[0], [13])  # premium tier only
        self.assertEqual(pick("gemini-4-hydrogen-high")[0], [4])  # cheap tier only
        listing["accounts"][0] = row(2, "paid-main@example.test", 5, active=True)
        switched, err, chosen = pick("gemini-4-neon-high")
        self.assertEqual(switched, [])  # tie: the current login stays
        self.assertEqual(chosen, "paid-main@example.test")
        self.assertIn("pick-best: using paid-main@example.test", err)

        # Cheap accounts skip 5h >= 80% or 7d >= 98%; 5h = 79% and 7d = 97.9% remain usable
        near_full = {"accounts": [
            row(2, "paid-main@example.test", 10),
            row(3, "cheap-5h-85@x", 85.0, active=True),
            row(4, "cheap-7d-98@x", 5, g7=98.0),
            row(7, "cheap-5h-80@x", 80.0),
            row(8, "cheap-5h-79@x", 79.0, g7=50),
        ]}
        self.assertEqual(pick("gemini-4-hydrogen-high", near_full)[0], [8])
        cheap_7d_ok = {"accounts": [
            row(2, "paid-main@example.test", 10),
            row(3, "cheap-5h-85@x", 85.0, active=True),
            row(4, "cheap-7d-98@x", 5, g7=98.0),
            row(9, "cheap-7d-979@x", 10, g7=97.9),
        ]}
        self.assertEqual(pick("gemini-4-hydrogen-high", cheap_7d_ok)[0], [9])

        # All cheap accounts unusable (5h >= 80%, 7d >= 98%, or disabled) -> Hydrogen falls back to best premium (still 98% cap)
        all_cheap_full = {"accounts": [
            row(2, "paid-main@example.test", 97.9),
            row(13, "paid-alt@example.test", 85.0),
            row(3, "cheap-5h-85@x", 85.0, active=True),
            row(4, "cheap-7d-98@x", 10, g7=98.0),
            row(5, "cheap-dis@x", 0, disabled=True),
        ]}
        switched, err, _ = pick("gemini-4-hydrogen-high", all_cheap_full)
        self.assertEqual(switched, [13])
        self.assertIn("premium", err.lower())
        # Neon also keeps the 98% cap for premium accounts (85% is still usable)
        self.assertEqual(pick("gemini-4-neon-high", all_cheap_full)[0], [13])

        # Fallback to already-active premium account still logs to stderr without switching
        active_premium_fb = {"accounts": [
            row(2, "paid-main@example.test", 5, active=True),
            row(3, "cheap-996@x", 99.6),
        ]}
        switched, err, chosen = pick("gemini-4-hydrogen-high", active_premium_fb)
        self.assertEqual(switched, [])
        self.assertEqual(chosen, "paid-main@example.test")
        self.assertIn("premium", err.lower())
        self.assertIn("pick-best: using paid-main@example.test", err)

        # Two live RUNNING agy tasks on A (+40pp each -> 80% >= 80% skipped) push new task to B
        spread_runs = self.temp_dir / "spread_runs"
        for rid, status, agent, acct, pid_val, finished in (
            ("live-1", "RUNNING", "agy", "cheap-a@x", os.getpid(), False),
            ("live-2", "RUNNING", "agy", "cheap-a@x", os.getpid(), False),
            ("dead-1", "RUNNING", "agy", "cheap-b@x", 99999999, False),
            ("done-1", "RUNNING", "agy", "cheap-b@x", os.getpid(), True),
            ("codex-1", "RUNNING", "codex", "cheap-b@x", os.getpid(), False),
        ):
            rdir = spread_runs / rid
            tdir = rdir / "turns" / "001"
            tdir.mkdir(parents=True, exist_ok=True)
            (rdir / "run.json").write_text(json.dumps({
                "run_id": rid, "agent": agent, "backend": agent,
                "latest_status": status, "turn_count": 1, "account": acct,
            }), encoding="utf-8")
            (tdir / "pid").write_text(f"{pid_val}\n", encoding="utf-8")
            if finished:
                (tdir / "result.json").write_text(json.dumps({"status": "SUCCESS"}), encoding="utf-8")

        spread_listing = {"accounts": [
            row(2, "paid-main@example.test", 5),
            row(3, "cheap-a@x", 0.0, active=True),
            row(4, "cheap-b@x", 50.0),
        ]}
        switched, err, _ = pick("gemini-4-hydrogen-high", spread_listing, runs_dir=spread_runs)
        self.assertEqual(switched, [4])
        self.assertIn("pick-best: using x@y", err)
        # Resuming live-1 excludes itself, so cheap-a@x only has 1 other live task (40% < 50%)
        switched, err, chosen = pick("gemini-4-hydrogen-high", spread_listing, runs_dir=spread_runs, exclude_run_id="live-1")
        self.assertEqual(switched, [])
        self.assertEqual(chosen, "cheap-a@x")
        self.assertIn("pick-best: using cheap-a@x", err)

        # Neon never borrows cheap accounts even when premium accounts are unusable or absent
        only_cheap = {"accounts": [row(3, "cheap-a@x", 0), row(2, "paid-main@example.test", 98.0)]}
        with self.assertRaises(RuntimeError):
            pick("gemini-4-neon-high", only_cheap)

        # Both tiers unusable raises for Hydrogen as well
        both_full = {"accounts": [row(2, "paid-main@example.test", 98.0), row(3, "cheap-a@x", 99.6)]}
        with self.assertRaises(RuntimeError):
            pick("gemini-4-hydrogen-high", both_full)

        with self.assertRaises(RuntimeError):
            pick("gemini-4-neon-high", ok=False)


if __name__ == "__main__":
    unittest.main()
