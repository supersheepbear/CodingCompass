"""Tests verifying codex, agy, and opencode launch cleanly with briefs over 200KB."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

os.environ["CODING_COMPASS_TEST"] = "1"
os.environ.setdefault("AGY_TASK_BRIEF_CHECK", "0")

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from agy_task import main as agy_main
from agy_task.runner import run_headless_agy


def _write_fake_cli(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/usr/bin/env python3\n" + body, encoding="utf-8")
    path.chmod(0o755)
    return path


class LargeBriefStdinTest(unittest.TestCase):
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_large_brief_")).resolve()
        self.runs_dir = self.temp_dir / "runs"
        self.runs_dir.mkdir(parents=True)
        self.workspace = self.temp_dir / "workspace"
        self.workspace.mkdir(parents=True)
        subprocess.run(["git", "init"], cwd=self.workspace, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=self.workspace, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=self.workspace, check=True, capture_output=True)
        (self.workspace / "README.md").write_text("hi\n", encoding="utf-8")
        subprocess.run(["git", "add", "README.md"], cwd=self.workspace, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=self.workspace, check=True, capture_output=True)

        self.fake_codex = _write_fake_cli(
            self.temp_dir / "bin" / "fake_codex.py",
            """import json, sys
prompt = sys.stdin.read()
assert len(prompt.encode("utf-8")) > 200 * 1024
print(json.dumps({"type": "thread.started", "thread_id": "codex-big-1"}))
print(json.dumps({"type": "item.completed", "item": {"id": "m1", "type": "agent_message", "text": f"codex got {len(prompt)} chars"}}))
print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 5}}))
""",
        )
        self.fake_agy = _write_fake_cli(
            self.temp_dir / "bin" / "fake_agy.py",
            """import json, sys
args = sys.argv[1:]
assert "--input-format" in args and args[args.index("--input-format") + 1] == "stream-json"
assert args[args.index("-p") + 1] == ""
msg = json.loads(sys.stdin.readline())
text = msg["message"]["content"]
assert msg["event"] == "user" and msg["message"]["role"] == "user"
assert len(text.encode("utf-8")) > 200 * 1024
print(json.dumps({"event": "init", "conversation_id": "agy-big-1"}))
print(json.dumps({"event": "result", "result": {"conversation_id": "agy-big-1", "status": "SUCCESS", "response": f"agy got {len(text)} chars"}}))
""",
        )
        self.fake_opencode = _write_fake_cli(
            self.temp_dir / "bin" / "fake_opencode.py",
            """import json, sys
args = sys.argv[1:]
assert args[0] == "run" and args[1] == "-m"
prompt = sys.stdin.read()
assert len(prompt.encode("utf-8")) > 200 * 1024
print(json.dumps({"type": "step_start", "sessionID": "oc-big-1", "part": {"type": "step-start"}}))
print(json.dumps({"type": "text", "sessionID": "oc-big-1", "part": {"type": "text", "text": f"opencode got {len(prompt)} chars"}}))
print(json.dumps({"type": "step_finish", "sessionID": "oc-big-1", "part": {"type": "step-finish", "tokens": {"input": 10, "output": 5, "reasoning": 0, "cache": {"read": 0}}}}))
""",
        )

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_three_backends_launch_with_brief_over_200kb(self):
        big_prompt = "BIG_BRIEF_MARKER_" + ("A" * (220 * 1024))
        env = {
            "CODEX_BIN": f"{sys.executable} {self.fake_codex}",
            "AGY_BIN": str(self.fake_agy),
            "OPENCODE_BIN": f"{sys.executable} {self.fake_opencode}",
            "ODKEY_BIN": "",
        }
        with mock.patch.dict(os.environ, env):
            for agent, model, expected_prefix in (
                ("codex", "gpt-6.2-sol", "codex got "),
                ("agy", "gemini-4-neon-high", "agy got "),
                ("opencode", "relay/deepseek-v4.1-flash-eco", "opencode got "),
            ):
                with self.subTest(agent=agent):
                    task_id = f"big-{agent}"
                    rc = run_headless_agy(
                        task_id=task_id,
                        prompt=big_prompt,
                        cwd=self.workspace,
                        runs_dir=self.runs_dir,
                        guard=True,
                        no_account_check=True,
                        agent=agent,
                        model=model,
                        effort="high",
                        group="roundtable",
                    )
                    self.assertEqual(rc, 0)
                    result = json.loads((self.runs_dir / task_id / "result.json").read_text(encoding="utf-8"))
                    self.assertEqual(result["status"], "SUCCESS")
                    self.assertIn(expected_prefix, result["response"])

    def test_roundtable_round2_over_200kb_launches_all_three_backends(self):
        big_chunk = "R1_CHUNK_" + ("X" * (60 * 1024))
        codex_r = _write_fake_cli(
            self.temp_dir / "bin" / "rt_codex.py",
            f"""import json, sys
