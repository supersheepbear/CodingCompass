"""Frozen-SHA validation package."""

from .evidence import (
    _write_record,
    evidence_allows,
    evidence_path,
    find_record_for_sha,
    load_evidence,
)
from .models import CommandResult, ValidationResult
from .runner import release_once, validate_frozen
from .worktree import (
    ValidationError,
    _cleanup_worktree,
    _git,
    _run_command,
    _validation_env,
    _venv,
    ensure_disjoint,
    freeze_worktree,
    git_head,
    make_read_only,
    resolve_sha,
    restore_writable,
)

__all__ = [
    "CommandResult",
    "ValidationError",
    "ValidationResult",
    "ensure_disjoint",
    "evidence_allows",
    "evidence_path",
    "find_record_for_sha",
    "freeze_worktree",
    "git_head",
    "load_evidence",
    "make_read_only",
    "release_once",
    "resolve_sha",
    "restore_writable",
    "validate_frozen",
]
