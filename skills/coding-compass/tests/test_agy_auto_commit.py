"""agy turns are committed by the runner like codex and Command Code, without the guard's hook files."""

import io
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from agy_task.backends import get_backend
from agy_task.backends.commit import auto_commit

try:
    from .helpers import slow
except ImportError:
    from helpers import slow


class AgyAutoCommitTest(unittest.TestCase):
    def git(self, *args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=self.root, capture_output=True, text=True, check=True
        ).stdout.strip()

    @slow
    def test_worker_change_is_committed_and_tracked_hooks_stay_out(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve() / "workspace"
        runs = self.root.parent / "runs"
        (self.root / ".agents").mkdir(parents=True)
        runs.mkdir()
        (runs / "run.json").write_text(json.dumps({"group": "implementation"}))
        hooks = self.root / ".agents/hooks.json"
        hooks.write_text('{"own": {}}\n')
        self.git("init")
        self.git("config", "user.name", "Backend Test")
        self.git("config", "user.email", "test@example.invalid")
        self.git("add", "-A")
        self.git("commit", "-m", "base")
        backend = get_backend("agy")
        guard = backend.setup_guard(self.root, runs, True)
        self.addCleanup(guard.cleanup)
        for change in (False, True):
            with self.subTest(change=change):
                before = self.git("rev-parse", "HEAD")
                if change:
                    (self.root / "change.py").write_text("pass\n")
                payload = {"exit_code": 0, "status": "SUCCESS"}
                backend.post_turn(self.root, runs, runs, payload, "task", None)
                self.assertEqual(payload["status"], "SUCCESS", payload)
                self.assertEqual("auto_commit" in payload, change)
                self.assertEqual(self.git("rev-parse", "HEAD") != before, change)
                self.assertEqual(
                    self.git("show", "HEAD:.agents/hooks.json"), '{"own": {}}'
                )
        self.assertEqual(self.git("show", "HEAD:change.py"), "pass")


class AutoCommitOutcomeTest(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.run_file = self.root / "run.json"
        self.run_file.write_text(
            json.dumps({"group": "implementation"}), encoding="utf-8"
        )
        self.payload = {"status": "SUCCESS"}
        self.output = io.StringIO()

    def test_pi_writer_commits_and_prints_full_sha(self) -> None:
        sha = "a" * 40
        with (
            mock.patch("agy_task.backends.commit.subprocess.run") as run,
            mock.patch("line_limit.check_staged", return_value=[]),
            redirect_stdout(self.output),
        ):
            run.side_effect = [
                subprocess.CompletedProcess([], 0, " M change.py\n"),
                subprocess.CompletedProcess([], 0, ""),
                subprocess.CompletedProcess([], 0, ""),
                subprocess.CompletedProcess([], 0, sha + "\n"),
            ]
            get_backend("pi").post_turn(
                self.root, self.root, self.root, self.payload, "task", None
            )

        self.assertEqual(self.payload["auto_commit"], sha)
        self.assertEqual(self.output.getvalue(), f"auto-commit: {sha}\n")
        self.assertEqual(
            run.call_args_list[2].args[0], ["git", "commit", "-m", "task: task"]
        )

    def test_read_only_groups_never_run_git(self) -> None:
        for group in ("review", "roundtable", "investigation", "Review", "ROUNDTABLE", " investigation "):
            with (
                self.subTest(group=group),
                mock.patch("agy_task.backends.commit.subprocess.run") as run,
            ):
                self.run_file.write_text(json.dumps({"group": group}), encoding="utf-8")
                with redirect_stdout(io.StringIO()) as output:
                    get_backend("pi").post_turn(
                        self.root, self.root, self.root, self.payload, "task", None
                    )
                run.assert_not_called()
                self.assertEqual(
                    output.getvalue(), f"auto-commit: none (group {group.strip()})\n"
                )
                self.assertNotIn("auto_commit", self.payload)

    def test_no_changes_prints_reason(self) -> None:
        with (
            mock.patch("agy_task.backends.commit.subprocess.run") as run,
            redirect_stdout(self.output),
        ):
            run.return_value = subprocess.CompletedProcess([], 0, "")
            auto_commit(self.root, self.root, self.root, self.payload, "task", None)

        self.assertEqual(self.output.getvalue(), "auto-commit: none (no changes)\n")
        self.assertEqual(self.payload["status"], "SUCCESS")
        self.assertEqual(run.call_count, 1)

    def test_partial_receipt_commits_inside_brief_scope_with_marker(self) -> None:
        (self.root / "brief.md").write_text("## Files\n- `inside.py`\n", encoding="utf-8")
        sha = "a" * 40
        payload = {
            "status": "PARTIAL",
            "error": "partial reply: missing Receipt Conclusion",
            "summary": {"did": "inside edit"},
        }
        with (
            mock.patch("agy_task.backends.commit.subprocess.run") as run,
            mock.patch("line_limit.check_staged", return_value=[]),
            redirect_stdout(io.StringIO()),
        ):
            run.side_effect = [
                subprocess.CompletedProcess([], 0, " M inside.py\n"),
                subprocess.CompletedProcess([], 0, ""),
                subprocess.CompletedProcess([], 0, ""),
                subprocess.CompletedProcess([], 0, sha + "\n"),
            ]
            get_backend("pi").post_turn(
                self.root, self.root, self.root, payload, "task", None
            )

        self.assertTrue(payload["receipt_incomplete"])
        self.assertEqual(payload["receipt_incomplete_note"], "回执不全")
        self.assertEqual(payload["auto_commit"], sha)
        self.assertEqual(
            run.call_args_list[2].args[0],
            ["git", "commit", "-m", "task: inside edit（回执不全）"],
        )

    def test_partial_receipt_skips_commit_outside_brief_scope(self) -> None:
        (self.root / "brief.md").write_text("## Files\n- `inside.py`\n", encoding="utf-8")
        payload = {
            "status": "ERROR",
            "error": "opencode: exit 6: partial reply: missing Receipt Conclusion",
        }
        with (
            mock.patch("agy_task.backends.commit.subprocess.run") as run,
            redirect_stdout(io.StringIO()),
        ):
            run.return_value = subprocess.CompletedProcess([], 0, " M outside.py\n")
            get_backend("pi").post_turn(
                self.root, self.root, self.root, payload, "task", None
            )

        self.assertTrue(payload["receipt_incomplete"])
        self.assertNotIn("auto_commit", payload)
        self.assertEqual(run.call_count, 1)

    def test_partial_receipt_requires_explicit_exact_files_scope(self) -> None:
        cases = (
            ("star bullet", "## Files\n* Allowed write: `docs/guide.md`\n", " M src/settings.py\n"),
            ("missing files", "## Goal\nwork\n", " M src/settings.py\n"),
            ("empty files", "## Files\n\n", " M src/settings.py\n"),
            ("prose only", "## Files\n只改要点卡和它引用的原文，别动代码。\n", " M outside.py\n"),
            ("read-only reference", "## Files\n- 允许改动文档 `notes.md`。\n- 只读来源 `source.py`。\n", " M source.py\n"),
            ("colon reference path", "## Files\n- core-card.md：更新措辞，参考 verification.md\n",
             " M verification.md\n"),
            ("second path same line", "## Files\n- `core-card.md`、`verification.md`\n",
             " M verification.md\n"),

        )
        for name, brief, status_line in cases:
            with self.subTest(case=name):
                (self.root / "brief.md").write_text(brief, encoding="utf-8")
                payload = {
                    "status": "PARTIAL",
                    "error": "partial reply: missing Receipt Conclusion",
                }
                with (
                    mock.patch("agy_task.backends.commit.subprocess.run") as run,
                    redirect_stdout(io.StringIO()),
                ):
                    run.return_value = subprocess.CompletedProcess([], 0, status_line)
                    get_backend("pi").post_turn(
                        self.root, self.root, self.root, payload, "task", None
                    )
                self.assertTrue(payload["receipt_incomplete"])
                self.assertNotIn("auto_commit", payload)
                self.assertEqual(run.call_count, 1)

    def test_partial_receipt_commits_star_list_and_dotfile_paths(self) -> None:
        sha = "b" * 40
        cases = (
            ("star list", "## Files\n* Allowed write: `docs/guide.md`\n", " M docs/guide.md\n",
             "docs/guide.md"),
            ("colon first path", "## Files\n- core-card.md：更新措辞，参考 verification.md\n",
             " M core-card.md\n", "core-card.md"),
            ("backtick first path", "## Files\n- `core-card.md`：更新措辞，参考 verification.md\n",
             " M core-card.md\n", "core-card.md"),
            ("backtick description", "## Files\n- `scripts/foo.py` — 说明\n", " M scripts/foo.py\n",
             "scripts/foo.py"),
            ("dash description", "## Files\n- scripts/foo.py — 说明\n", " M scripts/foo.py\n",
             "scripts/foo.py"),
            ("colon description", "## Files\n- scripts/foo.py：说明\n", " M scripts/foo.py\n",
             "scripts/foo.py"),
            ("bare filename", "## Files\n- Dockerfile\n", " M Dockerfile\n", "Dockerfile"),
            ("directory prefix", "## Files\n- pkg/\n", " M pkg/mod.py\n", "pkg/mod.py"),
            ("relative subpath", "## Files\n- references/plan-format.md\n",
             " M skills/coding-compass/references/plan-format.md\n",
             "skills/coding-compass/references/plan-format.md"),
            ("absolute path", f"## Files\n- `{self.root}/inside.py`\n", " M inside.py\n",
             "inside.py"),
        )
        for name, brief, status_line, expected in cases:
            with self.subTest(case=name):
                (self.root / "brief.md").write_text(brief, encoding="utf-8")
                payload = {
                    "status": "PARTIAL",
                    "error": "partial reply: missing Receipt Conclusion",
                    "summary": {"did": "fixture edit"},
                }
                with (
                    mock.patch("agy_task.backends.commit.subprocess.run") as run,
                    mock.patch("line_limit.check_staged", return_value=[]),
                    redirect_stdout(io.StringIO()),
                ):
                    run.side_effect = [
                        subprocess.CompletedProcess([], 0, status_line),
                        subprocess.CompletedProcess([], 0, ""),
                        subprocess.CompletedProcess([], 0, ""),
                        subprocess.CompletedProcess([], 0, sha + "\n"),
                    ]
                    get_backend("pi").post_turn(
                        self.root, self.root, self.root, payload, "task", None
                    )
                self.assertEqual(payload["auto_commit"], sha)
                self.assertIn("回执不全", run.call_args_list[2].args[0][-1])
                self.assertIn(f":(literal,top){expected}", run.call_args_list[1].args[0])

    def test_read_only_task_roles_never_run_git(self) -> None:
        for role in ("reviewer", "pre_reviewer", "architecture_reviewer", "roundtable",
                     "investigation", "repair_diagnose", "repair_synthesis", "pr_writer"):
            with self.subTest(role=role), mock.patch("agy_task.backends.commit.subprocess.run") as run:
                self.run_file.write_text(json.dumps({"task_role": role}), encoding="utf-8")
                with redirect_stdout(io.StringIO()) as output:
                    auto_commit(self.root, self.root, self.root, self.payload, "task", None)
                run.assert_not_called()
                self.assertEqual(output.getvalue(), f"auto-commit: none (task_role {role})\n")
                self.assertEqual(self.payload, {"status": "SUCCESS"})

    def test_unreadable_run_record_preserves_result_and_skips_git(self) -> None:
        for error in (
            FileNotFoundError("missing"),
            PermissionError("denied"),
            ValueError("invalid JSON"),
            UnicodeError("invalid encoding"),
        ):
            for status in ("SUCCESS", "ERROR", "QUOTA_EXHAUSTED"):
                with (
                    self.subTest(error=error, status=status),
                    mock.patch.object(Path, "read_text", side_effect=error),
                    mock.patch("agy_task.backends.commit.subprocess.run") as run,
                    redirect_stdout(io.StringIO()) as output,
                ):
                    payload = {"status": status, "error": "backend result"}
                    auto_commit(self.root, self.root, self.root, payload, "task", None)

                self.assertEqual(payload, {"status": status, "error": "backend result"})
                run.assert_not_called()
                self.assertEqual(
                    output.getvalue(), "auto-commit: none (no run record)\n"
                )

    def test_hook_rejection_sets_error_without_retry_or_bypass(self) -> None:
        with (
            mock.patch("agy_task.backends.commit.subprocess.run") as run,
            mock.patch("line_limit.check_staged", return_value=[]),
            redirect_stdout(self.output),
        ):
            run.side_effect = [
                subprocess.CompletedProcess([], 0, " M change.py\n"),
                subprocess.CompletedProcess([], 0, ""),
                subprocess.CalledProcessError(
                    1, ["git", "commit"], stderr="hook rejected\n"
                ),
            ]
            auto_commit(self.root, self.root, self.root, self.payload, "task", None)

        self.assertEqual(self.payload["status"], "ERROR")
        self.assertEqual(self.payload["error"], "git commit failed: hook rejected")
        self.assertTrue(self.payload["auto_commit_failed"])
        self.assertEqual(
            self.output.getvalue(),
            "auto-commit: none (git commit failed: hook rejected)\n",
        )
        self.assertEqual(run.call_count, 3)
        self.assertNotIn("--no-verify", run.call_args.args[0])

    def test_git_execution_exception_is_reported(self) -> None:
        with (
            mock.patch(
                "agy_task.backends.commit.subprocess.run",
                side_effect=OSError("access denied"),
            ),
            redirect_stdout(self.output),
        ):
            auto_commit(self.root, self.root, self.root, self.payload, "task", None)

        self.assertEqual(self.payload["status"], "ERROR")
        self.assertIn("access denied", self.payload["error"])
        self.assertEqual(
            self.output.getvalue(),
            "auto-commit: none (auto-commit failed: access denied)\n",
        )

    def test_git_failures_include_lock_and_commit_verification_errors(self) -> None:
        ok = subprocess.CompletedProcess([], 0, " M change.py\n")
        cases = [
            ([], "status", "status unavailable"),
            ([ok], "add", "index.lock already exists"),
            ([ok, ok, ok], "rev-parse", "cannot read HEAD"),
        ]
        for before, command, detail in cases:
            with (
                self.subTest(command=command),
                mock.patch("agy_task.backends.commit.subprocess.run") as run,
                mock.patch("line_limit.check_staged", return_value=[]),
                redirect_stdout(io.StringIO()) as output,
            ):
                run.side_effect = [
                    *before,
                    subprocess.CalledProcessError(1, ["git", command], stderr=detail),
                ]
                payload = {"status": "SUCCESS"}
                auto_commit(self.root, self.root, self.root, payload, "task", None)

                self.assertEqual(payload["status"], "ERROR")
                self.assertEqual(payload["error"], f"git {command} failed: {detail}")
                self.assertEqual(
                    output.getvalue(),
                    f"auto-commit: none (git {command} failed: {detail})\n",
                )
                self.assertEqual(run.call_count, len(before) + 1)
                self.assertNotIn("auto_commit", payload)

    def test_non_repository_keeps_original_turn_status(self) -> None:
        self.payload["status"] = "BLOCKED"
        with (
            mock.patch("agy_task.backends.commit.subprocess.run") as run,
            redirect_stdout(self.output),
        ):
            run.return_value = subprocess.CompletedProcess(
                [], 128, "", "fatal: not a git repository"
            )
            auto_commit(self.root, self.root, self.root, self.payload, "task", None)

        self.assertEqual(self.payload["status"], "BLOCKED")
        self.assertEqual(
            self.output.getvalue(), "auto-commit: none (not a git repository)\n"
        )

    def test_commit_failure_ends_runner_before_any_retry(self) -> None:
        from agy_task.runner import run_headless_agy

        for status in ("SUCCESS", "ERROR", "TIMEOUT", "NEEDS_APPROVAL"):
            with (
                self.subTest(status=status),
                mock.patch("agy_task.runner.codex_failover.execute_turn") as execute,
                mock.patch("agy_task.runner.StreamProcessor.finalize") as finalize,
                mock.patch("agy_task.accounts.normalize_turn_success"),
                mock.patch("agy_task.backends.pi._locate_pi_cmd", return_value=["pi"]),
                mock.patch(
                    "agy_task.backends.commit._git",
                    side_effect=OSError("quota lock denied"),
                ) as git,
                mock.patch("agy_task.runner.handle_quota_exhaustion") as quota_retry,
                mock.patch("agy_task.brief_rules.handle_tier_retry") as tier_retry,
                redirect_stdout(io.StringIO()),
            ):

                def finish(status: str = status, **kwargs) -> SimpleNamespace:
                    kwargs["processor"].last_response_text = "Worker finished"
                    return SimpleNamespace(
                        exit_code=int(status != "ERROR"),
                        timed_out=False,
                        error="quota" if status != "ERROR" else None,
                        stderr="quota" if status != "ERROR" else "",
                        account=None,
                    )

                execute.side_effect = finish
                finalize.return_value = {
                    "status": status,
                    "response": "Worker finished",
                }
                code = run_headless_agy(
                    status,
                    "test",
                    self.root,
                    runs_dir=self.root / "runs",
                    agent="pi",
                    model="model-smoke",
                    tier="轻",
                    guard=False,
                    no_account_check=True,
                )

                run_dir = self.root / "runs" / status
                for path in (
                    run_dir / "result.json",
                    run_dir / "turns/001/result.json",
                ):
                    result = json.loads(path.read_text(encoding="utf-8"))
                    self.assertEqual(result["status"], "ERROR")
                    self.assertTrue(result["auto_commit_failed"])
                    self.assertIn("quota lock denied", result["error"])
                summary = json.loads(
                    (run_dir / "summary.json").read_text(encoding="utf-8")
                )
                self.assertEqual(summary["status"], "ERROR")
                self.assertEqual(code, 1)
                self.assertEqual(execute.call_count, 1)
                self.assertEqual(git.call_count, 1)
                quota_retry.assert_not_called()
                tier_retry.assert_not_called()



if __name__ == "__main__":
    unittest.main()
