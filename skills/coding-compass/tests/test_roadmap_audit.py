"""Public-entry tests for `agy-task.py roadmap-audit` and its daily hook reminder."""

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

TESTS = Path(__file__).resolve().parent
SCRIPTS = TESTS.parent / "scripts"
HOOKS = TESTS.parent / "user_hooks"
CLI = SCRIPTS / "agy-task.py"
ENV_DROP = {
    "AGY_TASK_RUN_ID",
    "AGY_TASK_RUNS_DIR",
    "AGY_TASK_GH",
    "AGY_TASK_GH_BIN",
    "FAKE_GH",
    "RUN_HISTORY_GH",
    "FAKE_GH_RESPONSES_FILE",
    "FAKE_GH_RECORD_FILE",
}
RECENT = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
FAKE_GH = '''import json, os, sys
args = sys.argv[1:]
response = json.loads(open(os.environ["FAKE_ROADMAP_RESPONSES"], encoding="utf-8").read())
query = next((arg.split("=", 1)[1] for arg in args if arg.startswith("query=")), "")
key = "refs" if "issueOrPullRequest" in query else "issues"
sys.stdout.buffer.write(json.dumps(response[key], ensure_ascii=False).encode("utf-8"))
'''


def node(number, *, state="OPEN", milestone="", updated=None, title=""):
    return {
        "number": number,
        "title": title or f"Ticket {number}",
        "state": state,
        "labels": {"nodes": []},
        "milestone": {"title": milestone} if milestone else None,
        "createdAt": "2026-12-01T00:00:00Z",
        "updatedAt": updated or RECENT,
        "blockedBy": {"nodes": []},
    }


