"""Refused detached launches must not delete a newer run's files."""

import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
from agy_task import detach

LAUNCHER_FILES = {"host.log", "host.request.json", "host.ready.json"}


class RefusedCleanupTest(unittest.TestCase):
    def test_cleanup_keeps_new_runs_request_when_id_is_reused(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs, run_dir = Path(tmp), Path(tmp) / "reused"
            run_dir.mkdir()
            request = run_dir / "host.request.json"
            request.write_text(json.dumps({"args": {"_spawn_token": "new"}}), encoding="utf-8")
            self.assertIsNotNone(detach.reserve_run(runs, "reused"))
            self.assertTrue(detach.discard_refused_run(runs, "reused", "old", run_dir, LAUNCHER_FILES))
            self.assertTrue(request.exists())

    def test_cleanup_removes_only_its_own_refused_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs, run_dir = Path(tmp), Path(tmp) / "mine"
            run_dir.mkdir()
            (run_dir / "host.log").write_text("refused", encoding="utf-8")
            self.assertFalse(detach.discard_refused_run(runs, "mine", "old", run_dir, LAUNCHER_FILES))
            self.assertFalse(run_dir.exists())


if __name__ == "__main__":
    unittest.main()
