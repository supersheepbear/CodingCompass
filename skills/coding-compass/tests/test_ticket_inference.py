import importlib.util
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

spec_task = importlib.util.spec_from_file_location("agy_task", SCRIPTS_DIR / "agy-task.py")
agy_task = importlib.util.module_from_spec(spec_task)
spec_task.loader.exec_module(agy_task)

try:
    from .helpers_run_history import create_fake_agy, slow
except ImportError:
    from helpers_run_history import create_fake_agy, slow


@slow
class TestTicketInference(unittest.TestCase):
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_ticket_inf_"))
        self.runs_dir = self.temp_dir / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.claude_dir = self.temp_dir / "claude_projects"
        self.claude_dir.mkdir(parents=True, exist_ok=True)
        self.workspace = self.temp_dir / "workspace"
        self.workspace.mkdir(parents=True, exist_ok=True)

        if hasattr(run_history, "_GIT_REMOTE_REPO_CACHE"):
            run_history._GIT_REMOTE_REPO_CACHE.clear()

        self.fake_agy = create_fake_agy(self.temp_dir / "fake_agy.py")
        self.orig_env = os.environ.copy()
        os.environ.pop("CLAUDE_CODE_SESSION_ID", None)
        os.environ.pop("AGY_TASK_RUN_ID", None)
        os.environ["AGY_BIN"] = str(self.fake_agy)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.orig_env)
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def _spawn_run(self, run_id: str, title: str = None, ticket: str = None, cwd: str = None):
        target_cwd = cwd or str(self.workspace)
        brief_file = self.temp_dir / f"{run_id}_brief.md"
        brief_file.write_text(f"Brief for {run_id}", encoding="utf-8")

        class Args:
            agent = "agy"
            pass

        a = Args()
        a.id = run_id
        a.brief = str(brief_file)
        a.cwd = target_cwd
        a.parent = None
        a.title = title or f"Title {run_id}"
        a.timeout = None
        a.json_schema = None
        a.runs_dir = str(self.runs_dir)
        a.guard = False
        a.events = None
        a.ticket = [ticket] if ticket else []
        a.why = f"spawn {run_id}"
        a.group = "smoke"

        with self.assertRaises(SystemExit) as cm:
            agy_task.cmd_spawn(a)
        self.assertEqual(cm.exception.code, 0)

    def _init_git_repo_with_remote(self, repo_dir: Path, remote_url: str):
        repo_dir.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "-C", str(repo_dir), "init"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(repo_dir), "remote", "add", "origin", remote_url], check=True, capture_output=True)

    def _write_ticket_cache(self, repo: str, tickets: list):
        owner, name = repo.split("/", 1)
        cache_dir = self.runs_dir / "_tickets"
        cache_dir.mkdir(parents=True, exist_ok=True)
        cache_file = cache_dir / f"{owner}__{name}.json"
        data = {"repo": repo, "synced_at": "2026-10-17T12:00:00Z", "tickets": tickets}
        cache_file.write_text(json.dumps(data, indent=2), encoding="utf-8")

    def test_parse_github_remote_patterns(self):
        self.assertTrue(hasattr(run_history, "parse_github_remote"), "run_history must define parse_github_remote")
        self.assertEqual(run_history.parse_github_remote("https://github.com/supersheepbear/SampleRepo.git"), "supersheepbear/SampleRepo")
        self.assertEqual(run_history.parse_github_remote("https://github.com/supersheepbear/SampleRepo"), "supersheepbear/SampleRepo")
        self.assertEqual(run_history.parse_github_remote("git@github.com:supersheepbear/SampleRepo.git"), "supersheepbear/SampleRepo")
        self.assertEqual(run_history.parse_github_remote("git@github.com:supersheepbear/SampleRepo"), "supersheepbear/SampleRepo")
        self.assertEqual(run_history.parse_github_remote("ssh://git@github.com/supersheepbear/SampleRepo.git"), "supersheepbear/SampleRepo")
        self.assertEqual(run_history.parse_github_remote("https://x-access-token:ghp_secret@github.com/org-name/repo_name.git"), "org-name/repo_name")
        self.assertIsNone(run_history.parse_github_remote("https://gitlab.com/supersheepbear/SampleRepo.git"))
        self.assertIsNone(run_history.parse_github_remote("git@bitbucket.org:user/repo.git"))
        self.assertIsNone(run_history.parse_github_remote("/local/path/to/repo.git"))
        multi = "https://github.com/org1/repo1.git\nhttps://github.com/org2/repo2.git"
        self.assertIsNone(run_history.parse_github_remote(multi))

    def test_inference_path_a_recorded_repo(self):
        deleted_cwd = self.temp_dir / "deleted_worktree_path_a"
        run_folder = self.runs_dir / "run-path-a"
        run_folder.mkdir(parents=True, exist_ok=True)
        run_json = {
            "run_id": "run-path-a",
            "title": "Turn timing #11",
            "cwd": str(deleted_cwd),
            "project": str(deleted_cwd),
            "repo": "supersheepbear/SampleRepo",
            "ticket_links": [],
        }
        (run_folder / "run.json").write_text(json.dumps(run_json), encoding="utf-8")

        parsed = run_history.parse_worker_run(run_folder)
        self.assertIsNotNone(parsed)
        links = parsed.get("ticket_links", [])
        self.assertEqual(len(links), 1)
        self.assertEqual(links[0], {"repo": "supersheepbear/SampleRepo", "number": 11, "source": "inferred", "inferred_by": "recorded_repo"})

    def test_inference_path_b_git_remote(self):
        repo_dir = self.temp_dir / "git_repo_infer"
        self._init_git_repo_with_remote(repo_dir, "https://github.com/supersheepbear/SampleRepo.git")

        run_folder = self.runs_dir / "run-infer-b"
        run_folder.mkdir(parents=True, exist_ok=True)
        run_json = {
            "run_id": "run-infer-b",
            "title": "Implement feature (#18)",
            "cwd": str(repo_dir),
            "project": str(repo_dir),
            "repo": None,
            "ticket_links": [],
        }
        (run_folder / "run.json").write_text(json.dumps(run_json), encoding="utf-8")

        parsed = run_history.parse_worker_run(run_folder)
        self.assertIsNotNone(parsed)
        links = parsed.get("ticket_links", [])
        self.assertEqual(len(links), 1)
        self.assertEqual(links[0], {"repo": "supersheepbear/SampleRepo", "number": 18, "source": "inferred", "inferred_by": "git_remote"})

    def test_inference_path_c_unique_cache(self):
        deleted_cwd = self.temp_dir / "deleted_worktree_path_c"
        self._write_ticket_cache("supersheepbear/SampleRepo", [{"number": 18, "title": "Ticket 18", "state": "open"}])

        run_folder = self.runs_dir / "run-path-c"
        run_folder.mkdir(parents=True, exist_ok=True)
        run_json = {
            "run_id": "run-path-c",
            "title": "Fix issue #18",
            "cwd": str(deleted_cwd),
            "project": str(deleted_cwd),
            "repo": None,
            "ticket_links": [],
        }
        (run_folder / "run.json").write_text(json.dumps(run_json), encoding="utf-8")

        parsed = run_history.parse_worker_run(run_folder)
        self.assertIsNotNone(parsed)
        links = parsed.get("ticket_links", [])
        self.assertEqual(len(links), 1)
        self.assertEqual(links[0], {"repo": "supersheepbear/SampleRepo", "number": 18, "source": "inferred", "inferred_by": "unique_cache"})

    def test_inference_path_c_ambiguous_two_caches_yields_none(self):
        deleted_cwd = self.temp_dir / "deleted_worktree_multi_cache"
        self._write_ticket_cache("repoA/Skills", [{"number": 18, "title": "Ticket 18 in A", "state": "open"}])
        self._write_ticket_cache("repoB/Tools", [{"number": 18, "title": "Ticket 18 in B", "state": "open"}])

        run_folder = self.runs_dir / "run-ambiguous-cache"
        run_folder.mkdir(parents=True, exist_ok=True)
        run_json = {
            "run_id": "run-ambiguous-cache",
            "title": "Fix issue #18",
            "cwd": str(deleted_cwd),
            "project": str(deleted_cwd),
            "repo": None,
            "ticket_links": [],
        }
        (run_folder / "run.json").write_text(json.dumps(run_json), encoding="utf-8")

        parsed = run_history.parse_worker_run(run_folder)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed.get("ticket_links", []), [])

    def test_agy_task_spawn_and_resume_repo_field(self):
        repo_dir = self.temp_dir / "git_repo_for_spawn"
        self._init_git_repo_with_remote(repo_dir, "git@github.com:test-org/test-repo.git")

        self._spawn_run("run-spawn-repo", title="Spawn run", cwd=str(repo_dir))
        run_json_path = self.runs_dir / "run-spawn-repo" / "run.json"
        self.assertTrue(run_json_path.exists())
        data = json.loads(run_json_path.read_text(encoding="utf-8"))
        self.assertEqual(data.get("repo"), "test-org/test-repo")

        no_git_dir = self.temp_dir / "no_git_workspace"
        no_git_dir.mkdir(parents=True, exist_ok=True)
        self._spawn_run("run-no-git-repo", title="No git run", cwd=str(no_git_dir))
        data_no_git = json.loads((self.runs_dir / "run-no-git-repo" / "run.json").read_text(encoding="utf-8"))
        self.assertIsNone(data_no_git.get("repo"))

        class ResumeArgs:
            pass
        r_args = ResumeArgs()
        r_args.id = "run-spawn-repo"
        r_args.prompt = "resume prompt"
        r_args.cwd = None
        r_args.timeout = None
        r_args.json_schema = None
        r_args.runs_dir = str(self.runs_dir)
        r_args.guard = False
        r_args.events = None
        r_args.why = "resume test"

        with self.assertRaises(SystemExit) as cm:
            agy_task.cmd_resume(r_args)
        self.assertEqual(cm.exception.code, 0)

        data_after_resume = json.loads(run_json_path.read_text(encoding="utf-8"))
        self.assertEqual(data_after_resume.get("repo"), "test-org/test-repo")

    def test_inference_no_remote_or_non_github(self):
        no_remote_dir = self.temp_dir / "no_remote"
        no_remote_dir.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "-C", str(no_remote_dir), "init"], check=True, capture_output=True)

        self._spawn_run("run-no-remote", title="Fix issue #18", cwd=str(no_remote_dir))
        parsed = run_history.parse_worker_run(self.runs_dir / "run-no-remote")
        self.assertEqual(parsed.get("ticket_links", []), [])

        gitlab_dir = self.temp_dir / "gitlab_repo"
        self._init_git_repo_with_remote(gitlab_dir, "https://gitlab.com/owner/repo.git")

        self._spawn_run("run-gitlab", title="Fix issue #18", cwd=str(gitlab_dir))
        parsed_gl = run_history.parse_worker_run(self.runs_dir / "run-gitlab")
        self.assertEqual(parsed_gl.get("ticket_links", []), [])

    def test_inference_ambiguous_numbers_yields_none(self):
        repo_dir = self.temp_dir / "git_repo_multi_num"
        self._init_git_repo_with_remote(repo_dir, "https://github.com/supersheepbear/SampleRepo.git")

        self._spawn_run("run-multi-num", title="Address #18 and #19 together", cwd=str(repo_dir))
        parsed = run_history.parse_worker_run(self.runs_dir / "run-multi-num")
        self.assertEqual(parsed.get("ticket_links", []), [])

    def test_explicit_links_win_over_inference(self):
        repo_dir = self.temp_dir / "git_repo_explicit_wins"
        self._init_git_repo_with_remote(repo_dir, "https://github.com/supersheepbear/SampleRepo.git")

        self._spawn_run("run-explicit-wins", title="Implement #18", ticket="supersheepbear/SampleRepo#16", cwd=str(repo_dir))
        parsed = run_history.parse_worker_run(self.runs_dir / "run-explicit-wins")
        links = parsed.get("ticket_links", [])
        self.assertEqual(len(links), 1)
        self.assertEqual(links[0]["number"], 16)
        self.assertEqual(links[0]["source"], "explicit")


if __name__ == "__main__":
    unittest.main()
