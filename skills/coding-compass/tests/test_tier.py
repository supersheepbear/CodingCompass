"""Tests for brief tier mapping and automatic retry on failure."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from agy_task.brief_rules import map_tier, parse_tier
from agy_task import run_headless_agy

try:
    from .helpers import spawn_cmd, slow
except ImportError:
    from helpers import spawn_cmd, slow

AGY_TASK_PY = SCRIPTS_DIR / "agy-task.py"

FAKE_AGY_RECORDING_SCRIPT = """import json
import os
from pathlib import Path
import sys

args = sys.argv[1:]
conv_id = "conv-tier-1"
for i, arg in enumerate(args):
    if arg == "--conversation" and i + 1 < len(args):
        conv_id = args[i + 1]

effort = None
for i, arg in enumerate(args):
    if arg == "--effort" and i + 1 < len(args):
        effort = args[i + 1]

log_file = Path(os.environ["FAKE_AGY_LOG"])
entries = []
if log_file.is_file():
    try:
        entries = json.loads(log_file.read_text(encoding="utf-8"))
    except Exception:
        entries = []

call_index = len(entries) + 1
entries.append({
    "call_index": call_index,
    "argv": args,
    "effort": effort,
    "conversation_id": conv_id,
})
log_file.write_text(json.dumps(entries, indent=2), encoding="utf-8")

fail_on_call = os.environ.get("FAKE_AGY_FAIL_ON_CALL", "1").split(",")
override_status = os.environ.get("FAKE_AGY_STATUS")

print(json.dumps({"event": "init", "conversation_id": conv_id}))
if override_status:
    print(json.dumps({
        "event": "result",
        "result": {
            "conversation_id": conv_id,
            "status": override_status,
            "response": f"Call {call_index} ended with {override_status}",
            "duration_seconds": 0.1,
            "num_turns": 1,
            "usage": {"total_tokens": 10}
        }
    }))
    sys.exit(0)
elif str(call_index) in fail_on_call:
    print(json.dumps({
        "event": "result",
        "result": {
            "conversation_id": conv_id,
            "status": "FAILED",
            "response": f"Call {call_index} failed at effort {effort}",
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
            "conversation_id": conv_id,
            "status": "SUCCESS",
            "response": f"Call {call_index} succeeded at effort {effort}",
            "duration_seconds": 0.1,
            "num_turns": 1,
            "usage": {"total_tokens": 10}
        }
    }))
    sys.exit(0)
