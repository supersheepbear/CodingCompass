"""Tests for /retro reminder: plan done, 3 batches merged, dismissal resets the clock, and one-time notification."""

import json
import os
from pathlib import Path
import shutil
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

TESTS_DIR = Path(__file__).resolve().parent
SCRIPTS_DIR = TESTS_DIR.parent / "scripts"
import sys

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from run_history.retro_reminder import (
    check_retro_reminder,
    dismiss_retro,
)


class TestRetroReminder(unittest.TestCase):
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_retro_rem_"))
        self.runs_dir = self.temp_dir / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.repo_root = self.temp_dir / "repo"
        self.repo_root.mkdir(parents=True, exist_ok=True)
        self.plans_dir = self.runs_dir / "_plans" / "session-1"
        self.plans_dir.mkdir(parents=True, exist_ok=True)

        self.orig_env = os.environ.copy()
        os.environ["CODING_COMPASS_TEST"] = "1"

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.orig_env)
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def _create_plan(
        self,
        name: str,
        status: str,
        mtime_offset: float = 0.0,
        repo: str | None = None,
        session: str = "session-1",
    ) -> Path:
        sess_dir = self.runs_dir / "_plans" / session
        sess_dir.mkdir(parents=True, exist_ok=True)
        plan_path = sess_dir / name
        repo_line = f"Repository: {repo}\n" if repo else ""
        content = f"# Step plan\n\nSupervisor session: {session}\n{repo_line}Status: {status}\n\n| # | Step |\n"
        plan_path.write_text(content, encoding="utf-8")
        if mtime_offset != 0.0:
            t = time.time() + mtime_offset
            os.utime(plan_path, (t, t))
        return plan_path

    def test_absent_when_not_due(self):
        """When plan is running and batches < 3, no reminder appears."""
        self._create_plan("plan.md", status="running")
        res = check_retro_reminder(
            runs_dir=self.runs_dir,
            repo_root=self.repo_root,
            batch_count=0,
            notify=False,
        )
        self.assertIsNone(res)

    def test_manual_query_available_when_plan_done(self):
        """A completed plan can be queried manually."""
        self._create_plan("plan.md", status="done")

        res = check_retro_reminder(
            runs_dir=self.runs_dir,
            repo_root=self.repo_root,
            batch_count=0,
            notify=False,
        )
        self.assertIsNotNone(res)
        self.assertEqual(res["title"], "建议做 /retro")
        self.assertIn("plan done", res["reason"])

    def test_default_query_never_notifies_or_records_notification(self):
        self._create_plan("plan.md", status="done")
        notifier = Mock(return_value=True)
        for _ in range(2):
            result = check_retro_reminder(
                runs_dir=self.runs_dir, repo_root=self.repo_root, batch_count=0, notifier=notifier,
            )
            self.assertEqual(result["type"], "retro")
        notifier.assert_not_called()
        self.assertFalse((self.runs_dir / "_panel/retro_notified.json").exists())

    def test_reminder_appears_when_3_batches_merged(self):
        """When 3 batches have merged since last retro report, reminder appears."""
        self._create_plan("plan.md", status="running")
        res = check_retro_reminder(
            runs_dir=self.runs_dir,
            repo_root=self.repo_root,
            batch_count=3,
            notify=False,
        )
        self.assertIsNotNone(res)
        self.assertEqual(res["title"], "建议做 /retro")
        self.assertIn("3 batches", res["reason"])

    def test_3_batches_stable_trigger_time_and_dismiss(self):
        """3 batches trigger must have stable trigger_time so dismiss works immediately."""
        self._create_plan("plan.md", status="running")

        # First check with batch_count=3 and batch_timestamp
        res1 = check_retro_reminder(
            runs_dir=self.runs_dir,
            repo_root=self.repo_root,
            batch_count=3,
            batch_timestamp=1000.0,
            notify=False,
        )
        self.assertIsNotNone(res1)
        self.assertEqual(res1["trigger_time"], 1000.0)

        # Second check: trigger_time must remain identical (stable, not dynamically jumping)
        res2 = check_retro_reminder(
            runs_dir=self.runs_dir,
            repo_root=self.repo_root,
            batch_count=3,
            batch_timestamp=1000.0,
            notify=False,
        )
        self.assertIsNotNone(res2)
        self.assertEqual(res1["trigger_time"], res2["trigger_time"], "trigger_time must be stable across checks")

        # Dismiss the reminder
        dismiss_retro(runs_dir=self.runs_dir, repo_root=self.repo_root, why="标为已处理")

        # Subsequent check: reminder MUST be hidden (None)
        res_after = check_retro_reminder(
            runs_dir=self.runs_dir,
            repo_root=self.repo_root,
            batch_count=3,
            batch_timestamp=1000.0,
            notify=False,
        )
        self.assertIsNone(res_after, "Dismissed 3-batches reminder must stay hidden, not reappear on next check")

    def test_reminder_state_isolated_per_repository(self):
        """Reminder and dismiss state must be isolated per repository."""
        repo_a = self.temp_dir / "repo_a"
        repo_b = self.temp_dir / "repo_b"
        repo_a.mkdir(parents=True, exist_ok=True)
        repo_b.mkdir(parents=True, exist_ok=True)

        # Plan done for repo_a only
        self._create_plan("plan_a.md", status="done", repo=str(repo_a), session="sess_a")

        # check_retro_reminder for repo_a should be active
        res_a = check_retro_reminder(runs_dir=self.runs_dir, repo_root=repo_a, batch_count=0, notify=False)
        self.assertIsNotNone(res_a, "repo_a should have active reminder")

        # check_retro_reminder for repo_b should be None (repo_b has no done plans)
        res_b = check_retro_reminder(runs_dir=self.runs_dir, repo_root=repo_b, batch_count=0, notify=False)
        self.assertIsNone(res_b, "repo_b must not inherit repo_a reminder")

        # Dismiss repo_a reminder
        dismiss_retro(runs_dir=self.runs_dir, repo_root=repo_a, why="done A")
        self.assertIsNone(
            check_retro_reminder(runs_dir=self.runs_dir, repo_root=repo_a, batch_count=0, notify=False),
            "repo_a reminder must be dismissed",
        )

    def test_retro_file_in_repo_does_not_clear_reminder(self):
        """Retros are PR comments now: a docs/retros/ file is not expected and clears nothing."""
        self._create_plan("plan.md", status="done", mtime_offset=-100.0)
        retros = self.repo_root / "docs" / "retros"
        retros.mkdir(parents=True)
        (retros / "2026-10-18-retro.md").write_text("# Retro\n", encoding="utf-8")
        res = check_retro_reminder(runs_dir=self.runs_dir, repo_root=self.repo_root, batch_count=0, notify=False)
        self.assertIsNotNone(res)

    def test_merged_batches_counted_since_last_dismissal(self):
        """After a retro is marked done, merges are counted from that moment."""
        dismiss_retro(runs_dir=self.runs_dir, repo_root=self.repo_root, why="done")
        with patch("run_history.retro_reminder.get_merged_batches_info", return_value=(0, 0.0)) as info:
            self.assertIsNone(check_retro_reminder(runs_dir=self.runs_dir, repo_root=self.repo_root))
        self.assertGreater(info.call_args.kwargs["since_timestamp"], 0.0)

    def test_dismiss_hides_reminder(self):
        """Dismissing hides the reminder until new trigger occurs."""
        self._create_plan("plan.md", status="done", mtime_offset=-50.0)

        # Reminder is active
        res = check_retro_reminder(
            runs_dir=self.runs_dir,
            repo_root=self.repo_root,
            batch_count=0,
            notify=False,
        )
        self.assertIsNotNone(res)

        # Dismiss it
        dismiss_retro(runs_dir=self.runs_dir, repo_root=self.repo_root, why="标为已处理")

        # Now reminder is hidden
        res_after = check_retro_reminder(
            runs_dir=self.runs_dir,
            repo_root=self.repo_root,
            batch_count=0,
            notify=False,
        )
        self.assertIsNone(res_after, "Dismissed reminder must be hidden")

        # If a newer plan finishes later, it reshows
        self._create_plan("plan_new.md", status="done", mtime_offset=50.0)
        res_new = check_retro_reminder(
            runs_dir=self.runs_dir,
            repo_root=self.repo_root,
            batch_count=0,
            notify=False,
        )
        self.assertIsNotNone(res_new, "New plan completion after dismiss must reshow reminder")

    def test_notification_sent_once_with_injected_notifier(self):
        """Windows notification is sent exactly once per reminder trigger using injected notifier."""
        self._create_plan("plan.md", status="done")
        notifications = []

        def fake_notifier(title, msg, runs_dir=None):
            notifications.append((title, msg, runs_dir))
            return True

        # First check triggers notification via injected notifier
        res1 = check_retro_reminder(
            runs_dir=self.runs_dir,
            repo_root=self.repo_root,
            batch_count=0,
            notify=True,
            notifier=fake_notifier,
        )
        self.assertIsNotNone(res1)
        self.assertEqual(len(notifications), 1)
        title, msg, _ = notifications[0]
        self.assertEqual(title, "建议做 /retro")

        # Second check for the same trigger does NOT notify again
        res2 = check_retro_reminder(
            runs_dir=self.runs_dir,
            repo_root=self.repo_root,
            batch_count=0,
            notify=True,
            notifier=fake_notifier,
        )
        self.assertIsNotNone(res2)
        self.assertEqual(len(notifications), 1, "Must not send notification more than once for same reminder")


if __name__ == "__main__":
    unittest.main()
