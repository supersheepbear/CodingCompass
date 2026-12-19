"""agy child launches must drop SSH session markers; other agents keep them."""
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

TESTS_DIR = Path(__file__).resolve().parent
SCRIPTS_DIR = TESTS_DIR.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from agy_task import round_preflight, runner
from agy_task.backends.agy import AgyBackend, agy_env
from helpers import enable_aswap_config
try:
    from .test_account_pin import PinFixture
except ImportError:
    from test_account_pin import PinFixture

SSH_VARS = ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY")
SSH_ENV = {
    "SSH_CONNECTION": "1.2.3.4 5 5.6.7.8 22",
    "SSH_CLIENT": "1.2.3.4 5 22",
    "SSH_TTY": "/dev/pts/1",
    "FOO": "1",
}


class AgyEnvTest(unittest.TestCase):
    def test_strips_only_ssh_markers_without_mutating_source(self):
        source = dict(os.environ)
        source.update(SSH_ENV)
        env = agy_env(source)
        for name in SSH_VARS:
            self.assertNotIn(name, env)
            self.assertIn(name, source)
        for name in ("PATH", "HOME", "FOO"):
            self.assertEqual(env[name], source[name])


class RunnerAgySshEnvTest(PinFixture):
    def test_agy_turn_child_has_no_ssh_env(self):
        script = self.root / "capture_agy.py"
        script.write_text('''import json, os
from pathlib import Path
Path(os.environ["CAPTURE_ENV"]).write_text(json.dumps(dict(os.environ)), encoding="utf-8")
print(json.dumps({"event": "init", "conversation_id": "cid"}))
print(json.dumps({"event": "result", "result": {"conversation_id": "cid", "status": "SUCCESS", "response": "ok"}}))
''', encoding="utf-8")
        capture = self.root / "agy_env.json"
        with mock.patch.dict(os.environ, {"AGY_BIN": str(script), "CAPTURE_ENV": str(capture), **SSH_ENV}), \
                mock.patch.object(runner, "get_git_info", return_value=(None, None, None)), \
                mock.patch.object(AgyBackend, "post_turn"):
            code = runner.run_headless_agy(
                "ssh-agy", "do work", self.root, runs_dir=self.runs,
                guard=False, model="free")
        self.assertEqual(code, 0)
        child = json.loads(capture.read_text(encoding="utf-8"))
        for name in SSH_VARS:
            self.assertNotIn(name, child)
        self.assertEqual(child["FOO"], "1")
        self.assertEqual(child["PATH"], os.environ["PATH"])
        self.assertEqual(child["HOME"], os.environ["HOME"])


class OtherAgentSshEnvTest(unittest.TestCase):
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_agy_ssh_other_")).resolve()
        self.addCleanup(shutil.rmtree, self.temp_dir, ignore_errors=True)
        self.workspace = self.temp_dir / "workspace"
        self.workspace.mkdir()
        self.runs = self.temp_dir / "runs"
        self.runs.mkdir()

    def test_codex_turn_child_keeps_ssh_env(self):
        script = self.temp_dir / "capture_codex.py"
        script.write_text('''import json, os, sys
from pathlib import Path
Path(os.environ["CAPTURE_ENV"]).write_text(json.dumps(dict(os.environ)), encoding="utf-8")
sys.stdin.buffer.read()
print(json.dumps({"type": "thread.started", "thread_id": "thread-1"}))
print(json.dumps({"type": "item.completed", "item": {"id": "m", "type": "agent_message", "text": "done"}}))
print(json.dumps({"type": "turn.completed", "usage": {}}))
''', encoding="utf-8")
        capture = self.temp_dir / "codex_env.json"
        with mock.patch.dict(os.environ, {
                "CODEX_BIN": f"{sys.executable} {script}", "CAPTURE_ENV": str(capture), **SSH_ENV}), \
                mock.patch.object(runner, "get_git_info", return_value=(None, None, None)), \
                mock.patch("agy_task.backends.codex.CodexBackend.post_turn"):
            runner.run_headless_agy(
                "ssh-codex", "do work", self.workspace, runs_dir=self.runs,
                guard=False, no_account_check=True, agent="codex", model="test-model")
        child = json.loads(capture.read_text(encoding="utf-8"))
        for name in SSH_VARS:
            self.assertEqual(child[name], SSH_ENV[name])
        self.assertEqual(child["FOO"], "1")


class RoundPreflightSshEnvTest(unittest.TestCase):
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_agy_ssh_preflight_")).resolve()
        self.addCleanup(shutil.rmtree, self.temp_dir, ignore_errors=True)
        self.runs = self.temp_dir / "runs"
        self.runs.mkdir()
        self.log = self.temp_dir / "tools.json"
        self.log.write_text("[]", encoding="utf-8")
        self.home = self.temp_dir / "home"
        self.home.mkdir()
        self.tmp = self.temp_dir / "tmp"
        self.tmp.mkdir()
        self.fake_tool = self.temp_dir / "fake_tool.py"
        self.fake_tool.write_text(f'''import json, os, sys
from pathlib import Path
name = Path(sys.argv[0]).stem
args = sys.argv[1:]
log = Path(r"{self.log}")
data = json.loads(log.read_text(encoding="utf-8")) if log.exists() else []
data.append({{"tool": name, "args": args, "env": dict(os.environ)}})
log.write_text(json.dumps(data), encoding="utf-8")
if "--version" in args:
    print("codex-cli 0.160.0" if name == "fake_codex" else "1.2.0" if name == "fake_pi" else "1.4.0")
    sys.exit(0)
sys.exit(0)
''', encoding="utf-8")
        for name in ("fake_agy", "fake_pi", "fake_codex", "fake_npm"):
            shutil.copy(self.fake_tool, self.temp_dir / f"{name}.py")

    def test_version_update_and_smoke_of_agy_children_have_no_ssh_env(self):
        env = {
            "AGY_BIN": str(self.temp_dir / "fake_agy.py"),
            "PI_BIN": str(self.temp_dir / "fake_pi.py"),
            "CODEX_BIN": str(self.temp_dir / "fake_codex.py"),
            "NPM_BIN": str(self.temp_dir / "fake_npm.py"),
            "AGY_TASK_AGENTS_CONFIG": str(enable_aswap_config(self.temp_dir, use_aswap=False)),
            "HOME": str(self.home), "TMPDIR": str(self.tmp),
            **SSH_ENV,
        }
        with mock.patch.dict(os.environ, env):
            code = round_preflight.run_round_preflight(
                SimpleNamespace(runs_dir=str(self.runs)), notifier=lambda *args, **kwargs: None)
        self.assertEqual(code, 0)
        entries = json.loads(self.log.read_text(encoding="utf-8"))
        agy_calls = [entry for entry in entries if entry["tool"] == "fake_agy"]
        self.assertGreaterEqual(len(agy_calls), 3)
        for entry in agy_calls:
            for name in SSH_VARS:
                self.assertNotIn(name, entry["env"])
            self.assertEqual(entry["env"]["FOO"], "1")
            self.assertEqual(entry["env"]["HOME"], str(self.home))
        for tool in ("fake_codex", "fake_pi"):
            calls = [entry for entry in entries if entry["tool"] == tool]
            self.assertTrue(calls)
            for entry in calls:
                for name in SSH_VARS:
                    self.assertEqual(entry["env"][name], SSH_ENV[name])


if __name__ == "__main__":
    unittest.main()