class RoadmapAuditTest(unittest.TestCase):
    def setUp(self):
        holder = tempfile.TemporaryDirectory(prefix="roadmap-audit-")
        self.addCleanup(holder.cleanup)
        self.root = Path(holder.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.fake_gh = self.root / "fake_gh.py"
        self.fake_gh.write_text(FAKE_GH, encoding="utf-8")
        self.responses = self.root / "responses.json"
        self.env = {key: value for key, value in os.environ.items() if key not in ENV_DROP}
        self.env.update(
            HOME=str(self.home),
            CODING_COMPASS_TEST="1",
            PYTHONIOENCODING="utf-8",
            AGY_TASK_GH=str(self.fake_gh),
            FAKE_ROADMAP_RESPONSES=str(self.responses),
        )
        self.repo = self.root / "proj"
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        subprocess.run(
            ["git", "-C", str(self.repo), "remote", "add", "origin", "https://github.com/owner/repo.git"],
            check=True,
        )

    def respond(self, nodes, refs=None):
        self.responses.write_text(
            json.dumps(
                {
                    "issues": {
                        "data": {
                            "repository": {
                                "issues": {
                                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                                    "nodes": nodes,
                                }
                            }
                        }
                    },
                    "refs": {"data": refs or {}},
                }
            ),
            encoding="utf-8",
        )

    def run_cli(self, repo=None):
        repo = repo or self.repo
        return subprocess.run(
            [sys.executable, str(CLI), NAME, "--cwd", str(repo)],
            cwd=str(repo),
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=self.env,
            check=False,
        )

    def run_guard(self, event):
        return subprocess.run(
            [sys.executable, str(HOOKS / "guard.py")],
            input=json.dumps(event), capture_output=True, text=True, encoding="utf-8", env=self.env,
        )

    def test_roadmap_and_required_milestones_report_four_problem_classes(self):
        (self.repo / "docs").mkdir()
        (self.repo / "docs" / "plan-roadmap.md").write_text(
            "- 阶段 1\n  - 待做 #3 的功能\n  - #5 已完成\n  - #6 进行中\n"
            "  - owner/repo#7 TODO\n  - #8 上线\n",
            encoding="utf-8",
        )
        (self.repo / ".coding-compass.toml").write_text(
            'require_milestone = true\nroadmap_path = "docs/plan-roadmap.md"\n', encoding="utf-8"
        )
        self.respond(
            [
                node(1),
                node(2, milestone="阶段 3"),
                node(3, state="CLOSED", milestone="阶段 1"),
                node(4, milestone="阶段 3", updated="2020-01-01T00:00:00Z"),
                node(5, state="CLOSED", milestone="阶段 1"),
                node(6, milestone="阶段 2"),
                node(8, state="CLOSED", milestone="阶段 2"),
            ],
            {"r0": {"t0": {"__typename": "PullRequest", "state": "CLOSED", "merged": True,
                           "milestone": {"title": "阶段 2"}}}},
        )
        result = self.run_cli()
        self.assertEqual(result.returncode, 0, result.stderr)
        for needle in (
            "#1 Ticket 1（没挂里程碑）",
            "#2 Ticket 2（里程碑里开着但路线图没提）",
            "#3 Ticket 3（路线图未标完成）",
            "#4 Ticket 4（里程碑里开着但路线图没提、7 天没动静）",
            "#7（路线图未标完成）",
        ):
            self.assertIn(needle, result.stdout)
        self.assertNotIn("#5", result.stdout)
        self.assertNotIn("#8", result.stdout)
        self.assertNotIn("路线图与工单一致", result.stdout)
        self.assertNotIn("不存在", result.stderr)

    def test_missing_roadmap_with_default_config_only_checks_stale_tickets(self):
        self.respond(
            [
                node(1),
                node(2, milestone="阶段 1"),
                node(3, milestone="阶段 1", updated="2020-01-01T00:00:00Z"),
            ]
        )
        result = self.run_cli()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("docs/roadmap.md", result.stderr)
        self.assertIn("#3 Ticket 3（7 天没动静）", result.stdout)
        self.assertIn("没有路线图：只检查了“7 天没动静”", result.stdout)
        self.assertNotIn("没挂里程碑", result.stdout)
        self.assertNotIn("路线图没提", result.stdout)
        self.assertNotIn("路线图与工单一致", result.stdout)

    def test_missing_roadmap_with_required_milestones_also_checks_unmilestoned_tickets(self):
        (self.repo / ".coding-compass.toml").write_text("require_milestone = true\n", encoding="utf-8")
        self.respond(
            [
                node(1),
                node(2, milestone="阶段 1"),
                node(3, milestone="阶段 1", updated="2020-01-01T00:00:00Z"),
            ]
        )
        result = self.run_cli()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("#1 Ticket 1（没挂里程碑）", result.stdout)
        self.assertIn("#3 Ticket 3（7 天没动静）", result.stdout)
        self.assertIn("没有路线图：只检查了“没挂里程碑”和“7 天没动静”", result.stdout)
        self.assertNotIn("路线图没提", result.stdout)
        self.assertNotIn("路线图与工单一致", result.stdout)

    def test_manual_mode_does_not_write_the_checked_today_marker(self):
        manual = self.root / "manual"
        subprocess.run(["git", "init", "-q", str(manual)], check=True)
        result = self.run_cli(manual)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("手工模式", result.stdout)
        state = self.home / ".claude" / "hooks" / "state"
        self.assertEqual(list(state.glob("roadmap-audit-*.ran")), [])
        event = {
            "hook_event_name": "PreToolUse",
            "tool_name": "Bash",
            "session_id": "manual-session",
            "cwd": str(manual),
            "tool_input": {"command": "agy-task.py spawn --id x"},
        }
        out = self.run_guard(event)
        context = json.loads(out.stdout)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("今天还没跑 `agy-task.py roadmap-audit`", context)

    def test_spawn_cwd_uses_the_target_repository_roadmap_and_config(self):
        supervisor = self.root / "supervisor"
        target = self.root / "target"
        for repo, roadmap in ((supervisor, "docs/supervisor.md"), (target, "docs/PLAN.md")):
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            (repo / "docs").mkdir()
            (repo / roadmap).write_text("- 阶段 1\n  - #1 完成\n", encoding="utf-8")
            (repo / ".coding-compass.toml").write_text(
                f'roadmap_path = "{roadmap}"\n', encoding="utf-8"
            )
        event = {
            "hook_event_name": "PreToolUse",
            "tool_name": "Bash",
            "session_id": "spawn-cwd-session",
            "cwd": str(supervisor),
            "tool_input": {"command": f"agy-task.py spawn --id x --cwd {target}"},
        }
        out = self.run_guard(event)
        context = json.loads(out.stdout)["hookSpecificOutput"]["additionalContext"]
        self.assertIn((target / "docs" / "PLAN.md").as_posix(), context)
        self.assertIn(f"--cwd {target.as_posix()}", context)
        self.assertNotIn((supervisor / "docs" / "supervisor.md").as_posix(), context)

    def test_closed_ticket_without_unfinished_marker_is_not_reported(self):
        (self.repo / "docs").mkdir()
        (self.repo / "docs" / "roadmap.md").write_text("- #2 上线\n", encoding="utf-8")
        self.respond([node(2, state="CLOSED", milestone="阶段 1")])
        result = self.run_cli()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("#2", result.stdout)
        self.assertEqual(result.stdout.strip(), "路线图与工单一致")

    def test_milestone_covered_by_any_referenced_ticket_suppresses_sibling_tags(self):
        (self.repo / "docs").mkdir()
        (self.repo / "docs" / "roadmap.md").write_text(
            "- #1 进行中\n- #4 完成\n", encoding="utf-8"
        )
        self.respond(
            [
                node(1, milestone="M"),
                node(2, milestone="M"),
                node(3, milestone="N"),
                node(4, state="CLOSED", milestone="P"),
                node(5, milestone="P"),
            ]
        )
        result = self.run_cli()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("#3 Ticket 3（里程碑里开着但路线图没提）", result.stdout)
        self.assertNotIn("#2 Ticket 2", result.stdout)
        self.assertNotIn("#5 Ticket 5", result.stdout)

    def test_two_worktrees_share_the_same_daily_checked_marker(self):
        subprocess.run(
            ["git", "-C", str(self.repo), "-c", "user.email=t@t",
             "-c", "user.name=t", "commit", "--allow-empty", "-m", "init"],
            check=True, capture_output=True,
        )
        linked = self.root / "linked"
        subprocess.run(
            ["git", "-C", str(self.repo), "worktree", "add", "-b", "linked-branch", str(linked)],
            check=True, capture_output=True,
        )
        self.respond([])
        result = self.run_cli()
        self.assertEqual(result.returncode, 0, result.stderr)
        event = {
            "hook_event_name": "PreToolUse",
            "tool_name": "Bash",
            "session_id": "linked-session",
            "cwd": str(linked),
            "tool_input": {"command": "agy-task.py spawn --id x"},
        }
        out = self.run_guard(event)
        context = json.loads(out.stdout)["hookSpecificOutput"]["additionalContext"]
        self.assertNotIn("今天还没跑", context)

    def test_daily_reminder_is_once_per_repository_not_per_session(self):
        event = {
            "hook_event_name": "PreToolUse",
            "tool_name": "Bash",
            "session_id": "first-session",
            "cwd": str(self.repo),
            "tool_input": {"command": "agy-task.py spawn --id x"},
        }
        first = self.run_guard(event)
        first_context = json.loads(first.stdout)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("今天还没跑", first_context)
        second = self.run_guard({**event, "session_id": "second-session"})
        second_context = json.loads(second.stdout)["hookSpecificOutput"]["additionalContext"]
        self.assertNotIn("今天还没跑", second_context)

    def test_first_decision_command_reminds_until_the_audit_runs_today(self):
        self.respond([])
        event = {
            "hook_event_name": "PreToolUse",
            "tool_name": "Bash",
            "session_id": "roadmap-session",
            "cwd": str(self.repo),
            "tool_input": {"command": "agy-task.py spawn --id x"},
        }
        first = subprocess.run(
            [sys.executable, str(HOOKS / "guard.py")],
            input=json.dumps(event), capture_output=True, text=True, encoding="utf-8", env=self.env,
        )
        context = json.loads(first.stdout)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("今天还没跑 `agy-task.py roadmap-audit`", context)
        self.assertIn("docs/roadmap.md", context)
        result = self.run_cli()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(list((self.home / ".claude" / "hooks" / "state").glob("roadmap-audit-*.ran")))
        second = subprocess.run(
            [sys.executable, str(HOOKS / "guard.py")],
            input=json.dumps(event), capture_output=True, text=True, encoding="utf-8", env=self.env,
        )
        self.assertNotIn("今天还没跑", second.stdout)


NAME = "roadmap-audit"


if __name__ == "__main__":
    unittest.main()
