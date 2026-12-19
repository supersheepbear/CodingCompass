"""Resume default refusal for a strong reviewer after two consecutive non-PASS turns."""

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS_DIR))
sys.path.insert(0, str(TESTS_DIR.parent / "scripts"))
try:
    from .helpers import wait_for_host_exit
    from .test_codex_backend import create_fake_codex_script
except ImportError:
    from helpers import wait_for_host_exit
    from test_codex_backend import create_fake_codex_script

CLI = TESTS_DIR.parent / "scripts" / "agy-task.py"
REFUSAL = "该 Sol 席已连续两轮未通过，按规矩由主管拍板收口；确要再审加 --allow-strong-recheck 并在 --why 写理由"


class ResumeStrongRecheckTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.home, self.runs, self.ws = self.tmp / "home", self.tmp / "runs", self.tmp / "ws"
        self.home.mkdir()
        self.ws.mkdir()
        self.next = self.tmp / "next.md"
        self.next.write_text(
            "## Goal\nReview again\n## Why\n续审：上一轮的结论不算数\n"
            "## Current state\nReady\n## Completion criteria\n- Checked\n"
            "## Validation\nbreadth: smallest\n",
            encoding="utf-8",
        )
        self.fake_codex = create_fake_codex_script(self.tmp / "fake_codex.py")
        self.fake_opencode = self.tmp / "fake_opencode.py"
        self.fake_opencode.write_text(
            """import json, uuid
sid = "ses_fake_review"
for ev in (
    {"type": "step_start", "sessionID": sid, "part": {"type": "step-start"}},
    {"type": "text", "sessionID": sid, "part": {"type": "text", "text": "Review ok\\n\\nVERDICT: PASS"}},
    {"type": "step_finish", "sessionID": sid, "part": {"type": "step-finish", "tokens": {"input": 10, "output": 5, "reasoning": 0, "cache": {"read": 0}}}},
):
    print(json.dumps(ev))
""",
            encoding="utf-8",
        )
        self.env = os.environ.copy()
        for key in (
            "AGY_TASK_RUN_ID", "AGY_TASK_AGENTS_CONFIG", "CLAUDE_CODE_SESSION_ID",
            "CLAUDE_SESSION_ID",
        ):
            self.env.pop(key, None)
        self.env.update(
            HOME=str(self.home),
            USERPROFILE=str(self.home),
            CODING_COMPASS_TEST="1",
            PYTHONIOENCODING="utf-8",
            CODEX_FAILOVER="0",
            CODEX_BIN=f"{sys.executable} {self.fake_codex}",
            OPENCODE_BIN=f"{sys.executable} {self.fake_opencode}",
            ODKEY_BIN="",
        )

    def cli(self, *args, timeout=30):
        return subprocess.run(
            [sys.executable, str(CLI), *args],
            env=self.env, cwd=self.tmp, capture_output=True, text=True,
            encoding="utf-8", timeout=timeout,
        )

    def make_run(self, run_id, *, agent, model, results, conversation_id="conv-review"):
        run_dir = self.runs / run_id
        (run_dir / "turns").mkdir(parents=True)
        data = {
            "run_id": run_id,
            "agent": agent,
            "backend": agent,
            "model": model,
            "group": "review",
            "task_role": "reviewer",
            "review_sequence": {"k": 1, "m": 1},
            "cwd": str(self.ws),
            "conversation_id": conversation_id,
            "parent_session_id": "sess-review",
            "turn_count": len(results),
            "latest_status": results[-1][0],
            "ticket_links": [{"repo": "owner/repo", "number": 732}],
        }
        (run_dir / "run.json").write_text(json.dumps(data), encoding="utf-8")
        for index, (status, response) in enumerate(results, start=1):
            turn = run_dir / "turns" / f"{index:03d}"
            turn.mkdir()
            result = {
                "conversation_id": conversation_id,
                "status": status,
                "exit_code": 0 if status == "SUCCESS" else 1,
                "response": response,
                "head_sha": "a" * 40,
            }
            (turn / "result.json").write_text(json.dumps(result), encoding="utf-8")
            (run_dir / "result.json").write_text(json.dumps(result), encoding="utf-8")
        return run_dir

    def resume(self, run_id, *extra):
        return self.cli(
            "resume", "--id", run_id, "--brief", str(self.next),
            "--why", "续审", "--runs-dir", str(self.runs),
            "--no-account-check", "--no-guard", *extra,
        )

    def wait_for_result(self, run_id, turn, timeout=30):
        path = self.runs / run_id / "turns" / f"{turn:03d}" / "result.json"
        deadline = time.monotonic() + timeout
        while not path.is_file() and time.monotonic() < deadline:
            time.sleep(0.02)
        return path.is_file()

    def test_two_non_pass_strong_turns_refused_without_new_turn(self):
        self.make_run(
            "strong-two", agent="codex", model="gpt-6.2-sol",
            results=[("SUCCESS", "VERDICT: FAIL"), ("SUCCESS", "VERDICT: BLOCK")],
        )
        for extra in ((), ("--foreground",)):
            with self.subTest(extra=extra):
                res = self.resume("strong-two", *extra)
                self.assertEqual(res.returncode, 2, res.stderr)
                self.assertIn(REFUSAL, res.stderr)
        self.assertFalse((self.runs / "strong-two" / "turns" / "003").exists())
        self.assertFalse((self.runs / "_plans" / "sess-review" / "decisions.jsonl").exists())

    def test_allow_switch_dispatches_and_records_why(self):
        self.make_run(
            "strong-allow", agent="codex", model="gpt-6.2-sol",
            results=[("SUCCESS", "VERDICT: FAIL"), ("SUCCESS", "VERDICT: FAIL")],
        )
        res = self.resume(
            "strong-allow", "--allow-strong-recheck", "--why", "主管确认再审",
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertTrue(self.wait_for_result("strong-allow", 3))
        self.assertTrue(wait_for_host_exit(self.runs, "strong-allow"))
        turn3 = self.runs / "strong-allow" / "turns" / "003" / "result.json"
        self.assertTrue(turn3.is_file())
        result = json.loads(turn3.read_text(encoding="utf-8"))
        self.assertEqual(result.get("status"), "SUCCESS")
        decisions = self.runs / "_plans" / "sess-review" / "decisions.jsonl"
        self.assertTrue(decisions.is_file())
        records = [json.loads(line) for line in decisions.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertEqual(records[-1]["kind"], "resume")
        self.assertEqual(records[-1]["why"], "主管确认再审")

    def test_pass_between_fails_resets_then_next_fail_refused(self):
        self.make_run(
            "strong-reset", agent="codex", model="gpt-6.2-sol",
            results=[
                ("SUCCESS", "VERDICT: FAIL"),
                ("SUCCESS", "VERDICT: PASS"),
                ("SUCCESS", "VERDICT: FAIL"),
            ],
        )
        res = self.resume("strong-reset", "--foreground")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertTrue(self.wait_for_result("strong-reset", 4))
        turn4 = self.runs / "strong-reset" / "turns" / "004" / "result.json"
        result = json.loads(turn4.read_text(encoding="utf-8"))
        result.update(status="SUCCESS", response="VERDICT: FAIL")
        turn4.write_text(json.dumps(result), encoding="utf-8")
        run_json = self.runs / "strong-reset" / "run.json"
        run_data = json.loads(run_json.read_text(encoding="utf-8"))
        run_data["latest_status"] = "SUCCESS"
        run_json.write_text(json.dumps(run_data), encoding="utf-8")
        refused = self.resume("strong-reset", "--foreground")
        self.assertEqual(refused.returncode, 2, refused.stderr)
        self.assertIn(REFUSAL, refused.stderr)
        self.assertFalse((self.runs / "strong-reset" / "turns" / "005").exists())

    def test_deepseek_executor_reviewer_still_resumes(self):
        self.make_run(
            "deepseek-two", agent="opencode", model="relay/deepseek-v4.1-flash",
            results=[("SUCCESS", "VERDICT: FAIL"), ("SUCCESS", "VERDICT: FAIL")],
        )
        res = self.resume("deepseek-two", "--foreground")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertTrue((self.runs / "deepseek-two" / "turns" / "003").is_dir())

    def test_error_or_timeout_turns_do_not_count_as_two_failures(self):
        for suffix, status in (("error", "ERROR"), ("timeout", "TIMEOUT")):
            with self.subTest(status=status):
                run_id = f"strong-{suffix}"
                self.make_run(
                    run_id, agent="codex", model="gpt-6.2-sol",
                    results=[("SUCCESS", "VERDICT: FAIL"), (status, "")],
                )
                res = self.resume(run_id, "--foreground")
                self.assertEqual(res.returncode, 0, res.stderr)
                self.assertTrue((self.runs / run_id / "turns" / "003").is_dir())


if __name__ == "__main__":
    unittest.main()
