
from helpers import slow
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

import run_history

try:
    from .helpers_run_history import create_fake_gh
except ImportError:
    from helpers_run_history import create_fake_gh


class TestTicketCacheSync(unittest.TestCase):
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_ticket_cache_sync_"))
        self.runs_dir = self.temp_dir / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)

        self.fake_gh = create_fake_gh(self.temp_dir / "fake_gh.py")
        self.orig_env = os.environ.copy()
        os.environ["RUN_HISTORY_GH"] = str(self.fake_gh)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.orig_env)
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_sync_tickets_failure_leaves_previous_cache_untouched(self):
        cache_path = run_history.get_ticket_cache_path("owner/repo", runs_dir=self.runs_dir)
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        old_content = {
            "repo": "owner/repo",
            "synced_at": "2020-01-01T00:00:00Z",
            "tickets": [{"number": 99, "title": "Old", "state": "open", "labels": [], "parent": None, "blocked_by": []}],
        }
        cache_path.write_text(json.dumps(old_content), encoding="utf-8")

        responses_file = self.temp_dir / "responses_err.json"
        responses_file.write_text(
            json.dumps({
                "pages": {
                    "__first__": {
                        "exit_code": 1,
                        "error_message": "GraphQL error: Could not resolve to a Repository",
                    }
                }
            }),
            encoding="utf-8",
        )
        os.environ["FAKE_GH_RESPONSES_FILE"] = str(responses_file)

        with self.assertRaises(RuntimeError) as ctx:
            run_history.sync_tickets("owner/repo", runs_dir=self.runs_dir)
        self.assertIn("gh api graphql failed", str(ctx.exception))

        current = json.loads(cache_path.read_text(encoding="utf-8"))
        self.assertEqual(current, old_content)

        tmp_files = list(cache_path.parent.glob("*.tmp"))
        self.assertEqual(tmp_files, [])

    def test_sync_tickets_missing_gh_raises_runtime_error(self):
        os.environ["RUN_HISTORY_GH"] = str(self.temp_dir / "does_not_exist_gh_cli")
        with self.assertRaises(RuntimeError) as ctx:
            run_history.sync_tickets("owner/repo", runs_dir=self.runs_dir)
        self.assertIn("not found", str(ctx.exception))

    def test_sync_tickets_utf8_non_ascii_title(self):
        responses_file = self.temp_dir / "responses_utf8.json"
        responses_file.write_text(
            json.dumps({
                "pages": {
                    "__first__": {
                        "data": {
                            "repository": {
                                "issues": {
                                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                                    "nodes": [
                                        {
                                            "number": 7,
                                            "title": "中文工单测试 🐛 unicode ticket",
                                            "state": "CLOSED",
                                            "labels": {"nodes": [{"name": "中文标签"}]},
                                            "parent": None,
                                            "blockedBy": {"nodes": []},
                                        }
                                    ],
                                }
                            }
                        }
                    }
                }
            }, ensure_ascii=False),
            encoding="utf-8",
        )
        os.environ["FAKE_GH_RESPONSES_FILE"] = str(responses_file)

        cache_data = run_history.sync_tickets("owner/utf8-repo", runs_dir=self.runs_dir)
        self.assertEqual(cache_data["tickets"][0]["title"], "中文工单测试 🐛 unicode ticket")
        self.assertEqual(cache_data["tickets"][0]["labels"], ["中文标签"])

        loaded = run_history.load_ticket_cache("owner/utf8-repo", runs_dir=self.runs_dir)
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded["tickets"][0]["title"], "中文工单测试 🐛 unicode ticket")

    def test_sync_tickets_empty_stdout_raises_clear_error(self):
        responses_file = self.temp_dir / "responses_empty.json"
        responses_file.write_text(
            json.dumps({
                "pages": {
                    "__first__": {
                        "raw_output": "",
                        "exit_code": 0,
                    }
                }
            }),
            encoding="utf-8",
        )
        os.environ["FAKE_GH_RESPONSES_FILE"] = str(responses_file)

        with self.assertRaises(RuntimeError) as ctx:
            run_history.sync_tickets("owner/empty-repo", runs_dir=self.runs_dir)
        self.assertIn("gh api graphql returned empty output", str(ctx.exception))


    def test_sync_tickets_preserves_cached_specs_and_reflects_in_parent(self):
        # Pre-populate cache with a spec found via body reference (ticket 102 -> parent 62)
        cache_path = run_history.get_ticket_cache_path("owner/spec-repo", runs_dir=self.runs_dir)
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(
            json.dumps({
                "repo": "owner/spec-repo",
                "synced_at": "2020-01-01T00:00:00Z",
                "tickets": [],
                "specs": {
                    "102": {"repo": "owner/spec-repo", "number": 62, "title": "Spec 62: Auth Architecture"}
                },
            }),
            encoding="utf-8",
        )

        responses_file = self.temp_dir / "responses_sync_specs.json"
        responses_file.write_text(
            json.dumps({
                "pages": {
                    "__first__": {
                        "data": {
                            "repository": {
                                "issues": {
                                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                                    "nodes": [
                                        {
                                            "number": 101,
                                            "title": "Sub-issue ticket",
                                            "state": "OPEN",
                                            "labels": {"nodes": []},
                                            "parent": {"number": 50},
                                            "blockedBy": {"nodes": []},
                                        },
                                        {
                                            "number": 102,
                                            "title": "Body reference ticket",
                                            "state": "OPEN",
                                            "labels": {"nodes": []},
                                            "parent": None,
                                            "blockedBy": {"nodes": []},
                                        },
                                    ],
                                }
                            }
                        }
                    }
                }
            }),
            encoding="utf-8",
        )
        os.environ["FAKE_GH_RESPONSES_FILE"] = str(responses_file)

        data = run_history.sync_tickets("owner/spec-repo", runs_dir=self.runs_dir)
        # Check specs preserved
        self.assertIn("102", data["specs"])
        self.assertEqual(data["specs"]["102"]["number"], 62)
        # Check sub-issue parent populated in specs
        self.assertIn("101", data["specs"])
        self.assertEqual(data["specs"]["101"]["number"], 50)

        # Check tickets: 101 has parent 50 from GraphQL, 102 has parent 62 preserved from specs
        t101 = next(t for t in data["tickets"] if t["number"] == 101)
        t102 = next(t for t in data["tickets"] if t["number"] == 102)
        self.assertEqual(t101["parent"], 50)
        self.assertEqual(t102["parent"], 62)

    def test_sync_tickets_overwrites_null_spec_entry_when_parent_found(self):
        cache_path = run_history.get_ticket_cache_path("owner/spec-repo", runs_dir=self.runs_dir)
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(
            json.dumps({
                "repo": "owner/spec-repo",
                "synced_at": "2020-01-01T00:00:00Z",
                "tickets": [],
                "specs": {"101": None},
            }),
            encoding="utf-8",
        )

        responses_file = self.temp_dir / "responses_sync_null_overwrite.json"
        responses_file.write_text(
            json.dumps({
                "pages": {
                    "__first__": {
                        "data": {
                            "repository": {
                                "issues": {
                                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                                    "nodes": [
                                        {
                                            "number": 101,
                                            "title": "Sub-issue ticket",
                                            "state": "OPEN",
                                            "labels": {"nodes": []},
                                            "parent": {"number": 50},
                                            "blockedBy": {"nodes": []},
                                        },
                                    ],
                                }
                            }
                        }
                    }
                }
            }),
            encoding="utf-8",
        )
        os.environ["FAKE_GH_RESPONSES_FILE"] = str(responses_file)

        data = run_history.sync_tickets("owner/spec-repo", runs_dir=self.runs_dir)
        self.assertIn("101", data["specs"])
        self.assertIsNotNone(data["specs"]["101"])
        self.assertEqual(data["specs"]["101"], {"repo": "owner/spec-repo", "number": 50, "title": ""})
        t101 = next(t for t in data["tickets"] if t["number"] == 101)
        self.assertEqual(t101["parent"], 50)


if __name__ == "__main__":
    unittest.main()
