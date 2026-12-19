"""Shared fakes and manifest builders for batch tests (not discovered)."""

import json
from pathlib import Path
import sys

TESTS_DIR = Path(__file__).resolve().parent
SCRIPTS_DIR = TESTS_DIR.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from agy_task.batch import BatchOperations, BatchOptions  # noqa: E402
from agy_task.batch_validation import ValidationResult  # noqa: E402


def _brief(path: Path, ticket_id: str, files: list[str], deps: list[str] | None = None) -> None:
    path.write_text(
        "\n".join(
            [
                f"# {ticket_id}",
                "deps: " + ", ".join(deps or []),
                "files: " + ", ".join(files),
                "## Goal",
                f"Implement {ticket_id}",
                "## Why",
                "Batch test",
                "## Current state",
                "Baseline: abcdef0",
                "## Completion criteria",
                "- Done",
                "## Validation",
                "breadth: smallest",
                "",
            ]
        ),
        encoding="utf-8",
    )


def _manifest(root: Path, specs: list[dict]) -> Path:
    entries = []
    for spec in specs:
        ticket_id = spec["id"]
        brief = root / f"{ticket_id}.md"
        _brief(brief, ticket_id, spec.get("files", [f"{ticket_id}.py"]), spec.get("deps"))
        entries.append(
            {
                "id": ticket_id,
                "title": spec.get("title", f"Ticket {ticket_id}"),
                "brief": brief.name,
                "deps": spec.get("deps", []),
                "reviewers": spec.get("reviewers", 1),
            }
        )
    path = root / "manifest.json"
    path.write_text(json.dumps(entries), encoding="utf-8")
    return path


def _options(root: Path, manifest: Path, **kwargs) -> BatchOptions:
    values = dict(
        manifest=manifest,
        worktree=root / "integration",
        into="compass/v6-b5",
        spec="fake/repo#1",
        state_file=root / "state.json",
        worktree_root=root / "worktrees",
        runs_dir=root / "runs",
    )
    values.update(kwargs)
    return BatchOptions(**values)


class FakeOps(BatchOperations):
    worker_agent = "codex"
    worker_model = "model-a"
    review_agent = "codex"
    review_model = "model-a"

    def __init__(self, root: Path, max_agent: int = 6, max_profile: int = 2):
        self.root = root
        self.max_agent = max_agent
        self.max_profile = max_profile
        self.calls = []
        self.head = "int-0"
        self.integrations = 0
        self.releases = 0
        self.resumes = 0
        self.results = {}
        self.profiles = {}
        self.validation_failures = {}
        self.validate_active = []
        self.max_active = 0
        self.last_wait_active = 0
        self._worker_profile = 0
        self.release_fail = False
        self.raise_on_wait = None
        self.review_response = "VERDICT: PASS"

    def integration_head(self):
        return self.head

    def ensure_worktree(self, ticket, sha):
        self.calls.append(("worktree", ticket.id, sha))
        return self.root / "worktrees" / ticket.id, f"task/{ticket.id}"

    def spawn_worker(self, ticket, worktree, branch, sha):
        attempts = len([c for c in self.calls if c[0] == "spawn_worker" and c[1] == ticket.id])
        run_id = f"{ticket.id}-worker-{attempts + 1}"
        self.calls.append(("spawn_worker", ticket.id))
        self.profiles[run_id] = f"w{self._worker_profile % 2}"
        self._worker_profile += 1
        self.results[run_id] = {
            "status": "SUCCESS",
            "auto_commit": f"tip-{ticket.id}-{attempts + 1}",
            "response": "done",
            "report": f"{run_id}.json",
        }
        return run_id

    def spawn_review(self, ticket, index, round_no, base_sha, ticket_sha, integration_sha):
        run_id = f"{ticket.id}-review-{round_no}-{index}"
        self.calls.append(("spawn_review", ticket.id, index))
        self.profiles[run_id] = f"r{index}"
        self.results[run_id] = {
            "status": "SUCCESS",
            "response": self.review_response,
            "head_sha": integration_sha,
            "report": f"{run_id}.json",
        }
        return run_id

    def resume_worker(self, ticket, run_id, brief):
        self.resumes += 1
        self.calls.append(("resume", ticket.id, str(brief)))
        self.results[run_id] = {
            "status": "SUCCESS",
            "auto_commit": f"tip-repair-{ticket.id}-{self.resumes}",
            "response": "fixed",
            "report": f"{run_id}-repair.json",
        }

    def wait_any(self, run_ids):
        if self.raise_on_wait:
            raise RuntimeError(self.raise_on_wait)
        self.last_wait_active = len(run_ids)
        self.max_active = max(self.max_active, len(run_ids))
        run_id = run_ids[0]
        self.calls.append(("wait", run_id, len(run_ids)))
        return run_id, "SUCCESS"

    def run_result(self, run_id):
        return self.results.get(run_id, {"status": "SUCCESS", "report": run_id})

    def run_profile(self, run_id):
        return self.profiles.get(run_id, "")

    def can_spawn(self, agent, active):
        same = [entry for entry in active if entry.get("agent") == agent]
        if len(same) >= self.max_agent:
            return False, f"agent {agent} at cap"
        if agent == "codex":
            counts = {}
            for entry in same:
                profile = entry.get("profile") or ""
                counts[profile] = counts.get(profile, 0) + 1
            if counts and min(counts.values()) >= self.max_profile:
                return False, "profiles at cap"
        return True, ""

    def integrate(self, ticket):
        self.calls.append(("integrate", ticket.id))
        self.integrations += 1
        self.head = f"int-{self.integrations}"
        return 0, self.head, f"base-{ticket.id}"

    def validate(self, ticket, sha):
        self.calls.append(("validate", ticket.id, sha))
        self.validate_active.append(max(0, self.last_wait_active - 1))
        remaining = self.validation_failures.get(ticket.id, 0)
        if remaining:
            self.validation_failures[ticket.id] = remaining - 1
            return ValidationResult(
                sha=sha,
                kind=f"ticket-{ticket.id}",
                status="FAIL",
                record_path=f"{ticket.id}-{sha}-fail.json",
                reason="probe failed",
            )
        return ValidationResult(
            sha=sha,
            kind=f"ticket-{ticket.id}",
            status="PASS",
            record_path=f"{ticket.id}-{sha}-pass.json",
        )

    def release(self, sha):
        self.calls.append(("release", sha))
        self.releases += 1
        status = "FAIL" if self.release_fail else "PASS"
        return ValidationResult(sha=sha, kind="release", status=status, record_path=f"{sha}-release.json")
