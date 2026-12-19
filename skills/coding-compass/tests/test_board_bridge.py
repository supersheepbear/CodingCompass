"""Board bridge keeps the daily commands working when the board or gh fails."""

import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

TESTS_DIR = Path(__file__).resolve().parent
COMPASS_DIR = TESTS_DIR.parent
SCRIPTS_DIR = COMPASS_DIR / "scripts"
AGY_TASK = SCRIPTS_DIR / "agy-task.py"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from agy_task import board_bridge
from agy_task.commands import self_check_cmd
from agy_task.commands.finish_cmd import _mark_suite_board, _run_full_suite, _write_suite_board
from agy_task.run_folders import finish_run, sync_run_json_turn_start
from agy_task.commands.full_suite_cmd import _run as run_full_suite
from agy_task.commands.receipt_cmd import _board_receipt_update
from agy_task.ship import _board_ship_merged, _board_ship_result
from agy_task.spawn import _board_first_dispatch

TICKET = {"repo": "owner/repo", "number": 7}
FAKE_GH = """import json, sys
from pathlib import Path
log = Path(%(log)r)
with log.open("a", encoding="utf-8") as stream:
    stream.write(json.dumps(sys.argv[1:]) + "\\n")
args = sys.argv[1:]
if Path(%(fail)r).exists():
    sys.stderr.write("synthetic gh failure\\n")
    raise SystemExit(1)
if args[:2] == ["issue", "view"]:
    print(json.dumps({"state": "OPEN", "closedAt": None, "title": "工单标题" * 10}))
elif args[:2] == ["issue", "edit"]:
    print(json.dumps({"ok": True}))
elif args[:2] == ["issue", "comment"]:
    print(json.dumps({"ok": True}))
elif args[:2] == ["pr", "view"]:
    print(json.dumps({"number": 12, "url": "https://github.com/owner/repo/pull/12", "state": "OPEN"}))
elif args[:2] == ["pr", "create"]:
    print("https://github.com/owner/repo/pull/12")
elif args[:2] == ["pr", "merge"]:
    print("merged")
"""


def _git_head(repo: Path) -> str:
    return subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()


class BoardBridgeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="test_board_bridge_"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.home = self.tmp / "home"
        self.root = self.tmp / "board"
        self.runs = self.tmp / "runs"
        self.cwd = self.tmp / "project"
        self.cwd.mkdir(parents=True)
        (self.cwd / ".coding-compass.toml").write_text(
            "issue_workflow_enabled = true\n", encoding="utf-8"
        )
        config = self.home / ".config" / "compass" / "local.json"
        config.parent.mkdir(parents=True)
        config.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "board": {
                        "directory": str(self.root),
                        "ticket_repositories": {"#": "owner/repo"},
                    },
                }
            ),
            encoding="utf-8",
        )
        self.log = self.tmp / "gh.log"
        self.log.write_text("", encoding="utf-8")
        self.fail = self.tmp / "fail"
        self.gh = self.tmp / "gh.py"
        self.gh.write_text(FAKE_GH % {"log": str(self.log), "fail": str(self.fail)}, encoding="utf-8")
        self.env = {
            "HOME": str(self.home),
            "USERPROFILE": str(self.home),
            "XDG_CONFIG_HOME": str(self.home / ".config"),
            "AGY_TASK_RUNS_DIR": str(self.runs),
            "AGY_TASK_GH": str(self.gh),
            "AGY_TASK_GH_BIN": str(self.gh),
            "CODING_COMPASS_TEST": "1",
            "AGY_TASK_TEST_HEAVY_LOCK": str(self.tmp / "heavy-job.lock"),
        }
        self.patch = patch.dict(os.environ, self.env)
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def row(self, row_id="t7"):
        path = self.root / "data" / "rows" / f"{row_id}.json"
        return json.loads(path.read_text(encoding="utf-8"))

    def calls(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def test_first_dispatch_creates_row_label_and_one_claim_comment(self):
        new_ticket_title = "新建工单的长标题" * 10
        args = SimpleNamespace(id="run-1", new_ticket=new_ticket_title)
        _board_first_dispatch(
            args, self.cwd, [TICKET], "model-a", "#7 会话短名", None, None
        )
        row = self.row()
        self.assertEqual(row["status"], "进行中")
        self.assertEqual(row["stage"], "写代码")
        self.assertEqual(row["model"], "model-a")
        self.assertEqual(row["title"], new_ticket_title[:40])
        calls = self.calls()
        self.assertTrue(any(call[:2] == ["issue", "edit"] for call in calls))
        comments = [c for c in calls if c[:2] == ["issue", "comment"]]
        self.assertEqual(len(comments), 1)
        self.assertIn("run-1", comments[0][comments[0].index("--body") + 1])

        _board_first_dispatch(
            SimpleNamespace(id="run-2"), self.cwd, [TICKET], "model-b", "另一个标题", None, None
        )
        self.assertEqual(self.row()["model"], "model-b")
        self.assertEqual(self.row()["title"], new_ticket_title[:40])
        self.assertEqual(
            len([c for c in self.calls() if c[:2] == ["issue", "comment"]]), 1
        )

    def test_first_dispatch_uses_new_ticket_title_without_remote_lookup(self):
        title = "建单时已经拿到的长标题" * 10
        args = SimpleNamespace(id="run-1", new_ticket=title)
        _board_first_dispatch(
            args, self.cwd, [TICKET], "model-a", "#7 会话短名", None, None
        )
        self.assertEqual(self.row()["title"], title[:40])

    def test_first_dispatch_writes_no_title_without_new_ticket(self):
        args = SimpleNamespace(id="run-1")
        _board_first_dispatch(
            args, self.cwd, [TICKET], "model-a", "#7 会话短名", None, None
        )
        row = self.row()
        self.assertNotIn("title", row)

    def test_first_dispatch_records_owner_session_and_name(self):
        run = self.runs / "run-owner"
        run.mkdir(parents=True)
        (run / "run.json").write_text(
            json.dumps({"run_id": "run-owner", "parent_session_id": "sess-owner"}),
            encoding="utf-8",
        )
        with patch.dict(os.environ, {"COMPASS_SESSION_NAME": "主管甲"}):
            _board_first_dispatch(
                SimpleNamespace(id="run-owner"), self.cwd, [TICKET],
                "model-a", "#7 会话短名", None, None,
            )
        row = self.row()
        self.assertEqual(row["owner_session"], "sess-owner")
        self.assertEqual(row["owner_session_name"], "主管甲")

    def test_resume_records_owner_session_without_name(self):
        board_bridge.update_row(
            [TICKET], {"status": "进行中", "stage": "写代码", "title": "工单 7"},
            cwd=self.cwd,
        )
        with patch.dict(os.environ, {"COMPASS_SESSION_NAME": ""}):
            board_bridge.update_resume(
                {"run_id": "run-1", "parent_session_id": "sess-resume",
                 "ticket_links": [TICKET]},
                self.cwd, "model-a", 2,
            )
        row = self.row()
        self.assertEqual(row["owner_session"], "sess-resume")
        self.assertEqual(row["owner_session_name"], "")

    def test_receipt_writes_terminal_result_and_prints_next_step(self):
        board_bridge.update_row(
            [TICKET],
            {
                "status": "进行中",
                "stage": "写代码",
                "title": "工单 7",
                "next_step": "等回执后再更新",
            },
            cwd=self.cwd,
        )
        run = self.runs / "r1"
        (run / "turns" / "001").mkdir(parents=True)
        (run / "run.json").write_text(
            json.dumps({"turn_count": 1, "ticket_links": [TICKET], "cwd": str(self.cwd)}),
            encoding="utf-8",
        )
        (run / "turns" / "001" / "result.json").write_text(
            json.dumps(
                {
                    "status": "SUCCESS",
                    "exit_code": 0,
                    "receipt": {"text": "## Receipt\n- Conclusion: completed"},
                    "response": "## Receipt\n- Conclusion: completed",
                }
            ),
            encoding="utf-8",
        )
        proc = subprocess.run(
            [sys.executable, str(AGY_TASK), "receipt", "--id", "r1", "--runs-dir", str(self.runs)],
            capture_output=True,
            text=True,
            check=False,
            env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.row()["result"], "completed")
        self.assertIn("下一步：", proc.stdout)
        self.assertIn("board.py", proc.stdout)

    def test_receipt_records_review_verdict_on_the_row(self):
        board_bridge.update_row(
            [TICKET],
            {"status": "进行中", "stage": "审查", "stage_key": "审查",
             "title": "工单 7"},
            cwd=self.cwd,
        )
        run = self.runs / "r-review"
        (run / "turns" / "001").mkdir(parents=True)
        (run / "run.json").write_text(
            json.dumps({
                "run_id": "r-review", "group": "review", "ticket_links": [TICKET],
                "cwd": str(self.cwd), "turn_count": 1,
                "review_turns": [{"turn": 1, "verdict": "FAIL"}],
            }),
            encoding="utf-8",
        )
        response = "## Receipt\n- Conclusion: completed\n\nVERDICT: FAIL"
        (run / "turns" / "001" / "result.json").write_text(
            json.dumps({
                "status": "SUCCESS", "exit_code": 0,
                "receipt": {"text": response}, "response": response,
            }),
            encoding="utf-8",
        )
        proc = subprocess.run(
            [sys.executable, str(AGY_TASK), "receipt", "--id", "r-review",
             "--runs-dir", str(self.runs)],
            capture_output=True, text=True, check=False,
            env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.row()["review_verdict"], "FAIL")

    def test_receipt_records_stopped_review_seat_status(self):
        board_bridge.update_row(
            [TICKET], {"status": "进行中", "stage": "审查", "stage_key": "审查",
                       "review_active_activity": "act-stop", "review_activity_total": 2,
                       "review_verdicts": [
                           {"activity": "act-stop", "seat": 1, "total": 2,
                            "verdict": "PASS", "status": "SUCCESS"},
                       ],
                       "active_workers": [{"id": "rv-stop", "role": "reviewer"}],
                       "title": "工单 7"}, cwd=self.cwd
        )
        run = self.runs / "rv-stop"
        (run / "turns" / "001").mkdir(parents=True)
        (run / "run.json").write_text(
            json.dumps({
                "run_id": "rv-stop", "group": "review", "ticket_links": [TICKET],
                "cwd": str(self.cwd), "turn_count": 1,
                "review_activity_id": "act-stop",
                "review_sequence": {"k": 2, "m": 2},
                "review_turns": [],
            }), encoding="utf-8",
        )
        body = "Stopped by supervisor"
        (run / "turns" / "001" / "result.json").write_text(
            json.dumps({"status": "STOPPED", "exit_code": 130, "response": body}),
            encoding="utf-8",
        )
        proc = subprocess.run(
            [sys.executable, str(AGY_TASK), "receipt", "--id", "rv-stop",
             "--runs-dir", str(self.runs)],
            capture_output=True, text=True, check=False,
            env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        row = self.row()
        self.assertEqual(row["active_workers"], [])
        stopped = next(
            entry for entry in row["review_verdicts"] if entry.get("seat") == 2
        )
        self.assertEqual(stopped["status"], "STOPPED")
        board = json.loads((self.root / "data" / "board.json").read_text(encoding="utf-8"))
        item = next(entry for entry in board["rows"] if entry.get("row_id") == "t7")
        self.assertEqual(item["live_status"], "待命")
        self.assertEqual(item["waiting_reason"], "有审查席被停，等主管处理")

    def test_run_full_path_marks_running_with_live_pid(self):
        repo = self.tmp / "run-full-repo"
        repo.mkdir(parents=True, exist_ok=True)
        (repo / ".coding-compass.toml").write_text(
            "issue_workflow_enabled = true\n", encoding="utf-8"
        )
        suite = repo / "skills" / "coding-compass" / "tests" / "run_full.py"
        suite.parent.mkdir(parents=True)
        evidence = self.tmp / "run-full-evidence.txt"
        suite.write_text(
            "import json, os, time\n"
            "from pathlib import Path\n"
            "board = Path(%r)\n"
            "for _ in range(100):\n"
            "    row = next(r for r in json.loads(board.read_text())['rows'] if r.get('row_id') == 't7')\n"
            "    if row.get('full_suite_state') == 'running' and row.get('full_suite_pid'):\n"
            "        pid = row['full_suite_pid']\n"
            "        try:\n"
            "            os.kill(pid, 0)\n"
            "            alive = True\n"
            "        except OSError:\n"
            "            alive = False\n"
            "        Path(%r).write_text(row['full_suite_state'] + '|' + str(pid) + '|' + str(alive))\n"
            "        raise SystemExit(0)\n"
            "    time.sleep(0.02)\n"
            "raise SystemExit(1)\n"
            % (str(self.root / "data" / "board.json"), str(evidence)),
            encoding="utf-8",
        )
        board_bridge.update_row(
            [TICKET], {"status": "进行中", "stage": "审查", "title": "工单 7"},
            cwd=self.cwd,
        )
        rc = _run_full_suite(repo, ["owner/repo#7"], self.runs)
        self.assertEqual(rc, 0)
        self.assertTrue(evidence.read_text(encoding="utf-8").startswith("running|"))
        self.assertTrue(evidence.read_text(encoding="utf-8").endswith("|True"))
        row = self.row()
        self.assertEqual(row["full_suite_state"], "")
        self.assertFalse(row["full_suite_running"])

    def test_run_start_and_finish_rebuild_board_with_custom_runs_dir(self):
        board_bridge.update_row(
            [TICKET], {"status": "进行中", "stage": "写代码", "title": "工单 7",
                       "active_workers": [{"id": "run-life", "role": "worker",
                                           "model": "model-a"}]},
            cwd=self.cwd,
        )
        run_dir = self.runs / "run-life"
        (run_dir / "turns" / "001").mkdir(parents=True, exist_ok=True)
        (run_dir / "turns" / "001" / "pid").write_text(
            str(os.getpid()), encoding="utf-8"
        )
        run_json = run_dir / "run.json"
        other = self.tmp / "other-runs"
        other.mkdir()
        with patch.dict(os.environ, {"AGY_TASK_RUNS_DIR": str(other)}):
            sync_run_json_turn_start(
                run_json_path=run_json, task_id="run-life", title="工单 7",
                current_turn=1, parent_id=None, cwd=self.cwd, worktree=str(self.cwd),
                branch="main", current_account="acct", ticket_links=[TICKET],
                group="worker", agent="opencode", model="model-a", effort="high",
            )
            board = json.loads((self.root / "data" / "board.json").read_text(encoding="utf-8"))
            item = next(row for row in board["rows"] if row.get("row_id") == "t7")
            self.assertEqual(item["live_status"], "进行中")
            finish_run(run_json, "SUCCESS", 1, force=True)
            board = json.loads((self.root / "data" / "board.json").read_text(encoding="utf-8"))
            item = next(row for row in board["rows"] if row.get("row_id") == "t7")
            self.assertEqual(item["live_status"], "待命")

    def test_finish_suite_marker_writes_then_clears_the_row(self):
        board_bridge.update_row(
            [TICKET], {"status": "进行中", "stage": "审查", "stage_key": "审查",
                       "title": "工单 7"}, cwd=self.cwd
        )
        _mark_suite_board(["owner/repo#7"], "queued", self.cwd, self.runs)
        board = json.loads((self.root / "data" / "board.json").read_text(encoding="utf-8"))
        item = next(row for row in board["rows"] if row.get("row_id") == "t7")
        self.assertEqual(item["live_status"], "待命")
        self.assertEqual(item["waiting_reason"], "排队等完整测试")
        _mark_suite_board(
            ["owner/repo#7"], "running", self.cwd, self.runs, pid=os.getpid()
        )
        board = json.loads((self.root / "data" / "board.json").read_text(encoding="utf-8"))
        item = next(row for row in board["rows"] if row.get("row_id") == "t7")
        self.assertEqual(item["live_status"], "进行中")
        self.assertEqual(item["waiting_reason"], "在跑完整测试")
        self.assertTrue(self.row()["full_suite_running"])
        self.assertEqual(self.row()["full_suite_pid"], os.getpid())
        _mark_suite_board(["owner/repo#7"], "", self.cwd, self.runs)
        self.assertFalse(self.row()["full_suite_running"])

    def test_review_dispatch_on_queued_row_still_writes(self):
        board_bridge.update_row(
            [TICKET], {"status": "排队", "stage": "写代码", "title": "工单 7"},
            cwd=self.cwd,
        )
        _board_first_dispatch(
            SimpleNamespace(id="rv-queued"), self.cwd, [TICKET],
            "model-a", "工单 7", "review", None,
        )
        row = self.row()
        self.assertEqual(row["status"], "排队")
        self.assertIn("rv-queued", [worker["id"] for worker in row["active_workers"]])

    def test_receipts_accumulate_review_seats_for_the_same_activity(self):
        board_bridge.update_row(
            [TICKET], {"status": "进行中", "stage": "审查", "stage_key": "审查",
                       "review_active_activity": "act-1", "review_activity_total": 2,
                       "title": "工单 7"}, cwd=self.cwd
        )
        response = "## Receipt\n- Conclusion: completed\n\nVERDICT: "
        for run_id, seat, verdict in (
            ("rv-seat-1", 1, "FAIL"),
            ("rv-seat-2", 2, "PASS"),
        ):
            run = self.runs / run_id
            (run / "turns" / "001").mkdir(parents=True)
            (run / "run.json").write_text(
                json.dumps({
                    "run_id": run_id, "group": "review", "ticket_links": [TICKET],
                    "cwd": str(self.cwd), "turn_count": 1,
                    "review_activity_id": "act-1",
                    "review_sequence": {"k": seat, "m": 2},
                    "review_turns": [{"turn": 1, "verdict": verdict}],
                }), encoding="utf-8",
            )
            body = response + verdict
            (run / "turns" / "001" / "result.json").write_text(
                json.dumps({"status": "SUCCESS", "exit_code": 0,
                            "receipt": {"text": body}, "response": body}),
                encoding="utf-8",
            )
            proc = subprocess.run(
                [sys.executable, str(AGY_TASK), "receipt", "--id", run_id,
                 "--runs-dir", str(self.runs)],
                capture_output=True, text=True, check=False,
                env={**os.environ, "PYTHONIOENCODING": "utf-8"},
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
        row = self.row()
        self.assertEqual(len(row["review_verdicts"]), 2)
        self.assertEqual(row["review_active_activity"], "act-1")
        board = json.loads((self.root / "data" / "board.json").read_text(encoding="utf-8"))
        item = next(entry for entry in board["rows"] if entry.get("row_id") == "t7")
        self.assertEqual(item["live_status"], "待命")
        self.assertEqual(item["waiting_reason"], "等主管派修复")

    def test_full_suite_and_self_check_write_their_results(self):
        repo = self.tmp / "repo"
        repo.mkdir()
        (repo / ".coding-compass.toml").write_text("issue_workflow_enabled = true\n", encoding="utf-8")
        for command in (["git", "init", "-b", "main"], ["git", "config", "user.email", "t@t"],
                        ["git", "config", "user.name", "T"]):
            subprocess.run([*command, str(repo)] if command[1] == "init" else [*command], cwd=str(repo), check=True, capture_output=True)
        (repo / "file.txt").write_text("x\n", encoding="utf-8")
        subprocess.run(["git", "add", "file.txt"], cwd=str(repo), check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "one"], cwd=str(repo), check=True, capture_output=True)
        board_bridge.update_row(
            [TICKET], {"status": "进行中", "stage": "审查", "stage_key": "审查",
                       "title": "工单 7"}, cwd=repo
        )
        seen = self.tmp / "suite-seen.txt"
        writer = self.tmp / "writer.py"
        writer.write_text(
            "import json, sys\n"
            "from pathlib import Path\n"
            "board = json.loads(Path(%r).read_text())\n"
            "row = next(r for r in board['rows'] if r.get('issue_label') == '#7')\n"
            "import os\n"
            "pid = row.get('full_suite_pid')\n"
            "try:\n"
            "    os.kill(int(pid), 0)\n"
            "    alive = True\n"
            "except OSError:\n"
            "    alive = False\n"
            "Path(%r).write_text(str(row.get('live_status')) + '|' + str(row.get('waiting_reason')) + '|' + str(alive))\n"
            "for arg in sys.argv[1:]:\n"
            "    if arg.startswith('--junitxml='):\n"
            "        cases = ''.join(f'<testcase name=\"t{i}\"/>' for i in range(10))\n"
            "        open(arg.split('=', 1)[1], 'w').write('<testsuite tests=\"10\" failures=\"0\">' + cases + '</testsuite>')\n"
            % (str(self.root / "data" / "board.json"), str(seen)),
            encoding="utf-8",
        )
        run_full_suite(repo, f"{sys.executable} {writer}", "pytest", "owner/repo#7")
        row = self.row()
        self.assertEqual(seen.read_text(encoding="utf-8"), "进行中|在跑完整测试|True")
        self.assertFalse(row.get("full_suite_running", False))
        self.assertEqual(row["stage"], "完整测试")
        self.assertEqual(row["tests_passed"], 10)
        self.assertEqual(row["tests_sha"], _git_head(repo))

    @unittest.skipIf(sys.platform == "win32", "POSIX flock required")
    def test_lock_holder_makes_board_write_skip_quickly(self):
        board_bridge.update_row(
            [TICKET], {"status": "进行中", "stage": "写代码", "title": "工单 7"}, cwd=self.cwd
        )
        lock = self.root / "data" / ".board.lock"
        ready = self.tmp / "ready"
        holder = self.tmp / "holder.py"
        holder.write_text(
            "import fcntl, sys, time\nfrom pathlib import Path\n"
            "fd = open(sys.argv[1], 'a+')\nfcntl.flock(fd, fcntl.LOCK_EX)\n"
            "Path(sys.argv[2]).write_text('x')\ntime.sleep(5)\n",
            encoding="utf-8",
        )
        proc = subprocess.Popen([sys.executable, str(holder), str(lock), str(ready)])
        try:
            deadline = time.monotonic() + 3
            while not ready.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(ready.exists())
            started = time.monotonic()
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                ok = board_bridge.update_row(
                    [TICKET], {"stage": "审查"}, cwd=self.cwd
                )
            elapsed = time.monotonic() - started
            self.assertFalse(ok)
            self.assertLess(elapsed, 3)
            self.assertIn("占用", stderr.getvalue())
        finally:
            proc.terminate()
            proc.wait(timeout=5)

    def test_ship_merges_every_ticket_row(self):
        second = {"repo": "owner/repo", "number": 8}
        board_bridge.update_row([TICKET], {"status": "进行中", "stage": "合并", "title": "工单 7"}, cwd=self.cwd)
        board_bridge.update_row([second], {"status": "进行中", "stage": "合并", "title": "工单 8"}, cwd=self.cwd)
        _board_ship_merged("owner/repo", ["owner/repo#7", "owner/repo#8"], self.runs, self.cwd)
        self.assertFalse((self.root / "data" / "rows" / "t7.json").exists())
        self.assertFalse((self.root / "data" / "rows" / "t8.json").exists())
        comments = [c for c in self.calls() if c[:2] == ["issue", "comment"]]
        self.assertEqual(len(comments), 2)
        bodies = [c[c.index("--body") + 1] for c in comments]
        self.assertIn("compass-board-summary:owner/repo#7", bodies[0] + bodies[1])
        self.assertIn("compass-board-summary:owner/repo#8", bodies[0] + bodies[1])
        self.assertIn("工单 8", bodies[1])

    def test_finish_suite_writeup_carries_counts_and_sha(self):
        repo = self.tmp / "finish-repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@t"], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], check=True)
        (repo / ".coding-compass.toml").write_text("issue_workflow_enabled = true\n", encoding="utf-8")
        (repo / "f.txt").write_text("x\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-m", "one"], check=True, capture_output=True)
        head = _git_head(repo)
        board_bridge.update_row([TICKET], {"status": "进行中", "stage": "合并", "title": "工单 7"}, cwd=repo)
        folder = repo / ".git" / "compass" / "full-suite"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{head}.json").write_text(json.dumps({
            "commit": head, "ran": 10, "failures": 0, "errors": 0, "skipped": 0,
        }), encoding="utf-8")
        _write_suite_board(repo, ["owner/repo#7"], head)
        row = self.row()
        self.assertEqual(row["tests_passed"], 10)
        self.assertEqual(row["tests_sha"], head)
        self.assertEqual(row["stage"], "完整测试")

    def test_self_check_does_not_write_the_board(self):
        with (
            patch.object(self_check_cmd, "run_and_record_self_check", return_value=(0, "ok")),
            patch("agy_task.board_bridge.update_row") as update,
            self.assertRaises(SystemExit) as result,
        ):
            self_check_cmd.run(SimpleNamespace(
                check=False, cwd=self.cwd, name="x", cmd=None, base="main", heavy=False,
                wait_minutes=0, allow_in_repair=False, runs_dir=None, ticket="owner/repo#7"
            ))
        self.assertEqual(result.exception.code, 0)
        update.assert_not_called()

    def test_ship_writes_pr_and_merged_cleans_once(self):
        board_bridge.update_row(
            [TICKET],
            {"status": "进行中", "stage": "完整测试", "title": "工单 7"},
            cwd=self.cwd,
        )
        _board_ship_result("owner/repo", ["owner/repo#7"], 12, "https://github.com/owner/repo/pull/12", self.cwd)
        row = self.row()
        self.assertEqual(row["stage"], "合并")
        self.assertEqual(row["pr"], "12")
        _board_ship_merged("owner/repo", ["owner/repo#7"], self.runs, self.cwd)
        self.assertFalse((self.root / "data" / "rows" / "t7.json").exists())
        comments = [c for c in self.calls() if c[:2] == ["issue", "comment"]]
        self.assertEqual(len(comments), 1)
        marker = "compass-board-summary:owner/repo#7"
        self.assertIn(marker, comments[0][comments[0].index("--body") + 1])
        _board_ship_merged("owner/repo", ["owner/repo#7"], self.runs, self.cwd)
        self.assertEqual(len([c for c in self.calls() if c[:2] == ["issue", "comment"]]), 1)

    def test_gh_failure_only_warns_and_keeps_main_command_working(self):
        self.fail.touch()
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            _board_first_dispatch(
                SimpleNamespace(id="run-1"), self.cwd, [TICKET], "model-a", "工单 7", None, None
            )
        self.assertEqual(self.row()["status"], "进行中")
        self.assertIn("Warning:", stderr.getvalue())

    def test_explicit_workflow_off_skips_even_a_mapped_ticket(self):
        (self.cwd / ".coding-compass.toml").write_text(
            "issue_workflow_enabled = false\n", encoding="utf-8"
        )
        self.assertFalse(
            board_bridge.update_row(
                [TICKET], {"status": "进行中", "stage": "写代码"}, cwd=self.cwd
            )
        )
        _board_first_dispatch(
            SimpleNamespace(id="run-1", group=None, task_role=None),
            self.cwd, [TICKET], "model-a", "工单 7", None, None,
        )
        _board_ship_merged("owner/repo", ["owner/repo#7"], self.runs, self.cwd)
        self.assertFalse((self.root / "data" / "rows" / "t7.json").exists())
        self.assertEqual(self.calls(), [])

    def test_non_github_project_with_mapping_skips_automatic_actions(self):
        (self.cwd / ".coding-compass.toml").unlink()
        self.assertFalse(
            board_bridge.update_row(
                [TICKET], {"status": "进行中", "stage": "写代码"}, cwd=self.cwd
            )
        )
        _board_first_dispatch(
            SimpleNamespace(id="run-1", group=None, task_role=None),
            self.cwd, [TICKET], "model-a", "工单 7", None, None,
        )
        _board_ship_merged("owner/repo", ["owner/repo#7"], self.runs, self.cwd)
        self.assertEqual(self.calls(), [])

    def test_no_board_directory_makes_the_whole_set_skip(self):
        config = self.home / ".config" / "compass" / "local.json"
        config.write_text(
            json.dumps({"schema_version": 1, "board": {"ticket_repositories": {"#": "owner/repo"}}}),
            encoding="utf-8",
        )
        for _ in range(2):
            _board_first_dispatch(
                SimpleNamespace(id="run-1", group=None, task_role=None),
                self.cwd, [TICKET], "model-a", "工单 7", None, None,
            )
        self.assertEqual(self.calls(), [])
        self.assertFalse((self.root / "data" / "rows" / "t7.json").exists())

    def test_read_only_runs_never_create_rows_and_only_update_existing_ones(self):
        for group, role in (("review", None), ("investigation", None), ("roundtable", None),
                            ("docs", None), ("smoke", None), (None, "pr_writer"),
                            (None, "smoke"), (None, "investigation")):
            _board_first_dispatch(
                SimpleNamespace(id="run-1", group=None, task_role=None),
                self.cwd, [TICKET], "model-a", "工单 7", group, role,
            )
        self.assertFalse((self.root / "data" / "rows" / "t7.json").exists())
        board_bridge.update_row(
            [TICKET], {"status": "进行中", "stage": "写代码", "title": "工单 7"}, cwd=self.cwd
        )
        _board_first_dispatch(
            SimpleNamespace(id="review-1", group=None, task_role=None),
            self.cwd, [TICKET], "model-a", "工单 7", "review", None,
        )
        row = self.row()
        self.assertEqual(row["stage"], "写代码")
        self.assertIn("review-1", [item["id"] for item in row["active_workers"]])
        self.assertEqual([c for c in self.calls() if c[:2] == ["issue", "edit"]], [])
        _board_receipt_update(
            {"run_id": "review-1", "group": "review", "ticket_links": [TICKET],
             "cwd": str(self.cwd)},
            {"status": "SUCCESS", "response": "VERDICT: PASS"},
            "## Receipt\n- Conclusion: completed",
        )
        self.assertEqual(self.row()["active_workers"], [])

    def test_stage_changes_only_for_implementation_writers_and_formal_reviewers(self):
        cases = [
            ("", None, None, "写代码"),
            ("worker", None, None, "写代码"),
            ("worker_hard", None, None, "写代码"),
            ("batch", None, None, "写代码"),
            ("", "worker_hard", None, "写代码"),
            ("review", None, (1, 2), "审查"),
            ("review", "reviewer", (2, 2), "审查"),
            ("review", None, None, "计划"),
            ("review", "pre_reviewer", (1, 2), "计划"),
            ("review", "architecture_reviewer", (1, 2), "计划"),
            ("", "card_writer", None, "计划"),
            ("investigation", None, None, "计划"),
            ("roundtable", None, None, "计划"),
            ("docs", None, None, "计划"),
            ("smoke", None, None, "计划"),
            ("", "pr_writer", None, "计划"),
        ]
        for entry in ("spawn", "resume"):
            for group, role, review, expected in cases:
                with self.subTest(entry=entry, group=group, role=role):
                    board_bridge.update_row(
                        [TICKET], {"status": "进行中", "stage": "计划",
                                   "stage_key": "计划", "title": "工单 7",
                                   "active_workers": []},
                        cwd=self.cwd,
                    )
                    if entry == "spawn":
                        _board_first_dispatch(
                            SimpleNamespace(id="stage-run", group=None, task_role=None),
                            self.cwd, [TICKET], "model-a", "工单 7", group, role, review,
                        )
                    else:
                        board_bridge.update_resume(
                            {"run_id": "stage-run", "group": group, "task_role": role,
                             "review_sequence": review, "ticket_links": [TICKET]},
                            self.cwd, "model-a", 2,
                        )
                    row = self.row()
                    self.assertEqual(row["stage_key"], expected)
                    if expected == "计划":
                        self.assertEqual(row["stage"], "计划")

    def test_investigation_and_other_readonly_runs_leave_existing_cards_alone(self):
        board_bridge.update_row(
            [TICKET], {"status": "进行中", "stage": "完整测试",
                       "stage_key": "完整测试", "title": "工单 7",
                       "active_workers": [{"id": "worker-1", "role": "worker",
                                           "model": "model-a"}]},
            cwd=self.cwd,
        )
        before = self.row()
        for group, role in (("investigation", None), ("roundtable", None),
                            ("docs", None), ("smoke", None),
                            (None, "investigation"), (None, "smoke")):
            _board_first_dispatch(
                SimpleNamespace(id="readonly-1", group=None, task_role=None),
                self.cwd, [TICKET], "model-x", "工单 7", group, role,
            )
            self.assertEqual(self.row(), before)
            board_bridge.update_resume(
                {"run_id": "readonly-1", "group": group, "task_role": role,
                 "ticket_links": [TICKET]},
                self.cwd, "model-x", 2,
            )
            self.assertEqual(self.row(), before)

    def test_pr_writer_adds_activity_without_taking_the_stage(self):
        board_bridge.update_row(
            [TICKET], {"status": "进行中", "stage": "审查", "stage_key": "审查",
                       "title": "工单 7"}, cwd=self.cwd
        )
        _board_first_dispatch(
            SimpleNamespace(id="prwriter-1", group=None, task_role=None),
            self.cwd, [TICKET], "model-a", "工单 7", None, "pr_writer",
        )
        row = self.row()
        self.assertEqual(row["stage"], "审查")
        self.assertEqual(row["stage_key"], "审查")
        self.assertIn("prwriter-1", [item["id"] for item in row["active_workers"]])

    def test_new_run_start_clears_old_error_result(self):
        board_bridge.update_row([TICKET], {"status": "进行中", "stage": "写代码", "result": "ERROR"}, cwd=self.cwd)
        _board_first_dispatch(SimpleNamespace(id="new-run"), self.cwd, [TICKET], "model-a", "工单 7", None, None)
        self.assertEqual(self.row()["result"], "")

    def test_same_number_in_two_repositories_gets_separate_rows(self):
        config = self.home / ".config" / "compass" / "local.json"
        config.write_text(
            json.dumps({"schema_version": 1, "board": {
                "directory": str(self.root),
                "ticket_repositories": {"#": "owner/repo-a", "B#": "owner/repo-b"},
            }}),
            encoding="utf-8",
        )
        board_bridge.update_row([TICKET], {"status": "进行中", "stage": "写代码"}, cwd=self.cwd)
        second = {"repo": "owner/repo-b", "number": 7}
        board_bridge.update_row([second], {"status": "进行中", "stage": "写代码"}, cwd=self.cwd)
        self.assertTrue((self.root / "data" / "rows" / "t7.json").is_file())
        suffix = "t7" + "@" + "owner" + "@" + "repo-b"
        self.assertTrue((self.root / "data" / "rows" / f"{suffix}.json").is_file())
        self.assertEqual(
            board_bridge.read_row([second], repo="owner/repo-b")["ticket"],
            "https://github.com/owner/repo-b/issues/7",
        )
        self.assertEqual(board_bridge.row_name([second], repo="owner/repo-b"), suffix)

    def test_unconfigured_board_is_skipped_without_raising(self):
        config = self.home / ".config" / "compass" / "local.json"
        config.write_text(json.dumps({"schema_version": 1}), encoding="utf-8")
        self.assertFalse(board_bridge.update_row([TICKET], {"status": "进行中"}, cwd=self.cwd))

if __name__ == "__main__":
    unittest.main()
