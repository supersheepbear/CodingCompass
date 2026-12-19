"""Shared git fixtures for batch validation tests (not discovered)."""

import os
from pathlib import Path
import shlex
import stat
import subprocess
import sys
import tempfile
import unittest

TESTS_DIR = Path(__file__).resolve().parent
SCRIPTS_DIR = TESTS_DIR.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from agy_task.batch import BatchOperations  # noqa: E402
from agy_task.batch_validation import release_once, validate_frozen  # noqa: E402


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def _py_cmd(code: str) -> str:
    if os.name == "nt":
        return subprocess.list2cmdline([sys.executable, "-c", code])
    return f"{shlex.quote(sys.executable)} -c {shlex.quote(code)}"


def _counter_code(path: Path, exit_code: int = 0) -> str:
    return (
        "import pathlib,sys; "
        f"p=pathlib.Path({str(path)!r}); "
        "p.write_text(str(int(p.read_text())+1) if p.exists() else '1'); "
        f"sys.exit({exit_code})"
    )


class RepoCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="test_batch_validation_")
        self.root = Path(self.tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        _git(self.repo, "init", "-b", "main")
        _git(self.repo, "config", "user.email", "test@example.com")
        _git(self.repo, "config", "user.name", "Test")
        (self.repo / "f.txt").write_text("one\n", encoding="utf-8")
        _git(self.repo, "add", "f.txt")
        _git(self.repo, "commit", "-m", "one")

    def tearDown(self):
        for path in self.root.rglob("*"):
            try:
                path.chmod(path.stat().st_mode | stat.S_IWUSR)
            except OSError:
                pass
        self.tmp.cleanup()

    def commit(self, text: str) -> str:
        (self.repo / "f.txt").write_text(text, encoding="utf-8")
        _git(self.repo, "add", "f.txt")
        _git(self.repo, "commit", "-m", text.strip())
        return _git(self.repo, "rev-parse", "HEAD").stdout.strip()


class GitFakeOps(BatchOperations):
    worker_agent = "codex"
    worker_model = "model-a"
    review_agent = "codex"
    review_model = "model-a"

    def __init__(self, repo: Path, root: Path):
        self.repo = repo
        self.root = root
        self.records = root / "records"
        self.validation_root = root / "validation"
        self.results = {}
        self.profiles = {}
        self.branches = {}
        self.calls = []

    def preflight(self):
        pass

    def integration_head(self):
        return _git(self.repo, "rev-parse", "HEAD").stdout.strip()

    def ensure_worktree(self, ticket, sha):
        worktree = self.root / "worktrees" / ticket.id
        branch = f"task/{ticket.id}"
        _git(self.repo, "worktree", "add", "-b", branch, str(worktree), sha)
        self.branches[ticket.id] = branch
        return worktree, branch

    def spawn_worker(self, ticket, worktree, branch, sha):
        run_id = f"{ticket.id}-worker"
        (worktree / f"{ticket.id}.txt").write_text(ticket.id, encoding="utf-8")
        _git(worktree, "add", "-A")
        _git(worktree, "commit", "-m", f"ticket {ticket.id}")
        self.results[run_id] = {
            "status": "SUCCESS",
            "auto_commit": _git(worktree, "rev-parse", "HEAD").stdout.strip(),
            "response": "done",
            "report": f"{run_id}.json",
        }
        self.calls.append(("spawn_worker", ticket.id))
        return run_id

    def spawn_review(self, ticket, index, round_no, base_sha, ticket_sha, integration_sha):
        run_id = f"{ticket.id}-review-{round_no}-{index}"
        self.profiles[run_id] = f"p{index}"
        self.results[run_id] = {
            "status": "SUCCESS",
            "response": "VERDICT: PASS",
            "head_sha": integration_sha,
            "report": f"{run_id}.json",
        }
        self.calls.append(("spawn_review", ticket.id, index))
        return run_id

    def resume_worker(self, ticket, run_id, brief):
        raise AssertionError("smoke repo must not need a repair")

    def wait_any(self, run_ids):
        self.calls.append(("wait", run_ids[0]))
        return run_ids[0], "SUCCESS"

    def run_result(self, run_id):
        return self.results[run_id]

    def run_profile(self, run_id):
        return self.profiles.get(run_id, "")

    def can_spawn(self, agent, active):
        return True, ""

    def integrate(self, ticket):
        branch = self.branches[ticket.id]
        base = _git(self.repo, "merge-base", branch, "HEAD").stdout.strip()
        _git(self.repo, "merge", "--no-ff", "-m", f"merge {branch}", branch)
        self.calls.append(("integrate", ticket.id))
        return 0, self.integration_head(), base

    def validate(self, ticket, sha):
        return validate_frozen(
            self.repo,
            sha,
            records_dir=self.records,
            kind=f"ticket-{ticket.id}",
            root=self.validation_root,
            probe_cmd=_py_cmd("print('probe')"),
            smoke_cmd=_py_cmd("print('smoke')"),
        )

    def release(self, sha):
        return release_once(
            self.repo,
            sha,
            records_dir=self.records,
            root=self.validation_root,
            full_test_cmd=_py_cmd("print('full')"),
        )
