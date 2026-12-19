"""Tests for worker ticket requirements, --new-ticket, and panel chips (Refs #68)."""

from helpers import slow

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
AGY_TASK_PY = (SCRIPTS_DIR / "agy-task.py").resolve()

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

try:
    from .helpers import run_cli, spawn_cmd, create_fake_agy
except ImportError:
    from helpers import run_cli, spawn_cmd, create_fake_agy
from model_config_fixtures import build_model_config


def create_fake_gh(dest_path: Path) -> Path:
    script_content = '''import sys, json, os
from pathlib import Path
args = sys.argv[1:]
if "--body-file" in args:
    body_index = args.index("--body-file")
    args[body_index:body_index + 2] = ["--body", Path(args[body_index + 1]).read_text(encoding="utf-8")]
rec_file = os.environ.get("FAKE_GH_RECORD_FILE")
if rec_file:
    calls = []
    if os.path.exists(rec_file):
        try: calls = json.loads(Path(rec_file).read_text(encoding="utf-8"))
        except Exception: calls = []
    calls.append(args)
    Path(rec_file).write_text(json.dumps(calls), encoding="utf-8")
if len(args) >= 2 and args[0] == "issue":
    if args[1] == "view":
        print(json.dumps({"title": os.environ.get("FAKE_GH_SPEC_TITLE", "Spec: X"), "number": 62}))
        sys.exit(0)
    if args[1] == "create":
        repo = args[args.index("-R") + 1] if "-R" in args and args.index("-R") + 1 < len(args) else "owner/repo"
        num = int(os.environ.get("FAKE_GH_CREATE_NUM", "99"))
        print(f"https://github.com/{repo}/issues/{num}")
        sys.exit(0)
sys.exit(0)
'''
    dest_path.write_text(script_content, encoding="utf-8")
    return dest_path


