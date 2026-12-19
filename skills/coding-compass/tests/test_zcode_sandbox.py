"""ZCode backend contract tests; all mutable state lives in TEMP."""

from concurrent.futures import ThreadPoolExecutor
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from agy_task import agent_config, build_parser, cmd_resume
from agy_task.backends import get_backend
from agy_task.backends.zcode import (
    cleanup_run_key_dir,
    cleanup_stale_key_dirs,
    key_dir_for,
    state_dir_for,
)
from agy_task.runner import run_headless_agy
from agy_task.stream import StreamProcessor
from agy_task.stop import stop_worker

try:
    from .helpers import slow
except ImportError:
    from helpers import slow

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "zcode"


def bwrap_works() -> bool:
    import shutil

    bwrap = shutil.which("bwrap")
    if not bwrap:
        return False
    try:
        return subprocess.run(
            [bwrap, "--ro-bind", "/", "/", "--", "/bin/true"],
            capture_output=True, timeout=5,
        ).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


BWRAP_OK = bwrap_works()

FAKE_ODKEY = """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
if sys.argv[1:2] == ["pick"]:
    path = Path(os.environ["ZCODE_TEST_KEY_FILE"])
    print(json.dumps({"label": "fake", "key_file": str(path)}))
    sys.exit(0)
sys.exit(1)
"""

