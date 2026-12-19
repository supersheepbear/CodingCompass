"""Ship board automatic actions accept '#N' and 'owner/repo#N' tickets."""

from pathlib import Path
import sys
import unittest
from unittest import mock

TESTS_DIR = Path(__file__).resolve().parent
SCRIPTS_DIR = TESTS_DIR.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from agy_task.ship import _board_ship_merged, _board_ship_result


class ShipBoardTicketsTest(unittest.TestCase):
    def test_hash_and_repo_prefix_actions_resolve_to_the_same_row(self):
        for ticket in ("#1091", "owner/repo#1091"):
            with self.subTest(ticket=ticket):
                refs = [{"repo": "owner/repo", "number": 1091}]
                with mock.patch("agy_task.board_bridge.update_row") as update:
                    _board_ship_result(
                        "owner/repo", [ticket], 12, "https://example/pull/12",
                        Path("/tmp"),
                    )
                self.assertEqual(update.call_args.args[0], refs)

                with (
                    mock.patch(
                        "agy_task.board_bridge.is_bridge_enabled", return_value=True
                    ),
                    mock.patch("agy_task.board_bridge.read_row", return_value={}),
                    mock.patch("agy_task.board_bridge.remove_row") as remove,
                    mock.patch(
                        "agy_task.ticket_actions.remove_state_label", return_value=None
                    ),
                    mock.patch("agy_task.ticket_actions.post_closed_summary"),
                ):
                    _board_ship_merged("owner/repo", [ticket], Path("/tmp"), Path("/tmp"))
                self.assertEqual(remove.call_args.args[0], refs)


if __name__ == "__main__":
    unittest.main()
