"""Review handoff strips old tail notes before embedding the first brief."""

import json
from pathlib import Path
import tempfile
import unittest

from agy_task.dispatch_brief import get_quick_checks_note
from agy_task.resume_session import _prepare_resume_session


class ResumeSessionNotesTest(unittest.TestCase):
    def test_review_handoff_keeps_one_quick_checks_note(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            run_dir = root / "run"
            turn = run_dir / "turns" / "001"
            turn.mkdir(parents=True)
            note = get_quick_checks_note()
            (turn / "brief.md").write_text(
                f"## Goal\nx\n\n{note}\n", encoding="utf-8"
            )
            (turn / "result.json").write_text(
                json.dumps({"status": "SUCCESS", "response": "PASS"}),
                encoding="utf-8",
            )
            resume_brief = f"## Goal\nx\n\n{note}\n"
            prompt, _, _, fresh = _prepare_resume_session(
                "codex", 2, resume_brief, "conv", run_dir, {"group": "review"}, root,
            )
            self.assertTrue(fresh)
            self.assertEqual(prompt.count(note), 1)
            prev_copy = root / "resume-turn-002-previous-result.json"
            rule_copy = root / "resume-turn-002-review-verdict.md"
            self.assertIn(prev_copy.as_posix(), prompt)
            self.assertIn(rule_copy.as_posix(), prompt)
            prev_text = prev_copy.read_text(encoding="utf-8")
            self.assertIn("PASS", prev_text)
            self.assertIn((turn / "result.json").as_posix(), prev_text)
            self.assertTrue(rule_copy.read_text(encoding="utf-8").strip())
            self.assertNotIn("## 第一轮原始说明", prompt)
            self.assertNotIn("上一轮：", prompt)
            self.assertNotIn("PASS\n", prompt)

    def test_review_handoff_copies_only_reply_and_source_path(self) -> None:
        secret = "sk-abcdef1234567890abcdef123456"
        basic = "Basic " + "dXNlcjpwYXNz"
        owner_mail = "owner" + "@" + "example.com"
        other_mail = "other" + "@" + "example.com"
        commit = "1234567890abcdef1234567890abcdef12345678"
        log_path = "/tmp/run-abc123/logs/turn-001.log"
        response = f"Review found commit {commit}; full log {log_path}"
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            run_dir = root / "run"
            turn = run_dir / "turns" / "001"
            turn.mkdir(parents=True)
            (turn / "result.json").write_text(json.dumps({
                "status": "ERROR", "exit_code": 1, "response": response,
                "account": owner_mail,
                "error": f"401 {basic}; Authorization: Bearer {secret}; {owner_mail}",
                "error_details": {"stderr_tail": f"{basic}\nAuthorization: Bearer {secret}\n{owner_mail}"},
                "recovered_errors": [{"email": other_mail, "detail": f"mail {owner_mail}"}],
            }), encoding="utf-8")
            (turn / "stderr.txt").write_text(
                f"{basic}\nAuthorization: Bearer {secret}\n", encoding="utf-8"
            )
            prompt, _, _, _ = _prepare_resume_session(
                "codex", 2, "## Goal\nx\n", "conv", run_dir, {"group": "review"}, root,
            )
            prev_copy = root / "resume-turn-002-previous-result.json"
            self.assertIn(prev_copy.as_posix(), prompt)
            text = prev_copy.read_text(encoding="utf-8")
            self.assertIn(response, text)
            self.assertIn(commit, text)
            self.assertIn(log_path, text)
            self.assertIn(f"原 result.json：{(turn / 'result.json').as_posix()}", text)
            for forbidden in (
                secret, "dXNlcjpwYXNz", basic, owner_mail, other_mail,
                "error_details", "stderr_tail", "account", "failed 401",
            ):
                self.assertNotIn(forbidden, text)


if __name__ == "__main__":
    unittest.main()
