import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest import mock

TESTS_DIR = Path(__file__).resolve().parent
SCRIPTS_DIR = TESTS_DIR.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from agy_task import main
from helpers import slow
from helpers_aswap import create_fake_aswap
from test_roundtable import create_fake_roundtable_pi_script
try:
    from .model_config_fixtures import build_model_config
except ImportError:
    from model_config_fixtures import build_model_config


def aswap_config() -> dict:
    """Schema-2 synthetic aswap config with a healthy paid seat and an expired one."""
    cfg = build_model_config()
    base = {
        "channel": "test", "effort": "medium", "role": "worker", "bench": "test",
        "task_roles": ["worker", "worker_hard", "roundtable"],
        "review_class": "executor", "review_identity": None,
        "executor_note_roles": [], "network": True,
        "account_tier": "premium", "anonymous_tokens": [],
    }
    agy = cfg["agents"]["agy"]
    agy["use_aswap"] = True
    agy["pinned_max_per_account"] = 6
    models = agy["models"]
    models.update({
        "paid1": {**base, "account": "paid"},
        "paid2": {**base, "account": "paid"},
        "broken": {**base, "account": "broken"},
    })
    models["paid1"].update(review_class="strong", review_identity="agy/paid1")
    pi_models = cfg["agents"]["pi"]["models"]
    pi_models["model-alpha"] = {
        **base, "effort": "high", "account_tier": None,
        "task_roles": ["roundtable", "investigation"],
    }
    cfg["roles"]["roundtable"] = ["agy/paid1", "agy/paid2", "pi/model-alpha", "agy/broken"]
    cfg["task_fallbacks"]["roundtable"] = []
    cfg["roles"]["strong_models"] = sorted(set(cfg["roles"]["strong_models"]) | {"agy/paid1"})
    return cfg


@slow
class RoundtableAswapSeatStartTest(unittest.TestCase):
    """Restored roundtable seat start + refusal test when use_aswap is true."""

    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_rt_aswap_")).resolve()
        self.runs_dir = self.temp_dir / "runs"
        self.runs_dir.mkdir(parents=True)
        self.workspace_dir = self.temp_dir / "workspace"
        self.workspace_dir.mkdir(parents=True)
        self.question_file = self.temp_dir / "question.md"
        self.question_file.write_text("Should we cache in SQLite?", encoding="utf-8")
        self.fake_agy = self.temp_dir / "bin" / "agy.py"
        self.fake_agy.parent.mkdir(parents=True, exist_ok=True)
        self.fake_agy.write_text(
            "import json, os, time\n"
            "print(json.dumps({'event': 'init', 'conversation_id': 'cid-%d' % os.getpid()}))\n"
            "time.sleep(0.2)\n"
            "print(json.dumps({'event': 'result', 'result': "
            "{'response': 'answer from ' + os.environ.get('AGY_SEAT', 'worker'), 'status': 'SUCCESS'}}))\n",
            encoding="utf-8",
        )
        self.fake_pi = create_fake_roundtable_pi_script(self.temp_dir / "bin" / "fake_pi.py")
        self.home = self.temp_dir / "home"
        (self.home / ".config" / "compass").mkdir(parents=True, exist_ok=True)
        (self.home / ".config" / "compass" / "local.json").write_text(json.dumps({
            "schema_version": 1,
            "accounts": {"premium_accounts": ["paid-main@example.test", "paid-alt@example.test"]},
        }), encoding="utf-8")

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_agy_seats_start_alongside_other_seats_and_refusal_keeps_reason(self):
        import io
        aswap_cfg = self.temp_dir / "agents_aswap.json"
        aswap_cfg.write_text(json.dumps(aswap_config()), encoding="utf-8")
        state_file = self.temp_dir / "aswap-state.json"
        state_file.write_text(json.dumps({
            "email": "paid-main@example.test", "managed": True,
            "accounts": [
                {"number": 1, "email": "paid-main@example.test", "alias": "paid", "usageStatus": "ok", "quota": 100},
                {"number": 2, "email": "broken@x", "alias": "broken",
                 "usageStatus": "token_expired", "quota": 0},
            ],
        }), encoding="utf-8")
        fake_aswap = create_fake_aswap(
            self.temp_dir / "bin" / "aswap.py", state_file, self.temp_dir / "aswap.log")
        env = {
            "HOME": str(self.home),
            "AGY_TASK_AGENTS_CONFIG": str(aswap_cfg),
            "AGY_TASK_ASWAP": str(fake_aswap),
            "AGY_TASK_ACCOUNT_SETTLE": "0",
            "AGY_BIN": str(self.fake_agy),
            "PI_BIN": f"{sys.executable} {self.fake_pi.resolve()}",
        }
        with mock.patch.dict(os.environ, env), mock.patch("sys.stdout", io.StringIO()):
            main([
                "roundtable", "--question", str(self.question_file), "--why", "seat start",
                "--id", "rt-seats-aswap", "--cwd", str(self.workspace_dir),
                "--runs-dir", str(self.runs_dir),
            ])

        rt_dir = self.runs_dir / "_roundtables" / "rt-seats-aswap"
        answers = (rt_dir / "answers.md").read_text(encoding="utf-8")
        for worker in ("rt-seats-aswap-r1-1-paid1", "rt-seats-aswap-r1-2-paid2", "rt-seats-aswap-r1-3-model-alpha"):
            with self.subTest(worker=worker):
                result = json.loads((self.runs_dir / worker / "result.json").read_text(encoding="utf-8"))
                self.assertEqual(result["status"], "SUCCESS")
                self.assertTrue(result["response"])
                self.assertIn("answer from", answers)

        broken = self.runs_dir / "rt-seats-aswap-r1-4-broken"
        self.assertTrue((broken / "run.json").is_file(), "refused seat left an empty folder")
        result = json.loads((broken / "result.json").read_text(encoding="utf-8"))
        self.assertEqual(result["status"], "ERROR")
        self.assertIn("token_expired", result["error"])
        self.assertEqual(json.loads((broken / "run.json").read_text(encoding="utf-8"))["latest_status"], "ERROR")
        self.assertIn("token_expired", answers)
        self.assertIn("aswap refresh", answers)


if __name__ == "__main__":
    unittest.main()
