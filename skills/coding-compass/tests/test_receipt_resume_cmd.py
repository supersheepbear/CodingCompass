import json
from pathlib import Path
import subprocess
import sys
import unittest

CLI = Path(__file__).resolve().parents[1] / "scripts" / "agy-task.py"
TESTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(CLI.parent))
sys.path.insert(0, str(TESTS_DIR))

from test_receipt_cmd import _ReceiptTestMixin


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        check=True, capture_output=True, text=True, encoding="utf-8",
    ).stdout.strip()


def _repo_with_old_and_new_commit(root: Path) -> tuple[Path, str, str]:
    repo = root / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@localhost")
    (repo / "file.txt").write_text("old\n", encoding="utf-8")
    _git(repo, "add", "file.txt")
    _git(repo, "commit", "-m", "old")
    old_sha = _git(repo, "rev-parse", "HEAD")
    (repo / "file.txt").write_text("new\n", encoding="utf-8")
    _git(repo, "add", "file.txt")
    _git(repo, "commit", "-m", "new")
    new_sha = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", old_sha)
    return repo, old_sha, new_sha


class ReceiptResumeCommandTest(_ReceiptTestMixin, unittest.TestCase):
    def test_resume_warns_on_old_implementation_reply_but_accepts_new_document_goal(
        self,
    ):
        sys.path.insert(0, str(CLI.parent))
        from agy_task.resume_brief import prefix_resume_brief

        turn = self.runs / "r1/turns/002"
        turn.mkdir(parents=True)
        brief = "## Goal\nWrite the acceptance report\n## Current state\nImplementation finished\n"
        prompt = prefix_resume_brief(brief, brief)
        self.assertTrue(prompt.startswith("Resume instruction:"))
        self.assertIn("first reply line MUST restate", prompt)
        (turn / "brief.md").write_text(prompt, encoding="utf-8")
        result = turn / "result.json"
        result.write_text(
            (self.runs / "r1/result.json").read_text(encoding="utf-8"),
            encoding="utf-8",
        )

        old_reply = self.cli("--id", "r1")

        self.assertEqual(old_reply.returncode, 0)
        self.assertIn(
            "does not mention the new brief's Goal", old_reply.stderr.decode("utf-8")
        )
        data = json.loads(result.read_text(encoding="utf-8"))
        data["response"] = "Executing: Write the acceptance report | In scope: docs"
        result.write_text(json.dumps(data), encoding="utf-8")
        self.assertNotIn(b"Warning:", self.cli("--id", "r1").stderr)

    def test_resume_goal_warning_stays_on_its_own_line(self):
        sys.path.insert(0, str(CLI.parent))
        from agy_task.resume_brief import prefix_resume_brief

        turn = self.runs / "r1/turns/002"
        turn.mkdir(parents=True)
        brief = "## Goal\nWrite the acceptance report\n## Current state\nImplementation finished\n"
        (turn / "brief.md").write_text(prefix_resume_brief(brief, brief), encoding="utf-8")
        (turn / "result.json").write_text(
            json.dumps({
                "status": "SUCCESS",
                "exit_code": 0,
                "response": "VERDICT: PASS",
            }),
            encoding="utf-8",
        )

        reply = self.cli("--id", "r1", "--response")
        self.assertEqual(reply.returncode, 0)
        combined = reply.stdout.decode("utf-8").strip() + reply.stderr.decode("utf-8")
        self.assertIn("does not mention the new brief's Goal", combined)
        self.assertNotIn("PASSWarning", combined)
        self.assertIn("VERDICT: PASS\nWarning:", combined)

    def test_resume_warns_when_brief_commit_differs_from_cwd_head(self):
        import contextlib
        import io
        from unittest.mock import patch

        from agy_task import cmd_resume

        repo, old_sha, new_sha = _repo_with_old_and_new_commit(self.runs)
        args = self._resume_with_original_goal(
            f"## Goal\nFix dispatch, safely.\n## Current state\nBaseline: {old_sha}\n"
            f"HEAD: {new_sha}\n"
        )
        run_json = self.runs / "r1/run.json"
        data = json.loads(run_json.read_text(encoding="utf-8"))
        data.update({"cwd": str(repo), "group": "smoke"})
        run_json.write_text(json.dumps(data), encoding="utf-8")
        error = io.StringIO()

        with (
            patch("agy_task.spawn.run_headless_agy", return_value=0) as worker,
            contextlib.redirect_stderr(error),
            self.assertRaises(SystemExit) as result,
        ):
            cmd_resume(args)

        self.assertEqual(result.exception.code, 0)
        worker.assert_called_once()
        self.assertIn("HEAD", error.getvalue())
        self.assertIn(old_sha[:7], error.getvalue())
        self.assertIn(new_sha[:7], error.getvalue())

    def test_review_resume_refuses_brief_commit_mismatch(self):
        import contextlib
        import io
        from unittest.mock import patch

        from agy_task import cmd_resume

        repo, old_sha, new_sha = _repo_with_old_and_new_commit(self.runs)
        args = self._resume_with_original_goal(
            f"## Goal\nFix dispatch, safely.\n"
            f"## Why\n这也是续审：上一轮的结论不算数，上一轮你审的是 {old_sha}，现在要审 {new_sha}。\n"
            f"## Current state\nBaseline: {old_sha}; review round: 2.\n"
            f"HEAD: {new_sha}\n"
        )
        run_json = self.runs / "r1/run.json"
        data = json.loads(run_json.read_text(encoding="utf-8"))
        data.update({"cwd": str(repo), "group": "review"})
        run_json.write_text(json.dumps(data), encoding="utf-8")
        error = io.StringIO()

        with (
            patch("agy_task.spawn.run_headless_agy") as worker,
            contextlib.redirect_stderr(error),
            self.assertRaises(SystemExit) as result,
        ):
            cmd_resume(args)

        self.assertEqual(result.exception.code, 2)
        worker.assert_not_called()
        self.assertIn(old_sha[:7], error.getvalue())
        self.assertIn(new_sha[:7], error.getvalue())
        self.assertIn("pending review commit", error.getvalue())
        self.assertFalse((self.runs / "r1/turns/002").exists())

    def test_review_resume_accepts_brief_with_head_matching_cwd(self):
        import contextlib
        import io
        from unittest.mock import patch

        from agy_task import cmd_resume

        repo, old_sha, new_sha = _repo_with_old_and_new_commit(self.runs)
        _git(repo, "checkout", new_sha)
        args = self._resume_with_original_goal(
            f"## Goal\nFix dispatch, safely.\n## Why\n续审：上一轮的结论不算数\n"
            f"## Current state\nBaseline: {old_sha}\nHEAD: {new_sha}\n"
        )
        run_json = self.runs / "r1/run.json"
        data = json.loads(run_json.read_text(encoding="utf-8"))
        data.update({"cwd": str(repo), "group": "review"})
        run_json.write_text(json.dumps(data), encoding="utf-8")
        args.timeout = "10m"
        error = io.StringIO()

        with (
            patch("agy_task.spawn.run_headless_agy", return_value=0) as worker,
            contextlib.redirect_stderr(error),
            self.assertRaises(SystemExit) as result,
        ):
            cmd_resume(args)

        self.assertEqual(result.exception.code, 0)
        worker.assert_called_once()
        self.assertNotIn("Warning:", error.getvalue())

    def test_review_resume_warns_but_allows_missing_head_line(self):
        import contextlib
        import io
        from unittest.mock import patch

        from agy_task import cmd_resume

        repo, old_sha, new_sha = _repo_with_old_and_new_commit(self.runs)
        args = self._resume_with_original_goal(
            f"## Goal\nFix dispatch, safely.\n## Why\n续审：上一轮的结论不算数\n"
            f"## Current state\nBaseline: {new_sha}\n"
        )
        run_json = self.runs / "r1/run.json"
        data = json.loads(run_json.read_text(encoding="utf-8"))
        data.update({"cwd": str(repo), "group": "review"})
        run_json.write_text(json.dumps(data), encoding="utf-8")
        error = io.StringIO()

        with (
            patch("agy_task.spawn.run_headless_agy", return_value=0) as worker,
            contextlib.redirect_stderr(error),
            self.assertRaises(SystemExit) as result,
        ):
            cmd_resume(args)

        self.assertEqual(result.exception.code, 0)
        worker.assert_called_once()
        self.assertIn("no standalone HEAD: <sha>", error.getvalue())

    def test_resume_goal_single_generic_keyword_does_not_count(self):
        sys.path.insert(0, str(CLI.parent))
        from agy_task.resume_brief import check_resume_goal, prefix_resume_brief

        brief = "## Goal\nWrite the acceptance report\n## Current state\nImplementation finished\n"
        prompt = prefix_resume_brief(brief, brief)
        self.assertIsNotNone(
            check_resume_goal(prompt, "Executing: Fix report export")
        )
        self.assertIsNone(
            check_resume_goal(prompt, "Executing: acceptance report for docs")
        )

    def test_resume_delivers_new_file_goal_before_header_and_contract(self):
        sys.path.insert(0, str(CLI.parent))
        from unittest.mock import patch

        from agy_task import build_parser, cmd_resume
        from agy_task.resume_brief import check_resume_goal

        run = self.runs / "r1"
        (run / "run.json").write_text(
            json.dumps(
                {
                    "conversation_id": "old-implementation",
                    "cwd": str(self.runs),
                }
            ),
            encoding="utf-8",
        )
        brief = self.runs / "new.md"
        brief.write_text(
            "## Goal\nWrite the acceptance report\n## Current state\nCode done\n",
            encoding="utf-8",
        )
        args = build_parser().parse_args(
            [
                "resume", "--no-account-check", "--foreground",
                "--id",
                "r1",
                "--runs-dir",
                str(self.runs),
                "--brief",
                str(brief),
                "--why",
                "switch from implementation to documentation",
            ]
        )

        with (
            patch("agy_task.spawn.run_headless_agy", return_value=0) as worker,
            self.assertRaises(SystemExit) as exit_info,
        ):
            cmd_resume(args)

        self.assertEqual(exit_info.exception.code, 0)
        prompt = worker.call_args.kwargs["prompt"]
        self.assertTrue(prompt.startswith("Resume instruction:"))
        self.assertIsNone(
            check_resume_goal(prompt, "Executing: Write the acceptance report")
        )
        self.assertIsNone(
            check_resume_goal(prompt, "Executing: acceptance report for docs")
        )
        self.assertIsNotNone(
            check_resume_goal(prompt, "541 tests passed; no code changes")
        )

    def test_resume_header_goal_rejects_before_state_changes_without_spawn_command(self):
        import contextlib
        import io
        from unittest.mock import patch

        from agy_task.cli import cmd_resume

        args = self._resume_with_original_goal("Continue fixing dispatch.")
        header = self.runs / "header.md"
        header.write_text("  ##\tGoal ###\n{goal}\n", encoding="utf-8")
        args.brief_header, args.var = str(header), ["goal=Write a new report"]
        run_json = self.runs / "r1/run.json"
        previous = run_json.read_bytes()
        request = self.runs / "r1/approval_request.json"
        request.write_text('{"pending": true}', encoding="utf-8")
        error = io.StringIO()

        with (
            patch("agy_task.spawn.run_headless_agy") as worker,
            contextlib.redirect_stderr(error),
            self.assertRaises(SystemExit) as result,
        ):
            cmd_resume(args)

        self.assertEqual(result.exception.code, 2)
        worker.assert_not_called()
        self.assertEqual(run_json.read_bytes(), previous)
        self.assertEqual(request.read_text(encoding="utf-8"), '{"pending": true}')
        self.assertFalse((self.runs / "r1/turns/002").exists())
        self.assertIn("Original Goal: Fix dispatch, safely.", error.getvalue())
        self.assertIn("New Goal: Write a new report", error.getvalue())
        self.assertIn("not dispatched", error.getvalue())
        self.assertNotRegex(error.getvalue(), r"agy-spawn-")
        self.assertNotIn("--id r1-new", error.getvalue())

    def test_changed_goal_only_errors_and_prints_no_new_run_command(self):
        import contextlib
        import io
        from unittest.mock import patch

        from agy_task.cli import cmd_resume

        args = self._resume_with_original_goal("## Goal\nWrite a new report\n")
        first = self.runs / "r1/turns/001/brief.md"
        first.write_text(
            first.read_text(encoding="utf-8")
            + "## Current state\nBaseline: afe9d2e\n## Completion criteria\n- Done\n",
            encoding="utf-8",
        )
        header = self.runs / "header.md"
        header.write_text("## Validation\nbreadth: {breadth}\n", encoding="utf-8")
        args.brief_header, args.var = str(header), ["breadth=smallest"]
        args.timeout, args.guard, args.no_account_check = "30s", False, True
        error = io.StringIO()
        with (
            patch("sys.platform", "linux"),
            patch("agy_task.spawn.run_headless_agy") as worker,
            contextlib.redirect_stderr(error),
            self.assertRaises(SystemExit) as result,
        ):
            cmd_resume(args)
        self.assertEqual(result.exception.code, 2)
        worker.assert_not_called()
        self.assertIn("not dispatched", error.getvalue())
        self.assertIn("Start a new run manually", error.getvalue())
        self.assertNotRegex(error.getvalue(), r"agy-spawn-")
        self.assertNotRegex(error.getvalue(), r"agy-task\.py spawn")

    def test_resume_goal_normalizes_whitespace_and_punctuation(self):
        from unittest.mock import patch

        from agy_task import cmd_resume

        args = self._resume_with_original_goal(
            "## Goal\n  Fix   dispatch，\n safely！\n"
        )
        with (
            patch("agy_task.spawn.run_headless_agy", return_value=0) as worker,
            self.assertRaises(SystemExit) as result,
        ):
            cmd_resume(args)
        self.assertEqual(result.exception.code, 0)
        worker.assert_called_once()

        first = self.runs / "r1/turns/001/brief.md"
        first.write_text("## Goal\n修复派发\n", encoding="utf-8")
        Path(args.brief).write_text("## Goal\n修复\n派发。\n", encoding="utf-8")
        with (
            patch("agy_task.spawn.run_headless_agy", return_value=0) as worker,
            self.assertRaises(SystemExit) as result,
        ):
            cmd_resume(args)
        self.assertEqual(result.exception.code, 0)
        worker.assert_called_once()

    def test_resume_without_goal_keeps_original_task(self):
        from unittest.mock import patch

        from agy_task import cmd_resume

        args = self._resume_with_original_goal("Continue fixing the failing test.")
        with (
            patch("agy_task.spawn.run_headless_agy", return_value=0) as worker,
            self.assertRaises(SystemExit) as result,
        ):
            cmd_resume(args)
        self.assertEqual(result.exception.code, 0)
        worker.assert_called_once()

    def test_inline_resume_crlf_or_cr_closing_hashes_reject_changed_goal(self):
        import contextlib
        import io
        from unittest.mock import patch

        from agy_task import cmd_resume

        args = self._resume_with_original_goal("Continuation")
        for newline in ("\r\n", "\r"):
            with self.subTest(newline=newline):
                args.brief = f"## Goal ##{newline}Write a new report{newline}"
                error = io.StringIO()
                with (
                    patch("agy_task.spawn.run_headless_agy") as worker,
                    contextlib.redirect_stderr(error),
                    self.assertRaises(SystemExit) as result,
                ):
                    cmd_resume(args)
                self.assertEqual(result.exception.code, 2)
                self.assertIn("New Goal: Write a new report", error.getvalue())
                self.assertIn("not dispatched", error.getvalue())
                worker.assert_not_called()
                self.assertNotRegex(error.getvalue(), r"agy-spawn-")

    def test_resume_rejects_duplicate_goal_from_rendered_header_and_brief(self):
        import contextlib
        import io
        from unittest.mock import patch

        from agy_task import cmd_resume

        args = self._resume_with_original_goal("## Goal\r\nDifferent goal\r\n")
        header = self.runs / "header.md"
        header.write_text("## Goal ##\n{goal}\n", encoding="utf-8")
        args.brief_header, args.var = str(header), ["goal=Fix dispatch, safely."]
        state = self.runs / "r1/run.json"
        before = state.read_bytes()
        error = io.StringIO()
        with (
            patch("agy_task.spawn.run_headless_agy") as worker,
            contextlib.redirect_stderr(error),
            self.assertRaises(SystemExit) as result,
        ):
            cmd_resume(args)
        self.assertEqual(result.exception.code, 2)
        self.assertEqual(
            error.getvalue(), "Error: Duplicate constrained heading: ## Goal\n"
        )
        self.assertEqual(state.read_bytes(), before)
        self.assertFalse((self.runs / "r1/turns/002").exists())
        worker.assert_not_called()


if __name__ == "__main__":
    unittest.main()
