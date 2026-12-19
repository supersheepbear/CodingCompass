"""Batch scheduling package: manifest gates, operations, orchestration, validation."""

from .errors import BatchError, ManifestError
from .manifest import (
    BatchOptions,
    Ticket,
    load_manifest,
    parse_files_from_brief,
    validate_manifest,
)
from .review import review_verdict
from .state import MAX_SUMMARY_LINES, BatchState, format_summary
from .operations import BatchOperations
from .local import LocalOperations
from .scheduler import BatchOrchestrator
from .run import DEFAULT_FULL_TEST_CMD, DEFAULT_MAX_PARALLEL, run_batch

__all__ = [
    "BatchError",
    "BatchOperations",
    "BatchOptions",
    "BatchOrchestrator",
    "BatchState",
    "DEFAULT_FULL_TEST_CMD",
    "DEFAULT_MAX_PARALLEL",
    "LocalOperations",
    "MAX_SUMMARY_LINES",
    "ManifestError",
    "Ticket",
    "format_summary",
    "load_manifest",
    "parse_files_from_brief",
    "review_verdict",
    "run_batch",
    "validate_manifest",
]