prompt = sys.stdin.read()
reply = {big_chunk!r} if "## Positions" not in prompt else f"codex r2 saw {{len(prompt)}}"
print(json.dumps({{"type": "thread.started", "thread_id": "c-rt"}}))
print(json.dumps({{"type": "item.completed", "item": {{"id": "m1", "type": "agent_message", "text": reply}}}}))
print(json.dumps({{"type": "turn.completed", "usage": {{"input_tokens": 1, "output_tokens": 1}}}}))
""",
        )
        agy_r = _write_fake_cli(
            self.temp_dir / "bin" / "rt_agy.py",
            f"""import json, sys
args = sys.argv[1:]
prompt = json.loads(sys.stdin.readline())["message"]["content"] if "--input-format" in args else args[args.index("-p") + 1]
reply = {big_chunk!r} if "## Positions" not in prompt else f"agy r2 saw {{len(prompt)}}"
print(json.dumps({{"event": "init", "conversation_id": "a-rt"}}))
print(json.dumps({{"event": "result", "result": {{"conversation_id": "a-rt", "status": "SUCCESS", "response": reply}}}}))
""",
        )
        oc_r = _write_fake_cli(
            self.temp_dir / "bin" / "rt_oc.py",
            f"""import json, sys
args = sys.argv[1:]
prompt = sys.stdin.read() if args[1] == "-m" else args[1]
reply = {big_chunk!r} if "## Positions" not in prompt else f"opencode r2 saw {{len(prompt)}}"
print(json.dumps({{"type": "step_start", "sessionID": "o-rt", "part": {{"type": "step-start"}}}}))
print(json.dumps({{"type": "text", "sessionID": "o-rt", "part": {{"type": "text", "text": reply}}}}))
print(json.dumps({{"type": "step_finish", "sessionID": "o-rt", "part": {{"type": "step-finish", "tokens": {{"input": 1, "output": 1, "reasoning": 0, "cache": {{"read": 0}}}}}}}}))
""",
        )
        q_file = self.temp_dir / "q.md"
        q_file.write_text("Big roundtable question?", encoding="utf-8")
        env = {
            "CODEX_BIN": f"{sys.executable} {codex_r}",
            "AGY_BIN": str(agy_r),
            "OPENCODE_BIN": f"{sys.executable} {oc_r}",
            "ODKEY_BIN": "",
        }
        models = "codex/gpt-6.1-sol,agy/gemini-4-neon-high,opencode/relay/deepseek-v4.1-flash-eco"
        with mock.patch.dict(os.environ, env):
            agy_main([
                "roundtable", "--question", str(q_file), "--models", models,
                "--why", "test >200KB round2", "--rounds", "2",
                "--id", "rt-big-200k", "--cwd", str(self.workspace), "--runs-dir", str(self.runs_dir),
            ])
        meta = json.loads((self.runs_dir / "_roundtables" / "rt-big-200k" / "roundtable.json").read_text(encoding="utf-8"))
        self.assertEqual(len(meta["roles"]), 3)
        for role in meta["roles"]:
            r2_res = json.loads((self.runs_dir / role["worker_id_r2"] / "result.json").read_text(encoding="utf-8"))
            self.assertEqual(r2_res["status"], "SUCCESS")
            self.assertIn("r2 saw", r2_res["response"])


if __name__ == "__main__":
    unittest.main()
