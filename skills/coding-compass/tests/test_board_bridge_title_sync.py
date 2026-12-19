"""Tests for the background title sync triggered by board row updates."""

import os
import time
import unittest
from unittest.mock import patch

from agy_task import board_bridge
import test_board_bridge as _bridge


class TitleSyncTest(unittest.TestCase):
    def setUp(self):
        _bridge.BoardBridgeTest.setUp(self)
        del self.fail
        board_bridge._title_sync_done.clear()
        board_bridge.title_sync_launches.clear()

    def test_new_row_without_title_starts_one_background_sync(self):
        board_bridge.update_row([_bridge.TICKET], {"status": "进行中"}, cwd=self.cwd)
        board_bridge.update_row([_bridge.TICKET], {"model": "model-a"}, cwd=self.cwd)
        self.assertEqual(board_bridge.title_sync_launches, ["t7"])
        board_bridge._title_sync_done.clear()
        board_bridge.update_row([_bridge.TICKET], {"status": "进行中"}, cwd=self.cwd)
        self.assertEqual(board_bridge.title_sync_launches, ["t7"])

    def test_different_rows_each_start_within_60_seconds(self):
        board_bridge.update_row([_bridge.TICKET], {"status": "进行中"}, cwd=self.cwd)
        board_bridge.update_row(
            [{"repo": "owner/repo", "number": 8}], {"status": "进行中"}, cwd=self.cwd
        )
        self.assertEqual(board_bridge.title_sync_launches, ["t7", "t8"])

    def test_marker_allows_retry_after_60_seconds(self):
        board_bridge.update_row([_bridge.TICKET], {"status": "进行中"}, cwd=self.cwd)
        marker = next((self.root / "data").glob(".title-sync.*.pending"))
        old = time.time() - 61
        os.utime(marker, (old, old))
        board_bridge._title_sync_done.clear()
        board_bridge.update_row([_bridge.TICKET], {"status": "进行中"}, cwd=self.cwd)
        self.assertEqual(board_bridge.title_sync_launches, ["t7", "t7"])

    def test_title_or_missing_link_does_not_start_sync(self):
        board_bridge.update_row([_bridge.TICKET], {"status": "进行中", "title": "工单 7"}, cwd=self.cwd)
        with patch("agy_task.board_bridge.read_row", return_value={"status": "进行中"}):
            board_bridge.update_row([_bridge.TICKET], {"status": "进行中"}, cwd=self.cwd)
        self.assertEqual(board_bridge.title_sync_launches, [])

    def test_outside_test_mode_launches_detached_sync(self):
        with patch.dict(os.environ, {"CODING_COMPASS_TEST": ""}), \
                patch("agy_task.board_bridge.subprocess.Popen") as popen:
            board_bridge.update_row([_bridge.TICKET], {"status": "进行中"}, cwd=self.cwd, runs_dir=self.runs)
        self.assertEqual(popen.call_args.args[0][1:], [str(_bridge.SCRIPTS_DIR / "board.py"), "sync"])
        self.assertEqual(popen.call_args.kwargs["env"]["AGY_TASK_RUNS_DIR"], str(self.runs.resolve()))
        self.assertIs(popen.call_args.kwargs["start_new_session"], True)
