"""Tests for the merged-ticket retro counter, reminder, and retro-done reset."""

import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
SCRIPTS_DIR = TESTS_DIR.parent / "scripts"
for _path in (SCRIPTS_DIR, TESTS_DIR):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from agy_task.retro_counter import read_counter, record_merged
from test_ship import (
    SAMPLE_VALID_BODY,
    _ShipCommandMixin,
    add_local_remote,
    write_review_lineup,
    write_review_pass,
)

CLI = SCRIPTS_DIR / "agy-task.py"


class TestRetroCounterShip(_ShipCommandMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.home = self.temp_dir / "home"
        self.home.mkdir()
        os.environ["HOME"] = str(self.home)
        os.environ["CODING_COMPASS_TEST"] = "1"
        os.environ.pop("AGY_TASK_RUN_ID", None)
        add_local_remote(self.repo_dir, self.temp_dir)
        self._write_record(self.head_sha, ok=True)
        write_review_pass(self.runs_dir, self.head_sha)
        self.reviews = write_review_lineup(self.runs_dir, self.head_sha)

    def _ship_merge(self, tickets):
        import contextlib
        import io

        from agy_task.ship import ship_commit

        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            rc, msg = ship_commit(
                repo_path=self.repo_dir,
                body=SAMPLE_VALID_BODY,
                spec=tickets[0],
                tickets=tickets,
                runs_dir=self.runs_dir,
                reviews=self.reviews,
                merge=True,
                no_cleanup=True,
            )
        return rc, msg, stderr.getvalue()

    def test_merge_counts_each_new_ticket_once(self):
        rc, msg, err = self._ship_merge(["org/repo#70"])
        self.assertEqual(rc, 0, msg)
        data = read_counter(self.runs_dir)
        self.assertEqual(data["schema_version"], 1)
        self.assertEqual(data["count"], 1)
        self.assertEqual(data["last_merged"], ["org/repo#70"])
        self.assertIn("updated_at", data)
        self.assertNotIn("复盘计数写入失败", err)

        for duplicate in (["org/repo#70"], ["Org/Repo#70"]):
            rc, msg, _err = self._ship_merge(duplicate)
            self.assertEqual(rc, 0, msg)
            self.assertEqual(read_counter(self.runs_dir)["count"], 1)

        record_merged(self.runs_dir, ["org/repo#71", "org/repo#72"])
        self.assertEqual(read_counter(self.runs_dir)["count"], 3)
        record_merged(self.runs_dir, ["org/repo#70", "#70"], repo_hint="org/repo")
        self.assertEqual(read_counter(self.runs_dir)["count"], 3)

    def test_bare_ticket_merge_stores_repo_prefix(self):
        rc, msg, err = self._ship_merge(["70"])
        self.assertEqual(rc, 0, msg)
        data = read_counter(self.runs_dir)
        self.assertEqual(data["merged_tickets"], ["org/repo#70"])
        self.assertEqual(data["last_merged"], ["org/repo#70"])

    def test_reset_doc_example_includes_runs_dir(self):
        doc = (TESTS_DIR.parent / "references" / "manual" / "delivery.md").read_text(
            encoding="utf-8"
        )
        line = next(line for line in doc.splitlines() if "retro-done" in line)
        self.assertIn("--runs-dir", line)

    def test_counter_write_failure_warns_without_changing_merge_result(self):
        (self.runs_dir / "_retro").write_text("not a directory", encoding="utf-8")
        rc, msg, err = self._ship_merge(["org/repo#70"])
        self.assertEqual(rc, 0, msg)
        self.assertIn("Ship succeeded", msg)
        self.assertIn("Warning:", err)
        self.assertIn("复盘计数写入失败", err)


class TestRetroReceiptAndDone(unittest.TestCase):
    def setUp(self):
        import tempfile

        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.root = Path(holder.name)
        self.runs_dir = self.root / "runs"
        self.home = self.root / "home"
        self.home.mkdir()
        self.runs_dir.mkdir()
        run = self.runs_dir / "r1"
        run.mkdir()
        (run / "result.json").write_text(
            json.dumps(
                {"status": "SUCCESS", "exit_code": 0, "response": "worker reply"}
            ),
            encoding="utf-8",
        )
        (run / "run.json").write_text(json.dumps({"turn_count": 1}), encoding="utf-8")
        self.repo_dir = self._git_repo("repo", "org/repo")

    def _git_repo(self, name, slug):
        repo = self.root / name
        repo.mkdir()
        subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
        subprocess.run(
            ["git", "-C", str(repo), "remote", "add", "origin",
             f"https://github.com/{slug}.git"],
            check=True,
            capture_output=True,
        )
        return repo

    def _env(self):
        env = {**os.environ, "HOME": str(self.home), "CODING_COMPASS_TEST": "1"}
        env.pop("AGY_TASK_RUN_ID", None)
        env.pop("AGY_TASK_RUNS_DIR", None)
        return env

    def _config(self, value):
        config_dir = self.home / ".config" / "compass"
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / "local.json").write_text(
            json.dumps({"schema_version": 1, "retro": {"every_merged": value}}),
            encoding="utf-8",
        )

    def _receipt(self, response=True, cwd=None):
        args = [sys.executable, str(CLI), "receipt", "--id", "r1"]
        if response:
            args.append("--response")
        args.extend(["--runs-dir", str(self.runs_dir)])
        return subprocess.run(
            args,
            capture_output=True,
            text=True,
            env=self._env(),
            cwd=str(cwd or self.repo_dir),
            check=False,
        )

    def _retro_done(self, *extra, cwd=None):
        return subprocess.run(
            [
                sys.executable,
                str(CLI),
                "retro-done",
                "--runs-dir",
                str(self.runs_dir),
                *extra,
            ],
            capture_output=True,
            text=True,
            env=self._env(),
            cwd=str(cwd or self.repo_dir),
            check=False,
        )

    def test_reminder_shows_in_both_receipt_modes_at_default_threshold(self):
        self._config(8)
        record_merged(self.runs_dir, [f"org/repo#{n}" for n in range(1, 8)])
        below = self._receipt()
        self.assertEqual(below.returncode, 0, below.stderr)
        self.assertNotIn("该复盘了", below.stdout)

        record_merged(self.runs_dir, ["org/repo#8"])
        reached = self._receipt()
        self.assertEqual(reached.returncode, 0, reached.stderr)
        self.assertIn(
            "已合并 8 张，该复盘了：见 manual/process-qe.md 的定期复盘", reached.stdout
        )
        plain = self._receipt(response=False)
        self.assertEqual(plain.returncode, 0, plain.stderr)
        self.assertIn(
            "已合并 8 张，该复盘了：见 manual/process-qe.md 的定期复盘", plain.stdout
        )

    def test_zero_disables_reminder(self):
        self._config(0)
        record_merged(self.runs_dir, [f"org/repo#{n}" for n in range(1, 10)])
        proc = self._receipt()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("该复盘了", proc.stdout)

    def test_bad_config_keeps_receipt_exit_code_and_marks_read(self):
        config_dir = self.home / ".config" / "compass"
        config_dir.mkdir(parents=True)
        (config_dir / "local.json").write_text("{not json", encoding="utf-8")
        invalid = self._receipt()
        self.assertEqual(invalid.returncode, 0, invalid.stderr)
        self.assertIn("复盘提醒读取本机配置失败", invalid.stderr)
        self.assertTrue((self.runs_dir / "r1" / "receipt_read.json").is_file())

        self._config("eight")
        bad_value = self._receipt()
        self.assertEqual(bad_value.returncode, 0, bad_value.stderr)
        self.assertIn("retro.every_merged", bad_value.stderr)
        self.assertNotIn("该复盘了", bad_value.stdout)

    def test_retro_done_resets_and_records_note(self):
        record_merged(self.runs_dir, [f"org/repo#{n}" for n in range(1, 6)])
        note = "https://github.com/org/repo/pull/9#issuecomment-123"
        proc = self._retro_done("--note", note)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = read_counter(self.runs_dir)
        self.assertEqual(data["count"], 0)
        self.assertEqual(data["done_note"], note)
        self.assertIn("done_at", data)
        record_merged(self.runs_dir, ["org/repo#1"])
        self.assertEqual(read_counter(self.runs_dir)["count"], 1)

        empty = self._retro_done("--note", "   ")
        self.assertEqual(empty.returncode, 2)
        self.assertIn("--note", empty.stderr)

    def test_two_repos_count_and_reset_separately(self):
        self._config(8)
        other = self._git_repo("other", "org/other")
        record_merged(self.runs_dir, [f"org/repo#{n}" for n in range(1, 8)])
        record_merged(self.runs_dir, [f"org/other#{n}" for n in range(1, 10)])

        mine = self._receipt()
        self.assertNotIn("该复盘了", mine.stdout)
        theirs = self._receipt(cwd=other)
        self.assertIn("已合并 9 张，该复盘了", theirs.stdout)

        done = self._retro_done("--note", "https://example.test/comment")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(
            read_counter(self.runs_dir)["merged_tickets"],
            [f"org/other#{n}" for n in range(1, 10)],
        )
        self.assertIn("已合并 9 张，该复盘了", self._receipt(cwd=other).stdout)
        record_merged(self.runs_dir, [f"org/repo#{n}" for n in range(8, 16)])
        self.assertIn("已合并 8 张，该复盘了", self._receipt().stdout)

    def test_bare_number_merges_reach_threshold_for_current_repo(self):
        self._config(8)
        for number in range(1, 9):
            record_merged(self.runs_dir, [str(number)], repo_hint="org/repo")
        self.assertEqual(
            read_counter(self.runs_dir)["merged_tickets"],
            [f"org/repo#{n}" for n in range(1, 9)],
        )
        self.assertIn("已合并 8 张，该复盘了", self._receipt().stdout)

    def test_legacy_bare_entries_count_for_every_repo(self):
        self._config(8)
        other = self._git_repo("other", "org/other")
        counter = self.runs_dir / "_retro" / "counter.json"
        counter.parent.mkdir(parents=True)
        counter.write_text(
            json.dumps({
                "merged_tickets": [str(n) for n in range(1, 8)] + ["#8"],
            }),
            encoding="utf-8",
        )
        self.assertIn("已合并 8 张，该复盘了", self._receipt().stdout)
        self.assertIn("已合并 8 张，该复盘了", self._receipt(cwd=other).stdout)

    def test_legacy_global_count_field_is_ignored(self):
        self._config(8)
        counter = self.runs_dir / "_retro" / "counter.json"
        counter.parent.mkdir(parents=True)
        counter.write_text(
            json.dumps({
                "count": 99,
                "merged_tickets": ["org/repo#1", "Org/Repo#2"],
            }),
            encoding="utf-8",
        )
        self.assertNotIn("该复盘了", self._receipt().stdout)


if __name__ == "__main__":
    unittest.main()
