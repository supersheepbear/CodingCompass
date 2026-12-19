"""Identity-checked tree termination used by stop on Linux (pidfd)."""

import signal
from pathlib import Path
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import platform_pidfd


TREE = {100: (1, 111), 200: (100, 222), 300: (200, 333)}


class KillTreeVerifiedTest(unittest.TestCase):
    def setUp(self):
        self.table = dict(TREE)
        self.signals = []
        self.opened = []
        self.fail_open = {}
        self.before_first_open = []
        self._next_fd = 10

        def fake_table():
            return dict(self.table)

        def fake_fields(pid):
            if pid not in self.table:
                raise OSError(f"no proc entry for {pid}")
            parent, ticks = self.table[pid]
            fields = ["S"] + [""] * 21
            fields[1] = str(parent)
            fields[19] = str(ticks)
            return fields

        def fake_pidfd_open(pid):
            if self.before_first_open:
                actions, self.before_first_open = self.before_first_open, []
                for action in actions:
                    action()
            if pid in self.fail_open:
                raise self.fail_open[pid]
            fd = self._next_fd
            self._next_fd += 1
            self.opened.append(pid)
            return fd

        def fake_send(fd, sig):
            self.signals.append((fd, sig))

        self._patches = [
            mock.patch.object(platform_pidfd, '_read_process_table', side_effect=fake_table),
            mock.patch.object(platform_pidfd, '_proc_stat_fields', side_effect=fake_fields),
            mock.patch.object(platform_pidfd.os, 'pidfd_open', side_effect=fake_pidfd_open, create=True),
            mock.patch.object(platform_pidfd.signal, 'pidfd_send_signal', side_effect=fake_send, create=True),
            mock.patch.object(platform_pidfd.signal, 'SIGKILL', 9, create=True),
            mock.patch.object(platform_pidfd.os, 'close'),
            mock.patch.object(platform_pidfd.os, 'kill'),
        ]
        for patch in self._patches:
            patch.start()
            self.addCleanup(patch.stop)

    def signalled_pids(self):
        return [self.opened[fd - 10] for fd, _sig in self.signals]

    def test_kills_descendants_before_root(self):
        self.assertTrue(platform_pidfd.kill_tree_verified(100, 111))
        self.assertEqual(self.signalled_pids(), [300, 200, 100])
        self.assertTrue(all(sig == signal.SIGKILL for _fd, sig in self.signals))

    def test_pidfd_failure_skips_and_never_falls_back_to_plain_kill(self):
        self.fail_open = {200: ProcessLookupError(200)}
        self.assertTrue(platform_pidfd.kill_tree_verified(100, 111))
        self.assertEqual(self.signalled_pids(), [300, 100])
        platform_pidfd.os.kill.assert_not_called()

    def test_permission_error_on_pidfd_open_skips(self):
        self.fail_open = {100: PermissionError(100)}
        self.assertFalse(platform_pidfd.kill_tree_verified(100, 111))
        self.assertEqual(self.signalled_pids(), [300, 200])
        platform_pidfd.os.kill.assert_not_called()

    def test_reused_pid_with_different_start_time_is_skipped(self):
        self.before_first_open.append(lambda: self.table.__setitem__(200, (100, 999)))
        self.assertTrue(platform_pidfd.kill_tree_verified(100, 111))
        self.assertEqual(self.signalled_pids(), [100])

    def test_descendant_with_changed_parent_chain_is_skipped(self):
        self.before_first_open.append(lambda: self.table.__setitem__(200, (999, 222)))
        self.assertTrue(platform_pidfd.kill_tree_verified(100, 111))
        self.assertEqual(self.signalled_pids(), [100])

    def test_mismatched_root_start_time_blocks_the_whole_tree(self):
        self.assertFalse(platform_pidfd.kill_tree_verified(100, 5555))
        self.assertEqual(self.signalled_pids(), [])

    def test_unreadable_proc_table_refuses_to_kill(self):
        with mock.patch.object(
            platform_pidfd, '_read_process_table', side_effect=OSError('no proc')
        ):
            with self.assertRaises(OSError):
                platform_pidfd.kill_tree_verified(100, 111)
        self.assertEqual(self.signals, [])

    def test_missing_root_sends_no_signal(self):
        self.table.pop(100)
        self.assertFalse(platform_pidfd.kill_tree_verified(100, 111))
        self.assertEqual(self.signals, [])


if __name__ == '__main__':
    unittest.main()
