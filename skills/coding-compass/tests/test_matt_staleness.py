#!/usr/bin/env python3
"""Test staleness of shared skills against Matt Pocock's repository."""

from helpers import slow

import json
from pathlib import Path
import sys
import unittest
import warnings

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPTS_DIR = REPO_ROOT / "scripts"
MATT_REPO = Path(r"D:\repos\matt-skills-with-to-goal")
SYNC_FILE = REPO_ROOT / "scripts" / "matt_sync.json"


class TestMattStaleness(unittest.TestCase):
    @slow
    def test_shared_skills_staleness(self):
        """Report when Matt repository has commits newer than recorded base commit."""
        if not MATT_REPO.exists():
            raise unittest.SkipTest(f"Matt repo {MATT_REPO} is absent")

        if not SYNC_FILE.exists():
            raise unittest.SkipTest(f"Sync file {SYNC_FILE} does not exist yet")

        if str(SCRIPTS_DIR) not in sys.path:
            sys.path.insert(0, str(SCRIPTS_DIR))
        from sync_from_matt import check_staleness

        sync_state = json.loads(SYNC_FILE.read_text(encoding="utf-8"))
        stale = check_staleness(MATT_REPO, sync_state)
        if stale:
            msg = "\n".join([f"  {sk}: {len(commits)} newer commits" for sk, commits in stale.items()])
            warnings.warn(f"Shared skills have newer commits in Matt's repo:\n{msg}", UserWarning)


if __name__ == "__main__":
    unittest.main()
