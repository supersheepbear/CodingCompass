"""Public-entry tests for `agy-task.py patrol` and its result file."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

TESTS = Path(__file__).resolve().parent
SCRIPTS = TESTS.parent / "scripts"
CLI = SCRIPTS / "agy-task.py"
SID = "patrol-session"
ENV_DROP = {
    "AGY_TASK_RUN_ID",
    "AGY_TASK_RUNS_DIR",
    "AGY_TASK_GH",
    "AGY_TASK_GH_BIN",
    "FAKE_GH",
    "RUN_HISTORY_GH",
    "FAKE_GH_RESPONSES_FILE",
    "FAKE_GH_RECORD_FILE",
    "CLAUDE_SESSION_ID",
    "CLAUDE_CODE_SESSION_ID",
}
RECENT = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
FAKE_GH = '''import json, os, sys
args = sys.argv[1:]
record = os.environ.get("FAKE_GH_RECORD_FILE")
if record:
    calls = json.loads(open(record, encoding="utf-8").read()) if os.path.exists(record) else []
    calls.append(args)
    open(record, "w", encoding="utf-8").write(json.dumps(calls))
response = json.loads(open(os.environ["FAKE_PATROL_RESPONSES"], encoding="utf-8").read())
query = next((arg.split("=", 1)[1] for arg in args if arg.startswith("query=")), "")
key = "refs" if "issueOrPullRequest" in query else "issues"
sys.stdout.buffer.write(json.dumps(response[key], ensure_ascii=False).encode("utf-8"))
'''


def node(number, *, state="OPEN", labels=(), milestone="", updated=None, title="",
         blocked_by=(), blocked_details=None, body=""):
    blockers = (
        list(blocked_details)
        if blocked_details is not None
        else [{"number": blocker} for blocker in blocked_by]
    )
    return {
        "number": number,
        "title": title or f"Ticket {number}",
        "state": state,
        "labels": {"nodes": [{"name": label} for label in labels]},
        "milestone": {"title": milestone} if milestone else None,
        "createdAt": "2026-12-01T00:00:00Z",
        "updatedAt": updated or RECENT,
        "blockedBy": {"nodes": blockers},
        "body": body,
    }


def hours_ago(hours):
    return (datetime.now(timezone.utc) - timedelta(hours=hours)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


class PatrolTest(unittest.TestCase):
    def setUp(self):
        holder = tempfile.TemporaryDirectory(prefix="patrol-")
        self.addCleanup(holder.cleanup)
        self.root = Path(holder.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.runs = self.root / "runs"
        self.repo = self.root / "proj"
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        subprocess.run(
            ["git", "-C", str(self.repo), "remote", "add", "origin",
             "https://github.com/owner/repo.git"],
            check=True,
        )
        self.fake_gh = self.root / "fake_gh.py"
        self.fake_gh.write_text(FAKE_GH, encoding="utf-8")
        self.responses = self.root / "responses.json"
        self.record = self.root / "gh_calls.json"
        self.env = {key: value for key, value in os.environ.items() if key not in ENV_DROP}
        self.env.update(
            HOME=str(self.home),
            CODING_COMPASS_TEST="1",
            PYTHONIOENCODING="utf-8",
            AGY_TASK_RUNS_DIR=str(self.runs),
            AGY_TASK_GH=str(self.fake_gh),
            FAKE_PATROL_RESPONSES=str(self.responses),
            FAKE_GH_RECORD_FILE=str(self.record),
        )

    def configure(self, **keys):
        config = {"schema_version": 1, **keys}
        path = self.home / ".config" / "compass" / "local.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(config), encoding="utf-8")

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

    def fail_gh(self):
        self.responses.write_text(
            json.dumps({"issues": {"exit_code": 1, "error_message": "boom"},
                        "refs": {"data": {}}}),
            encoding="utf-8",
        )

    def make_run(self, run_id, *, ticket=None, group="worker", task_role="worker",
                 status="RUNNING", session=SID, cwd=True, ended=None):
        folder = self.runs / run_id
        folder.mkdir(parents=True)
        data = {
            "run_id": run_id,
            "latest_status": status,
            "parent_session_id": session,
            "turn_count": 1,
            "ticket_links": [],
        }
        if ticket is not None:
            data["ticket_links"] = [{"repo": ticket[0], "number": ticket[1]}]
        if group is not None:
            data["group"] = group
        if task_role is not None:
            data["task_role"] = task_role
        if cwd:
            data["cwd"] = str(self.repo)
            data["session_cwd"] = str(self.repo)
        if ended is not None:
            data["updated_at"] = ended
        (folder / "run.json").write_text(json.dumps(data), encoding="utf-8")
        if ended is not None:
            turn = folder / "turns" / "001"
            turn.mkdir(parents=True)
            (turn / "result.json").write_text(json.dumps({
                "status": status,
                "exit_code": 1,
                "ended_at": ended,
                "response": "work interrupted",
            }), encoding="utf-8")

    def run_cli(self, *, session=SID):
        args = [sys.executable, str(CLI), "patrol", "--cwd", str(self.repo)]
        if session is not None:
            args.extend(["--session", session])
        return subprocess.run(
            args,
            cwd=str(self.repo),
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=self.env,
            check=False,
        )

    def result(self, session=SID):
        return json.loads(
            (self.runs / "_plans" / session / "patrol.json").read_text(encoding="utf-8")
        )

    def gh_calls(self):
        return (
            json.loads(self.record.read_text(encoding="utf-8"))
            if self.record.exists()
            else []
        )

    def test_patrol_fills_open_slots_in_next_order_with_one_query(self):
        self.configure(max_parallel_tickets=3)
        self.make_run("w1", ticket=("owner/repo", 1))
        self.make_run("w2", ticket=("owner/repo", 2))
        self.respond([
            node(1, labels=("P0",)),
            node(2, labels=("P0",)),
            node(3, labels=("P1",)),
            node(4, labels=("P2",)),
        ])

        res = self.run_cli()

        self.assertEqual(res.returncode, 0, res.stderr)
        result = self.result()
        self.assertEqual(result["statuses"]["claimable"], "ok")
        self.assertEqual(result["max_parallel_tickets"], 3)
        self.assertEqual(result["active_implementations"], 2)
        self.assertEqual(
            [(item["repo"], item["number"]) for item in result["claimable_tickets"]],
            [("owner/repo", 3)],
        )
        self.assertEqual(len(self.gh_calls()), 1)
        self.assertIn("generated_at", result)

    def test_patrol_review_roundtable_and_investigation_do_not_take_slots(self):
        self.make_run("review", ticket=("owner/repo", 1), group="review", task_role=None)
        self.make_run("roundtable", ticket=("owner/repo", 2), group="roundtable", task_role=None)
        self.make_run("investigation", ticket=("owner/repo", 3),
                      task_role="investigation")
        self.make_run("writer", ticket=("owner/repo", 4))
        self.make_run("other-session", ticket=("owner/repo", 5), session="elsewhere")
        self.respond([node(n) for n in range(1, 7)])

        res = self.run_cli()

        self.assertEqual(res.returncode, 0, res.stderr)
        result = self.result()
        self.assertEqual(result["active_implementations"], 1)
        claimable = {(item["repo"], item["number"]) for item in result["claimable_tickets"]}
        self.assertEqual(claimable, {("owner/repo", 6)})

    def test_patrol_card_writer_does_not_take_a_slot(self):
        self.configure(max_parallel_tickets=3)
        self.make_run("w1", ticket=("owner/repo", 1))
        self.make_run("card-x", ticket=("owner/repo", 2),
                      group=None, task_role="card_writer")
        self.respond([node(n) for n in range(1, 7)])

        res = self.run_cli()

        self.assertEqual(res.returncode, 0, res.stderr)
        result = self.result()
        self.assertEqual(result["active_implementations"], 1)
        self.assertEqual(
            [item["number"] for item in result["claimable_tickets"]],
            [3, 4],
        )

    def test_patrol_accepts_shorthand_and_url_board_rows(self):
        board = self.root / "board"
        (board / "data" / "rows").mkdir(parents=True)
        self.configure(
            board={"directory": str(board),
                   "ticket_repositories": {"#": "owner/repo"}},
            max_parallel_tickets=2,
        )
        self.make_run("w1", ticket=("owner/repo", 1))
        self.respond([node(1), node(2)])
        rows = [
            ("t1.json", {"ticket": "#1"}),
            ("m310.json", {"ticket": "#1"}),
            ("t1.json", {"ticket": "owner/repo#1"}),
            ("t1.json", {"ticket": "1"}),
            ("t1.json", {"url": "https://github.com/owner/repo/issues/1"}),
            ("t1.json", {"issue": "https://github.com/owner/repo/issues/1"}),
        ]
        for name, row in rows:
            with self.subTest(row=row, name=name):
                for old in (board / "data" / "rows").glob("*.json"):
                    old.unlink()
                (board / "data" / "rows" / name).write_text(
                    json.dumps(row), encoding="utf-8"
                )
                res = self.run_cli()
                self.assertEqual(res.returncode, 0, res.stderr)
                result = self.result()
                self.assertEqual(result["statuses"]["board"], "ok")
                self.assertEqual(result["board_missing_tickets"], [])

    def test_patrol_counts_two_writers_on_the_same_ticket_once(self):
        self.configure(max_parallel_tickets=2)
        self.make_run("w1", ticket=("owner/repo", 1))
        self.make_run("w2", ticket=("owner/repo", 1))
        self.respond([node(1), node(2), node(3)])

        res = self.run_cli()

        self.assertEqual(res.returncode, 0, res.stderr)
        result = self.result()
        self.assertEqual(result["active_implementations"], 1)
        self.assertEqual(
            [(item["repo"], item["number"]) for item in result["claimable_tickets"]],
            [("owner/repo", 2)],
        )

    def test_patrol_does_not_mix_the_same_number_in_another_repo(self):
        self.configure(max_parallel_tickets=2)
        self.make_run("w1", ticket=("other/box", 1))
        self.respond([node(1), node(2)])

        res = self.run_cli()

        self.assertEqual(res.returncode, 0, res.stderr)
        result = self.result()
        self.assertEqual(result["active_implementations"], 1)
        self.assertEqual(
            [(item["repo"], item["number"]) for item in result["claimable_tickets"]],
            [("owner/repo", 1)],
        )

    def test_patrol_reports_roadmap_differences_with_category_and_ticket(self):
        (self.repo / "docs").mkdir()
        (self.repo / "docs" / "roadmap.md").write_text("- 待做 #3\n", encoding="utf-8")
        (self.repo / ".coding-compass.toml").write_text(
            'roadmap_path = "docs/roadmap.md"\nrequire_milestone = true\n',
            encoding="utf-8",
        )
        self.respond([
            node(1),
            node(2, milestone="阶段 1"),
            node(3, state="CLOSED", milestone="阶段 1"),
            node(4, milestone="阶段 2"),
        ])

        res = self.run_cli()

        self.assertEqual(res.returncode, 0, res.stderr)
        result = self.result()
        self.assertEqual(result["statuses"]["roadmap"], "ok")
        found = {
            (item["category"], item["repo"], item["number"])
            for item in result["roadmap_differences"]
        }
        self.assertIn(("没挂里程碑", "owner/repo", 1), found)
        self.assertNotIn(("里程碑里开着但路线图没提", "owner/repo", 2), found)
        self.assertIn(("里程碑里开着但路线图没提", "owner/repo", 4), found)
        self.assertIn(("路线图未标完成", "owner/repo", 3), found)

        (self.repo / "docs" / "roadmap.md").unlink()
        res = self.run_cli()
        self.assertEqual(res.returncode, 0, res.stderr)
        result = self.result()
        self.assertEqual(result["statuses"]["roadmap"], "n/a")
        self.assertEqual(result["roadmap_differences"], [])

    def test_patrol_reports_a_missing_board_row_for_a_running_ticket(self):
        board = self.root / "board"
        self.configure(
            board={"directory": str(board)},
            max_parallel_tickets=2,
        )
        self.make_run("w1", ticket=("owner/repo", 1))
        self.respond([node(1), node(2)])

        res = self.run_cli()

        self.assertEqual(res.returncode, 0, res.stderr)
        result = self.result()
        self.assertEqual(result["statuses"]["board"], "ok")
        self.assertEqual(
            [(item["repo"], item["number"]) for item in result["board_missing_tickets"]],
            [("owner/repo", 1)],
        )

    def test_patrol_marks_board_unknown_when_a_row_is_unreadable(self):
        board = self.root / "board"
        (board / "data" / "rows").mkdir(parents=True)
        (board / "data" / "rows" / "t1.json").write_text("{not json", encoding="utf-8")
        self.configure(
            board={"directory": str(board)},
            max_parallel_tickets=2,
        )
        self.make_run("w1", ticket=("owner/repo", 1))
        self.respond([node(1), node(2)])

        res = self.run_cli()

        self.assertEqual(res.returncode, 0, res.stderr)
        result = self.result()
        self.assertEqual(result["statuses"]["board"], "failed")
        self.assertEqual(result["board_missing_tickets"], [])

    def test_patrol_reports_in_progress_ticket_without_a_live_run_for_five_hours(self):
        self.respond([
            node(7, labels=("进行中",), updated=hours_ago(5)),
            node(8, labels=("进行中",), updated=hours_ago(1)),
        ])

        res = self.run_cli()

        self.assertEqual(res.returncode, 0, res.stderr)
        result = self.result()
        self.assertEqual(result["statuses"]["stale_in_progress"], "ok")
        self.assertEqual(
            [(item["repo"], item["number"])
             for item in result["stale_in_progress_tickets"]],
            [("owner/repo", 7)],
        )
        self.assertIn("stale_in_progress=1", res.stdout)

    def test_patrol_does_not_report_in_progress_ticket_with_a_live_run(self):
        self.make_run("w1", ticket=("owner/repo", 7))
        self.respond([node(7, labels=("进行中",), updated=hours_ago(5))])

        res = self.run_cli()

        self.assertEqual(res.returncode, 0, res.stderr)
        result = self.result()
        self.assertEqual(result["statuses"]["stale_in_progress"], "ok")
        self.assertEqual(result["stale_in_progress_tickets"], [])
        self.assertIn("stale_in_progress=0", res.stdout)

    def test_patrol_stale_age_uses_the_latest_ended_run(self):
        self.respond([
            node(7, labels=("进行中",), updated=hours_ago(5)),
            node(8, labels=("进行中",), updated=hours_ago(5)),
        ])
        self.make_run("ended-long-ago", ticket=("owner/repo", 7),
                      status="INTERRUPTED", ended=hours_ago(4.1))
        self.make_run("ended-recently", ticket=("owner/repo", 8),
                      status="INTERRUPTED", ended=hours_ago(1 / 6))

        res = self.run_cli()

        self.assertEqual(res.returncode, 0, res.stderr)
        result = self.result()
        self.assertEqual(
            [(item["repo"], item["number"])
             for item in result["stale_in_progress_tickets"]],
            [("owner/repo", 7)],
        )

    def test_patrol_reports_unblocked_ticket_after_blocker_closed(self):
        self.respond([
            node(10, blocked_by=(11,)),
            node(11, state="CLOSED"),
        ])

        res = self.run_cli()

        self.assertEqual(res.returncode, 0, res.stderr)
        result = self.result()
        self.assertEqual(result["statuses"]["unblocked"], "ok")
        self.assertEqual(
            [(item["repo"], item["number"]) for item in result["unblocked_tickets"]],
            [("owner/repo", 10)],
        )
        self.assertIn("unblocked=1", res.stdout)

    def test_patrol_does_not_report_unblocked_ticket_with_open_blocker(self):
        self.respond([
            node(10, blocked_by=(11,)),
            node(11),
        ])

        res = self.run_cli()

        self.assertEqual(res.returncode, 0, res.stderr)
        result = self.result()
        self.assertEqual(result["statuses"]["unblocked"], "ok")
        self.assertEqual(result["unblocked_tickets"], [])
        self.assertIn("unblocked=0", res.stdout)

    def test_patrol_uses_native_blocker_state_for_cross_repo_dependencies(self):
        def blocking(foreign_state):
            return node(70, blocked_details=[
                {"number": 526, "state": "CLOSED",
                 "repository": {"nameWithOwner": "owner/repo"}},
                {"number": 527, "state": foreign_state,
                 "repository": {"nameWithOwner": "tools/repo"}},
            ])

        self.respond([blocking("OPEN"), node(526, state="CLOSED"),
                      node(527, state="CLOSED")])
        res = self.run_cli()
        self.assertEqual(res.returncode, 0, res.stderr)
        result = self.result()
        self.assertEqual(result["unblocked_tickets"], [])

        self.respond([blocking("CLOSED"), node(526, state="CLOSED"), node(527)])
        res = self.run_cli()
        self.assertEqual(res.returncode, 0, res.stderr)
        result = self.result()
        self.assertEqual(
            [(item["repo"], item["number"]) for item in result["unblocked_tickets"]],
            [("owner/repo", 70)],
        )

    def test_patrol_ignores_blockers_written_in_the_issue_body(self):
        self.respond([
            node(10, body="Blocked by #11, #12"),
            node(11, state="CLOSED"),
            node(12, state="CLOSED"),
        ])

        res = self.run_cli()

        self.assertEqual(res.returncode, 0, res.stderr)
        result = self.result()
        self.assertEqual(result["statuses"]["unblocked"], "ok")
        self.assertEqual(result["unblocked_tickets"], [])

    def test_patrol_does_not_report_unblocked_ticket_with_a_live_run(self):
        self.make_run("w1", ticket=("owner/repo", 10))
        self.respond([
            node(10, blocked_by=(11,)),
            node(11, state="CLOSED"),
        ])

        res = self.run_cli()

        self.assertEqual(res.returncode, 0, res.stderr)
        result = self.result()
        self.assertEqual(result["unblocked_tickets"], [])

    def test_patrol_failed_query_keeps_failed_status_and_summary(self):
        self.make_run("w1", ticket=("owner/repo", 1))
        self.fail_gh()

        res = self.run_cli()

        self.assertEqual(res.returncode, 0, res.stderr)
        result = self.result()
        self.assertEqual(result["statuses"]["claimable"], "failed")
        self.assertEqual(result["statuses"]["stale_in_progress"], "failed")
        self.assertEqual(result["statuses"]["unblocked"], "failed")
        self.assertEqual(result["claimable_tickets"], [])
        self.assertEqual(result["stale_in_progress_tickets"], [])
        self.assertEqual(result["unblocked_tickets"], [])
        self.assertIn("claimable=failed", res.stdout)
        self.assertIn("roadmap=failed", res.stdout)
        self.assertIn("board=n/a", res.stdout)
        self.assertIn("stale_in_progress=failed", res.stdout)
        self.assertIn("unblocked=failed", res.stdout)
        self.assertNotIn("claimable=0", res.stdout)

    def test_patrol_skips_when_config_disables_it(self):
        (self.repo / ".coding-compass.toml").write_text(
            "parallel_patrol = false\n", encoding="utf-8"
        )
        self.respond([node(1)])

        res = self.run_cli()

        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("skip", res.stdout.lower())
        self.assertFalse((self.runs / "_plans" / SID / "patrol.json").exists())
        self.assertEqual(self.gh_calls(), [])

    def test_patrol_skips_a_non_github_project(self):
        subprocess.run(
            ["git", "-C", str(self.repo), "remote", "remove", "origin"], check=True
        )
        self.respond([node(1)])

        res = self.run_cli()

        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("skip", res.stdout.lower())
        self.assertFalse((self.runs / "_plans" / SID / "patrol.json").exists())

    def test_patrol_skips_without_a_session_id(self):
        self.env.pop("CLAUDE_CODE_SESSION_ID", None)
        self.env.pop("CLAUDE_SESSION_ID", None)
        self.respond([node(1)])

        res = self.run_cli(session=None)

        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("skip", res.stdout.lower())


if __name__ == "__main__":
    unittest.main()