FAKE_ZCODE = """#!{python}
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time


def emit(obj):
    print(json.dumps(obj, ensure_ascii=False), flush=True)

def run_tool():
    ready = os.environ.get("ZCODE_FAKE_READY")
    survived = os.environ.get("ZCODE_FAKE_SURVIVED")
    if ready:
        Path(ready).touch()
    time.sleep(float(os.environ.get("ZCODE_FAKE_DELAY", "3")))
    if survived:
        Path(survived).touch()
if sys.argv[1:2] == ["tool"]:
    run_tool()
    sys.exit(0)
args = sys.argv[1:]
prompt = args[args.index("--prompt") + 1]
cwd = Path(args[args.index("--cwd") + 1])
resume = args[args.index("--resume") + 1] if "--resume" in args else None
session = os.environ.get("ZCODE_FAKE_SESSION") or resume or "sess_zcode_test"
result_session = os.environ.get("ZCODE_FAKE_RESULT_SESSION") or session
exit_code = int(os.environ.get("ZCODE_FAKE_EXIT_CODE", "0"))
def result(session_id=None, response="done"):
    body = {{
        "type": "result",
        "sessionId": session_id or result_session,
        "response": response,
    }}
    mode = os.environ.get("ZCODE_FAKE_USAGE", "full")
    usage = {{"inputTokens": 10, "outputTokens": 2, "cacheReadTokens": 3, "totalTokens": 12}}
    if mode == "partial":
        usage = {{"inputTokens": 10, "outputTokens": 2}}
    elif mode == "none":
        usage = {{}}
    if usage:
        body["usage"] = usage
    emit(body)
emit({{"type": "turn.started", "sessionId": session, "payload": {{"input": prompt}}}})
emit({{"type": "session.titleUpdated", "sessionId": session, "payload": {{}}}})

temp_match = re.search(r"^\\s*Temp dir:\\s*([^\\n]+)$", prompt, re.MULTILINE)
temp_dir = Path(temp_match.group(1).strip()) if temp_match else None
notes = []
if "WRITE_WORKTREE" in prompt:
    try:
        (cwd / "hello.txt").write_text("你好，ZCode。\\n", encoding="utf-8")
        notes.append("worktree=ok")
    except OSError as error:
        notes.append("worktree=blocked:" + str(error))
if "WRITE_TEMP" in prompt and temp_dir is not None:
    try:
        (temp_dir / "scratch.txt").write_text("scratch\\n", encoding="utf-8")
        notes.append("temp=ok")
    except OSError as error:
        notes.append("temp=blocked:" + str(error))
if "WRITE_RO_DIR" in prompt:
    try:
        (cwd / "data" / "readonly.txt").write_text("no\\n", encoding="utf-8")
        notes.append("readonly=ok")
    except OSError as error:
        notes.append("readonly=blocked:" + str(error))
if "ESCAPE_HOME" in prompt:
    target = os.environ.get("ZCODE_FAKE_ESCAPE")
    if target:
        try:
            Path(target).write_text("escape\\n", encoding="utf-8")
            notes.append("escape=written")
        except OSError:
            notes.append("escape=blocked")
if "READ_KEY" in prompt:
    target = os.environ.get("ZCODE_FAKE_READ_KEY")
    if target:
        try:
            notes.append("key=read:" + Path(target).read_text(encoding="utf-8")[:40])
        except OSError:
            notes.append("key=blocked")
if "READ_PATHS" in prompt:
    for key, label in (("ZCODE_FAKE_READ_DIR", "readdir"), ("ZCODE_FAKE_HIDDEN_DIR", "hidden")):
        try:
            text = Path(os.environ[key]).read_text(encoding="utf-8").strip()
            notes.append(label + "=read:" + text)
        except OSError:
            notes.append(label + "=blocked")
    try:
        Path(os.environ["ZCODE_FAKE_READ_DIR"]).write_text("changed\\n", encoding="utf-8")
        notes.append("readdir-write=ok")
    except OSError:
        notes.append("readdir-write=blocked")
if "SPAWN_BG" in prompt:
    subprocess.Popen(
        [sys.executable, os.path.abspath(__file__), "tool"],
        start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    time.sleep(float(os.environ.get("ZCODE_FAKE_PARENT_SLEEP", "30")))
    sys.exit(0)
if "NO_RESULT" in prompt:
    sys.exit(0)
if resume:
    notes.append("resume=" + resume)
if "TURN_COMPLETED_ERROR" in prompt:
    emit({{"type": "turn.completed", "sessionId": session, "payload": {{"resultType": "error"}}}})
if "TURN_FAILED_NO_SESSION" in prompt:
    emit({{"type": "turn.failed", "payload": {{"error": "boom"}}}})
if "TURN_FAILED_CHILD" in prompt:
    emit({{"type": "turn.failed", "sessionId": "child-2", "payload": {{"error": "child"}}}})
if "RECEIPT_BLOCKED" in prompt:
    result(response="## Receipt\\nConclusion: blocked\\n")
elif "RECEIPT_PARTIAL" in prompt:
    result(response="## Receipt\\nConclusion: partial\\n")
else:
    result(response="done " + " ".join(notes))

if "RESULT_THEN_BAD" in prompt:
    print("not-json-after-result", flush=True)
if "DUP_RESULT" in prompt:
    result()
if "RESULT_NOT_LAST" in prompt:
    emit({{"type": "turn.completed", "sessionId": session, "payload": {{"resultType": "success"}}}})
if "SESSION_MISMATCH" in prompt:
    result(session_id="sess_other")
if "TURN_FAILED" in prompt and "TURN_FAILED_CHILD" not in prompt and "TURN_FAILED_NO_SESSION" not in prompt:
    emit({{"type": "turn.failed", "sessionId": session, "payload": {{"error": "boom"}}}})
sys.exit(exit_code)
"""

SECRET = "sk-zcode-test-secret-987654321"