class TestTicketRequirement(unittest.TestCase):
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_ticketreq_"))
        self.runs_dir = self.temp_dir / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.brief_file = self.temp_dir / "brief.md"
        self.brief_file.write_text(
            "## Goal\nTest\n## Why\nWhy\n## Current state\nInit\n## Completion criteria\n- ok\n## Validation\nbreadth: smallest\n",
            encoding="utf-8",
        )
        self.ticket_body_file = self.temp_dir / "ticket.md"
        self.ticket_body_file.write_text(
            "## 大白话\n修好登录偶发失败。\n\n## 完成标准\n- 连续一百次登录成功。\n",
            encoding="utf-8",
        )
        self.fake_agy = create_fake_agy(self.temp_dir / "fake_agy.py")
        self.fake_gh = create_fake_gh(self.temp_dir / "fake_gh.py")
        self.gh_record_file = self.temp_dir / "gh_calls.json"

        self.orig_env = os.environ.copy()
        os.environ["AGY_BIN"] = str(self.fake_agy)
        os.environ["AGY_TASK_GH"] = str(self.fake_gh)
        os.environ["FAKE_GH"] = str(self.fake_gh)
        os.environ["FAKE_GH_RECORD_FILE"] = str(self.gh_record_file)
        os.environ["CODING_COMPASS_TEST"] = "1"
        os.environ["AGY_TASK_BRIEF_CHECK"] = "0"
        os.environ.pop("AGY_TASK_RUN_ID", None)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.orig_env)
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def _run_spawn(self, extra_args: list[str], task_id: str = "w1") -> subprocess.CompletedProcess:
        cmd = spawn_cmd(
            id=task_id,
            brief=self.brief_file,
            cwd=self.temp_dir,
            why='testing ticket requirement',
            runs_dir=self.runs_dir,
            no_account_check=True,
            no_brief_check=True,
        ) + extra_args
        return run_cli(cmd[2:], cwd=self.temp_dir)

    def test_missing_ticket_refused_exit_2(self):
        """spawn without --ticket is refused with exit code 2 and message names --ticket / --new-ticket."""
        res = self._run_spawn([], task_id="w-no-ticket")
        self.assertEqual(res.returncode, 2, f"Expected exit code 2, got {res.returncode}: {res.stderr}")
        stderr_lower = res.stderr.lower()
        self.assertIn("--ticket", stderr_lower)
        self.assertIn("--new-ticket", stderr_lower)

    def test_missing_ticket_with_arbitrary_group_refused_exit_2(self):
        """spawn with a non-exempt group and no ticket is also refused with exit code 2."""
        res = self._run_spawn(["--group", "feature-x"], task_id="w-feat-no-ticket")
        self.assertEqual(res.returncode, 2, f"Expected exit code 2, got {res.returncode}: {res.stderr}")
        self.assertIn("--ticket", res.stderr.lower())
        self.assertIn("--new-ticket", res.stderr.lower())

    @slow
    def test_exempt_groups_pass_without_ticket(self):
        """--group smoke and investigation pass without a ticket."""
        for grp in ["smoke", "investigation"]:
            with self.subTest(group=grp):
                res = self._run_spawn(["--group", grp, "--title", "已豁免"], task_id=f"w-exempt-{grp}")
                self.assertEqual(res.returncode, 0, f"Group {grp} should pass without ticket: {res.stderr}")
                run_json = self.runs_dir / f"w-exempt-{grp}" / "run.json"
                self.assertTrue(run_json.is_file())
                data = json.loads(run_json.read_text(encoding="utf-8"))
                self.assertEqual(data.get("group"), grp)

    @slow
    def test_review_requires_ticket(self):
        cfg = build_model_config()
        helper = dict(cfg["agents"]["agy"]["models"]["model-c"])
        helper["task_roles"] = ["pre_reviewer", "worker", "investigation", "smoke"]
        cfg["agents"]["agy"]["models"]["pre-review-helper"] = helper
        cfg_path = self.temp_dir / "review_agents.json"
        cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
        review_target = ["--task-role", "pre_reviewer", "--agent", "agy",
                         "--model", "pre-review-helper"]
        with mock.patch.dict(os.environ, {"AGY_TASK_AGENTS_CONFIG": str(cfg_path)}):
            refused = self._run_spawn(
                ["--group", "review", *review_target], task_id="w-review-no-ticket"
            )
            self.assertEqual(refused.returncode, 2, refused.stderr)
            self.assertIn("--ticket", refused.stderr)
            self.assertFalse((self.runs_dir / "w-review-no-ticket").exists())
            res = self._run_spawn(
                ["--group", "review", *review_target, "--ticket", "owner/repo#10"],
                task_id="w-review-ticket",
            )
        self.assertEqual(res.returncode, 0, f"review spawn failed: {res.stderr}")
        data = json.loads((self.runs_dir / "w-review-ticket" / "run.json").read_text(encoding="utf-8"))
        self.assertTrue(data.get("title", "").startswith("审查 #10"), data.get("title"))

    @slow
    def test_new_ticket_creates_issue_with_parent_body_and_records_ticket(self):
        """spawn --new-ticket creates GitHub issue under current spec and links it."""
        os.environ["FAKE_GH_CREATE_NUM"] = "88"
        res = self._run_spawn(
            ["--new-ticket", "Fix login race condition", "--ticket-body", str(self.ticket_body_file), "--spec", "owner/repo#62"],
            task_id="w-new-ticket",
        )
        self.assertEqual(res.returncode, 0, f"spawn with --new-ticket failed: {res.stderr}")

        # Check fake gh calls
        self.assertTrue(self.gh_record_file.is_file(), "gh should have been called")
        calls = json.loads(self.gh_record_file.read_text(encoding="utf-8"))
        create_calls = [c for c in calls if len(c) >= 2 and c[0] == "issue" and c[1] == "create"]
        self.assertEqual(len(create_calls), 1)
        create_args = create_calls[0]
        self.assertIn("-R", create_args)
        r_idx = create_args.index("-R")
        self.assertEqual(create_args[r_idx + 1], "owner/repo")
        self.assertIn("--title", create_args)
        t_idx = create_args.index("--title")
        self.assertEqual(create_args[t_idx + 1], "Fix login race condition")
        self.assertIn("--body", create_args)
        b_idx = create_args.index("--body")
        body = create_args[b_idx + 1]
        self.assertIn("Parent: #62", body)
        self.assertIn("#62", body)

        # Check run.json records the newly created ticket and spec
        run_json = self.runs_dir / "w-new-ticket" / "run.json"
        self.assertTrue(run_json.is_file())
        data = json.loads(run_json.read_text(encoding="utf-8"))
        self.assertEqual(data.get("ticket_links"), [{"repo": "owner/repo", "number": 88}])
        self.assertIsNotNone(data.get("spec"))
        self.assertEqual(data["spec"]["number"], 62)

    def test_new_ticket_requires_milestone_when_project_config_enables_it(self):
        """Projects with require_milestone refuse --new-ticket without --milestone, then attach it."""
        os.environ["FAKE_GH_CREATE_NUM"] = "88"
        (self.temp_dir / "pyproject.toml").write_text(
            "[tool.coding-compass]\nrequire_milestone = true\n", encoding="utf-8"
        )
        args = [
            "--new-ticket", "Fix login race condition",
            "--ticket-body", str(self.ticket_body_file), "--spec", "owner/repo#62",
        ]
        refused = self._run_spawn(args, task_id="w-milestone-missing")
        self.assertEqual(refused.returncode, 2, refused.stderr)
        self.assertIn("先选里程碑", refused.stderr)
        self.assertIn("先在路线图加一个阶段再建单", refused.stderr)
        self.assertFalse(self.gh_record_file.exists(), "fake gh should not be called without a milestone")

        accepted = self._run_spawn(args + ["--milestone", "阶段 1"], task_id="w-milestone-ok")
        self.assertEqual(accepted.returncode, 0, accepted.stderr)
        calls = json.loads(self.gh_record_file.read_text(encoding="utf-8"))
        create_args = next(c for c in calls if len(c) >= 2 and c[0] == "issue" and c[1] == "create")
        self.assertEqual(create_args[create_args.index("--milestone") + 1], "阶段 1")

    def test_new_ticket_without_milestone_stays_unchanged_when_config_disabled(self):
        """require_milestone = false keeps the old new-ticket flow with no milestone."""
        os.environ["FAKE_GH_CREATE_NUM"] = "89"
        (self.temp_dir / "pyproject.toml").write_text(
            "[tool.coding-compass]\nrequire_milestone = false\n", encoding="utf-8"
        )
        res = self._run_spawn(
            ["--new-ticket", "Fix login race condition", "--ticket-body", str(self.ticket_body_file),
             "--spec", "owner/repo#62"],
            task_id="w-milestone-off",
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        calls = json.loads(self.gh_record_file.read_text(encoding="utf-8"))
        create_args = next(c for c in calls if len(c) >= 2 and c[0] == "issue" and c[1] == "create")
        self.assertNotIn("--milestone", create_args)

    def test_new_ticket_without_body_refused_exit_2(self):
        """spawn --new-ticket refuses without --ticket-body and does not call fake gh."""
        res = self._run_spawn(
            ["--new-ticket", "Fix bug", "--spec", "owner/repo#62"],
            task_id="w-no-ticket-body",
        )
        self.assertEqual(res.returncode, 2, res.stderr)
        self.assertIn("--ticket-body", res.stderr)
        self.assertFalse(self.gh_record_file.exists(), "fake gh should not be called without a ticket body")

    def test_new_ticket_without_current_spec_refused_exit_2(self):
        """F7: no session env + no --spec refuses --new-ticket with exit 2 and does not call fake gh."""
        os.environ.pop("CLAUDE_CODE_SESSION_ID", None)
        os.environ.pop("CLAUDE_SESSION_ID", None)
        # Seed a run belonging to another session
        other_dir = self.runs_dir / "other-session-run"
        other_dir.mkdir(parents=True, exist_ok=True)
        (other_dir / "run.json").write_text(json.dumps({
            "run_id": "other-session-run",
            "parent_session_id": "other-session",
            "spec": {"repo": "owner/repo", "number": 12, "title": "Other Spec"},
            "created_at": "2026-10-18T10:00:00Z",
        }), encoding="utf-8")

        res = self._run_spawn(["--new-ticket", "Orphan ticket"], task_id="w-orphan-ticket")
        self.assertEqual(res.returncode, 2, f"Expected exit code 2, got {res.returncode}: {res.stderr}")
        self.assertIn("spec", res.stderr.lower())
        self.assertFalse(self.gh_record_file.exists(), "fake gh should not be called when spec is missing")

    def test_new_ticket_with_invalid_agent_does_not_create_issue(self):
        """F8: valid --new-ticket/--spec with invalid --agent exits 2 without calling fake gh."""
        res = self._run_spawn(
            ["--new-ticket", "Fix bug", "--spec", "owner/repo#62", "--agent", "nonexistent"],
            task_id="w-invalid-agent",
        )
        self.assertEqual(res.returncode, 2, f"Expected exit code 2 for invalid agent, got {res.returncode}")
        self.assertFalse(self.gh_record_file.exists(), "fake gh should not be called if spawn is refused")

    @slow
    def test_new_ticket_infers_spec_from_session_latest_run(self):
        """spawn --new-ticket infers spec from the latest run in the supervisor session."""
        os.environ["CLAUDE_CODE_SESSION_ID"] = "sess-123"
        # Seed an earlier run in the session with spec #62
        prior_dir = self.runs_dir / "prior-run"
        prior_dir.mkdir(parents=True, exist_ok=True)
        prior_run_data = {
            "run_id": "prior-run",
            "parent_session_id": "sess-123",
            "spec": {"repo": "owner/repo", "number": 62, "title": "Spec 62"},
            "created_at": "2026-10-18T12:00:00Z",
        }
        (prior_dir / "run.json").write_text(json.dumps(prior_run_data), encoding="utf-8")

        os.environ["FAKE_GH_CREATE_NUM"] = "91"
        res = self._run_spawn(
            ["--new-ticket", "Subtask from session spec", "--ticket-body", str(self.ticket_body_file)],
            task_id="w-inferred-spec",
        )
        self.assertEqual(res.returncode, 0, f"spawn should succeed inferring spec: {res.stderr}")
        run_json = self.runs_dir / "w-inferred-spec" / "run.json"
        data = json.loads(run_json.read_text(encoding="utf-8"))
        self.assertEqual(data.get("ticket_links"), [{"repo": "owner/repo", "number": 91}])
        self.assertEqual(data.get("spec", {}).get("number"), 62)

    @slow
    def test_explicit_spec_fetches_title_and_references_parent_in_issue(self):
        """A3: --spec owner/repo#62 with fake gh title 'Spec: X' -> run.json spec.title == 'Spec: X' and body references #62."""
        os.environ["FAKE_GH_SPEC_TITLE"] = "Spec: X"
        os.environ["FAKE_GH_CREATE_NUM"] = "88"
        res = self._run_spawn(
            ["--new-ticket", "Fix login race condition", "--ticket-body", str(self.ticket_body_file), "--spec", "owner/repo#62"],
            task_id="w-spec-title-a3",
        )
        self.assertEqual(res.returncode, 0, f"spawn with --new-ticket failed: {res.stderr}")

        run_json = self.runs_dir / "w-spec-title-a3" / "run.json"
        self.assertTrue(run_json.is_file())
        data = json.loads(run_json.read_text(encoding="utf-8"))
        self.assertEqual(data.get("spec", {}).get("title"), "Spec: X")
        self.assertEqual(data.get("spec", {}).get("number"), 62)

        calls = json.loads(self.gh_record_file.read_text(encoding="utf-8"))
        create_calls = [c for c in calls if len(c) >= 2 and c[0] == "issue" and c[1] == "create"]
        self.assertEqual(len(create_calls), 1)
        b_idx = create_calls[0].index("--body")
        body = create_calls[0][b_idx + 1]
        self.assertIn("Parent: #62", body)
        self.assertIn("#62", body)


if __name__ == "__main__":
    unittest.main()
