"""Result objects emitted by frozen-SHA validation."""

from dataclasses import dataclass
from datetime import datetime, timezone


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class CommandResult:
    command: str
    exit_code: int
    log_path: str
    tail: str = ""

    @property
    def ok(self) -> bool:
        return self.exit_code == 0

    def as_dict(self) -> dict:
        return {
            "command": self.command,
            "exit_code": self.exit_code,
            "log": self.log_path,
            "tail": self.tail,
        }


@dataclass
class ValidationResult:
    sha: str
    kind: str
    status: str
    record_path: str | None = None
    worktree: str | None = None
    probe: CommandResult | None = None
    smoke: CommandResult | None = None
    reason: str = ""

    @property
    def ok(self) -> bool:
        return self.status == "PASS"

    @property
    def report_path(self) -> str | None:
        if self.smoke and not self.smoke.ok and self.smoke.log_path:
            return self.smoke.log_path
        if self.probe and not self.probe.ok and self.probe.log_path:
            return self.probe.log_path
        return self.record_path

    def as_dict(self) -> dict:
        return {
            "sha": self.sha,
            "kind": self.kind,
            "status": self.status,
            "record": self.record_path,
            "worktree": self.worktree,
            "probe": self.probe.as_dict() if self.probe else None,
            "smoke": self.smoke.as_dict() if self.smoke else None,
            "reason": self.reason,
            "created_at": _now(),
        }
