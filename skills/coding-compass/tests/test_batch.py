"""Batch manifest gates and line-3 file parsing."""

import json
from pathlib import Path
import tempfile
import unittest

from batch_test_helpers import _manifest, _options, FakeOps

from agy_task.batch import (
    ManifestError,
    load_manifest,
    parse_files_from_brief,
    run_batch,
    validate_manifest,
)


class TestManifestAndFiles(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="test_batch_")
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _expect_refused(self, manifest, text):
        ops = FakeOps(self.root)
        with self.assertRaises(ManifestError) as caught:
            run_batch(_options(self.root, manifest), ops)
        self.assertIn(text, " ".join(caught.exception.errors))
        self.assertEqual(ops.calls, [])
        self.assertFalse((self.root / "state.json").exists())

    def test_unknown_and_duplicate_ids_refused_before_side_effects(self):
        manifest = _manifest(self.root, [{"id": "A", "deps": ["ghost"]}])
        self._expect_refused(manifest, "unknown dependency")

        path = self.root / "dupes.json"
        path.write_text(
            json.dumps(
                [
                    {"id": "A", "title": "A", "brief": "A.md", "deps": [], "reviewers": 1},
                    {"id": "A", "title": "A2", "brief": "A.md", "deps": [], "reviewers": 1},
                ]
            ),
            encoding="utf-8",
        )
        self._expect_refused(path, "duplicate ticket id")

    def test_cycle_reviewers_missing_file_and_file_overlap_refused(self):
        manifest = _manifest(self.root, [{"id": "A", "deps": ["B"]}, {"id": "B", "deps": ["A"]}])
        self._expect_refused(manifest, "dependency cycle")

        root2 = self.root / "two"
        root2.mkdir()
        manifest = _manifest(root2, [{"id": "A", "reviewers": 3}])
        self._expect_refused(manifest, "reviewers")

        root3 = self.root / "three"
        root3.mkdir()
        manifest = root3 / "manifest.json"
        manifest.write_text(
            json.dumps([{"id": "A", "title": "A", "brief": "missing.md", "deps": [], "reviewers": 1}]),
            encoding="utf-8",
        )
        self._expect_refused(manifest, "brief file not found")

        root4 = self.root / "four"
        root4.mkdir()
        manifest = _manifest(root4, [{"id": "A", "files": ["same.py"]}, {"id": "B", "files": ["same.py"]}])
        self._expect_refused(manifest, "without a dependency chain")

    def test_files_are_read_from_brief_line_three(self):
        brief = self.root / "A.md"
        brief.write_text(
            "\n".join(["# A", "deps:", "files: one.py, two.py", "## Goal", "x", "## Validation", "breadth: smallest"]),
            encoding="utf-8",
        )
        manifest = self.root / "m.json"
        manifest.write_text(
            json.dumps([{"id": "A", "title": "A", "brief": "A.md", "deps": [], "reviewers": 1}]),
            encoding="utf-8",
        )
        tickets = load_manifest(manifest)
        self.assertEqual(tickets[0].files, ("one.py", "two.py"))
        self.assertEqual(parse_files_from_brief("a\nb\nfiles: z.py\n"), ("z.py",))
        self.assertEqual(validate_manifest(tickets), [])


if __name__ == "__main__":
    unittest.main()
