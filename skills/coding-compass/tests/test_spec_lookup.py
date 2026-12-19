import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

try:
    from .helpers import spawn_cmd, create_fake_agy, slow
except ImportError:
    from helpers import spawn_cmd, create_fake_agy, slow


SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
AGY_TASK_PY = (SCRIPTS_DIR / "agy-task.py").resolve()


def create_fake_gh(dest_path: Path) -> Path:
    script_content = '''import sys
import json
import os
from pathlib import Path

args = sys.argv[1:]

rec_file = os.environ.get("FAKE_GH_RECORD_FILE")
if rec_file:
    calls = []
    if os.path.exists(rec_file):
        try:
            calls = json.loads(Path(rec_file).read_text(encoding="utf-8"))
        except Exception:
            calls = []
    calls.append(args)
    Path(rec_file).write_text(json.dumps(calls), encoding="utf-8")

mode = os.environ.get("FAKE_GH_MODE", "success")
if mode == "fail":
    sys.stderr.write("fake gh error: repository not reachable\\n")
    sys.exit(1)

responses_file = os.environ.get("FAKE_GH_RESPONSES_FILE")
if responses_file and os.path.exists(responses_file):
    cfg = json.loads(Path(responses_file).read_text(encoding="utf-8"))
    # look up issue number in args
    issue_num = None
    for i, a in enumerate(args):
        if a.isdigit():
            issue_num = a
            break
    if issue_num and issue_num in cfg:
        print(json.dumps(cfg[issue_num]))
        sys.exit(0)

# Default behavior
print(json.dumps({"number": 1, "title": "Default Issue", "body": "No spec"}))
sys.exit(0)
'''
    dest = Path(dest_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(script_content, encoding="utf-8")
    return dest


class TestSpecLookup(unittest.TestCase):
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_spec_"))
        self.cwd_dir = self.temp_dir / "worker_ws"
        self.cwd_dir.mkdir(parents=True, exist_ok=True)
        self.runs_dir = self.temp_dir / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)

        self.fake_agy = create_fake_agy(self.temp_dir / "fake_agy.py")
        self.fake_gh = create_fake_gh(self.temp_dir / "fake_gh.py")
        self.gh_record_file = self.temp_dir / "gh_calls.json"

        self.orig_env = os.environ.copy()
        os.environ["AGY_BIN"] = str(self.fake_agy)
        os.environ["CODING_COMPASS_TEST"] = "1"
        os.environ["AGY_TASK_GH"] = str(self.fake_gh)
        os.environ["FAKE_GH_RECORD_FILE"] = str(self.gh_record_file)
        os.environ.pop("AGY_TASK_RUN_ID", None)

        self.brief_file = self.cwd_dir / "brief.md"
        self.brief_file.write_text(
            "## Goal\nTest spec\n## Why\nTesting spec recording\n## Current state\nInit\n## Completion criteria\n- ok\n## Validation\nbreadth: smallest\n",
            encoding="utf-8",
        )

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.orig_env)
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def _get_gh_calls(self) -> list:
        if self.gh_record_file.exists():
            return json.loads(self.gh_record_file.read_text(encoding="utf-8"))
        return []

    def _run_cli(self, args: list[str]) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(AGY_TASK_PY)] + args,
            cwd=str(self.cwd_dir),
            capture_output=True,
            text=True,
            env=os.environ,
        )

    @slow
    def test_spec_found_via_subissue_parent(self):
        resp_file = self.temp_dir / "responses.json"
        resp_file.write_text(
            json.dumps({
                "101": {
                    "number": 101,
                    "title": "Sub-task for spec",
                    "parent": {"number": 50, "title": "Spec 50: Grand Design"},
                }
            }),
            encoding="utf-8",
        )
        os.environ["FAKE_GH_RESPONSES_FILE"] = str(resp_file)

        res = self._run_cli((spawn_cmd(
            id='spec-run-1',
            brief=self.brief_file,
            cwd=self.cwd_dir,
            runs_dir=self.runs_dir,
            ticket='myowner/myrepo#101',
            why='implementing spec sub-issue',
            no_guard=True,
            no_account_check=True,
        ))[2:])
        self.assertEqual(res.returncode, 0, f"Spawn failed: {res.stderr}")

        run_json = self.runs_dir / "spec-run-1" / "run.json"
        self.assertTrue(run_json.exists())
        data = json.loads(run_json.read_text(encoding="utf-8"))
        self.assertEqual(
            data.get("spec"),
            {"repo": "myowner/myrepo", "number": 50, "title": "Spec 50: Grand Design"},
        )

    @slow
    def test_spec_found_via_body_reference(self):
        resp_file = self.temp_dir / "responses.json"
        resp_file.write_text(
            json.dumps({
                "102": {
                    "number": 102,
                    "title": "Task 102",
                    "body": "Part of this system.\nSpec: #40\nDetails here.",
                },
                "40": {
                    "number": 40,
                    "title": "Spec 40: Auth Architecture",
                },
            }),
            encoding="utf-8",
        )
        os.environ["FAKE_GH_RESPONSES_FILE"] = str(resp_file)

        res = self._run_cli((spawn_cmd(
            id='spec-run-2',
            brief=self.brief_file,
            cwd=self.cwd_dir,
            runs_dir=self.runs_dir,
            ticket='myowner/myrepo#102',
            why='implementing spec from body reference',
            no_guard=True,
            no_account_check=True,
        ))[2:])
        self.assertEqual(res.returncode, 0, f"Spawn failed: {res.stderr}")

        run_json = self.runs_dir / "spec-run-2" / "run.json"
        data = json.loads(run_json.read_text(encoding="utf-8"))
        self.assertEqual(
            data.get("spec"),
            {"repo": "myowner/myrepo", "number": 40, "title": "Spec 40: Auth Architecture"},
        )

    @slow
    def test_spec_not_found_records_null(self):
        resp_file = self.temp_dir / "responses.json"
        resp_file.write_text(
            json.dumps({
                "103": {
                    "number": 103,
                    "title": "Standalone issue",
                    "body": "Just a bug fix without parent",
                }
            }),
            encoding="utf-8",
        )
        os.environ["FAKE_GH_RESPONSES_FILE"] = str(resp_file)

        res = self._run_cli((spawn_cmd(
            id='spec-run-3',
            brief=self.brief_file,
            cwd=self.cwd_dir,
            runs_dir=self.runs_dir,
            ticket='myowner/myrepo#103',
            why='fixing standalone bug',
            no_guard=True,
            no_account_check=True,
        ))[2:])
        self.assertEqual(res.returncode, 0, f"Spawn failed: {res.stderr}")

        run_json = self.runs_dir / "spec-run-3" / "run.json"
        data = json.loads(run_json.read_text(encoding="utf-8"))
        self.assertIn("spec", data)
        self.assertIsNone(data.get("spec"))

    @slow
    def test_spec_lookup_failure_warns_and_does_not_fail_spawn(self):
        os.environ["FAKE_GH_MODE"] = "fail"

        res = self._run_cli((spawn_cmd(
            id='spec-run-4',
            brief=self.brief_file,
            cwd=self.cwd_dir,
            runs_dir=self.runs_dir,
            ticket='myowner/myrepo#999',
            why='testing gh failure',
            no_guard=True,
            no_account_check=True,
        ))[2:])
        self.assertEqual(res.returncode, 0, f"Spawn must not fail on gh error: {res.stderr}")
        self.assertIn("Warning", res.stderr)

        run_json = self.runs_dir / "spec-run-4" / "run.json"
        data = json.loads(run_json.read_text(encoding="utf-8"))
        self.assertIsNone(data.get("spec"))

    @slow
    def test_spec_lookup_cached_on_second_call(self):
        resp_file = self.temp_dir / "responses.json"
        resp_file.write_text(
            json.dumps({
                "201": {
                    "number": 201,
                    "title": "Task 201",
                    "parent": {"number": 20, "title": "Spec 20"},
                }
            }),
            encoding="utf-8",
        )
        os.environ["FAKE_GH_RESPONSES_FILE"] = str(resp_file)

        # First call: calls gh
        res1 = self._run_cli((spawn_cmd(
            id='spec-run-c1',
            brief=self.brief_file,
            cwd=self.cwd_dir,
            runs_dir=self.runs_dir,
            ticket='myowner/cached-repo#201',
            why='first spawn call',
            no_guard=True,
            no_account_check=True,
        ))[2:])
        self.assertEqual(res1.returncode, 0)
        calls_after_1 = len(self._get_gh_calls())
        self.assertGreater(calls_after_1, 0)

        # Second call: uses cache, does NOT call gh again
        res2 = self._run_cli((spawn_cmd(
            id='spec-run-c2',
            brief=self.brief_file,
            cwd=self.cwd_dir,
            runs_dir=self.runs_dir,
            ticket='myowner/cached-repo#201',
            why='second spawn call with same ticket',
            no_guard=True,
            no_account_check=True,
        ))[2:])
        self.assertEqual(res2.returncode, 0)
        calls_after_2 = len(self._get_gh_calls())
        self.assertEqual(calls_after_1, calls_after_2, "Second call must be served from cache without calling gh")

        run_json2 = self.runs_dir / "spec-run-c2" / "run.json"
        data2 = json.loads(run_json2.read_text(encoding="utf-8"))
        self.assertEqual(data2.get("spec"), {"repo": "myowner/cached-repo", "number": 20, "title": "Spec 20"})

    @slow
    def test_under_coding_compass_test_no_gh_without_fake(self):
        os.environ.pop("AGY_TASK_GH", None)
        os.environ.pop("RUN_HISTORY_GH", None)
        os.environ.pop("FAKE_GH", None)

        res = self._run_cli((spawn_cmd(
            id='spec-run-no-fake',
            brief=self.brief_file,
            cwd=self.cwd_dir,
            runs_dir=self.runs_dir,
            ticket='myowner/myrepo#301',
            why='test without fake under test env',
            no_guard=True,
            no_account_check=True,
        ))[2:])
        self.assertEqual(res.returncode, 0)
        # Verify fake gh was never called
        self.assertEqual(len(self._get_gh_calls()), 0)


if __name__ == "__main__":
    unittest.main()