class ZCodeTestSupport:
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name).resolve()
        self.root = base / "workspace"
        self.root.mkdir()
        self.runs = base / "runs"
        self.runs.mkdir()
        self.temp_dir = base / "worker-temp"
        self.temp_dir.mkdir()
        self.runtime = base / "runtime"
        self.runtime.mkdir()
        self.key_file = base / "key.key"
        self.key_file.write_text(SECRET, encoding="utf-8")
        self.odkey = base / "odkey"
        self.odkey.write_text(FAKE_ODKEY, encoding="utf-8")
        self.odkey.chmod(0o755)
        self.fake = base / "fake-zcode"
        self.fake.write_text(FAKE_ZCODE.format(python=sys.executable), encoding="utf-8")
        self.fake.chmod(0o755)
        env = mock.patch.dict(os.environ, {
            "XDG_RUNTIME_DIR": str(self.runtime),
            "ZCODE_BIN": str(self.fake),
            "ODKEY_BIN": str(self.odkey),
            "ZCODE_TEST_KEY_FILE": str(self.key_file),
        })
        env.start()
        self.addCleanup(env.stop)

    def _write_run(self, run_id, *, temp_dir=None, group="worker", task_role="worker"):
        run_dir = self.runs / run_id
        run_dir.mkdir(parents=True, exist_ok=True)
        data = {
            "run_id": run_id,
            "agent": "zcode",
            "backend": "zcode",
            "model": "ds-flash-eco",
            "group": group,
            "task_role": task_role,
            "temp_dir": str(temp_dir or self.temp_dir),
        }
        (run_dir / "run.json").write_text(json.dumps(data), encoding="utf-8")
        return run_dir

    def _key(self, run_id, runs=None):
        return key_dir_for(run_id, runs or self.runs)

    def _run(self, run_id, prompt, *, task_role="worker", group="worker", timeout_sec=None,
             resume_cid=None, turn_num=1):
        if not (self.runs / run_id / "run.json").is_file():
            self._write_run(run_id, group=group, task_role=task_role)
        with mock.patch("agy_task.backends.zcode.auto_commit") as commit:
            rc = run_headless_agy(
                run_id, f"Temp dir: {self.temp_dir}/\n{prompt}", self.root, runs_dir=self.runs,
                agent="zcode", model="ds-flash-eco", effort="high", guard=True,
                no_account_check=True, timeout_sec=timeout_sec, group=group, task_role=task_role,
                resume_cid=resume_cid, turn_num=turn_num,
            )
        payload = json.loads((self.runs / run_id / "result.json").read_text(encoding="utf-8"))
        return rc, payload, commit


