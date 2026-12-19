"""Run metadata tail options stay limited to the persisted dispatch flags."""

import json
from pathlib import Path
import tempfile
import unittest

from agy_task.run_folders import _read_brief_tail_options


class RunFoldersTailOptionsTest(unittest.TestCase):
    def test_read_brief_tail_options_keeps_saved_options(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "run.json"
            path.write_text(
                json.dumps({"brief_tail_options": {"reply_contract": False}}),
                encoding="utf-8",
            )
            self.assertEqual(
                _read_brief_tail_options(path), {"reply_contract": False}
            )


if __name__ == "__main__":
    unittest.main()
