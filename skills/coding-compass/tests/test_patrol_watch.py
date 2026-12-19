"""Scheduled patrol and wake behaviour in user_hooks/compass-watch-all."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

HOOKS_DIR = Path(__file__).resolve().parent.parent / "user_hooks"
WATCH = HOOKS_DIR / "compass-watch-all"
SID = "patrol-watch-session"
FAKE_PATROL = '''import json, os, sys, time
from datetime import datetime, timezone
from pathlib import Path
args = sys.argv[1:]
if args[:1] == ["notify"]:
    log = os.environ.get("FAKE_NOTIFY_CALLS")
    if log:
        with open(log, "a", encoding="utf-8") as stream:
            stream.write(json.dumps(args) + "\\n")
    raise SystemExit(0)
calls = os.environ.get("FAKE_PATROL_CALLS")
if calls:
    with open(calls, "a", encoding="utf-8") as stream:
        stream.write("patrol\\n")
mode = os.environ.get("FAKE_PATROL_WRITE_MODE", "")
due = os.environ.get("FAKE_PATROL_DUE_PAST")
if due:
    data = json.loads(Path(due).read_text(encoding="utf-8"))
    Path(due).write_text(json.dumps({**data, "due": "2020-01-01T00:00:00+00:00"}), encoding="utf-8")
if mode == "skip":
    sys.exit(0)
if mode == "slow":
    started = os.environ.get("FAKE_PATROL_STARTED")
    if started:
        Path(started).write_text("1", encoding="utf-8")
    time.sleep(float(os.environ.get("FAKE_PATROL_SLEEP", "0.5")))
sid = args[args.index("--session") + 1] if "--session" in args else ""
runs = Path(os.environ.get("AGY_TASK_RUNS_DIR") or os.environ.get("COMPASS_WATCH_RUNS_DIR") or Path.home() / ".agent-runs")
payload = json.loads(Path(os.environ["FAKE_PATROL_RESULT"]).read_text(encoding="utf-8"))
if mode == "stale-generated":
    payload["generated_at"] = "2026-12-12T00:00:00+00:00"
else:
    payload["generated_at"] = datetime.now(timezone.utc).isoformat()
payload.setdefault("repo", "owner/repo")
payload.setdefault("statuses", {"claimable": "ok", "roadmap": "n/a", "board": "n/a"})
plan = runs / "_plans" / sid
plan.mkdir(parents=True, exist_ok=True)
(plan / "patrol.json").write_text(json.dumps(payload), encoding="utf-8")
'''


def gap_result(*, claimable=(), roadmap=(), board=(), stale=(), unblocked=(),
               statuses=None):
    return {
        "generated_at": "2026-12-12T00:00:00+00:00",
        "repo": "owner/repo",
        "max_parallel_tickets": 3,
        "active_implementations": 1,
        "claimable_tickets": [
            {"repo": "owner/repo", "number": number, "title": f"Ticket {number}"}
            for number in claimable
        ],
        "roadmap_differences": [
            {"category": category, "repo": "owner/repo", "number": number}
            for category, number in roadmap
        ],
        "board_missing_tickets": [
            {"repo": "owner/repo", "number": number} for number in board
        ],
        "stale_in_progress_tickets": [
            {"repo": "owner/repo", "number": number, "title": f"Ticket {number}"}
            for number in stale
        ],
        "unblocked_tickets": [
            {"repo": "owner/repo", "number": number, "title": f"Ticket {number}"}
            for number in unblocked
        ],
        "statuses": statuses or {
            "claimable": "ok", "roadmap": "ok", "board": "ok",
            "stale_in_progress": "ok", "unblocked": "ok",
        },
    }


class PatrolWatchTest(unittest.TestCase):
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="patrol_watch_"))
        self.home = self.temp_dir / "home"
        self.home.mkdir()
        self.runs = self.temp_dir / "runs"
        self.runs.mkdir()
        self.repo = self.temp_dir / "repo"
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        self.scripts = self.temp_dir / "compass-scripts"
        self.scripts.mkdir()
        (self.scripts / "agy-task.py").write_text(FAKE_PATROL, encoding="utf-8")
        self.marker = self.home / ".local" / "lib" / "compass" / "scripts-root"
        self.marker.parent.mkdir(parents=True)
        self.marker.write_text(str(self.scripts) + "\n", encoding="utf-8")
        self.result_file = self.temp_dir / "fake-result.json"
        self.calls = self.temp_dir / "patrol-calls.txt"
        self.notify_path = self.temp_dir / "notify-calls.jsonl"

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def env(self, **extra):
        clean = {
            key: value for key, value in os.environ.items()
            if key not in ("AGY_TASK_RUNS_DIR", "COMPASS_WATCH_RUNS_DIR", "AGY_TASK_RUN_ID",
                           "CLAUDE_CODE_SESSION_ID", "CLAUDE_SESSION_ID")
        }
        clean.update({
            "HOME": str(self.home),
            "CODING_COMPASS_TEST": "1",
            "COMPASS_WATCH_RUNS_DIR": str(self.runs),
            "AGY_TASK_RUNS_DIR": str(self.runs),
            "COMPASS_WATCH_POLL": "0.05",
            "COMPASS_WATCH_TIMEOUT": "0.5",
            "CLAUDE_PROJECT_DIR": str(self.repo),
            "FAKE_PATROL_RESULT": str(self.result_file),
            "FAKE_PATROL_CALLS": str(self.calls),
            "FAKE_NOTIFY_CALLS": str(self.notify_path),
        })
        clean.update(extra)
        return clean

    def make_run(self, run_id, *, status="RUNNING", session=SID, result_status=None):
        folder = self.runs / run_id
        folder.mkdir(parents=True)
        data = {
            "run_id": run_id,
            "latest_status": status,
            "parent_session_id": session,
            "turn_count": 1,
            "cwd": str(self.repo),
        }
        (folder / "run.json").write_text(json.dumps(data), encoding="utf-8")
        if result_status is not None:
            turn = folder / "turns" / "001"
            turn.mkdir(parents=True)
            (turn / "result.json").write_text(json.dumps({
                "status": result_status,
                "exit_code": 0,
                "response": "done",
                "receipt": "## Receipt\n- Conclusion: completed",
            }), encoding="utf-8")

    def set_result(self, payload):
        self.result_file.write_text(json.dumps(payload), encoding="utf-8")

    def result_path(self):
        return self.runs / "_plans" / SID / "patrol.json"

    def age_result(self, seconds=600):
        path = self.result_path()
        if path.exists():
            old = time.time() - seconds
            os.utime(path, (old, old))

    def seen_path(self):
        return self.runs / "_plans" / SID / "patrol-notified.json"
    def make_board(self, rows):
        board = self.temp_dir / "board"
        (board / "data" / "rows").mkdir(parents=True)
        config = self.home / ".config" / "compass" / "local.json"
        config.parent.mkdir(parents=True)
        config.write_text(json.dumps({"schema_version": 1, "board": {"directory": str(board), "ticket_repositories": {"#": "owner/repo"}}}), encoding="utf-8")
        for row_id, row in rows.items():
            (board / "data" / "rows" / f"{row_id}.json").write_text(json.dumps(row), encoding="utf-8")
        return board

    def notified(self):
        lines = self.notify_path.read_text(encoding="utf-8").splitlines() if self.notify_path.exists() else []
        return [json.loads(line) for line in lines]
    def run_watch(self, **extra):
        return subprocess.run(
            ["bash", str(WATCH), SID],
            cwd=str(self.repo),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=20,
            env=self.env(**extra),
        )

    def patrol_calls(self):
        if not self.calls.exists():
            return 0
        return len(self.calls.read_text(encoding="utf-8").splitlines())

    def test_watch_prints_claimable_tickets_without_waking(self):
        self.make_run("w1")
        self.set_result(gap_result(claimable=(7,)))

        res = self.run_watch()

        self.assertEqual(res.returncode, 2, res.stderr)
        self.assertIn("owner/repo#7", res.stdout)
        self.assertIn("patrol-gaps", res.stdout)
        self.assertNotIn("wait-exit=0", res.stdout)
        self.assertEqual(self.patrol_calls(), 1)

    def test_watch_reports_stale_and_unblocked_tickets_without_waking(self):
        self.make_run("w1")
        self.set_result(gap_result(stale=(9,), unblocked=(10,)))

        res = self.run_watch()

        self.assertEqual(res.returncode, 2, res.stderr)
        self.assertIn("patrol-gaps", res.stdout)
        self.assertIn("stale in progress owner/repo#9", res.stdout)
        self.assertIn("unblocked owner/repo#10", res.stdout)
        self.assertEqual(self.patrol_calls(), 1)

        self.age_result()
        second = self.run_watch()

        self.assertEqual(second.returncode, 2, second.stderr)
        self.assertNotIn("patrol-gaps", second.stdout)
        self.assertEqual(self.patrol_calls(), 2)

    def test_watch_keeps_stale_and_unblocked_keys_when_query_fails(self):
        self.make_run("w1")
        self.set_result(gap_result(stale=(7,), unblocked=(10,)))
        first = self.run_watch()
        self.assertEqual(first.returncode, 2, first.stderr)
        self.assertIn("stale in progress owner/repo#7", first.stdout)
        self.assertIn("unblocked owner/repo#10", first.stdout)

        self.age_result()
        self.set_result(gap_result(stale=(7,), unblocked=(10,), statuses={
            "claimable": "failed", "roadmap": "failed", "board": "n/a",
            "stale_in_progress": "failed", "unblocked": "failed",
        }))
        failed = self.run_watch()
        self.assertEqual(failed.returncode, 2, failed.stderr)
        self.assertNotIn("patrol-gaps", failed.stdout)
        seen = json.loads(self.seen_path().read_text(encoding="utf-8"))
        self.assertIn("stale_in_progress:owner/repo#7", seen["owner/repo"])
        self.assertIn("unblocked:owner/repo#10", seen["owner/repo"])

        self.age_result()
        self.set_result(gap_result(stale=(7,), unblocked=(10,)))
        recovered = self.run_watch()
        self.assertEqual(recovered.returncode, 2, recovered.stderr)
        self.assertNotIn("patrol-gaps", recovered.stdout)

    def test_watch_does_not_repeat_the_same_gap_after_a_restart(self):
        self.make_run("w1")
        self.set_result(gap_result(claimable=(7,)))
        first = self.run_watch()
        self.assertEqual(first.returncode, 2, first.stderr)
        self.assertIn("owner/repo#7", first.stdout)
        self.age_result()

        second = self.run_watch()

        self.assertEqual(second.returncode, 2, second.stderr)
        self.assertNotIn("owner/repo#7", second.stdout)
        self.assertEqual(self.patrol_calls(), 2)

    def test_watch_reuses_a_result_younger_than_five_minutes(self):
        self.make_run("w1")
        self.set_result(gap_result(claimable=(7,)))
        first = self.run_watch()
        self.assertEqual(first.returncode, 2, first.stderr)

        second = self.run_watch()

        self.assertEqual(second.returncode, 2, second.stderr)
        self.assertNotIn("owner/repo#7", second.stdout)
        self.assertEqual(self.patrol_calls(), 1)

    def test_watch_reports_a_gap_again_after_it_disappears(self):
        self.make_run("w1")
        self.set_result(gap_result(claimable=(7,)))
        first = self.run_watch()
        self.assertEqual(first.returncode, 2, first.stderr)
        self.assertIn("owner/repo#7", first.stdout)

        self.set_result(gap_result())
        self.age_result()
        quiet = self.run_watch()
        self.assertEqual(quiet.returncode, 2, quiet.stderr)
        self.assertNotIn("owner/repo#7", quiet.stdout)
        self.assertEqual(
            json.loads(self.seen_path().read_text(encoding="utf-8")),
            {"owner/repo": []},
        )

        self.set_result(gap_result(claimable=(7,)))
        self.age_result()
        again = self.run_watch()
        self.assertEqual(again.returncode, 2, again.stderr)
        self.assertIn("owner/repo#7", again.stdout)

    def test_watch_does_not_wake_or_report_zero_differences_when_query_failed(self):
        self.make_run("w1")
        self.set_result(gap_result(statuses={
            "claimable": "failed", "roadmap": "n/a", "board": "n/a",
        }))

        res = self.run_watch()

        self.assertEqual(res.returncode, 2, res.stderr)
        self.assertNotIn("patrol-gaps", res.stdout)
        self.assertNotIn("owner/repo#", res.stdout)

    def test_watch_survives_failed_category_after_notified_gap(self):
        self.make_run("w1")
        self.set_result(gap_result(claimable=(7,)))
        first = self.run_watch()
        self.assertEqual(first.returncode, 2, first.stderr)
        self.age_result()

        self.set_result(gap_result(statuses={
            "claimable": "failed", "roadmap": "n/a", "board": "n/a",
        }))
        second = self.run_watch()

        self.assertEqual(second.returncode, 2, second.stderr)
        self.assertNotIn("patrol-gaps", second.stdout)
        seen = json.loads(self.seen_path().read_text(encoding="utf-8"))
        self.assertIn("claimable:owner/repo#7", seen["owner/repo"])

    def test_watch_ignores_results_not_written_by_this_run(self):
        self.make_run("w1")
        for mode in ("skip", "stale-generated"):
            with self.subTest(mode=mode):
                self.result_path().parent.mkdir(parents=True, exist_ok=True)
                self.result_path().write_text(
                    json.dumps(gap_result(claimable=(7,))), encoding="utf-8"
                )
                self.age_result()
                before = self.patrol_calls()
                res = self.run_watch(FAKE_PATROL_WRITE_MODE=mode)
                self.assertEqual(res.returncode, 2, res.stderr)
                self.assertNotIn("patrol-gaps", res.stdout)
                self.assertEqual(self.patrol_calls(), before + 1)

    def test_watch_does_not_wake_when_parallel_patrol_is_disabled(self):
        (self.repo / ".coding-compass.toml").write_text(
            "parallel_patrol = false\n", encoding="utf-8"
        )
        self.make_run("w1")
        self.result_path().parent.mkdir(parents=True, exist_ok=True)
        self.result_path().write_text(json.dumps(gap_result(claimable=(7,))),
                                      encoding="utf-8")

        res = self.run_watch()

        self.assertEqual(res.returncode, 2, res.stderr)
        self.assertNotIn("patrol-gaps", res.stdout)
        self.assertEqual(self.patrol_calls(), 0)

    def test_watch_keeps_old_behaviour_without_a_compass_scripts_dir(self):
        self.marker.unlink()
        shutil.rmtree(self.scripts)
        self.make_run("w1")
        self.set_result(gap_result(claimable=(7,)))

        res = self.run_watch()

        self.assertEqual(res.returncode, 2, res.stderr)
        self.assertNotIn("patrol-gaps", res.stdout)
        self.assertNotIn("owner/repo#7", res.stdout)
        self.assertEqual(self.patrol_calls(), 0)

    def test_installer_records_the_compass_scripts_dir(self):
        self.marker.unlink()
        result = subprocess.run(
            [sys.executable, str(HOOKS_DIR / "install.py"), "--home", str(self.home)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=self.env(),
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        marker = self.home / ".local" / "lib" / "compass" / "scripts-root"
        self.assertTrue(marker.is_file())
        scripts = Path(marker.read_text(encoding="utf-8").strip())
        self.assertTrue((scripts / "agy-task.py").is_file())

    def test_watch_reports_a_receipt_that_arrives_during_patrol(self):
        self.make_run("w1")
        self.set_result(gap_result(claimable=(7,)))
        started = self.temp_dir / "patrol-started"
        proc = subprocess.Popen(
            ["bash", str(WATCH), SID],
            cwd=str(self.repo), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, env=self.env(
                FAKE_PATROL_WRITE_MODE="slow",
                FAKE_PATROL_STARTED=str(started),
                FAKE_PATROL_SLEEP="0.8",
                COMPASS_WATCH_TIMEOUT="5",
            ),
        )
        try:
            deadline = time.time() + 5
            while not started.exists() and time.time() < deadline and proc.poll() is None:
                time.sleep(0.02)
            self.assertTrue(started.exists(), "fake patrol did not start")
            self.make_run("writer", status="SUCCESS", result_status="SUCCESS")
            out, err = proc.communicate(timeout=10)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate()

        self.assertEqual(proc.returncode, 0, err)
        self.assertIn("[writer] SUCCESS", out)
        self.assertNotIn("patrol-gaps", out)
        self.assertFalse(self.seen_path().exists())

    def test_watch_reports_receipts_before_patrol_gaps(self):
        self.make_run("finished", status="SUCCESS", result_status="SUCCESS")
        self.make_run("w1")
        self.set_result(gap_result(claimable=(7,)))

        res = self.run_watch()

        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("[finished] SUCCESS", res.stdout)
        self.assertNotIn("patrol-gaps", res.stdout)
        self.assertEqual(self.patrol_calls(), 0)


    def test_due_wakes_once_for_the_current_session(self):
        board = self.make_board({
            "mine-past": {"owner_session": SID, "status": "进行中", "due": "2020-01-01T00:00:00+00:00", "ticket": "owner/repo#629", "title": "我的过期事项"},
            "mine-future": {"owner_session": SID, "status": "进行中", "due": "2099-01-01T00:00:00+00:00", "ticket": "owner/repo#630", "title": "未来事项"},
            "other": {"owner_session": "other", "status": "进行中", "due": "2020-01-01T00:00:00+00:00", "ticket": "owner/repo#631", "title": "外会话事项"},
            "done": {"owner_session": SID, "status": "完成", "due": "2020-01-01T00:00:00+00:00", "ticket": "owner/repo#632", "title": "已结束事项"},
        })
        self.make_run("w1")
        self.set_result(gap_result(claimable=(7,)))
        first = self.run_watch()
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertIn("[due] owner/repo#629 我的过期事项", first.stdout)
        self.assertNotIn("owner/repo#630", first.stdout)
        self.assertNotIn("owner/repo#631", first.stdout)
        calls = self.notified()
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][-1], "--message=[due] owner/repo#629 我的过期事项")
        second = self.run_watch()
        self.assertEqual(second.returncode, 2, second.stderr)
        self.assertEqual(len(self.notified()), 1)

    def test_due_wakes_when_patrol_writes_no_result(self):
        board = self.make_board({"mine": {"owner_session": SID, "status": "进行中", "due": "2099-01-01T00:00:00+00:00", "ticket": "owner/repo#629", "next_step": "巡检后到期\n第二行"}})
        res = self.run_watch(FAKE_PATROL_WRITE_MODE="skip",
                             FAKE_PATROL_DUE_PAST=str(board / "data" / "rows" / "mine.json"))
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("[due] owner/repo#629 巡检后到期", res.stdout)
        self.assertNotIn("第二行", res.stdout)
        self.assertNotIn("no running workers", res.stdout)
        self.assertEqual(len(self.notified()), 1)

    def test_due_wakes_after_watching_when_it_crosses(self):
        board = self.make_board({"mine": {"owner_session": SID, "status": "进行中", "due": "2099-01-01T00:00:00+00:00", "ticket": "owner/repo#629", "title": "等待中到期"}})
        self.make_run("w1")
        self.set_result(gap_result())
        proc = subprocess.Popen(["bash", str(WATCH), SID], cwd=str(self.repo), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", env=self.env(FAKE_PATROL_WRITE_MODE="slow", FAKE_PATROL_SLEEP="0.1"))
        out = []
        try:
            for line in proc.stdout:
                out.append(line)
                if "watching:" in line:
                    (board / "data" / "rows" / "mine.json").write_text(json.dumps({"owner_session": SID, "status": "进行中", "due": "2020-01-01T00:00:00+00:00", "ticket": "owner/repo#629", "title": "等待中到期"}), encoding="utf-8")
            tail, err = proc.communicate(timeout=5)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate()
        self.assertEqual(proc.returncode, 0, err)
        self.assertIn("[due] owner/repo#629 等待中到期", "".join(out) + tail)
        self.assertNotIn("wait-exit=2", "".join(out) + tail)
        self.assertEqual(len(self.notified()), 1)

if __name__ == "__main__":
    unittest.main()
