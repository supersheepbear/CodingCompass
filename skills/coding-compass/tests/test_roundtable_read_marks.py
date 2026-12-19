"""Roundtable marks its own seats read, so the stop guard lets the turn end."""

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import unittest

TESTS_DIR = Path(__file__).resolve().parent


def _load_roundtable_fixture():
    spec = importlib.util.spec_from_file_location(
        "roundtable_fixture", TESTS_DIR / "test_roundtable.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


RoundtableSetupMixin = _load_roundtable_fixture().RoundtableSetupMixin


class TestRoundtableReadMarks(RoundtableSetupMixin, unittest.TestCase):
    def test_roundtable_marks_its_seats_read_so_stop_guard_allows(self):
        calls, meta, _answers = self._run_roundtable("rt-read", rounds=2)
        self.assertEqual(meta["status"], "SUCCESS")
        for call in calls:
            run_dir = self.runs_dir / call["task_id"]
            marker = run_dir / "receipt_read.json"
            self.assertTrue(marker.is_file(), call["task_id"])
            self.assertEqual(json.loads(marker.read_text(encoding="utf-8"))["turn"], 1)
            (run_dir / "run.json").write_text(json.dumps({
                "run_id": call["task_id"], "latest_status": "SUCCESS",
                "parent_session_id": "rt-session", "turn_count": 1,
            }), encoding="utf-8")

        script = Path(__file__).resolve().parent.parent / "user_hooks" / "compass-stop-guard"
        env = {k: v for k, v in os.environ.items() if k not in (
            "AGY_TASK_RUNS_DIR", "COMPASS_WATCH_RUNS_DIR", "AGY_TASK_RUN_ID",
            "CLAUDE_CODE_SESSION_ID")}
        env.update(HOME=str(self.temp_dir / "home"),
                   COMPASS_WATCH_RUNS_DIR=str(self.runs_dir),
                   CODING_COMPASS_TEST="1",
                   PYTHONPATH=str(Path(__file__).resolve().parent.parent / "scripts"))
        payload = json.dumps({"session_id": "rt-session", "stop_hook_active": False})
        allowed = subprocess.run(["bash", str(script)], input=payload, capture_output=True,
                                 text=True, timeout=30, env=env)
        self.assertEqual(allowed.returncode, 0, allowed.stderr)
        self.assertEqual(allowed.stdout.strip(), "")

        removed = calls[0]["task_id"]
        (self.runs_dir / removed / "receipt_read.json").unlink()
        blocked = subprocess.run(["bash", str(script)], input=payload, capture_output=True,
                                 text=True, timeout=30, env=env)
        self.assertEqual(blocked.returncode, 0, blocked.stderr)
        result = json.loads(blocked.stdout)
        self.assertEqual(result["decision"], "block")
        self.assertIn(removed, result["reason"])


if __name__ == "__main__":
    unittest.main()
