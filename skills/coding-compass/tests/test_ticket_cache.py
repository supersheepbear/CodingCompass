
from helpers import slow
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import run_history


class TestTicketCache(unittest.TestCase):
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_ticket_cache_"))
        self.runs_dir = self.temp_dir / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)

        self.fake_gh = self.temp_dir / "fake_gh.py"
        self.fake_gh.write_text(
            '''import sys
import json
import os

responses_file = os.environ.get("FAKE_GH_RESPONSES_FILE")
if not responses_file or not os.path.exists(responses_file):
    sys.stderr.write("No responses file configured\\n")
    sys.exit(1)

with open(responses_file, "r", encoding="utf-8") as f:
    config = json.load(f)

record_file = os.environ.get("FAKE_GH_RECORD_FILE")
if record_file:
    records = []
    if os.path.exists(record_file):
        try:
            with open(record_file, "r", encoding="utf-8") as rf:
                records = json.load(rf)
        except Exception:
            records = []
    records.append(sys.argv[1:])
    with open(record_file, "w", encoding="utf-8") as rf:
        json.dump(records, rf)

if "view" in sys.argv:
    issues = config.get("issues", {})
    num = next((a for a in sys.argv if a.isdigit()), None)
    if num and num in issues:
        sys.stdout.buffer.write(json.dumps(issues[num], ensure_ascii=False).encode("utf-8"))
        sys.exit(0)

cursor = None
for i, arg in enumerate(sys.argv):
    if arg == "-F" and i + 1 < len(sys.argv):
        val = sys.argv[i + 1]
        if val.startswith("cursor="):
            cursor = val.split("cursor=", 1)[1]

pages = config.get("pages", {})
key = cursor if cursor else "__first__"
resp = pages.get(key)
if resp is None:
    exit_code = config.get("exit_code", 1)
    err_msg = config.get("error_message", f"Unexpected cursor {cursor}")
    sys.stderr.write(err_msg + "\\n")
    sys.exit(exit_code)

if isinstance(resp, dict) and "raw_output" in resp:
    sys.stdout.buffer.write(resp["raw_output"].encode("utf-8"))
    sys.exit(resp.get("exit_code", 0))

if isinstance(resp, dict) and "exit_code" in resp:
    sys.stderr.write(resp.get("error_message", "Error") + "\\n")
    sys.exit(resp["exit_code"])

sys.stdout.buffer.write(json.dumps(resp, ensure_ascii=False).encode("utf-8"))
sys.exit(0)
''',
            encoding="utf-8",
        )

        self.orig_env = os.environ.copy()
        os.environ["RUN_HISTORY_GH"] = str(self.fake_gh)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.orig_env)
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_load_ticket_cache_returns_none_when_missing(self):
        result = run_history.load_ticket_cache("owner/repo", runs_dir=self.runs_dir)
        self.assertIsNone(result)

    def test_load_ticket_cache_returns_none_when_corrupted(self):
        cache_path = run_history.get_ticket_cache_path("owner/repo", runs_dir=self.runs_dir)
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text("invalid json content {{{", encoding="utf-8")

        result = run_history.load_ticket_cache("owner/repo", runs_dir=self.runs_dir)
        self.assertIsNone(result)

    def test_run_folder_scanning_ignores_tickets_dir(self):
        tickets_dir = self.runs_dir / "_tickets"
        tickets_dir.mkdir(parents=True, exist_ok=True)
        (tickets_dir / "owner__repo.json").write_text("{}", encoding="utf-8")
        (tickets_dir / "run.json").write_text('{"run_id": "_tickets", "latest_status": "RUNNING"}', encoding="utf-8")

        history = run_history.build_history(runs_dir=self.runs_dir, claude_projects_dir=self.temp_dir / "none")
        self.assertNotIn("_tickets", history.get("runs", {}))
        self.assertNotIn("_tickets", history.get("runs_by_id", {}))

    def test_agy_task_status_ignores_tickets_dir(self):
        import contextlib
        import importlib.util
        import io
        agy_task_spec = importlib.util.spec_from_file_location("agy_task", SCRIPTS_DIR / "agy-task.py")
        agy_task = importlib.util.module_from_spec(agy_task_spec)
        agy_task_spec.loader.exec_module(agy_task)

        tickets_dir = self.runs_dir / "_tickets"
        tickets_dir.mkdir(parents=True, exist_ok=True)
        (tickets_dir / "owner__repo.json").write_text("{}", encoding="utf-8")

        real_run = self.runs_dir / "real-run-1"
        real_run.mkdir(parents=True, exist_ok=True)
        (real_run / "run.json").write_text(json.dumps({
            "run_id": "real-run-1",
            "title": "Real Run",
            "latest_status": "SUCCESS",
        }), encoding="utf-8")

        class StatusArgs:
            id = None
            runs_dir = str(self.runs_dir)

        f = io.StringIO()
        with contextlib.redirect_stdout(f):
            agy_task.cmd_status(StatusArgs())
        output = f.getvalue()
        self.assertIn("[real-run-1]", output)
        self.assertNotIn("_tickets", output)

    @slow
    def test_sync_tickets_single_page(self):
        responses_file = self.temp_dir / "responses.json"
        responses_file.write_text(
            json.dumps({
                "pages": {
                    "__first__": {
                        "data": {
                            "repository": {
                                "issues": {
                                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                                    "nodes": [
                                        {"number": 10, "title": "Spec 10", "state": "CLOSED", "labels": {"nodes": [{"name": "spec"}, {"name": "graph"}]}, "parent": None, "blockedBy": {"nodes": []}},
                                        {"number": 17, "title": "Ticket 17", "state": "OPEN", "labels": {"nodes": [{"name": "ready-for-agent"}]}, "parent": {"number": 15}, "blockedBy": {"nodes": [{"number": 10}]}},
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

        cache_data = run_history.sync_tickets("owner/repo", runs_dir=self.runs_dir)
        self.assertEqual(cache_data["repo"], "owner/repo")
        self.assertIn("synced_at", cache_data)
        self.assertEqual(len(cache_data["tickets"]), 2)

        ticket_10 = cache_data["tickets"][0]
        self.assertEqual(ticket_10["number"], 10)
        self.assertEqual(ticket_10["title"], "Spec 10")
        self.assertEqual(ticket_10["state"], "closed")
        self.assertEqual(ticket_10["labels"], ["spec", "graph"])
        self.assertIsNone(ticket_10["parent"])
        self.assertEqual(ticket_10["blocked_by"], [])

        ticket_17 = cache_data["tickets"][1]
        self.assertEqual(ticket_17["number"], 17)
        self.assertEqual(ticket_17["title"], "Ticket 17")
        self.assertEqual(ticket_17["state"], "open")
        self.assertEqual(ticket_17["labels"], ["ready-for-agent"])
        self.assertEqual(ticket_17["parent"], 15)
        self.assertEqual(ticket_17["blocked_by"], [10])

        loaded = run_history.load_ticket_cache("owner/repo", runs_dir=self.runs_dir)
        self.assertEqual(loaded, cache_data)

    @slow
    def test_sync_tickets_pagination(self):
        record_file = self.temp_dir / "gh_calls.json"
        os.environ["FAKE_GH_RECORD_FILE"] = str(record_file)

        responses_file = self.temp_dir / "responses_paged.json"
        responses_file.write_text(
            json.dumps({
                "pages": {
                    "__first__": {
                        "data": {
                            "repository": {
                                "issues": {
                                    "pageInfo": {"hasNextPage": True, "endCursor": "cursor_page_1"},
                                    "nodes": [
                                        {"number": 1, "title": "Issue 1", "state": "CLOSED", "labels": {"nodes": []}, "parent": None, "blockedBy": {"nodes": []}},
                                        {"number": 2, "title": "Issue 2", "state": "OPEN", "labels": {"nodes": []}, "parent": None, "blockedBy": {"nodes": []}},
                                    ],
                                }
                            }
                        }
                    },
                    "cursor_page_1": {
                        "data": {
                            "repository": {
                                "issues": {
                                    "pageInfo": {"hasNextPage": False, "endCursor": "cursor_page_2"},
                                    "nodes": [
                                        {"number": 3, "title": "Issue 3", "state": "OPEN", "labels": {"nodes": []}, "parent": None, "blockedBy": {"nodes": []}},
                                    ],
                                }
                            }
                        }
                    },
                }
            }),
            encoding="utf-8",
        )
        os.environ["FAKE_GH_RESPONSES_FILE"] = str(responses_file)

        cache_data = run_history.sync_tickets("owner/paged-repo", runs_dir=self.runs_dir)
        self.assertEqual(len(cache_data["tickets"]), 3)
        self.assertEqual([t["number"] for t in cache_data["tickets"]], [1, 2, 3])

        with open(record_file, "r", encoding="utf-8") as f:
            calls = json.load(f)
        self.assertEqual(len(calls), 2)
        self.assertIn("cursor=cursor_page_1", calls[1])


    @slow
    def test_spec_found_via_body_ref_and_subissue_parent_share_same_cache(self):
        responses_file = self.temp_dir / "responses_unified.json"
        responses_file.write_text(
            json.dumps({
                "issues": {
                    "101": {
                        "number": 101,
                        "title": "Sub-task for spec",
                        "parent": {"number": 50, "title": "Spec 50: Grand Design"},
                    },
                    "102": {
                        "number": 102,
                        "title": "Body ref ticket",
                        "body": "Some body\n## Parent #62\nMore details",
                    },
                    "62": {
                        "number": 62,
                        "title": "Spec 62: Auth",
                    },
                }
            }),
            encoding="utf-8",
        )
        os.environ["FAKE_GH_RESPONSES_FILE"] = str(responses_file)

        spec1 = run_history.lookup_spec("owner/repo", 101, runs_dir=self.runs_dir)
        self.assertEqual(spec1, {"repo": "owner/repo", "number": 50, "title": "Spec 50: Grand Design"})

        spec2 = run_history.lookup_spec("owner/repo", 102, runs_dir=self.runs_dir)
        self.assertEqual(spec2, {"repo": "owner/repo", "number": 62, "title": "Spec 62: Auth"})

        cache_path = run_history.get_ticket_cache_path("owner/repo", runs_dir=self.runs_dir)
        self.assertTrue(cache_path.is_file())
        data = json.loads(cache_path.read_text(encoding="utf-8"))
        self.assertIn("specs", data)
        self.assertEqual(data["specs"]["101"], {"repo": "owner/repo", "number": 50, "title": "Spec 50: Grand Design"})
        self.assertEqual(data["specs"]["102"], {"repo": "owner/repo", "number": 62, "title": "Spec 62: Auth"})

        c1_ok, c1_spec = run_history.load_cached_spec("owner/repo", 101, runs_dir=self.runs_dir)
        self.assertTrue(c1_ok)
        self.assertEqual(c1_spec, spec1)

        c2_ok, c2_spec = run_history.load_cached_spec("owner/repo", 102, runs_dir=self.runs_dir)
        self.assertTrue(c2_ok)
        self.assertEqual(c2_spec, spec2)

    @slow
    def test_lookup_spec_retries_when_cached_spec_is_null_and_finds_body_parent(self):
        cache_path = run_history.get_ticket_cache_path("owner/repo", runs_dir=self.runs_dir)
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(
            json.dumps({"repo": "owner/repo", "synced_at": "2026-01-01T00:00:00Z", "tickets": [], "specs": {"102": None}}),
            encoding="utf-8",
        )
        responses_file = self.temp_dir / "responses_null_retry.json"
        responses_file.write_text(
            json.dumps({
                "issues": {
                    "102": {"number": 102, "title": "Body ref ticket", "body": "Some body\n## Parent #62\nMore details"},
                    "62": {"number": 62, "title": "Spec 62: Auth"},
                }
            }),
            encoding="utf-8",
        )
        os.environ["FAKE_GH_RESPONSES_FILE"] = str(responses_file)

        spec = run_history.lookup_spec("owner/repo", 102, runs_dir=self.runs_dir)
        self.assertEqual(spec, {"repo": "owner/repo", "number": 62, "title": "Spec 62: Auth"})
        cache_data = run_history.load_ticket_cache("owner/repo", runs_dir=self.runs_dir)
        self.assertEqual(cache_data["specs"]["102"], {"repo": "owner/repo", "number": 62, "title": "Spec 62: Auth"})

    def test_find_cached_repos_with_ticket_looks_in_specs_for_legacy_cache(self):
        cache_path = run_history.get_ticket_cache_path("owner/legacy-repo", runs_dir=self.runs_dir)
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(
            json.dumps({
                "repo": "owner/legacy-repo",
                "synced_at": "2026-01-01T00:00:00Z",
                "tickets": [],
                "specs": {"42": {"repo": "owner/legacy-repo", "number": 10, "title": "Spec 10"}},
            }),
            encoding="utf-8",
        )

        repos = run_history.find_cached_repos_with_ticket(42, runs_dir=self.runs_dir)
        self.assertEqual(repos, ["owner/legacy-repo"])


if __name__ == "__main__":
    unittest.main()
