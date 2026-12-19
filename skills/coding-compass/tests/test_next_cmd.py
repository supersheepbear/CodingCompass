"""Tests for `agy-task.py next`: claimable tickets, settings, cache safety and request fields."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
TESTS = Path(__file__).resolve().parent
for directory in (SCRIPTS, TESTS):
    if str(directory) not in sys.path:
        sys.path.insert(0, str(directory))

from helpers_run_history import create_fake_gh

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


def node(
    number,
    *,
    state="OPEN",
    labels=(),
    blocked_by=(),
    created="2026-12-01T00:00:00Z",
    milestone="",
    title="",
):
    return {
        "number": number,
        "title": title or f"Ticket {number}",
        "state": state,
        "labels": {"nodes": [{"name": label} for label in labels]},
        "milestone": {"title": milestone} if milestone else None,
        "createdAt": created,
        "blockedBy": {"nodes": [{"number": blocker} for blocker in blocked_by]},
    }


class NextCmdTest(unittest.TestCase):
    def setUp(self):
        holder = tempfile.TemporaryDirectory(prefix="next-cmd-")
        self.addCleanup(holder.cleanup)
        self.root = Path(holder.name)
        self.runs = self.root / "runs"
        self.home = self.root / "home"
        self.home.mkdir()
        self.fake_gh = create_fake_gh(self.root / "fake_gh.py")
        self.record = self.root / "gh_calls.json"
        self.env = {
            key: value for key, value in os.environ.items() if key not in ENV_DROP
        }
        self.env.update(
            HOME=str(self.home),
            CODING_COMPASS_TEST="1",
            PYTHONIOENCODING="utf-8",
            AGY_TASK_RUNS_DIR=str(self.runs),
            RUN_HISTORY_GH=str(self.fake_gh),
            FAKE_GH_RECORD_FILE=str(self.record),
        )

    def repo(self, name="proj", remote=True):
        path = self.root / name
        subprocess.run(["git", "init", "-q", str(path)], check=True)
        if remote:
            subprocess.run(
                [
                    "git",
                    "-C",
                    str(path),
                    "remote",
                    "add",
                    "origin",
                    "https://github.com/owner/repo.git",
                ],
                check=True,
            )
        return path

    def responses(self, nodes):
        path = self.root / "responses.json"
        path.write_text(
            json.dumps(
                {
                    "pages": {
                        "__first__": {
                            "data": {
                                "repository": {
                                    "issues": {
                                        "pageInfo": {
                                            "hasNextPage": False,
                                            "endCursor": None,
                                        },
                                        "nodes": nodes,
                                    }
                                }
                            }
                        }
                    }
                }
            ),
            encoding="utf-8",
        )
        self.env["FAKE_GH_RESPONSES_FILE"] = str(path)
        return path

    def run_cli(self, repo):
        return subprocess.run(
            [sys.executable, str(CLI), "next", "--cwd", str(repo)],
            cwd=str(repo),
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=self.env,
            check=False,
        )

    def gh_calls(self):
        return (
            json.loads(self.record.read_text(encoding="utf-8"))
            if self.record.exists()
            else []
        )

    def test_lists_claimable_tickets_in_priority_milestone_and_age_order(self):
        repo = self.repo()
        (repo / ".coding-compass.toml").write_text(
            'milestone_order = ["阶段 1", "阶段 2", "阶段 3"]\n',
            encoding="utf-8",
        )
        self.responses(
            [
                node(
                    1,
                    labels=("P0",),
                    milestone="阶段 2",
                    created="2026-12-01T00:00:00Z",
                ),
                node(
                    2,
                    labels=("P1",),
                    milestone="阶段 1",
                    created="2026-12-02T00:00:00Z",
                ),
                node(
                    3,
                    labels=("P1",),
                    milestone="阶段 1",
                    created="2026-12-01T00:00:00Z",
                ),
                node(
                    4,
                    labels=("P1", "进行中"),
                    milestone="阶段 1",
                    created="2025-01-01T00:00:00Z",
                ),
                node(5, state="CLOSED", labels=("P0",)),
                node(
                    6,
                    labels=("P0",),
                    milestone="阶段 3",
                    blocked_by=(5,),
                    created="2026-12-03T00:00:00Z",
                ),
                node(7, labels=("P0",), blocked_by=(4,)),
                node(8, milestone="阶段 3", created="2026-12-01T00:00:00Z"),
                node(
                    9,
                    labels=("P1",),
                    milestone="阶段 2",
                    created="2026-11-01T00:00:00Z",
                ),
                node(10, labels=("P0",), blocked_by=(999,)),
                node(
                    11,
                    labels=("P2",),
                    milestone="阶段 1",
                    created="2026-12-01T00:00:00Z",
                ),
                node(
                    12,
                    labels=("P3",),
                    milestone="阶段 1",
                    created="2026-12-01T00:00:00Z",
                ),
            ]
        )

        result = self.run_cli(repo)

        self.assertEqual(result.returncode, 0, result.stderr)
        lines = result.stdout.splitlines()
        self.assertEqual(lines[0], "可领工单（按优先级排序）：")
        positions = [
            next(i for i, line in enumerate(lines) if f"owner/repo#{n} " in line)
            for n in (1, 6, 3, 2, 9, 11, 12, 8)
        ]
        self.assertEqual(positions, sorted(positions))
        for number in (4, 5, 7, 10):
            self.assertNotIn(f"owner/repo#{number} ", result.stdout)

    def test_milestone_order_is_not_overridden_by_same_named_label(self):
        repo = self.repo()
        (repo / ".coding-compass.toml").write_text(
            'milestone_order = ["A", "B"]\n', encoding="utf-8"
        )
        self.responses(
            [
                node(
                    20,
                    labels=("P0", "A"),
                    milestone="B",
                    created="2026-12-01T00:00:00Z",
                ),
                node(
                    21,
                    labels=("P0",),
                    milestone="A",
                    created="2026-12-02T00:00:00Z",
                ),
            ]
        )

        result = self.run_cli(repo)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertLess(
            result.stdout.index("owner/repo#21 "), result.stdout.index("owner/repo#20 ")
        )
        line_20 = next(
            line for line in result.stdout.splitlines() if "owner/repo#20 " in line
        )
        self.assertIn("阶段=B", line_20)

    def test_missing_milestone_order_does_not_sort_by_milestone(self):
        repo = self.repo()
        self.responses(
            [
                node(
                    30,
                    labels=("P1",),
                    milestone="A",
                    created="2026-12-02T00:00:00Z",
                ),
                node(
                    31,
                    labels=("P1",),
                    milestone="B",
                    created="2026-12-01T00:00:00Z",
                ),
            ]
        )

        result = self.run_cli(repo)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertLess(
            result.stdout.index("owner/repo#31 "), result.stdout.index("owner/repo#30 ")
        )

    def test_ticket_config_keys_control_state_and_priority(self):
        repo = self.repo()
        (repo / ".coding-compass.toml").write_text(
            'priority_labels = ["A", "B"]\n'
            'state_labels = { in_progress = "In Progress" }\n',
            encoding="utf-8",
        )
        self.responses(
            [
                node(50, labels=("B",), created="2026-01-01T00:00:00Z"),
                node(51, labels=("A",), created="2026-12-01T00:00:00Z"),
                node(52, labels=("A", "In Progress")),
            ]
        )

        result = self.run_cli(repo)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("owner/repo#52 ", result.stdout)
        self.assertLess(
            result.stdout.index("owner/repo#51 "), result.stdout.index("owner/repo#50 ")
        )
        self.assertIn("[A]", result.stdout)
        self.assertIn("[B]", result.stdout)

    def test_default_state_labels_are_all_excluded_from_claimable_list(self):
        repo = self.repo()
        self.responses(
            [
                node(60, labels=("进行中",)),
                node(61, labels=("等你拍板",)),
                node(62, labels=("待分诊",)),
                node(63, labels=("P0",)),
            ]
        )

        result = self.run_cli(repo)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("owner/repo#63 ", result.stdout)
        for number in (60, 61, 62):
            self.assertNotIn(f"owner/repo#{number} ", result.stdout)

    def test_next_skip_labels_excludes_tickets_with_configured_labels(self):
        repo = self.repo()
        (repo / ".coding-compass.toml").write_text(
            'next_skip_labels = ["跳过", "backlog"]\n', encoding="utf-8"
        )
        self.responses(
            [
                node(70, labels=("P0", "跳过")),
                node(71, labels=("backlog",)),
                node(72, labels=("P1",)),
            ]
        )

        result = self.run_cli(repo)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("owner/repo#72 ", result.stdout)
        for number in (70, 71):
            self.assertNotIn(f"owner/repo#{number} ", result.stdout)

    def test_no_next_skip_labels_keeps_otherwise_eligible_tickets(self):
        repo = self.repo()
        self.responses([node(80, labels=("P0", "跳过"))])

        result = self.run_cli(repo)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("owner/repo#80 ", result.stdout)

    def test_disabled_project_prints_manual_mode_without_calling_gh(self):
        repo = self.repo()
        (repo / ".coding-compass.toml").write_text(
            "issue_workflow_enabled = false\n", encoding="utf-8"
        )
        self.responses([])

        result = self.run_cli(repo)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("手工模式", result.stdout)
        self.assertEqual(self.gh_calls(), [])

    def test_non_github_project_prints_manual_mode_without_calling_gh(self):
        repo = self.repo(remote=False)
        self.responses([])

        result = self.run_cli(repo)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("手工模式", result.stdout)
        self.assertEqual(self.gh_calls(), [])

    def test_bad_settings_name_the_key_and_refuse(self):
        repo = self.repo()
        cases = [
            ("issue_workflow_enabled = 1\n", "issue_workflow_enabled"),
            ("milestone_order = [1]\n", "milestone_order"),
            ('priority_labels = "P0"\n', "priority_labels"),
            ('state_labels = "进行中"\n', "state_labels"),
            ('state_labels = { unknown = "x" }\n', "state_labels"),
            ('next_skip_labels = "x"\n', "next_skip_labels"),
        ]
        for text, key in cases:
            with self.subTest(key=text):
                (repo / ".coding-compass.toml").write_text(text, encoding="utf-8")
                self.responses([])
                result = self.run_cli(repo)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("Refusal:", result.stderr)
                self.assertIn(key, result.stderr)
                self.assertEqual(self.gh_calls(), [])

    def test_next_does_not_write_ticket_cache(self):
        repo = self.repo()
        cache = self.runs / "_tickets" / "owner__repo.json"
        cache.parent.mkdir(parents=True)
        before = {
            "repo": "owner/repo",
            "tickets": [{"number": 99, "state": "open"}],
            "specs": {"99": {"repo": "owner/repo", "number": 10}},
            "issue_titles": {"99": "Saved title"},
        }
        cache.write_text(json.dumps(before), encoding="utf-8")
        self.responses([node(1, labels=("P0",))])

        result = self.run_cli(repo)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(cache.read_text(encoding="utf-8")), before)

    def test_query_requests_milestone_and_created_at(self):
        repo = self.repo()
        self.responses([node(1, labels=("P0",), milestone="A")])

        result = self.run_cli(repo)

        self.assertEqual(result.returncode, 0, result.stderr)
        query = next(
            arg.split("=", 1)[1]
            for call in self.gh_calls()
            for arg in call
            if arg.startswith("query=")
        )
        for field in ("createdAt", "milestone", "blockedBy"):
            self.assertIn(field, query)

    def test_no_claimable_ticket_says_so(self):
        repo = self.repo()
        self.responses([node(1, state="CLOSED", labels=("P0",))])

        result = self.run_cli(repo)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "可领工单：无")


if __name__ == "__main__":
    unittest.main()
