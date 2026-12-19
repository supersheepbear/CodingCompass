
from helpers import slow
import io
import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import importlib.util

spec = importlib.util.spec_from_file_location("agy_task", SCRIPTS_DIR / "agy-task.py")
agy_task = importlib.util.module_from_spec(spec)
spec.loader.exec_module(agy_task)


class TestRunStatus(unittest.TestCase):
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_run_status_"))
        self.runs_dir = self.temp_dir / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_status_shows_run_link_and_turn_count(self):
        run_dir = self.runs_dir / "linked-run"
        run_dir.mkdir(parents=True, exist_ok=True)
        run_json_data = {
            "run_id": "linked-run",
            "title": "Linked Run",
            "kind": "nested",
            "latest_status": "SUCCESS",
            "turn_count": 3,
            "conversation_id": "conv-status-test",
            "parent_session_id": "sess-status-123",
            "parent_run_id": "run-status-parent",
        }
        (run_dir / "run.json").write_text(json.dumps(run_json_data), encoding="utf-8")
        (run_dir / "result.json").write_text(
            json.dumps({"exit_code": 0, "duration": 12.5, "status": "SUCCESS"}),
            encoding="utf-8",
        )

        class StatusArgs:
            id = "linked-run"
            runs_dir = str(self.runs_dir)

        with patch("sys.stdout", new=io.StringIO()) as fake_out:
            agy_task.cmd_status(StatusArgs())
            out = fake_out.getvalue()
            self.assertIn("[linked-run] status: SUCCESS", out)
            self.assertIn("turns: 3", out)
            self.assertIn("cid: conv-status-test", out)
            self.assertIn("run_link: session=sess-status-123, parent_run=run-status-parent", out)

    def test_status_shows_codex_balance_message(self):
        run_dir = self.runs_dir / "balance-run"
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "run.json").write_text(json.dumps({"run_id": "balance-run", "latest_status": "ERROR"}), encoding="utf-8")
        (run_dir / "result.json").write_text(json.dumps({
            "status": "ERROR", "exit_code": 1, "quota_message": "该账号配置余额不足",
        }), encoding="utf-8")

        class StatusArgs:
            id = "balance-run"
            runs_dir = str(self.runs_dir)

        with patch("sys.stdout", new=io.StringIO()) as fake_out:
            agy_task.cmd_status(StatusArgs())
            self.assertIn("该账号配置余额不足", fake_out.getvalue())

    def test_status_legacy_folder_compatibility(self):
        # Old run folder: no run.json and no turns/ directory, only result.json
        legacy_dir = self.runs_dir / "legacy-run-42"
        legacy_dir.mkdir(parents=True, exist_ok=True)
        (legacy_dir / "result.json").write_text(
            json.dumps({
                "conversation_id": "legacy-conv-999",
                "status": "SUCCESS",
                "exit_code": 0,
                "duration": 5.1,
                "num_turns": 1,
            }),
            encoding="utf-8",
        )

        class StatusArgs:
            id = "legacy-run-42"
            runs_dir = str(self.runs_dir)

        with patch("sys.stdout", new=io.StringIO()) as fake_out:
            agy_task.cmd_status(StatusArgs())
            out = fake_out.getvalue()
            self.assertIn("[legacy-run-42] status: SUCCESS", out)
            self.assertIn("turns: 1", out)
            self.assertIn("cid: legacy-conv-999", out)
            self.assertIn("run_link: none", out)

    def test_status_multi_id_prints_both(self):
        for rid in ("run-a", "run-b"):
            r_dir = self.runs_dir / rid
            r_dir.mkdir(parents=True, exist_ok=True)
            (r_dir / "run.json").write_text(json.dumps({"run_id": rid, "latest_status": "SUCCESS"}), encoding="utf-8")
            (r_dir / "result.json").write_text(json.dumps({"status": "SUCCESS", "exit_code": 0, "duration": 1.0}), encoding="utf-8")

        from agy_task.cli import build_parser
        parser = build_parser()
        args = parser.parse_args(["status", "--id", "run-a", "--id", "run-b", "--runs-dir", str(self.runs_dir)])
        self.assertEqual(args.id, ["run-a", "run-b"])

        with patch("sys.stdout", new=io.StringIO()) as fake_out:
            agy_task.cmd_status(args)
            out = fake_out.getvalue()
            self.assertIn("[run-a] status: SUCCESS", out)
            self.assertIn("[run-b] status: SUCCESS", out)

    def test_status_running_run_shows_real_elapsed(self):
        from datetime import datetime, timezone, timedelta
        run_dir = self.runs_dir / "running-task"
        run_dir.mkdir(parents=True, exist_ok=True)
        created = (datetime.now(timezone.utc) - timedelta(seconds=15)).isoformat()
        (run_dir / "run.json").write_text(json.dumps({
            "run_id": "running-task",
            "latest_status": "RUNNING",
            "created_at": created,
        }), encoding="utf-8")
        turn_dir = run_dir / "turns" / "001"
        turn_dir.mkdir(parents=True, exist_ok=True)
        (turn_dir / "brief.md").write_text("running prompt", encoding="utf-8")
        # Ensure mtime is 15 seconds ago
        import os, time
        t15 = time.time() - 15.0
        os.utime(turn_dir / "brief.md", (t15, t15))

        class RunningArgs:
            id = "running-task"
            runs_dir = str(self.runs_dir)

        with patch("sys.stdout", new=io.StringIO()) as fake_out:
            agy_task.cmd_status(RunningArgs())
            out = fake_out.getvalue()
            self.assertIn("[running-task] status: RUNNING", out)
            self.assertNotIn("duration: 0.0s", out)
            # Duration should be >= 10s
            import re
            m = re.search(r"duration:\s*([0-9.]+)s", out)
            self.assertIsNotNone(m, f"duration string not found in: {out}")
            self.assertGreater(float(m.group(1)), 0.0)

    def test_status_group_table_compact(self):
        # Create 2 synthetic runs in group "smoke"
        for i in (1, 2):
            rid = f"smoke-run-{i}"
            r_dir = self.runs_dir / rid
            r_dir.mkdir(parents=True, exist_ok=True)
            t_dir = r_dir / "turns" / "001"
            t_dir.mkdir(parents=True, exist_ok=True)
            (t_dir / "stream.ndjson").write_text(
                json.dumps({"event": "step_update", "step_update": {"tool_name": "write_to_file", "step_index": 0}}) + "\n",
                encoding="utf-8",
            )
            (r_dir / "run.json").write_text(json.dumps({
                "run_id": rid,
                "group": "smoke",
                "latest_status": "SUCCESS" if i == 1 else "RUNNING",
                "turn_count": 1,
            }), encoding="utf-8")
            (r_dir / "result.json").write_text(json.dumps({
                "status": "SUCCESS" if i == 1 else "RUNNING",
                "exit_code": 0,
                "duration": 120.0 * i,
            }), encoding="utf-8")

        class GroupArgs:
            id = None
            group = "smoke"
            runs_dir = str(self.runs_dir)

        with patch("sys.stdout", new=io.StringIO()) as fake_out:
            agy_task.cmd_status(GroupArgs())
            out = fake_out.getvalue()
            self.assertIn("smoke-run-1", out)
            self.assertIn("smoke-run-2", out)
            self.assertIn("SUCCESS", out)
            self.assertIn("RUNNING", out)
            self.assertIn("write_to_file", out)
            self.assertLessEqual(len(out.encode("utf-8")), 2048)

    @slow
    def test_status_group_table_row_based_truncation_with_omitted_message(self):
        """Table truncation omits whole rows and adds an explicit omitted notice."""
        for i in range(35):
            rid = f"overflow-run-{i:03d}"
            r_dir = self.runs_dir / rid
            r_dir.mkdir(parents=True, exist_ok=True)
            (r_dir / "run.json").write_text(json.dumps({"run_id": rid, "group": "biggroup", "latest_status": "SUCCESS"}), encoding="utf-8")
            (r_dir / "result.json").write_text(json.dumps({"status": "SUCCESS", "exit_code": 0, "duration": 10.0}), encoding="utf-8")

        class BigGroupArgs:
            id = None
            group = "biggroup"
            runs_dir = str(self.runs_dir)
            verbose = False

        with patch("sys.stdout", new=io.StringIO()) as fake_out:
            agy_task.cmd_status(BigGroupArgs())
            out = fake_out.getvalue()
            self.assertLessEqual(len(out.encode("utf-8")), 2048)
            self.assertIn("more runs omitted; use --verbose", out)
            # Ensure no partial row line exists before the omitted note
            lines = out.strip().splitlines()
            for line in lines[1:-1]:
                self.assertTrue(line.startswith("overflow-run-"))
                self.assertIn("SUCCESS", line)

    def test_status_uses_run_json_or_brief_base(self):
        """status resolves base from run.json or brief.md instead of assuming default branch."""
        from agy_task.status import _get_run_base_ref
        r_dir = self.runs_dir / "run-with-brief-base"
        r_dir.mkdir(parents=True, exist_ok=True)
        (r_dir / "brief.md").write_text("## Current state\nBranch task/x from compass/v6-b2 463fb7b\n", encoding="utf-8")
        base = _get_run_base_ref(r_dir, {})
        self.assertEqual(base, "463fb7b")

    def test_status_cumulative_duration_across_multiple_turns(self):
        """status reports cumulative duration across finished and running turns."""
        from agy_task.status import _calculate_run_duration
        r_dir = self.runs_dir / "multi-turn-run"
        t1 = r_dir / "turns" / "001"
        t2 = r_dir / "turns" / "002"
        t1.mkdir(parents=True, exist_ok=True)
        t2.mkdir(parents=True, exist_ok=True)
        (t1 / "result.json").write_text(json.dumps({"status": "SUCCESS", "duration": 120.0}), encoding="utf-8")
        (t2 / "result.json").write_text(json.dumps({"status": "SUCCESS", "duration": 30.0}), encoding="utf-8")
        dur_num, dur_str = _calculate_run_duration(r_dir, {}, {}, "SUCCESS")
        self.assertEqual(dur_num, 150.0)
        self.assertEqual(dur_str, "150.0s")

    def test_status_running_without_output_reports_suspected_stall(self):
        import os
        import time
        from datetime import datetime, timezone

        run_dir = self.runs_dir / "silent-run"
        turn_dir = run_dir / "turns" / "001"
        turn_dir.mkdir(parents=True)
        (run_dir / "run.json").write_text(json.dumps({
            "run_id": "silent-run", "latest_status": "RUNNING", "turn_count": 1,
            "created_at": datetime.now(timezone.utc).isoformat(),
        }), encoding="utf-8")
        (turn_dir / "brief.md").write_text("resume brief", encoding="utf-8")
        (turn_dir / "pid").write_text(f"{os.getpid()}\n", encoding="utf-8")
        old = time.time() - 6 * 60
        os.utime(turn_dir / "brief.md", (old, old))

        class SilentArgs:
            id = "silent-run"
            runs_dir = str(self.runs_dir)

        with patch("sys.stdout", new=io.StringIO()) as fake_out, patch("sys.stderr", new=io.StringIO()) as fake_err:
            agy_task.cmd_status(SilentArgs())
            out, err = fake_out.getvalue(), fake_err.getvalue()
            self.assertIn("[silent-run] status: RUNNING", out)
            self.assertNotIn("疑似卡死", out)
            self.assertIn("[silent-run] 疑似卡死：", err)
            self.assertIn("分钟无输出", err)

    def test_status_shows_latest_turn_capacity_reconnects_and_progress(self):
        import os
        import time

        run_dir = self.runs_dir / "progress-run"
        for index, count in ((1, 5), (2, 2)):
            turn = run_dir / "turns" / f"{index:03d}"
            turn.mkdir(parents=True)
            lines = [
                json.dumps({
                    "type": "error",
                    "message": f"Reconnecting... {i}/5 capacity full",
                })
                for i in range(count)
            ]
            (turn / "stream.ndjson").write_text(
                "\n".join(lines) + "\n", encoding="utf-8"
            )
        temp = self.temp_dir / "run-temp"
        temp.mkdir()
        progress = temp / "progress.md"
        progress.write_text(
            "old line\n2026-12-07 在补测试，已确认 3 条发现，下一步跑测试\n",
            encoding="utf-8",
        )
        old = time.time() - 3.5 * 60
        os.utime(progress, (old, old))
        (run_dir / "run.json").write_text(json.dumps({
            "run_id": "progress-run", "latest_status": "SUCCESS", "turn_count": 2,
            "temp_dir": str(temp),
        }), encoding="utf-8")
        (run_dir / "result.json").write_text(json.dumps({
            "status": "SUCCESS", "exit_code": 0, "duration": 1.0,
        }), encoding="utf-8")

        from agy_task.cli import build_parser
        args = build_parser().parse_args(
            ["status", "--id", "progress-run", "--runs-dir", str(self.runs_dir)]
        )
        with patch("sys.stdout", new=io.StringIO()) as fake_out:
            agy_task.cmd_status(args)
            out = fake_out.getvalue()
            self.assertIn("满载重连: 2 次", out)
            self.assertIn("2026-12-07 在补测试，已确认 3 条发现，下一步跑测试", out)
            self.assertIn("3 分钟前", out)

    def test_status_marks_new_session_resume(self):
        import os

        run_dir = self.runs_dir / "new-session-run"
        turn_dir = run_dir / "turns" / "002"
        turn_dir.mkdir(parents=True)
        (run_dir / "run.json").write_text(json.dumps({
            "run_id": "new-session-run", "latest_status": "RUNNING", "turn_count": 2,
            "resume_new_sessions": [{"turn": 2, "from": "/old", "to": "/new"}],
        }), encoding="utf-8")
        (turn_dir / "brief.md").write_text("resume brief", encoding="utf-8")
        (turn_dir / "pid").write_text(f"{os.getpid()}\n", encoding="utf-8")

        class NewSessionArgs:
            id = "new-session-run"
            runs_dir = str(self.runs_dir)

        with patch("sys.stdout", new=io.StringIO()) as fake_out, patch("sys.stderr", new=io.StringIO()):
            agy_task.cmd_status(NewSessionArgs())
            out = fake_out.getvalue()
            self.assertIn("[new-session-run] status: RUNNING", out)
            self.assertIn("resume: new-session", out)


if __name__ == "__main__":
    unittest.main()

