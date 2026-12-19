"""Exercise the default worker header through the spawn CLI."""

import contextlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agy_task import build_parser, cmd_spawn
from agy_task.batch import LocalOperations, load_manifest
from agy_task.briefs import get_reply_contract
from batch_test_helpers import _manifest, _options
from model_config_fixtures import build_model_config

MARKER = "Fresh implementation session."


class SpawnBriefTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.worktree = self.root / "worktree"
        self.worktree.mkdir()
        self.runs = self.root / "runs"
        config = self.root / "agents.json"
        config.write_text(json.dumps(build_model_config()), encoding="utf-8")
        self.enterContext(
            patch.dict(os.environ, {"AGY_TASK_AGENTS_CONFIG": str(config)})
        )
        self.enterContext(
            patch("agy_task.agent_config.load_local_config", return_value={})
        )
        manifest = _manifest(self.root, [{"id": "A"}])
        self.ticket = load_manifest(manifest)[0]
        self.ops = LocalOperations(
            _options(self.root, manifest),
            [self.ticket],
            "header",
            self.root / "state.json",
            self.root / "worktrees",
            self.runs,
        )
        self.ops.worker_agent, self.ops.worker_model = "codex", "model-a"
        self.worker = self.enterContext(
            patch("agy_task.spawn.run_headless_agy", return_value=0)
        )
        self.enterContext(
            patch(
                "agy_task.concurrency.check_spawn_concurrency",
                return_value=(True, None),
            )
        )

    def _spawn(self, *extra: str, run_id: str = "header") -> str:
        return self._dispatch(
            [
                "--id",
                run_id,
                "--brief",
                str(self.ticket.brief),
                "--cwd",
                os.path.relpath(self.worktree),
                "--runs-dir",
                str(self.runs),
                "--why",
                "test header",
                "--ticket",
                "fake/repo#1",
                *extra,
            ]
        )

    def _dispatch(self, argv: list[str], *, expected_code: int = 0) -> str:
        args = build_parser().parse_args(
            ["spawn", *argv, "--title", "Header", "--no-account-check", "--foreground"]
        )
        with (
            contextlib.redirect_stderr(io.StringIO()) as stderr,
            self.assertRaises(SystemExit) as result,
        ):
            cmd_spawn(args)
        self.assertEqual(result.exception.code, expected_code, stderr.getvalue())
        if expected_code:
            self.worker.assert_not_called()
            self.assertFalse(self.runs.exists())
            return stderr.getvalue()
        return self.worker.call_args.kwargs["prompt"]

    def test_default_from_batch_spawn_argv_uses_worktree_and_branch(self) -> None:
        branch = "task/batch-header-A"
        subprocess.run(
            ["git", "init", "--initial-branch", branch, str(self.worktree)],
            check=True,
            capture_output=True,
        )
        with patch.object(
            self.ops, "_run", return_value=subprocess.CompletedProcess([], 0)
        ) as run:
            self.ops.spawn_worker(self.ticket, self.worktree, branch, "abc123")
        argv = run.call_args.args[0][3:]
        argv.remove("--detach")
        prompt = self._dispatch(argv)
        self.assertTrue(
            prompt.startswith(
                f"{MARKER} Repository: {self.worktree} (worktree), branch {branch}."
            )
        )
        self.assertIn("## Goal\nImplement A", prompt)
        self.assertEqual(prompt.count(get_reply_contract()), 1)

    def test_relative_cwd_is_resolved_when_branch_is_unknown(self) -> None:
        prompt = self._spawn()
        self.assertTrue(
            prompt.startswith(
                f"{MARKER} Repository: {self.worktree} (worktree), branch unknown."
            )
        )

    def test_explicit_variables_override_header_defaults(self) -> None:
        prompt = self._spawn("--var", "worktree=/given path", "--var", "branch=given")
        self.assertTrue(
            prompt.startswith(
                f"{MARKER} Repository: /given path (worktree), branch given."
            )
        )

    def test_empty_branch_name_is_rendered_as_detached(self) -> None:
        with patch("agy_task.briefs.get_git_current_branch", return_value=""):
            prompt = self._spawn()
        self.assertIn("(worktree), branch detached.", prompt.splitlines()[0])

    def test_spawn_brief_requires_timed_progress_in_run_temp_dir(self) -> None:
        with patch(
            "agy_task.spawn_checks.platform_ops.temp_dir",
            return_value=self.root / "temp",
        ):
            prompt = self._spawn()
        folder = self.root / "temp" / "compass" / "fake-repo-1" / "header"
        self.assertIn(
            f"每 10 分钟往 `{folder.as_posix()}/progress.md` 追加一行：", prompt
        )
        self.assertIn("时间、在做什么、已确认几条发现、下一步。", prompt)
        data = json.loads((self.runs / "header" / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(data["temp_dir"], folder.as_posix())

    def test_dispatched_brief_requires_conclusion_as_first_receipt_line(self) -> None:
        prompt = self._spawn()
        self.assertIn(
            "## Receipt` section whose first line MUST be `- Conclusion: completed | partial | blocked`",
            prompt,
        )

    def test_opt_out_keeps_reply_contract(self) -> None:
        prompt = self._spawn("--brief-header", "none")
        self.assertNotIn(MARKER, prompt)
        self.assertEqual(prompt.count(get_reply_contract()), 1)
        record = json.loads(
            (self.runs / "header" / "run.json").read_text(encoding="utf-8")
        )
        self.assertTrue(record["brief_tail_options"]["reply_contract"])

    def test_no_reply_contract_keeps_the_rest_of_the_default_header(self) -> None:
        prompt = self._spawn("--no-reply-contract")
        self.assertTrue(prompt.startswith(MARKER))
        self.assertNotIn(get_reply_contract(), prompt)

    def test_default_header_does_not_duplicate_a_contract_in_the_body(self) -> None:
        contract = get_reply_contract()
        body = self.ticket.brief.read_text(encoding="utf-8")
        self.ticket.brief.write_text(f"{body}\n{contract}\n", encoding="utf-8")

        prompt = self._spawn()
        self.assertTrue(prompt.startswith(MARKER))
        self.assertEqual(prompt.count(contract), 1)

    def test_copied_standard_header_gets_one_reply_contract(self) -> None:
        original = Path(__file__).resolve().parents[1] / "references/worker-brief-header.md"
        copied = self.root / "copied-header.md"
        copied.write_bytes(original.read_bytes())

        prompt = self._spawn(
            "--brief-header", str(copied), "--var", "worktree=/given", "--var", "branch=given",
        )
        self.assertTrue(prompt.startswith(MARKER))
        self.assertEqual(prompt.count(get_reply_contract()), 1)
        record = json.loads((self.runs / "header/run.json").read_text(encoding="utf-8"))
        self.assertTrue(record["receipt_required"])

    def test_modified_standard_header_expands_project_include_in_its_own_directory(self) -> None:
        original = Path(__file__).resolve().parents[1] / "references/worker-brief-header.md"
        template = original.read_text(encoding="utf-8").replace(
            "<!-- brief-examples:",
            "<!-- include project-rules.md -->\n\n<!-- brief-examples:",
            1,
        )
        custom = self.root / "custom-header.md"
        custom.write_text(template, encoding="utf-8")
        (self.root / "project-rules.md").write_text(
            "Project rule: write only in {project_dir}.\n", encoding="utf-8"
        )

        prompt = self._spawn(
            "--brief-header", str(custom),
            "--var", "worktree=/given", "--var", "branch=given", "--var", "project_dir=src",
        )
        self.assertTrue(prompt.startswith(MARKER))
        self.assertIn("Project rule: write only in src.", prompt)
        self.assertNotIn("<!-- include project-rules.md -->", prompt)
        self.assertNotIn(get_reply_contract(), prompt)

    def test_help_documents_opt_out(self) -> None:
        with (
            contextlib.redirect_stdout(io.StringIO()) as stdout,
            self.assertRaises(SystemExit),
        ):
            build_parser().parse_args(["spawn", "--help"])
        self.assertIn("'none'", stdout.getvalue())

    def test_read_only_group_and_role_skip_default_header(self) -> None:
        for options in (
            ("--group", "investigation"),
            ("--task-role", "pr_writer", "--agent", "agy", "--model", "model-c"),
        ):
            with self.subTest(options=options):
                prompt = self._spawn(*options, run_id=options[1])
                self.assertNotIn(MARKER, prompt)

    def test_existing_header_after_preamble_is_kept_once(self) -> None:
        body = self.ticket.brief.read_text(encoding="utf-8")
        first_line = f"{MARKER} Repository: provided (worktree), branch provided."
        self.ticket.brief.write_text(
            f"Read this first.\n\n{first_line}\n\n{body}", encoding="utf-8"
        )
        prompt = self._spawn()
        self.assertTrue(prompt.startswith("Read this first."))
        self.assertEqual(prompt.count(MARKER), 1)

    def test_default_header_render_failure_refuses_before_dispatch(self) -> None:
        self.assertIn(
            "Invalid variable format 'branch'",
            self._dispatch(
                [
                    "--id",
                    "bad-header",
                    "--brief",
                    str(self.ticket.brief),
                    "--cwd",
                    str(self.worktree),
                    "--runs-dir",
                    str(self.runs),
                    "--why",
                    "invalid variable",
                    "--var",
                    "branch",
                ],
                expected_code=2,
            ),
        )

    def test_missing_default_header_refuses_before_dispatch(self) -> None:
        with patch("agy_task.briefs.DEFAULT_WORKER_HEADER", self.root / "missing.md"):
            error = self._dispatch(
                [
                    "--id",
                    "missing-header",
                    "--brief",
                    str(self.ticket.brief),
                    "--cwd",
                    str(self.worktree),
                    "--runs-dir",
                    str(self.runs),
                    "--why",
                    "test",
                ],
                expected_code=2,
            )
        self.assertIn("Brief header file not found:", error)
