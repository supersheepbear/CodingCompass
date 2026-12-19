"""Operations the batch scheduler needs; tests provide a fake implementation."""

from pathlib import Path


class BatchOperations:
    worker_agent = ""
    worker_model = ""
    review_agent = ""
    review_model = ""

    def preflight(self) -> None:
        pass

    def review_seats(self, ticket) -> list[tuple[str, str]]:
        return [(self.review_agent, self.review_model)] * ticket.reviewers

    def ensure_started(self, run_id: str) -> None:
        pass

    def integration_head(self) -> str:
        raise NotImplementedError

    def ensure_worktree(self, ticket, sha: str) -> tuple[Path, str]:
        raise NotImplementedError

    def spawn_worker(self, ticket, worktree: Path, branch: str, sha: str) -> str:
        raise NotImplementedError

    def spawn_review(self, ticket, index: int, round_no: int, base_sha: str, ticket_sha: str, integration_sha: str) -> str:
        raise NotImplementedError

    def resume_worker(self, ticket, run_id: str, brief: Path) -> None:
        raise NotImplementedError

    def wait_any(self, run_ids: list[str]) -> tuple[str, str]:
        raise NotImplementedError

    def run_result(self, run_id: str) -> dict:
        raise NotImplementedError

    def run_profile(self, run_id: str) -> str:
        return ""

    def can_spawn(self, agent: str, active: list[dict]) -> tuple[bool, str]:
        return True, ""

    def integrate(self, ticket) -> tuple[int, str, str]:
        raise NotImplementedError

    def validate(self, ticket, sha: str):
        raise NotImplementedError

    def release(self, sha: str):
        raise NotImplementedError
