"""Dispatch checks use isolated folders and fake external probes."""

import contextlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from platform_ops import temp_dir_label
from agy_task import build_parser, cmd_spawn
from agy_task.agent_config import load_agent_config
from agy_task.briefs import append_project_review_rules, get_reply_contract
from agy_task.commands.roles_cmd import cmd_roles
from agy_task.spawn_checks import collect_spawn_checks, prepare_spawn
from helpers_aswap import enable_aswap_config

BRIEF = (
    "## Goal\nFix dispatch\n## Why\nAvoid wasted runs\n"
    "## Current state\nBaseline: 1e0e60d\n## Completion criteria\n- Done\n## Validation\nbreadth: smallest\n"
)


class SpawnChecksTest(unittest.TestCase):
    def setUp(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.cwd = Path(holder.name)
        self.runs = self.cwd / "runs"
        self.enterContext(patch.dict("os.environ", {"AGY_TASK_AGENTS_CONFIG": str(enable_aswap_config(self.cwd))}))

    def _spawn_args(self, brief=BRIEF):
        path = self.cwd / "brief.md"
        path.write_text(brief, encoding="utf-8")
        argv = ["spawn", "--id", "test", "--brief", str(path), "--cwd", str(self.cwd), "--why", "test dispatch checks", "--foreground"]
        args = build_parser().parse_args(argv)
        args.runs_dir = str(self.runs)
        args.agent, args.group = "agy", "smoke"
        return args

    def _check(self, prompt=BRIEF, agent="agy", group="worker", task_role=None):
        return collect_spawn_checks(
            prompt, self.cwd, agent, group, check_brief=True, task_role=task_role
        )

    def _declare(self, **values):
        config = self.cwd / ".coding-compass.toml"
        config.write_text(
            "".join(f"{key} = {json.dumps(value)}\n" for key, value in values.items()),
            encoding="utf-8",
        )

    def _review_args(self, brief=BRIEF + "## Approved decisions\nnone\n"):
        args = self._spawn_args(brief)
        args.group, args.review = "review", "1/2"
        args.ticket, args.agent, args.model = ["owner/repo#10"], "agy", "model-a"
        return args

    @patch("agy_task.accounts.get_aswap_cmd", return_value=["fake-aswap"])
    def test_spawn_collects_brief_preflight_and_quota_failures(self, _command):
        (self.cwd / ".venv").mkdir()
        self._declare(preflight_command="/missing-preflight-command")
        args = self._spawn_args(BRIEF.replace("Baseline: 1e0e60d", "No baseline"))
        error = io.StringIO()
        with (
            patch.dict("os.environ", {"AGY_TASK_BRIEF_CHECK": "1"}),
            patch(
                "agy_task.accounts.query_aswap_status",
                return_value=(True, {"accounts": [{"usageStatus": "exhausted"}]}, ""),
            ),
            patch("agy_task.spawn.run_headless_agy") as worker,
            contextlib.redirect_stderr(error),
            self.assertRaises(SystemExit) as result,
        ):
            cmd_spawn(args)
        self.assertEqual(result.exception.code, 2)
        self.assertEqual(
            sum(line.startswith("Error:") for line in error.getvalue().splitlines()), 3
        )
        worker.assert_not_called()
        self.assertFalse((self.runs / "_locks/account.lock").exists())
        self.assertIn("Quota confirmed exhausted", error.getvalue())

    def test_spawn_continues_after_declared_preflight_timeout(self):
        self._declare(preflight_command="python -m pytest --version")
        args = self._spawn_args()
        args.no_account_check = True
        error = io.StringIO()
        with (
            patch(
                "agy_task.spawn_checks.subprocess.run",
                side_effect=subprocess.TimeoutExpired("preflight", 10),
            ),
            patch("agy_task.spawn.run_headless_agy", return_value=0) as worker,
            contextlib.redirect_stderr(error),
            self.assertRaises(SystemExit) as result,
        ):
            cmd_spawn(args)
        self.assertEqual(result.exception.code, 0)
        self.assertIn("Warning: preflight_command timed out", error.getvalue())
        worker.assert_called_once()
        self.assertTrue(worker.call_args.kwargs["no_account_check"])

    @patch("agy_task.accounts.get_aswap_cmd", return_value=["fake-aswap"])
    def test_spawn_continues_after_quota_probe_error(self, _command):
        args = self._spawn_args()
        error = io.StringIO()
        with (
            patch(
                "agy_task.accounts.query_aswap_status",
                return_value=(False, {}, "unavailable"),
            ),
            patch("agy_task.spawn.run_headless_agy", return_value=0) as worker,
            contextlib.redirect_stderr(error),
            self.assertRaises(SystemExit) as result,
        ):
            cmd_spawn(args)
        self.assertEqual(result.exception.code, 0)
        self.assertIn("Warning: Quota probe failed", error.getvalue())
        worker.assert_called_once()
        self.assertNotIn("account_preflight_done", worker.call_args.kwargs)
        self.assertFalse(worker.call_args.kwargs["no_account_check"])
        self.assertNotIn("selected_account", worker.call_args.kwargs)

    def test_worker_spawn_reminds_when_ticket_has_no_roundtable(self):
        def spawn(run_id, roundtable=False):
            runs = self.cwd / f"runs-{run_id}"
            if roundtable:
                seat = runs / "rt-seat"
                seat.mkdir(parents=True)
                (seat / "run.json").write_text(json.dumps({
                    "group": "roundtable",
                    "ticket_links": [{"repo": "owner/repo", "number": 10}],
                }), encoding="utf-8")
            args = self._spawn_args()
            args.id, args.group, args.runs_dir = run_id, "worker", str(runs)
            args.ticket, args.no_account_check = ["owner/repo#10"], True
            error = io.StringIO()
            with (
                patch("agy_task.spawn.run_headless_agy", return_value=0),
                patch("agy_task.ticket_rule.fetch_issue_title", return_value="Ticket title"),
                contextlib.redirect_stderr(error),
                self.assertRaises(SystemExit) as result,
            ):
                cmd_spawn(args)
            self.assertEqual(result.exception.code, 0)
            return error.getvalue()

        self.assertIn("owner/repo#10 还没开过联网圆桌", spawn("no-roundtable"))
        self.assertNotIn("还没开过联网圆桌", spawn("with-roundtable", roundtable=True))

    def test_precheck_does_not_mutate_existing_run_json(self):
        args = self._spawn_args(BRIEF.replace("Baseline: 1e0e60d", "No baseline"))
        run_json = self.runs / "stale" / "run.json"
        run_json.parent.mkdir(parents=True)
        original = b'{"latest_status": "RUNNING", "agent": "agy", "account": "a"}'
        run_json.write_bytes(original)
        modified_ns = run_json.stat().st_mtime_ns

        with (
            patch.dict("os.environ", {"AGY_TASK_BRIEF_CHECK": "1"}),
            patch(
                "agy_task.accounts.query_aswap_status",
                return_value=(
                    True,
                    {"accounts": [{"email": "a", "usageStatus": "ok"}]},
                    "",
                ),
            ),
            patch(
                "agy_task.run_folders.check_run_interrupted", return_value=True
            ) as scan,
            patch("agy_task.spawn.run_headless_agy") as worker,
            contextlib.redirect_stderr(io.StringIO()),
            self.assertRaises(SystemExit) as result,
        ):
            cmd_spawn(args)

        self.assertEqual(result.exception.code, 2)
        self.assertEqual(run_json.read_bytes(), original)
        self.assertEqual(run_json.stat().st_mtime_ns, modified_ns)
        scan.assert_not_called()
        worker.assert_not_called()
        self.assertFalse((self.runs / "_locks").exists())

    def test_detach_resolves_and_validates_ticket_title_before_dispatch(self):
        for title, exit_code, dispatched in (
            ("Ticket title", 0, True),
            ("bad\ufffd", 2, False),
        ):
            with self.subTest(title=title):
                args = self._spawn_args()
                args.detach, args.no_account_check = True, True
                args.ticket = ["owner/repo#10"]
                with (
                    patch("agy_task.ticket_rule.lookup_spec", return_value=None),
                    patch(
                        "agy_task.ticket_rule.fetch_issue_title", return_value=title
                    ) as fetch,
                    patch(
                        "agy_task.detach.dispatch_spawn", side_effect=SystemExit(0)
                    ) as dispatch,
                    contextlib.redirect_stderr(io.StringIO()) as error,
                    self.assertRaises(SystemExit) as result,
                ):
                    cmd_spawn(args)

                self.assertEqual(result.exception.code, exit_code)
                fetch.assert_called_once_with(
                    "owner/repo", 10, runs_dir=self.runs.resolve()
                )
                self.assertEqual(dispatch.call_count, int(dispatched))
                if not dispatched:
                    self.assertIn("U+FFFD", error.getvalue())
                self.assertFalse((self.runs / "test").exists())

    def test_only_temp_dir_lines_override_backend_default(self):
        for instruction in (
            "Put scratch files under %TEMP%/<run-id>/",
            "Use %TEMP% for scratch files.",
            "Temp directory: %TEMP%",
            "Put scratch files under C:/outside/scratch",
            "Do not put scratch in %TEMP%",
        ):
            with self.subTest(instruction=instruction):
                prompt, errors, _ = self._check(instruction + "\n" + BRIEF, agent="pi")
                self.assertEqual(errors, [])
                self.assertEqual(prompt.count("Temp dir:"), 1)
                self.assertIn(
                    "Temp dir: none. Do not create scratch files or temporary scripts; "
                    "write any file you need inside the worktree at a path named in the brief.",
                    prompt,
                )

    def test_review_brief_without_approved_decisions_warns(self):
        errors, warnings = self._check(group="review")[1:]
        self.assertEqual((errors, len(warnings)), ([], 1))
        self.assertIn("Approved decisions", warnings[0])
        self.assertEqual(self._check(BRIEF + "## Approved decisions\nnone\n", group="review")[1:], ([], []))

    def test_review_dispatch_refuses_missing_role_and_review(self):
        brief = BRIEF + "## Approved decisions\nnone\n"
        message = "预审请写 --task-role pre_reviewer；正式审查请写 --review k/m --review-risk <档>"

        for agent in (None, "codex"):
            with self.subTest(agent=agent):
                args = self._spawn_args(brief)
                args.group, args.ticket = "review", ["owner/repo#10"]
                args.agent, args.review, args.task_role = agent, None, None
                args.no_account_check, args.no_guard = True, True
                error = io.StringIO()
                with (
                    patch("agy_task.ticket_rule.lookup_spec", return_value=None),
                    patch("agy_task.ticket_rule.fetch_issue_title", return_value="Ticket title"),
                    patch("agy_task.spawn.run_headless_agy", return_value=0) as worker,
                    contextlib.redirect_stderr(error),
                    self.assertRaises(SystemExit) as result,
                ):
                    cmd_spawn(args)
                self.assertEqual(result.exception.code, 2)
                worker.assert_not_called()
                self.assertIn(f"Error: {message}", error.getvalue())

        def prepare(group, task_role=None, review=None, agent=None, model=None):
            args = self._spawn_args(brief)
            args.group, args.task_role = group, task_role
            args.review, args.agent, args.model = review, agent, model
            return prepare_spawn(args)

        for case in (
            {"group": "review", "task_role": "reviewer"},
            {"group": "worker", "task_role": "reviewer"},
            {"group": "review", "task_role": "reviewer",
             "agent": "codex", "model": "model-a", "review": "1/1"},
            {"group": "review", "task_role": "reviewer",
             "agent": "codex", "review": "1/1"},
            {"group": "review", "task_role": "reviewer",
             "agent": "codex", "model": "model-a"},
            {"group": "review", "task_role": "reviewer", "agent": "codex"},
            {"group": "review", "task_role": "pre_reviewer"},
            {"group": "review", "task_role": "pre_reviewer",
             "agent": "codex", "model": "model-a"},
        ):
            with self.subTest(case=case):
                prepared = prepare(**case)
                self.assertEqual(prepared.errors, [])

    def test_preflight_requires_explicit_valid_declaration(self):
        probe_dir = self.cwd / ".venv" / "bin"
        probe_dir.mkdir(parents=True)
        marker = self.cwd / "probe-ran"
        fake_python = probe_dir / "python"
        fake_python.write_text(f"#!/bin/sh\ntouch '{marker}'\nexit 0\n", encoding="utf-8")
        fake_python.chmod(0o755)
        _, errors, warnings = self._check()
        self.assertEqual((errors, warnings), ([], []))
        self.assertFalse(marker.exists())
        for value in (123, "", "   "):
            with self.subTest(value=value):
                self._declare(preflight_command=value)
                _, errors, _ = self._check()
                self.assertTrue(errors)
                self.assertIn("preflight_command", errors[0])
        self._declare(preflight_command="python -m pytest --version")
        with patch(
            "agy_task.spawn_checks.subprocess.run",
            return_value=subprocess.CompletedProcess([], 0, "ok", ""),
        ) as probe:
            _, errors, warnings = self._check()
        self.assertEqual((errors, warnings), ([], []))
        self.assertEqual(probe.call_args.args[0], "python -m pytest --version")
        self.assertEqual(probe.call_args.kwargs["cwd"], self.cwd)
        self.assertTrue(probe.call_args.kwargs["shell"])

    def test_declared_preflight_nonzero_exit_refuses_writer(self):
        self._declare(preflight_command="python -m pytest --version")
        with patch(
            "agy_task.spawn_checks.subprocess.run",
            return_value=subprocess.CompletedProcess(
                [], 1, "", "No module named pytest"
            ),
        ) as probe:
            _, errors, warnings = self._check()
        self.assertIn("No module named pytest", errors[0])
        self.assertEqual(warnings, [])
        self.assertEqual(probe.call_args.args[0], "python -m pytest --version")

    def test_read_only_groups_skip_declared_preflight(self):
        (self.cwd / ".venv").mkdir()
        self._declare(preflight_command="python -m pytest --version")
        with patch("agy_task.spawn_checks.subprocess.run") as probe:
            for group in ("review", "roundtable", "investigation"):
                _, errors, _ = self._check(group=group)
                self.assertEqual(errors, [])
        probe.assert_not_called()

    def test_worker_high_risk_role_is_listed_with_its_fallback(self):
        config = Path(__file__).resolve().parents[1] / "agents" / "agents.json"
        cfg = load_agent_config(config)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertEqual(cmd_roles(config_path=config), 0)
        self.assertIn("worker_high_risk", buf.getvalue())
        self.assertEqual(cfg["roles"]["worker_high_risk"], "opencode/relay/deepseek-v4.1-flash-1214")
        self.assertEqual(
            cfg["task_fallbacks"]["worker_high_risk"],
            [
                "commandcode/deepseek/deepseek-v4.1-flash",
                "commandcode/deepseek/deepseek-v4-flash-fast",
            ],
        )

    def test_worker_high_risk_role_is_suggested_for_declared_high_risk(self):
        for declaration in ("风险档 high", "风险档：高", "（高风险档）"):
            brief = BRIEF.replace(
                "## Current state\nBaseline: 1e0e60d",
                f"## Current state\nBaseline: 1e0e60d\n{declaration}",
            )
            for task_role in ("worker", "worker_hard"):
                with self.subTest(declaration=declaration, task_role=task_role):
                    _, errors, warnings = self._check(prompt=brief, task_role=task_role)
                    self.assertEqual(errors, [])
                    self.assertIn("--task-role worker_high_risk", warnings[0])
            for task_role in ("worker_high_risk", None):
                with self.subTest(declaration=declaration, task_role=task_role):
                    _, errors, warnings = self._check(prompt=brief, task_role=task_role)
                    self.assertEqual((errors, warnings), ([], []))

    def test_worker_high_risk_role_is_suggested_for_declared_high_risk_path(self):
        self._declare(high_risk_paths=["db/migrations/", "Dockerfile"])
        for brief, expected in (
            (BRIEF + "## Files\n- `db/migrations/001.sql`\n", True),
            (BRIEF + "## Files\n- `Dockerfile`\n", True),
            (BRIEF + "## Files\n- `docs/guide.md`\n", False),
            (BRIEF.replace("Fix dispatch", "Fix db/migrations/001.sql dispatch"), True),
            (BRIEF.replace("Fix dispatch", "Fix docs/guide.md dispatch"), False),
        ):
            with self.subTest(brief=brief):
                _, errors, warnings = self._check(prompt=brief, task_role="worker")
                self.assertEqual(errors, [])
                self.assertEqual(bool(warnings), expected)
        _, errors, warnings = self._check(
            prompt=BRIEF + "## Files\n- `Dockerfile`\n", task_role="worker_hard"
        )
        self.assertEqual(errors, [])
        self.assertIn("--task-role worker_high_risk", warnings[0])

    def test_worker_high_risk_role_is_not_suggested_without_a_hit(self):
        self._declare(high_risk_paths=["db/migrations/"])
        _, errors, warnings = self._check(task_role="worker")
        self.assertEqual((errors, warnings), ([], []))

    def test_systemd_low_risk_warning_matches_unit_paths(self):
        from agy_task.project_risk import systemd_low_risk_warning

        for changed, risk, expected in (
            (["deploy/app.service"], "low", True),
            (["deploy/app.timer"], "low", True),
            (["packaging/systemd/app.conf"], "low", True),
            (["deploy/app.service"], "medium", False),
            (["src/app.py"], "low", False),
            ([], "low", False),
        ):
            with self.subTest(changed=changed, risk=risk):
                warning = systemd_low_risk_warning(changed, risk)
                self.assertEqual(warning is not None, expected)
                if expected:
                    self.assertIn("--review-risk medium", warning)

    @patch("agy_task.spawn_checks.changed_paths_since_main", return_value=["deploy/app.service"])
    def test_low_risk_first_review_warns_on_systemd_file(self, _changed):
        args = self._review_args()
        args.review_risk = "low"
        prepared = prepare_spawn(args)
        self.assertEqual(prepared.errors, [])
        self.assertIn("--review-risk medium", prepared.warnings[0])
        args.review_risk = "medium"
        prepared = prepare_spawn(args)
        self.assertEqual(prepared.warnings, [])

    def test_review_rules_append_declared_files_once(self):
        docs = self.cwd / "docs"
        docs.mkdir()
        body = "Rule: treat irreversible state changes as high risk."
        (docs / "review.md").write_text(body + "\n", encoding="utf-8")
        self._declare(review_rules=["docs/review.md", "docs/review.md"])
        prepared = prepare_spawn(self._review_args())
        self.assertEqual(prepared.errors, [])
        self.assertIn("本次审查必须加载以下项目规则", prepared.prompt)
        self.assertIn("docs/review.md", prepared.prompt)
        self.assertEqual(prepared.prompt.count(body), 1)
        self.assertIn(
            "compass 技能目录下的 references/project-config.md", prepared.prompt
        )
        self.assertNotIn(
            "skills/coding-compass/references/project-config.md", prepared.prompt
        )
        self.assertEqual(
            append_project_review_rules(prepared.prompt, self.cwd).count(body), 1
        )

    def test_review_rules_mentioning_reply_contract_keep_full_contract(self):
        docs = self.cwd / "docs"
        docs.mkdir()
        body = "Project rule: reviewers must follow Reply contract: exactly."
        (docs / "review.md").write_text(body + "\n", encoding="utf-8")
        self._declare(review_rules=["docs/review.md"])
        prepared = prepare_spawn(self._review_args())
        self.assertEqual(prepared.errors, [])
        self.assertIn(body, prepared.prompt)
        self.assertEqual(prepared.prompt.count(get_reply_contract()), 1)
        self.assertEqual(prepared.prompt.count("## Receipt"), 1)

    def test_review_rules_with_constrained_headings_do_not_block_spawn(self):
        docs = self.cwd / "docs"
        docs.mkdir()
        (docs / "review.md").write_text(
            "## Validation\nrule text\n## Goal\nrule goal\n", encoding="utf-8"
        )
        self._declare(review_rules=["docs/review.md"])
        args = self._review_args()
        args.no_account_check, args.no_guard = True, True
        error = io.StringIO()
        from types import SimpleNamespace

        registration = SimpleNamespace(
            decision=SimpleNamespace(action="OPEN"),
            snapshot={"activity_id": "act", "config_fingerprint": "fp", "risk": "low"},
        )
        with (
            patch("agy_task.ticket_rule.lookup_spec", return_value=None),
            patch("agy_task.spawn.open_review_activity", return_value=registration),
            patch("agy_task.spawn.run_headless_agy", return_value=0) as worker,
            contextlib.redirect_stderr(error),
            self.assertRaises(SystemExit) as result,
        ):
            cmd_spawn(args)
        self.assertEqual(result.exception.code, 0)
        worker.assert_called_once()
        delivered = worker.call_args.kwargs["prompt"]
        self.assertTrue(delivered.startswith("## Goal\n"))
        self.assertEqual(delivered.count("\n## Validation"), 1)
        self.assertIn("\n> ## Validation\n> rule text", delivered)
        self.assertIn("\n> ## Goal\n> rule goal", delivered)
        self.assertIn("breadth: smallest", delivered)

    def test_missing_review_rule_refuses_before_backend(self):
        self._declare(review_rules=["docs/missing.md"])
        args = self._review_args()
        args.no_account_check, args.no_guard = True, True
        error = io.StringIO()
        with (
            patch("agy_task.spawn.run_headless_agy") as worker,
            contextlib.redirect_stderr(error),
            self.assertRaises(SystemExit) as result,
        ):
            cmd_spawn(args)
        self.assertEqual(result.exception.code, 2)
        self.assertIn("review_rules", error.getvalue())
        self.assertIn("docs/missing.md", error.getvalue())
        worker.assert_not_called()
        self.assertFalse((self.runs / "test").exists())

    def test_review_rules_reject_invalid_declarations(self):
        (self.cwd / "docs").mkdir()
        cases = (
            ({"review_rules": "docs/review.md"}, "expected a list"),
            ({"review_rules": [""]}, "non-empty"),
            ({"review_rules": ["/etc/hostname"]}, "must be relative"),
            ({"review_rules": ["../escape.md"]}, "escapes"),
            ({"review_rules": ["docs"]}, "directory"),
            ({"review_rules": ["docs/missing.md"]}, "file not found"),
        )
        for declaration, fragment in cases:
            with self.subTest(declaration=declaration):
                self._declare(**declaration)
                prepared = prepare_spawn(self._review_args())
                self.assertTrue(prepared.errors)
                self.assertIn("review_rules", prepared.errors[0])
                self.assertIn(fragment, prepared.errors[0])

    def test_review_rules_reject_symlink_escape_and_bad_toml(self):
        outside = self.cwd / "outside.md"
        outside.write_text("outside\n", encoding="utf-8")
        repo = self.cwd / "repo"
        (repo / "docs").mkdir(parents=True)
        (repo / "docs" / "link.md").symlink_to(outside)
        config = repo / ".coding-compass.toml"
        config.write_text('review_rules = ["docs/link.md"]\n', encoding="utf-8")
        args = self._review_args()
        args.cwd = str(repo)
        prepared = prepare_spawn(args)
        self.assertTrue(prepared.errors)
        self.assertIn("escapes repository root", prepared.errors[0])
        config.write_text("review_rules = [\n", encoding="utf-8")
        prepared = prepare_spawn(args)
        self.assertTrue(prepared.errors)
        self.assertIn("Invalid .coding-compass.toml", prepared.errors[0])

    def test_standard_header_gets_exactly_one_backend_temp_assignment(self):
        args = self._spawn_args()
        compass = Path(__file__).resolve().parents[1]
        args.brief_header = str(compass / "references/worker-brief-header.md")
        args.var = [f"worktree={self.cwd}", "branch=test"]
        prepared = prepare_spawn(args)
        self.assertEqual(prepared.errors, [])
        self.assertEqual(prepared.prompt.count("\nTemp dir:"), 1)
        self.assertIn(f"Temp dir: {temp_dir_label()}/compass/<ticket>/<run-id>/", prepared.prompt)
        self.assertIn("This Temp dir line is authoritative;", prepared.prompt)

    def test_pi_rejects_any_folder_and_accepts_no_temp(self):
        from agy_task.spawn_checks import PI_TEMP_LINE

        for value in ("scratch", "../scratch", "%TEMP%/<run-id>/", "C:/outside", ""):
            with self.subTest(value=value):
                _, errors, _ = self._check(BRIEF + f"Temp dir: {value}\n", agent="pi")
                self.assertEqual(errors, ["pi has no writable temp dir"])
        for value in ("Temp dir: none", PI_TEMP_LINE):
            with self.subTest(value=value):
                prompt = BRIEF + value + "\n"
                delivered, errors, _ = self._check(prompt, agent="pi")
                self.assertEqual(errors, [])
                self.assertEqual(delivered, prompt)

    def test_other_backends_accept_temp_line_as_written(self):
        for agent in ("agy", "codex", "commandcode"):
            for value in ("C:/outside", "../scratch", "%TEMP%/<run-id>/", ""):
                with self.subTest(agent=agent, value=value):
                    prompt = BRIEF + f"Temp dir: {value}\n"
                    delivered, errors, _ = self._check(prompt, agent=agent)
                    self.assertEqual(errors, [])
                    self.assertEqual(delivered, prompt)

    def test_spawn_rejects_rendered_header_and_brief_duplicate(self):
        args = self._spawn_args()
        header = self.cwd / "header.md"
        header.write_text("## Goal ##\r\n{goal}\r\n", encoding="utf-8")
        args.brief_header, args.var = str(header), ["goal=Another goal"]
        args.no_account_check, args.no_brief_check = True, True
        error = io.StringIO()
        with (
            patch("agy_task.spawn.run_headless_agy") as worker,
            contextlib.redirect_stderr(error),
            self.assertRaises(SystemExit) as result,
        ):
            cmd_spawn(args)
        self.assertEqual(result.exception.code, 2)
        self.assertEqual(
            error.getvalue(), "Error: Duplicate constrained heading: ## Goal\n"
        )
        worker.assert_not_called()

    @patch("agy_task.accounts.get_aswap_cmd", return_value=["fake-aswap"])
    def test_malformed_quota_warns_and_other_cli_errors_are_collected(self, _command):
        for payload in (
            RuntimeError("probe crashed"),
            None,
            {"accounts": None},
            {"accounts": [None]},
            {"accounts": [{"managed": "false", "usageStatus": "exhausted"}]},
            {"accounts": [{"email": "a", "usageStatus": "unknown"}]},
            {"accounts": [{"email": "a", "usage": {"window": {"usedPct": "50"}}}]},
        ):
            with self.subTest(payload=payload):
                args = self._spawn_args(
                    BRIEF.replace("Baseline: 1e0e60d", "No baseline")
                )
                error = io.StringIO()
                with (
                    patch.dict("os.environ", {"AGY_TASK_BRIEF_CHECK": "1"}),
                    patch(
                        "agy_task.accounts.query_aswap_status",
                        return_value=(True, payload, ""),
                        side_effect=payload if isinstance(payload, Exception) else None,
                    ),
                    patch("agy_task.spawn.run_headless_agy") as worker,
                    contextlib.redirect_stderr(error),
                    self.assertRaises(SystemExit) as result,
                ):
                    cmd_spawn(args)
                self.assertEqual(result.exception.code, 2)
                self.assertIn("Warning: Quota probe", error.getvalue())
                self.assertEqual(error.getvalue().count("Warning:"), 1)
                self.assertIn("baseline", error.getvalue())
                worker.assert_not_called()

    def test_atx_spacing_cannot_bypass_content_rules(self):
        from itertools import product

        from agy_task.briefs import validate_brief

        cases = product(
            (" ", "   ", "\t"),
            ("Baseline: 1e0e60d", "No baseline"),
            ("smallest", "full", ""),
        )
        for spacing, baseline, breadth in cases:
            with self.subTest(spacing=spacing, baseline=baseline, breadth=breadth):
                brief = (
                    f"## Goal\nTest\n## Why\nTest\n## Current state\n{baseline}\n"
                    f"## Completion criteria\n- Done\n## Validation\nbreadth: {breadth}\n"
                )
                brief = "\n".join(
                    f"  ##{spacing}{line[3:]} ###" if line.startswith("## ") else line
                    for line in brief.splitlines()
                )
                errors = validate_brief(brief)
                expected = (baseline == "No baseline") + (breadth != "smallest")
                self.assertEqual(len(errors), expected)
                self.assertEqual(
                    len(validate_brief(brief.replace("Done", "looks good"))),
                    expected + 1,
                )

    def test_replaces_seat_is_only_a_shape_check_before_registration(self):
        sol = "codex/gpt-6.1-sol"
        ds = "opencode/relay/deepseek-v4.1-flash"
        cases = [
            ("agy", "gemini-4-neon-high", sol),
            ("claude", "claude-opus-5-5", sol),
            ("claude", "claude-opus-5-5", "codex/gpt-6.2-sol"),
            ("claude", "claude-opus-5-5", "agy/gemini-4-neon-high"),
            ("claude", "claude-opus-5-5", ds),
            ("claude", "claude-sonnet-5-5", sol),
            ("agy", "gemini-4-neon-high", ds),
            ("opencode", "relay/deepseek-v4.1-flash", sol),
            ("opencode", "relay/deepseek-v4.1-flash", "codex/gpt-6.2-sol"),
        ]
        for agent, model, seat in cases:
            with self.subTest(agent=agent, model=model, seat=seat):
                args = self._spawn_args(BRIEF + "## Approved decisions\nnone\n")
                args.group, args.agent, args.model, args.replaces_seat = "review", agent, model, seat
                prepared = prepare_spawn(args)
                seat_errors = [e for e in prepared.errors if "--replaces-seat" in e]
                self.assertEqual(seat_errors, [])

    def test_replaces_seat_authorization_defers_to_activity_registration(self):
        from agy_task.agent_config import load_agent_config
        from agy_task.model_policy import ReviewRunFacts
        from agy_task.review_snapshot import build_review_snapshot, open_review_activity

        config = load_agent_config()
        activity_id = "spawn-checks-activity"
        snapshot = build_review_snapshot(config, "low", activity_id)
        fingerprint = snapshot["config_fingerprint"]

        def facts_for(target: str, run_id: str):
            return lambda rid: ReviewRunFacts(
                initial_record="complete", target=target, run_id=rid,
                activity_id=activity_id, k=1, m=1, task_role="reviewer",
                latest_status="RUNNING", fingerprint=fingerprint,
                model_config_version=2,
            )

        for target, allowed in (
            ("codex/model-b", True),
            ("opencode/model-b", False),
        ):
            with self.subTest(target=target):
                args = self._spawn_args(BRIEF + "## Approved decisions\nnone\n")
                args.group, args.agent, args.model = "review", *target.split("/", 1)
                args.replaces_seat = "codex/model-a"
                run_id = f"checks-{target.replace('/', '-')}"
                with self.assertRaises(ValueError) if not allowed else contextlib.nullcontext():
                    open_review_activity(
                        self.runs,
                        config=config,
                        target=target,
                        ticket="owner/repo#1",
                        review_sequence=(1, 1),
                        run_id=run_id,
                        write_run=lambda snapshot, decision: None,
                        activity_id=activity_id,
                        risk="low",
                        replaces_seat="codex/model-a",
                        task_role="reviewer",
                        quota_fallbacks=[],
                        operation="register",
                        read_run_facts=facts_for(target, run_id),
                    )
                if allowed:
                    self.assertTrue((self.runs / "_review_activities" / f"{activity_id}.json").is_file())

    def test_replaces_seat_rejects_empty_shape_with_exit_2(self):
        for seat in ("no-slash", "/model", "agent/"):
            with self.subTest(seat=seat):
                args = self._spawn_args(BRIEF + "## Approved decisions\nnone\n")
                args.group = "review"
                args.agent, args.model, args.replaces_seat = "codex", "model-a", seat
                args.no_account_check = True
                args.no_guard = True
                error = io.StringIO()
                with contextlib.redirect_stderr(error), self.assertRaises(SystemExit) as stopped:
                    cmd_spawn(args)
                self.assertEqual(stopped.exception.code, 2)
                self.assertIn("--replaces-seat", error.getvalue())
                self.assertFalse((self.runs / "test").exists())

    def test_read_dir_outside_worktree_is_accepted(self):
        with patch.dict("os.environ", {"AGY_TASK_AGENTS_CONFIG": ""}), \
                tempfile.TemporaryDirectory() as outer_name:
            args = self._spawn_args()
            args.agent = "zcode"
            args.model = "ds-flash-eco"
            args.group = "smoke"
            args.task_role = "smoke"
            args.no_account_check = True
            args.read_dirs = [outer_name]
            prepared = prepare_spawn(args)
        self.assertEqual(prepared.read_dirs, [outer_name])
        self.assertEqual(prepared.errors, [])

    def test_spawn_refuses_read_dir_inside_worktree_and_overlapping(self):
        inner = self.cwd / "inner"
        inner.mkdir()
        with patch.dict("os.environ", {"AGY_TASK_AGENTS_CONFIG": ""}), \
                tempfile.TemporaryDirectory() as outer_name:
            outer = Path(outer_name)
            nested = outer / "nested"
            nested.mkdir()
            alias = self.cwd / "alias"
            alias.symlink_to(outer, target_is_directory=True)
            cases = {
                "cwd": ([str(self.cwd)], "inside the worktree"),
                "inside": ([str(inner)], "inside the worktree"),
                "alias-in-work": ([str(alias)], "inside the worktree"),
                "same": ([str(outer), str(outer)], "overlaps"),
                "nested": ([str(outer), str(nested)], "overlaps"),
            }
            for label, (dirs, reason) in cases.items():
                args = self._spawn_args()
                args.agent = "zcode"
                args.model = "ds-flash-eco"
                args.group = "smoke"
                args.task_role = "smoke"
                args.no_account_check = True
                args.read_dirs = dirs
                with self.subTest(label=label), \
                        contextlib.redirect_stderr(io.StringIO()) as err, \
                        patch("agy_task.spawn.run_headless_agy") as worker, \
                        self.assertRaises(SystemExit) as raised:
                    cmd_spawn(args)
                self.assertEqual(raised.exception.code, 2)
                self.assertIn(reason, err.getvalue())
                worker.assert_not_called()
            self.assertFalse((self.runs / "test" / "run.json").exists())


if __name__ == "__main__":
    unittest.main()
