"""Tests for concurrent 'agy-task roundtable' seat startup and failure isolation."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

os.environ["CODING_COMPASS_TEST"] = "1"
os.environ.setdefault("AGY_TASK_BRIEF_CHECK", "0")

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from agy_task import main
from agy_task.quota_wait import host_process_state
from agy_task.repair_clock import collect_ticket_clocks
from agy_task.run_folders import is_pid_alive
from agy_task.stop import kill_process_tree
from agy_task.wait import check_run_done
from helpers import slow
from test_roundtable import create_fake_roundtable_pi_script
try:
    from .model_config_fixtures import build_model_config
except ImportError:
    from model_config_fixtures import build_model_config

AGY_TASK_PY = SCRIPTS_DIR / "agy-task.py"


def seat_config() -> dict:
    """Schema-2 synthetic config using only local fake agy/pi seats."""
    cfg = build_model_config()
    base = {
        "channel": "test", "effort": "medium", "role": "worker", "bench": "test",
        "task_roles": ["worker", "worker_hard", "roundtable"],
        "review_class": "executor", "review_identity": None,
        "executor_note_roles": [], "network": True,
        "account_tier": "premium", "anonymous_tokens": [],
    }
    agy_models = cfg["agents"]["agy"]["models"]
    for name in ("paid1", "paid2", "seat4"):
        agy_models[name] = dict(base)
    agy_models["paid1"].update(review_class="strong", review_identity="agy/paid1")
    pi_models = cfg["agents"]["pi"]["models"]
    pi_models["model-alpha"] = {
        **base, "effort": "high", "account_tier": None,
        "task_roles": ["roundtable", "investigation"],
    }
    cfg["roles"]["roundtable"] = ["agy/paid1", "agy/paid2", "pi/model-alpha", "agy/seat4"]
    cfg["roles"]["strong_models"] = sorted(set(cfg["roles"]["strong_models"]) | {"agy/paid1"})
    return cfg


class RoundtableSeatStartTest(unittest.TestCase):
    """Concurrent agy seats start beside other seats; a refused seat keeps its reason."""

    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_roundtable_seats_")).resolve()
        self.runs_dir = self.temp_dir / "runs"
        self.runs_dir.mkdir(parents=True)
        self.workspace_dir = self.temp_dir / "workspace"
        self.workspace_dir.mkdir(parents=True)
        self.question_file = self.temp_dir / "question.md"
        self.question_file.write_text("Should we cache in SQLite?", encoding="utf-8")

        self.config = self.temp_dir / "agents.json"
        self.config.write_text(json.dumps(seat_config()), encoding="utf-8")
        self.fake_agy = self.temp_dir / "bin" / "agy.py"
        self.fake_agy.parent.mkdir(parents=True, exist_ok=True)
        self.fake_agy.write_text(
            "import json, os, time\n"
            "print(json.dumps({'event': 'init', 'conversation_id': 'cid-%d' % os.getpid()}))\n"
            "time.sleep(0.2)\n"
            "print(json.dumps({'event': 'result', 'result': "
            "{'response': 'answer from ' + os.environ.get('AGY_SEAT', 'worker'), 'status': 'SUCCESS'}}))\n",
            encoding="utf-8")
        self.fake_pi = create_fake_roundtable_pi_script(self.temp_dir / "bin" / "fake_pi.py")

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_agy_seats_start_directly_with_roundtable_group(self):
        import io
        env = {
            "AGY_TASK_AGENTS_CONFIG": str(self.config),
            "AGY_BIN": str(self.fake_agy),
            "PI_BIN": f"{sys.executable} {self.fake_pi.resolve()}",
        }
        with mock.patch.dict(os.environ, env), mock.patch("sys.stdout", io.StringIO()):
            main([
                "roundtable", "--question", str(self.question_file), "--why", "seat start",
                "--id", "rt-seats", "--cwd", str(self.workspace_dir),
                "--runs-dir", str(self.runs_dir),
            ])

        rt_dir = self.runs_dir / "_roundtables" / "rt-seats"
        answers = (rt_dir / "answers.md").read_text(encoding="utf-8")
        for worker in ("rt-seats-r1-1-paid1", "rt-seats-r1-2-paid2", "rt-seats-r1-3-model-alpha", "rt-seats-r1-4-seat4"):
            with self.subTest(worker=worker):
                run_data = json.loads((self.runs_dir / worker / "run.json").read_text(encoding="utf-8"))
                self.assertEqual(run_data["group"], "roundtable")
                self.assertEqual(run_data["budget_sec"], 3600.0)
                self.assertNotIn("host_pid", run_data)
                self.assertNotIn("host_create_time", run_data)
                result = json.loads((self.runs_dir / worker / "result.json").read_text(encoding="utf-8"))
                self.assertEqual(result["status"], "SUCCESS")
                self.assertTrue(result["response"])
                self.assertIn("answer from", answers)

    def test_default_timeout_uses_60m_budget(self):
        import io
        observed_timeouts = []

        def fake_runner(**kwargs):
            observed_timeouts.append((kwargs.get("timeout_sec"), kwargs.get("group")))
            folder = self.runs_dir / kwargs["task_id"]
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "result.json").write_text(json.dumps({"status": "SUCCESS", "response": "ok"}), encoding="utf-8")
            return 0

        env = {"AGY_TASK_AGENTS_CONFIG": str(self.config)}
        with mock.patch.dict(os.environ, env), \
                mock.patch("agy_task.roundtable.run_headless_agy", side_effect=fake_runner), \
                mock.patch("sys.stdout", io.StringIO()):
            main([
                "roundtable", "--question", str(self.question_file), "--why", "default timeout",
                "--id", "rt-timeout", "--rounds", "1", "--cwd", str(self.workspace_dir),
                "--runs-dir", str(self.runs_dir),
            ])

        self.assertEqual(len(observed_timeouts), 4)
        self.assertTrue(all(t == 3600.0 and g == "roundtable" for t, g in observed_timeouts), observed_timeouts)
        run_jsons = sorted(self.runs_dir.glob("rt-timeout-r1-*/run.json"))
        self.assertEqual(len(run_jsons), 4)
        self.assertTrue(all(json.loads(path.read_text(encoding="utf-8"))["budget_sec"] == 3600.0
                            for path in run_jsons), run_jsons)

    def test_non_network_default_also_uses_60m_budget(self):
        from types import SimpleNamespace
        from agy_task.roundtable import cmd_roundtable
        observed = []
        def fake_runner(**kwargs):
            observed.append((kwargs.get("timeout_sec"), kwargs.get("network")))
            folder = self.runs_dir / kwargs["task_id"]
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "result.json").write_text(
                json.dumps({"status": "SUCCESS", "response": "ok"}), encoding="utf-8"
            )
            return 0

        args = SimpleNamespace(
            why="non-network default", question=str(self.question_file), rounds=1,
            anonymous=False, network=False, models=None, allow_no_strong=False,
            runs_dir=str(self.runs_dir), cwd=str(self.workspace_dir), group=None,
            ticket=[], block=None, id="rt-no-network", timeout=None,
        )
        with mock.patch.dict(os.environ, {"AGY_TASK_AGENTS_CONFIG": str(self.config)}), \
                mock.patch("agy_task.roundtable.run_headless_agy", side_effect=fake_runner):
            cmd_roundtable(args)

        self.assertEqual(len(observed), 4)
        self.assertTrue(all(t == 3600.0 and n is False for t, n in observed), observed)
        run_jsons = sorted(self.runs_dir.glob("rt-no-network-r1-*/run.json"))
        self.assertEqual(len(run_jsons), 4)
        self.assertTrue(all(json.loads(path.read_text(encoding="utf-8"))["budget_sec"] == 3600.0
                            for path in run_jsons), run_jsons)

    def test_explicit_timeout_sets_seat_budget(self):
        import io

        def fake_runner(**kwargs):
            folder = self.runs_dir / kwargs["task_id"]
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "result.json").write_text(json.dumps({"status": "SUCCESS", "response": "ok"}), encoding="utf-8")
            return 0

        env = {"AGY_TASK_AGENTS_CONFIG": str(self.config)}
        with mock.patch.dict(os.environ, env), \
                mock.patch("agy_task.roundtable.run_headless_agy", side_effect=fake_runner), \
                mock.patch("sys.stdout", io.StringIO()):
            main([
                "roundtable", "--question", str(self.question_file), "--why", "explicit timeout",
                "--timeout", "42s", "--id", "rt-timeout-explicit", "--rounds", "1",
                "--cwd", str(self.workspace_dir), "--runs-dir", str(self.runs_dir),
            ])

        run_jsons = sorted(self.runs_dir.glob("rt-timeout-explicit-r1-*/run.json"))
        self.assertEqual(len(run_jsons), 4)
        self.assertTrue(all(json.loads(path.read_text(encoding="utf-8"))["budget_sec"] == 42.0
                            for path in run_jsons), run_jsons)

    def test_seat_start_exception_is_reported_without_losing_other_seats(self):
        import io

        def seat(**kwargs):
            if kwargs["model"] == "seat4":
                raise RuntimeError("guard install failed")
            folder = self.runs_dir / kwargs["task_id"]
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "result.json").write_text(json.dumps({"status": "SUCCESS", "response": "ok"}), encoding="utf-8")
            return 0

        env = {
            "AGY_TASK_AGENTS_CONFIG": str(self.config),
            "AGY_BIN": str(self.fake_agy),
            "PI_BIN": f"{sys.executable} {self.fake_pi.resolve()}",
        }
        with mock.patch.dict(os.environ, env), \
                mock.patch("agy_task.roundtable.run_headless_agy", side_effect=seat), \
                mock.patch("sys.stdout", io.StringIO()):
            main([
                "roundtable", "--question", str(self.question_file), "--why", "seat crash",
                "--id", "rt-seat-crash", "--cwd", str(self.workspace_dir),
                "--runs-dir", str(self.runs_dir),
            ])

        answers = (self.runs_dir / "_roundtables" / "rt-seat-crash" / "answers.md").read_text(
            encoding="utf-8")
        self.assertIn("guard install failed", answers)
        self.assertIn("启动失败", answers)
        broken = self.runs_dir / "rt-seat-crash-r1-4-seat4"
        self.assertEqual(json.loads((broken / "result.json").read_text(encoding="utf-8"))["status"],
                         "ERROR")

    def test_reused_roundtable_id_refuses_and_leaves_records_byte_identical(self):
        import io

        env = {
            "AGY_TASK_AGENTS_CONFIG": str(self.config),
            "AGY_BIN": str(self.fake_agy),
            "PI_BIN": f"{sys.executable} {self.fake_pi.resolve()}",
        }
        argv = [
            "roundtable", "--question", str(self.question_file), "--why", "reuse id",
            "--id", "rt-reuse", "--cwd", str(self.workspace_dir),
            "--runs-dir", str(self.runs_dir),
        ]
        with mock.patch.dict(os.environ, env), mock.patch("sys.stdout", io.StringIO()):
            main(argv)

        def snapshot():
            return {
                path.relative_to(self.runs_dir).as_posix(): path.read_bytes()
                for path in self.runs_dir.rglob("*") if path.is_file()
            }

        before = snapshot()
        stderr = io.StringIO()
        with mock.patch.dict(os.environ, env), mock.patch("sys.stdout", io.StringIO()), \
                mock.patch("sys.stderr", stderr), self.assertRaises(SystemExit) as raised:
            main(argv)
        self.assertEqual(raised.exception.code, 2)
        self.assertIn("rt-reuse", stderr.getvalue())
        self.assertIn("new --id", stderr.getvalue())
        self.assertEqual(snapshot(), before)

    def _start_slow_finishing_roundtable(self, roundtable_id: str, release_marker: Path):
        slow_finish_agy = self.temp_dir / "bin" / f"{roundtable_id}_agy.py"
        slow_finish_agy.write_text(
            "import json, os, subprocess, sys\n"
            "from pathlib import Path\n"
            f"RELEASE = Path({str(release_marker)!r})\n"
            'print(json.dumps({"event": "init", "conversation_id": "conv-ok"}), flush=True)\n'
            'print(json.dumps({"event": "result", "result": {'
            '"conversation_id": "conv-ok", "status": "SUCCESS", "response": "Done", '
            '"duration_seconds": 0.1, "num_turns": 1, "usage": {"total_tokens": 5}'
            '}}), flush=True)\n'
            "subprocess.Popen(\n"
            "    [sys.executable, '-c',\n"
            "     'import time; from pathlib import Path; '\n"
            "     f'r = Path({str(RELEASE)!r}); '\n"
            "     'dl = time.monotonic() + 10.0; '\n"
            "     'exec(\"while not r.is_file() and time.monotonic() < dl: time.sleep(0.02)\")'],\n"
            "    stdin=subprocess.DEVNULL,\n"
            ")\n"
            "run_dir = Path(os.environ['AGY_TASK_RUNS_DIR']) / os.environ['AGY_TASK_RUN_ID']\n"
            "(run_dir / 'finishing.marker').write_text('1', encoding='utf-8')\n",
            encoding="utf-8",
        )
        env = os.environ.copy()
        env.update(
            AGY_TASK_AGENTS_CONFIG=str(self.config), AGY_BIN=str(slow_finish_agy),
            AGY_TASK_BRIEF_CHECK="0", AGY_TASK_ACCOUNT_SETTLE="0",
            AGY_TASK_STALE_STREAM_SEC="0.05", PYTHONIOENCODING="utf-8",
        )
        seat_id = f"{roundtable_id}-r1-1-paid1"
        rt_proc = subprocess.Popen(
            [
                sys.executable, str(AGY_TASK_PY), "roundtable",
                "--question", str(self.question_file), "--why", "slow finish test",
                "--models", "agy/paid1,agy/paid2,agy/seat4,agy/paid1", "--rounds", "1",
                "--id", roundtable_id, "--cwd", str(self.workspace_dir),
                "--runs-dir", str(self.runs_dir),
            ],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        seat_dir = self.runs_dir / seat_id
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if rt_proc.poll() is not None:
                break
            if (seat_dir / "finishing.marker").is_file() and (seat_dir / "turns" / "001" / "pid").is_file():
                break
            time.sleep(0.02)
        self.assertTrue((seat_dir / "finishing.marker").is_file(), "seat did not reach finishing stage")
        worker_pid = int((seat_dir / "turns" / "001" / "pid").read_text(encoding="utf-8").strip())
        wait_dead = time.monotonic() + 5
        while is_pid_alive(worker_pid) and time.monotonic() < wait_dead:
            time.sleep(0.02)
        self.assertFalse(is_pid_alive(worker_pid))
        run_data = json.loads((seat_dir / "run.json").read_text(encoding="utf-8"))
        self.assertNotIn("host_pid", run_data)
        self.assertNotIn("host_create_time", run_data)
        time.sleep(0.08)
        return rt_proc, env, seat_dir, seat_id

    def test_missing_host_identity_never_backfills_stopped_across_paths(self):
        dead = subprocess.Popen([sys.executable, "-c", "pass"])
        dead.wait()
        old = time.time() - 200.0
        for run_id, extra in (("no-host", {}), ("pid-only", {"host_pid": dead.pid}), ("ctime-only", {"host_create_time": 1.0})):
            with self.subTest(run_id=run_id):
                run_dir = self.runs_dir / run_id
                turn_dir = run_dir / "turns" / "001"
                turn_dir.mkdir(parents=True)
                (turn_dir / "pid").write_text(f"{dead.pid}\n", encoding="utf-8")
                stream = turn_dir / "stream.ndjson"
                stream.write_text('{"event": "init"}\n', encoding="utf-8")
                os.utime(stream, (old, old))
                run_data = {"run_id": run_id, "turn_count": 1, "latest_status": "RUNNING",
                            "ticket_links": [{"repo": "o/r", "number": 1}]}
                run_data.update(extra)
                (run_dir / "run.json").write_text(json.dumps(run_data), encoding="utf-8")
                self.assertEqual(host_process_state(run_data), "unknown")
                clocks, _ = collect_ticket_clocks(self.runs_dir)
                self.assertEqual(clocks, {})
                self.assertFalse((turn_dir / "result.json").exists())
                done, status, res_path = check_run_done(run_dir)
                self.assertEqual((done, status, res_path), (True, "INTERRUPTED", None))
                self.assertFalse((turn_dir / "result.json").exists())
                res = subprocess.run(
                    [sys.executable, str(AGY_TASK_PY), "status", "--id", run_id, "--runs-dir", str(self.runs_dir)],
                    capture_output=True, text=True, timeout=10,
                )
                self.assertEqual(res.returncode, 0, res.stderr)
                self.assertNotIn("STOPPED", res.stdout)
                self.assertFalse((turn_dir / "result.json").exists())
                self.assertFalse((run_dir / "result.json").exists())

    @slow
    def test_roundtable_slow_finishing_seat_without_host_identity_ends_success(self):
        release_marker = self.temp_dir / "release_ok.marker"
        rt_proc, env, seat_dir, seat_id = self._start_slow_finishing_roundtable("rt-slow-ok", release_marker)
        try:
            status_res = subprocess.run(
                [sys.executable, str(AGY_TASK_PY), "status", "--id", seat_id, "--runs-dir", str(self.runs_dir)],
                env=env, capture_output=True, text=True, timeout=10,
            )
            self.assertEqual(status_res.returncode, 0, status_res.stderr)
            self.assertNotIn("STOPPED", status_res.stdout)
            self.assertFalse((seat_dir / "turns" / "001" / "result.json").exists())
            self.assertFalse((seat_dir / "result.json").exists())
            release_marker.write_text("go", encoding="utf-8")
            rt_out, rt_err = rt_proc.communicate(timeout=15)
            self.assertEqual(rt_proc.returncode, 0, rt_err or rt_out)
        finally:
            release_marker.write_text("go", encoding="utf-8")
            if rt_proc.poll() is None:
                kill_process_tree(rt_proc.pid)
                rt_proc.communicate()
        self.assertEqual(json.loads((seat_dir / "result.json").read_text(encoding="utf-8"))["status"], "SUCCESS")
        self.assertEqual(json.loads((seat_dir / "turns" / "001" / "result.json").read_text(encoding="utf-8"))["status"], "SUCCESS")
        self.assertEqual(json.loads((seat_dir / "run.json").read_text(encoding="utf-8"))["latest_status"], "SUCCESS")

    @slow
    def test_roundtable_slow_finishing_seat_stop_succeeds_without_identity_rejection(self):
        release_marker = self.temp_dir / "release_stop.marker"
        rt_proc, env, seat_dir, seat_id = self._start_slow_finishing_roundtable("rt-slow-stop", release_marker)
        try:
            stop_res = subprocess.run(
                [sys.executable, str(AGY_TASK_PY), "stop", "--id", seat_id, "--runs-dir", str(self.runs_dir), "--why", "stop slow seat"],
                env=env, capture_output=True, text=True, timeout=10,
            )
            self.assertEqual(stop_res.returncode, 0, stop_res.stderr)
            self.assertNotIn("启动进程身份不符", stop_res.stderr)
            self.assertIn("STOPPED", stop_res.stdout)
            self.assertEqual(json.loads((seat_dir / "turns" / "001" / "result.json").read_text(encoding="utf-8"))["status"], "STOPPED")
            self.assertEqual(json.loads((seat_dir / "result.json").read_text(encoding="utf-8"))["status"], "STOPPED")
            self.assertEqual(json.loads((seat_dir / "run.json").read_text(encoding="utf-8"))["latest_status"], "STOPPED")
            release_marker.write_text("go", encoding="utf-8")
            rt_out, rt_err = rt_proc.communicate(timeout=15)
            self.assertEqual(rt_proc.returncode, 0, rt_err or rt_out)
        finally:
            release_marker.write_text("go", encoding="utf-8")
            if rt_proc.poll() is None:
                kill_process_tree(rt_proc.pid)
                rt_proc.communicate()
        self.assertEqual(json.loads((seat_dir / "result.json").read_text(encoding="utf-8"))["status"], "STOPPED")


if __name__ == "__main__":
    unittest.main()
