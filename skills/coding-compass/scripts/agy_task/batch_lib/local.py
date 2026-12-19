"""Real git/spawn operations used by the batch scheduler."""

from pathlib import Path
import subprocess
import sys

from ..agent_config import load_agent_config, resolve_agent_model
from ..review_snapshot import build_review_snapshot, load_review_snapshot
from ..tickets import parse_ticket
from .. import batch_validation
from .errors import BatchError
from .local_review import LocalReviewMixin
from .local_validation import LocalValidationMixin
from .operations import BatchOperations
from .state import _safe_slug


class LocalOperations(LocalReviewMixin, LocalValidationMixin, BatchOperations):
    """Integration/task worktrees, agent spawning, reviews, and evidence."""

    def __init__(self, options, tickets, batch_id, state_file, worktree_root, runs_dir):
        self.options = options
        self.tickets = {ticket.id: ticket for ticket in tickets}
        self.batch_id = batch_id
        self.state_file = Path(state_file)
        self.state_dir = self.state_file.parent
        self.worktree_root = Path(worktree_root)
        self.runs_dir = Path(runs_dir)
        self.repo = Path(options.worktree).expanduser().resolve()
        self.script = Path(__file__).resolve().parent.parent.parent / "agy-task.py"
        self.records_dir = self.state_dir / "records"
        self.validation_root = self.state_dir / "validation"
        self.briefs_dir = self.state_dir / "briefs"
        self.worker_agent = ""
        self.worker_model = ""
        self.review_agent = ""
        self.review_model = ""
        self._review_lineups: dict[str, list[tuple[str, str]]] = {}
        self._review_snapshots: dict[str, dict] = {}
        self.effort = ""

    def _slug(self, text: str) -> str:
        return _safe_slug(text)

    def _run(self, argv: list[str], timeout: float | None = 120.0, cwd: Path | None = None) -> subprocess.CompletedProcess:
        return subprocess.run(
            argv,
            cwd=str(cwd) if cwd else None,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )

    def _git(self, *args: str) -> str:
        result = self._run(["git", "-C", str(self.repo), *args])
        if result.returncode != 0:
            raise BatchError(f"git {' '.join(args)} failed: {(result.stderr or result.stdout).strip()}")
        return result.stdout.strip()

    def _tail(self, result: subprocess.CompletedProcess, lines: int = 4) -> str:
        text = (result.stderr or "") + "\n" + (result.stdout or "")
        picked = [line for line in text.splitlines() if line.strip()][-lines:]
        return " / ".join(picked)

    def preflight(self) -> None:
        if not self.repo.is_dir():
            raise BatchError(f"Integration worktree not found: {self.repo}")
        into = (self.options.into or "").strip()
        if not into:
            raise BatchError("--into is required")
        if into.startswith("task/"):
            raise BatchError("--into cannot be a task/* branch")
        branch = self._git("branch", "--show-current")
        if branch != into:
            raise BatchError(f"Integration worktree is on '{branch}', expected '{into}'")
        if self._git("status", "--porcelain"):
            raise BatchError("Integration worktree must be clean")
        if self.options.max_parallel < 1:
            raise BatchError("--max-parallel must be at least 1")
        if not self.options.spec or not parse_ticket(self.options.spec):
            raise BatchError("--spec owner/repo#N is required to link every slice to the same issue")

        try:
            self.worker_agent, self.worker_model, worker_info = resolve_agent_model(
                self.options.agent, self.options.model
            )
            config = load_agent_config()
            roles = config["roles"]
            reviewer_agent, reviewer_model = roles["reviewer"].split("/", 1)
            self.review_agent, self.review_model, _ = resolve_agent_model(reviewer_agent, reviewer_model)
            self._review_lineups = {}
            self._review_snapshots = {}
            for risk_tier in ("high", "medium", "low", "structural"):
                snapshot = build_review_snapshot(
                    config, risk_tier, f"batch-{self.batch_id}-{risk_tier}"
                )
                seats: list[tuple[str, str]] = []
                for target in snapshot["ordered_lineup"]:
                    ag, mo = target.split("/", 1)
                    ag, mo, _ = resolve_agent_model(ag, mo)
                    seats.append((ag, mo))
                self._review_snapshots[risk_tier] = snapshot
                self._review_lineups[risk_tier] = seats
        except ValueError as exc:
            raise BatchError(str(exc))
        self.effort = worker_info.get("effort", "")

        try:
            batch_validation.ensure_disjoint(self.repo, self.worktree_root)
            batch_validation.ensure_disjoint(self.repo, self.state_dir)
        except batch_validation.ValidationError as exc:
            raise BatchError(str(exc))

    def _review_activity_id(self, ticket) -> str:
        risk_tier = getattr(ticket, "risk", None) or "medium"
        return f"batch-{self.batch_id}-{self._slug(ticket.id)}-{risk_tier}"

    def review_policy(self, ticket) -> dict:
        risk_tier = getattr(ticket, "risk", None) or "medium"
        activity_path = (
            self.runs_dir / "_review_activities" / f"{self._review_activity_id(ticket)}.json"
        )
        if activity_path.is_file():
            return load_review_snapshot(activity_path)
        return self._review_snapshots[risk_tier]

    def review_seats(self, ticket) -> list[tuple[str, str]]:
        risk_tier = getattr(ticket, "risk", None) or "medium"
        activity_path = (
            self.runs_dir / "_review_activities" / f"{self._review_activity_id(ticket)}.json"
        )
        if activity_path.is_file():
            snapshot = load_review_snapshot(activity_path)
            seats: list[tuple[str, str]] = []
            for target in snapshot["ordered_lineup"]:
                agent, model = target.split("/", 1)
                seats.append((agent, model))
            return seats
        if self._review_lineups:
            return list(self._review_lineups[risk_tier])
        return [(self.review_agent, self.review_model)] * ticket.reviewers

    def integration_head(self) -> str:
        return self._git("rev-parse", "HEAD")

    def ensure_worktree(self, ticket, sha: str) -> tuple[Path, str]:
        worktree = self.worktree_root / _safe_slug(ticket.id)
        branch = f"task/batch-{self.batch_id}-{_safe_slug(ticket.id)}"
        # A new state directory can request a different path for the same batch.
        # Reuse Git's registered location rather than checking out its branch twice.
        for record in self._git("worktree", "list", "--porcelain", "-z").split("\0\0"):
            fields = dict(line.split(" ", 1) for line in record.split("\0") if " " in line)
            if fields.get("branch") == f"refs/heads/{branch}":
                registered = Path(fields["worktree"])
                if registered.is_dir():
                    worktree = registered
                else:
                    # Remove only this missing registration, preserving its branch.
                    self._git("worktree", "remove", str(registered))
                break
        if worktree.exists():
            result = self._run(["git", "-C", str(worktree), "symbolic-ref", "--quiet", "HEAD"])
            if result.returncode != 0 or result.stdout.strip() != f"refs/heads/{branch}":
                raise BatchError(f"Existing task worktree is not on '{branch}': {worktree}")
            top = self._run(["git", "-C", str(worktree), "rev-parse", "--show-toplevel"])
            if top.returncode != 0 or Path(top.stdout.strip()).resolve() != worktree.resolve():
                raise BatchError(f"Existing task path is not a worktree root: {worktree}")
            return worktree, branch
        self.worktree_root.mkdir(parents=True, exist_ok=True)
        exists = self._run(["git", "-C", str(self.repo), "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"])
        if exists.returncode == 0:
            argv = ["git", "-C", str(self.repo), "worktree", "add", str(worktree), branch]
        else:
            argv = ["git", "-C", str(self.repo), "worktree", "add", "-b", branch, str(worktree), sha]
        result = self._run(argv)
        if result.returncode != 0:
            raise BatchError(f"Cannot create task worktree: {self._tail(result)}")
        return worktree, branch

    def spawn_worker(self, ticket, worktree: Path, branch: str, sha: str) -> str:
        run_id = f"batch-{self.batch_id}-{_safe_slug(ticket.id)}"
        if (self.runs_dir / run_id / "run.json").is_file():
            return run_id
        argv = [
            sys.executable,
            str(self.script),
            "spawn",
            "--id",
            run_id,
            "--brief",
            str(ticket.brief),
            "--cwd",
            str(worktree),
            "--why",
            f"batch {self.batch_id} ticket {ticket.id}",
            "--detach",
            "--agent",
            self.worker_agent,
            "--model",
            self.worker_model,
            "--runs-dir",
            str(self.runs_dir),
            "--group",
            "batch",
            "--task-role",
            "worker",
            "--ticket",
            self.options.spec,
        ]
        result = self._run(argv, timeout=180)
        if result.returncode != 0:
            raise BatchError(f"Cannot spawn ticket '{ticket.id}': {self._tail(result)}")
        return run_id