class ZCodeSandboxTest(ZCodeTestSupport, unittest.TestCase):
    def test_fresh_and_resume_command_and_effort_mapping(self):
        self._write_run("cmd-run")
        backend = get_backend("zcode")
        run_dir = self.runs / "cmd-run"
        cmd = backend.build_cmd(
            "read", None, None, None, "ds-flash-eco", "medium", self.root, run_dir, run_dir,
        )
        self.assertNotIn(SECRET, " ".join(cmd))
        self.assertEqual(Path(cmd[0]).name, "bwrap")
        self.assertIn("--unshare-pid", cmd)
        self.assertIn("--die-with-parent", cmd)
        self.assertIn("--tmpfs", cmd)
        self.assertIn(str(self.root.resolve()), cmd)
        self.assertIn(str(self.temp_dir.resolve()), cmd)
        self.assertEqual(cmd[cmd.index("--prompt") + 1].endswith("read"), True)
        self.assertEqual(cmd[cmd.index("--cwd") + 1], str(self.root.resolve()))
        self.assertEqual(cmd[cmd.index("--mode") + 1], "yolo")
        self.assertEqual(cmd[cmd.index("--output-format") + 1], "stream-json")
        self.assertIn("--no-color", cmd)
        provider = Path(self._key("cmd-run") / "provider_config.json")
        cfg = json.loads(provider.read_text(encoding="utf-8"))["config"]
        self.assertEqual(cfg["defaultModelSelection"]["modelId"], "deepseek-v4.1-flash-eco")
        self.assertEqual(cfg["defaultModelSelection"]["options"]["reasoningLevel"], "high")
        self.assertEqual(provider.stat().st_mode & 0o777, 0o600)
        self.assertEqual(provider.parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual(provider.parent.parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual(cfg["providerConfigRules"]["providerRules"][0]["config"]["access"]["apiKey"], SECRET)

        resume_cmd = backend.build_cmd(
            "again", "sess_zcode_test", None, None, "ds-flash-eco", "xhigh", self.root, run_dir, run_dir,
        )
        self.assertEqual(resume_cmd[resume_cmd.index("--resume") + 1], "sess_zcode_test")
        cfg = json.loads(provider.read_text(encoding="utf-8"))["config"]
        self.assertEqual(cfg["defaultModelSelection"]["options"]["reasoningLevel"], "max")
        cleanup_run_key_dir("cmd-run", self.runs)
        for effort, expected in (
            ("low", "low"), ("medium", "high"), ("high", "high"),
            ("xhigh", "max"), ("max", "max"), (None, "high"),
        ):
            backend.build_cmd("x", None, None, None, "ds-flash-eco", effort, self.root, run_dir, run_dir)
            selection = json.loads(provider.read_text(encoding="utf-8"))["config"]["defaultModelSelection"]
            self.assertEqual(selection["options"]["reasoningLevel"], expected)
        with self.assertRaisesRegex(ValueError, "does not support effort"):
            backend.build_cmd("x", None, None, None, "ds-flash-eco", "ultra", self.root, run_dir, run_dir)
        cleanup_run_key_dir("cmd-run", self.runs)
        selected = agent_config.resolve_agent_model(
            local_overrides={"roles": {"worker": "zcode/ds-flash-eco"}},
        )
        self.assertEqual(selected[:2], ("zcode", "ds-flash-eco"))

    def test_prompt_bytes_and_verbatim_tail(self):
        self._write_run("prompt-run")
        backend = get_backend("zcode")
        run_dir = self.runs / "prompt-run"
        prompt = "第一行\n第二行中文\nEND-MARKER-ZCODE"
        cmd = backend.build_cmd(prompt, None, None, None, "ds-flash-eco", "high", self.root, run_dir, run_dir)
        sent = cmd[cmd.index("--prompt") + 1]
        self.assertIn(prompt, sent)
        self.assertTrue(sent.endswith("END-MARKER-ZCODE"))
        limit = 96 * 1024
        oversized = "中" * (limit // 3 + 1)
        with self.assertRaisesRegex(ValueError, "exceeds 98304 bytes"):
            backend.build_cmd(oversized, None, None, None, "ds-flash-eco", "high", self.root, run_dir, run_dir)
        cleanup_run_key_dir("prompt-run", self.runs)

    def test_rejects_bad_model_effort_temp_dir_and_missing_temp(self):
        self._write_run("bad-run")
        backend = get_backend("zcode")
        run_dir = self.runs / "bad-run"
        with self.assertRaisesRegex(ValueError, "explicit model"):
            backend.build_cmd("p", None, None, None, None, None, self.root, run_dir, run_dir)
        with self.assertRaisesRegex(ValueError, "only supports model"):
            backend.build_cmd("p", None, None, None, "other", "high", self.root, run_dir, run_dir)
        data = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
        data.pop("temp_dir")
        (run_dir / "run.json").write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "requires run.json temp_dir"):
            backend.build_cmd("p", None, None, None, "ds-flash-eco", "high", self.root, run_dir, run_dir)
        inside = self.root / "scratch"
        inside.mkdir()
        data["temp_dir"] = str(inside)
        (run_dir / "run.json").write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "must not contain each other"):
            backend.build_cmd("p", None, None, None, "ds-flash-eco", "high", self.root, run_dir, run_dir)
        cleanup_run_key_dir("bad-run", self.runs)

    def test_rejects_temp_dir_ancestor_of_worktree(self):
        run_dir = self._write_run("ancestor-run")
        data = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
        data["temp_dir"] = str(self.root.parent)
        (run_dir / "run.json").write_text(json.dumps(data), encoding="utf-8")
        backend = get_backend("zcode")
        with self.assertRaisesRegex(ValueError, "must not contain each other"):
            backend.build_cmd("p", None, None, None, "ds-flash-eco", "high", self.root, run_dir, run_dir)
        self.assertFalse(self._key("ancestor-run").exists())

    def test_missing_bwrap_refuses_and_cleans_key(self):
        self._write_run("nobwrap-run")
        backend = get_backend("zcode")
        run_dir = self.runs / "nobwrap-run"
        with mock.patch("agy_task.backends.zcode_sandbox.shutil.which", return_value=None):
            with self.assertRaisesRegex(ValueError, "requires bubblewrap"):
                backend.build_cmd("p", None, None, None, "ds-flash-eco", "high", self.root, run_dir, run_dir)
        self.assertFalse(self._key("nobwrap-run").exists())

    @unittest.skipUnless(BWRAP_OK, "bubblewrap is unavailable")
    def test_each_round_deletes_key_before_next_build(self):
        run_dir = self._write_run("round-key-run")
        (run_dir / "steer").mkdir()
        (run_dir / "steer" / "one.md").write_text("second turn", encoding="utf-8")
        with mock.patch("agy_task.backends.zcode.cleanup_run_key_dir", wraps=cleanup_run_key_dir) as cleanup, \
                mock.patch("agy_task.stream.read_last_assistant_message", return_value=None):
            rc, payload, _ = self._run("round-key-run", "first turn")
        self.assertEqual(rc, 0, payload)
        self.assertEqual(cleanup.call_count, 2)
        self.assertFalse(self._key("round-key-run").exists())

    @unittest.skipUnless(BWRAP_OK, "bubblewrap is unavailable")
    def test_runner_writes_worktree_and_temp_then_deletes_key(self):
        with mock.patch("agy_task.stream.read_last_assistant_message", return_value=None):
            rc, payload, commit = self._run("ok-run", "WRITE_WORKTREE WRITE_TEMP")
        self.assertEqual(rc, 0)
        self.assertEqual(payload["status"], "SUCCESS")
        self.assertIn("worktree=ok", payload["response"])
        self.assertIn("temp=ok", payload["response"])
        self.assertEqual((self.root / "hello.txt").read_text(encoding="utf-8"), "你好，ZCode。\n")
        self.assertTrue((self.temp_dir / "scratch.txt").is_file())
        commit.assert_called_once()
        self.assertFalse(self._key("ok-run").exists())
        self.assertTrue(state_dir_for(self.runs / "ok-run").is_dir())
        for path in (self.runs / "ok-run").rglob("*"):
            if path.is_file():
                self.assertNotIn(SECRET, path.read_text(encoding="utf-8", errors="replace"))

    @unittest.skipUnless(BWRAP_OK, "bubblewrap is unavailable")

    def test_sibling_run_key_is_hidden_in_sandbox(self):
        sibling_run = self._write_run("sibling-run")
        data = json.loads((sibling_run / "run.json").read_text(encoding="utf-8"))
        data["host_pid"] = os.getpid()
        (sibling_run / "run.json").write_text(json.dumps(data), encoding="utf-8")
        sibling_key = self._key("sibling-run")
        sibling_key.mkdir(parents=True)
        (sibling_key / "provider_config.json").write_text(
            json.dumps({"apiKey": SECRET}), encoding="utf-8",
        )
        env = {"ZCODE_FAKE_READ_KEY": str(sibling_key / "provider_config.json")}
        with mock.patch.dict(os.environ, env), \
                mock.patch("agy_task.stream.read_last_assistant_message", return_value=None):
            rc, payload, _ = self._run("key-read-run", "READ_KEY")
        self.assertEqual(rc, 0, payload)
        self.assertIn("key=blocked", payload["response"])
        self.assertNotIn(SECRET, payload["response"])
        self.assertTrue(sibling_key.is_dir())

    @unittest.skipUnless(BWRAP_OK, "bubblewrap is unavailable")

    def test_read_only_role_writes_temp_but_not_worktree(self):
        with mock.patch("agy_task.stream.read_last_assistant_message", return_value=None):
            rc, payload, _ = self._run(
                "readonly-run", "WRITE_WORKTREE WRITE_TEMP", task_role="reviewer", group="review",
            )
        self.assertEqual(rc, 0, payload)
        self.assertIn("worktree=blocked", payload["response"])
        self.assertIn("temp=ok", payload["response"])
        self.assertFalse((self.root / "hello.txt").exists())
        self.assertTrue((self.temp_dir / "scratch.txt").is_file())

    @unittest.skipUnless(BWRAP_OK, "bubblewrap is unavailable")

    def test_declared_read_only_dir_in_worktree_is_not_writable(self):
        data_dir = self.root / "data"
        data_dir.mkdir()
        (self.root / ".coding-compass.toml").write_text(
            f"read_only_dirs = {json.dumps([str(data_dir)])}\n", encoding="utf-8",
        )
        with mock.patch("agy_task.stream.read_last_assistant_message", return_value=None):
            rc, payload, _ = self._run("readonly-dir-run", "WRITE_WORKTREE WRITE_RO_DIR")
        self.assertEqual(rc, 0, payload)
        self.assertIn("worktree=ok", payload["response"])
        self.assertIn("readonly=blocked", payload["response"])
        self.assertTrue((self.root / "hello.txt").is_file())
        self.assertFalse((data_dir / "readonly.txt").exists())

    @unittest.skipUnless(BWRAP_OK, "bubblewrap is unavailable")

    def test_write_to_real_home_does_not_touch_host(self):
        target = Path(os.environ["HOME"]) / "zcode-escape-test.txt"
        with mock.patch.dict(os.environ, {"ZCODE_FAKE_ESCAPE": str(target)}), \
                mock.patch("agy_task.stream.read_last_assistant_message", return_value=None):
            rc, payload, _ = self._run("escape-run", "ESCAPE_HOME")
        self.assertEqual(rc, 0)
        self.assertFalse(target.exists())
        self.assertIn("escape=", payload["response"])

    @unittest.skipUnless(BWRAP_OK, "bubblewrap is unavailable")

    def test_timeout_kills_background_child(self):
        ready = self.temp_dir / "ready-timeout"
        survived = self.temp_dir / "survived-timeout"
        env = {"ZCODE_FAKE_READY": str(ready), "ZCODE_FAKE_SURVIVED": str(survived),
               "ZCODE_FAKE_DELAY": "2", "ZCODE_FAKE_PARENT_SLEEP": "30"}
        with mock.patch.dict(os.environ, env), \
                mock.patch("agy_task.stream.read_last_assistant_message", return_value=None):
            rc, payload, _ = self._run("timeout-run", "SPAWN_BG", timeout_sec=1.2)
        self.assertEqual(rc, 1)
        self.assertEqual(payload["status"], "TIMEOUT")
        self.assertTrue(ready.is_file())
        time.sleep(2.2)
        self.assertFalse(survived.exists())
        self.assertFalse(self._key("timeout-run").exists())

    @unittest.skipUnless(BWRAP_OK, "bubblewrap is unavailable")

    def test_stop_kills_background_child_and_cleans_key(self):
        ready = self.temp_dir / "ready-stop"
        survived = self.temp_dir / "survived-stop"
        env = {"ZCODE_FAKE_READY": str(ready), "ZCODE_FAKE_SURVIVED": str(survived),
               "ZCODE_FAKE_DELAY": "2", "ZCODE_FAKE_PARENT_SLEEP": "30"}

        def stop_when_ready():
            deadline = time.monotonic() + 5
            while not ready.is_file() and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(ready.is_file(), "fake ZCode tool did not start")
            return stop_worker("stop-run", self.runs)

        with mock.patch.dict(os.environ, env), \
                mock.patch("agy_task.stream.read_last_assistant_message", return_value=None), \
                ThreadPoolExecutor(max_workers=1) as executor:
            stop_result = executor.submit(stop_when_ready)
            rc, payload, _ = self._run("stop-run", "SPAWN_BG", timeout_sec=20)
            self.assertTrue(stop_result.result())
        self.assertIn(rc, (1, 130), payload)
        self.assertIn(payload["status"], ("STOPPED", "ERROR"))
        time.sleep(2.2)
        self.assertFalse(survived.exists())
        self.assertFalse(self._key("stop-run").exists())

    def test_stale_key_cleanup_keeps_running_run(self):
        active = self._key("active-run")
        dead = self._key("dead-run")
        active.mkdir(parents=True)
        dead.mkdir(parents=True)
        (active / "provider_config.json").write_text("x", encoding="utf-8")
        (dead / "provider_config.json").write_text("x", encoding="utf-8")
        active_run = self._write_run("active-run")
        data = json.loads((active_run / "run.json").read_text(encoding="utf-8"))
        data["host_pid"] = os.getpid()
        (active_run / "run.json").write_text(json.dumps(data), encoding="utf-8")
        dead_run = self._write_run("dead-run")
        data = json.loads((dead_run / "run.json").read_text(encoding="utf-8"))
        data["host_pid"] = 999999999
        (dead_run / "run.json").write_text(json.dumps(data), encoding="utf-8")
        cleanup_stale_key_dirs(self.runs)
        self.assertTrue(active.is_dir())
        self.assertFalse(dead.exists())

    def test_cleanup_scoped_to_runs_dir_hash(self):
        other_runs = self.root.parent / "runs-other"
        other_run = other_runs / "other-run"
        other_run.mkdir(parents=True)
        (other_run / "run.json").write_text(json.dumps({
            "run_id": "other-run", "agent": "zcode", "host_pid": os.getpid(),
        }), encoding="utf-8")
        other_key = key_dir_for("other-run", other_runs)
        other_key.mkdir(parents=True)
        (other_key / "provider_config.json").write_text("{}", encoding="utf-8")
        cleanup_stale_key_dirs(self.runs)
        self.assertTrue(other_key.is_dir())
        self._write_run("stop-scope")
        (self.runs / "stop-scope" / "turns" / "001").mkdir(parents=True)
        self.assertTrue(stop_worker("stop-scope", self.runs))
        self.assertTrue(other_key.is_dir())

    def test_zcode_key_cleanup_only_runs_for_zcode_agent(self):
        stop_run = self._write_run("stop-opencode")
        data = json.loads((stop_run / "run.json").read_text(encoding="utf-8"))
        data.update({"agent": "opencode", "backend": "opencode"})
        (stop_run / "run.json").write_text(json.dumps(data), encoding="utf-8")
        (stop_run / "turns" / "001").mkdir(parents=True)
        stop_key = self._key("stop-opencode")
        stop_key.mkdir(parents=True)
        self.assertTrue(stop_worker("stop-opencode", self.runs))
        self.assertTrue(stop_key.is_dir())
        runner_key = self._key("opencode-run")
        runner_key.mkdir(parents=True)
        with mock.patch.dict(os.environ, {"OPENCODE_BIN": "/bin/true"}), \
                mock.patch("agy_task.runner._execute_turn_proc", return_value=(0, False, None, "")), \
                mock.patch("agy_task.backends.opencode.auto_commit"), \
                mock.patch("agy_task.backends.zcode.cleanup_run_key_dir") as cleanup:
            run_headless_agy(
                "opencode-run", "prompt", self.root, runs_dir=self.runs,
                agent="opencode", model="relay/deepseek-v4.1-flash-eco",
                guard=True, no_account_check=True,
            )
        cleanup.assert_not_called()
        self.assertTrue(runner_key.is_dir())

    def test_stop_cleans_target_key_dir_but_keeps_other_runs(self):
        target = self._key("stop-target")
        other = self._key("still-running")
        target.mkdir(parents=True)
        other.mkdir(parents=True)
        run_dir = self._write_run("stop-target")
        (run_dir / "turns" / "001").mkdir(parents=True)
        other_run = self._write_run("still-running")
        data = json.loads((other_run / "run.json").read_text(encoding="utf-8"))
        data["host_pid"] = os.getpid()
        (other_run / "run.json").write_text(json.dumps(data), encoding="utf-8")
        self.assertTrue(stop_worker("stop-target", self.runs))
        self.assertFalse(target.exists())
        self.assertTrue(other.is_dir())


if __name__ == "__main__":
    unittest.main()
