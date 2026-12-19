"""Compatibility surface for the split batch validation package."""

from .batch_validation_lib import (  # noqa: F401
    CommandResult,
    ValidationError,
    ValidationResult,
    ensure_disjoint,
    evidence_allows,
    evidence_path,
    find_record_for_sha,
    freeze_worktree,
    git_head,
    load_evidence,
    make_read_only,
    release_once,
    resolve_sha,
    restore_writable,
    validate_frozen,
)