"""


class TestTierUnit(unittest.TestCase):
    def test_parse_tier_defaults_to_standard(self):
        self.assertEqual(parse_tier(""), "标准")
        self.assertEqual(parse_tier(None), "标准")
        self.assertEqual(parse_tier("Some brief without tier"), "标准")

    def test_parse_tier_from_brief_text(self):
        brief_qing = "## Goal\nDo task\nTier: 轻\n## Validation\nbreadth: smallest"
        self.assertEqual(parse_tier(brief_qing), "轻")

        brief_std = "## Goal\nDo task\nTier: 标准\n## Validation\nbreadth: smallest"
        self.assertEqual(parse_tier(brief_std), "标准")

        brief_adv = "## Goal\nDo task\nTier: 高级\n## Validation\nbreadth: smallest"
        self.assertEqual(parse_tier(brief_adv), "高级")

    def test_parse_tier_from_cli_arg(self):
        self.assertEqual(parse_tier("", tier_arg="轻"), "轻")
        self.assertEqual(parse_tier("Tier: 高级", tier_arg="轻"), "轻")
        with self.assertRaises(ValueError):
            parse_tier("", tier_arg="invalid")

    def test_map_tier_values(self):
        qing = map_tier("轻")
        self.assertEqual(qing["size"], "small")
        self.assertEqual(qing["effort"], "medium")
        self.assertEqual(qing["budget_sec"], 600)

        std = map_tier("标准")
        self.assertEqual(std["size"], "medium")
        self.assertEqual(std["effort"], "high")
        self.assertEqual(std["budget_sec"], 1200)

        adv = map_tier("高级")
        self.assertEqual(adv["size"], "large")
        self.assertEqual(adv["effort"], "high")
        self.assertEqual(adv["budget_sec"], 1800)


@slow
class TestTierSpawnAndRetry(unittest.TestCase):
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_tier_"))
        self.runs_dir = self.temp_dir / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.workspace = self.temp_dir / "workspace"
        self.workspace.mkdir(parents=True, exist_ok=True)

        self.fake_agy = self.temp_dir / "fake_agy.py"
        self.fake_agy.write_text(FAKE_AGY_RECORDING_SCRIPT, encoding="utf-8")
        self.log_file = self.temp_dir / "fake_agy_log.json"

        self.orig_env = os.environ.copy()
        os.environ["AGY_BIN"] = str(self.fake_agy)
        os.environ["FAKE_AGY_LOG"] = str(self.log_file)
        os.environ.setdefault("CODING_COMPASS_TEST", "1")
        os.environ["AGY_TASK_BRIEF_CHECK"] = "1"

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.orig_env)
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def _write_brief(self, tier_line: str = "") -> Path:
        p = self.workspace / "brief.md"
        content = (
            "## Goal\nTest tier\n"
            "## Why\nTesting tier mapping and retry\n"
            "## Current state\nStarting from commit 463fb7b\n"
            + (f"{tier_line}\n" if tier_line else "")
            + "## Completion criteria\n- [ ] pass test\n"
            "## Validation\nbreadth: smallest\n"
        )
        p.write_text(content, encoding="utf-8")
        return p

    def _run_spawn(self, brief_path: Path, extra_args: list[str] | None = None) -> subprocess.CompletedProcess:
        cmd = spawn_cmd(
            model="gemini-3.8-flash-medium",
            id='tier-test-run',
            brief=brief_path,
            cwd=self.workspace,
            runs_dir=self.runs_dir,
            why='testing tier spawn',
            no_account_check=True,
            no_guard=True,
            group='smoke',
        )
        if extra_args:
            cmd.extend(extra_args)
        return subprocess.run(cmd, capture_output=True, text=True, env=os.environ.copy())

    def test_spawn_tier_mappings_recorded_in_run_json(self):
        """Tier controls size and budget while the configured model keeps its effort."""
        cases = [
            ("轻", "small", 600, "medium"),
            ("标准", "medium", 1200, "medium"),
            ("高级", "large", 1800, "medium"),
        ]
        for tier, expected_size, expected_budget, expected_effort in cases:
            run_id = f"run-tier-{tier}"
            brief_file = self.workspace / f"brief_{tier}.md"
            brief_file.write_text(
                "## Goal\nDo task\n## Why\nWhy\n## Current state\nCommit 463fb7b\n"
                f"Tier: {tier}\n"
                "## Completion criteria\n- [ ] done\n## Validation\nbreadth: smallest\n",
                encoding="utf-8",
            )
            # Ensure fake agy succeeds on call 1
            os.environ["FAKE_AGY_FAIL_ON_CALL"] = ""
            cmd = spawn_cmd(
            model="gemini-3.8-flash-medium",
                id=run_id,
                tier=tier,
                brief=brief_file,
                cwd=self.workspace,
                runs_dir=self.runs_dir,
                why=f'test {tier}',
                no_account_check=True,
                no_guard=True,
                group='smoke',
            )
            res = subprocess.run(cmd, capture_output=True, text=True, env=os.environ.copy())
            self.assertEqual(res.returncode, 0, f"Spawn failed for tier {tier}: err={res.stderr} out={res.stdout}")

            run_json = self.runs_dir / run_id / "run.json"
            self.assertTrue(run_json.is_file())
            data = json.loads(run_json.read_text(encoding="utf-8"))
            self.assertEqual(data.get("tier"), tier)
            self.assertEqual(data.get("effort"), expected_effort)
            self.assertEqual(data.get("budget_sec"), expected_budget)

    def test_qing_tier_automatic_high_effort_retry_on_failure(self):
        """A 轻 run failing on turn 1 at medium effort is retried once at high effort."""
        brief_file = self._write_brief("Tier: 轻")
        # Fail on call 1, succeed on call 2
        os.environ["FAKE_AGY_FAIL_ON_CALL"] = "1"

        res = self._run_spawn(brief_file)
        self.assertEqual(res.returncode, 0, f"Spawn expected 0 after retry, got: {res.stderr}\n{res.stdout}")

        # Check fake agy log
        self.assertTrue(self.log_file.is_file())
        calls = json.loads(self.log_file.read_text(encoding="utf-8"))
        self.assertEqual(len(calls), 2)
        # Call 1: medium effort
        self.assertEqual(calls[0]["effort"], "medium")
        # Call 2: high effort
        self.assertEqual(calls[1]["effort"], "high")

        # Check run.json
        run_json = self.runs_dir / "tier-test-run" / "run.json"
        data = json.loads(run_json.read_text(encoding="utf-8"))
        self.assertEqual(data.get("tier"), "轻")
        self.assertEqual(data.get("effort"), "high")
        self.assertTrue(data.get("tier_retried"))
        self.assertEqual(data.get("turn_count"), 2)
        self.assertEqual(data.get("latest_status"), "SUCCESS")

    def test_qing_tier_never_retries_a_second_time(self):
        """A 轻 run failing both turn 1 and turn 2 stops and does not attempt a third turn."""
        brief_file = self._write_brief("Tier: 轻")
        # Fail on call 1 AND call 2
        os.environ["FAKE_AGY_FAIL_ON_CALL"] = "1,2,3"

        res = self._run_spawn(brief_file)
        self.assertNotEqual(res.returncode, 0)

        # Check fake agy log: exactly 2 calls, not 3
        calls = json.loads(self.log_file.read_text(encoding="utf-8"))
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]["effort"], "medium")
        self.assertEqual(calls[1]["effort"], "high")

    def test_qing_tier_no_retry_on_blocked_or_needs_approval(self):
        """A 轻 run ending in BLOCKED or NEEDS_APPROVAL is never retried."""
        brief_file = self._write_brief("Tier: 轻")
        os.environ["FAKE_AGY_STATUS"] = "BLOCKED"

        res = self._run_spawn(brief_file)

        # fake agy called only once
        calls = json.loads(self.log_file.read_text(encoding="utf-8"))
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["effort"], "medium")

        run_json = self.runs_dir / "tier-test-run" / "run.json"
        data = json.loads(run_json.read_text(encoding="utf-8"))
        self.assertFalse(data.get("tier_retried", False))
        self.assertEqual(data.get("turn_count"), 1)

    def test_spawn_cli_tier_flag_overrides_brief(self):
        """CLI --tier flag overrides brief's Tier line."""
        brief_file = self._write_brief("Tier: 标准")
        os.environ["FAKE_AGY_FAIL_ON_CALL"] = ""

        res = self._run_spawn(brief_file, extra_args=["--tier", "高级"])
        self.assertEqual(res.returncode, 0)

        run_json = self.runs_dir / "tier-test-run" / "run.json"
        data = json.loads(run_json.read_text(encoding="utf-8"))
        self.assertEqual(data.get("tier"), "高级")
        self.assertEqual(data.get("effort"), "medium")
        self.assertEqual(data.get("budget_sec"), 1800)


class TestRoundtableBriefValidation(unittest.TestCase):
    def test_roundtable_brief_passes_validate_brief(self):
        """Roundtable brief passes validate_brief with all required sections and baseline sha."""
        from agy_task.briefs import validate_brief
        import tempfile

        with tempfile.TemporaryDirectory() as td:
            cwd = Path(td)
            sha = "463fb7b"
            brief_text = f"""## Goal
Analyze the question below and provide your answer and recommendation.

## Why
Roundtable consultation: test why

## Current state
Read-only roundtable consultation from commit {sha}. Tools are limited to read/search. Do not make edits.

## Completion criteria
- [ ] question answered thoroughly

## Validation
breadth: smallest

## Question
What architecture to use?
"""
            errs = validate_brief(brief_text)
            self.assertEqual(errs, [])


if __name__ == "__main__":
    unittest.main()
