"""Entry point for a resumable batch manifest."""

from pathlib import Path
import hashlib

from ..run_folders import get_default_runs_dir
from .errors import BatchError, ManifestError
from .local import LocalOperations
from .manifest import BatchOptions, DEFAULT_MAX_PARALLEL, load_manifest, validate_manifest
from .operations import BatchOperations
from .scheduler import BatchOrchestrator
from .state import BatchState, format_summary


DEFAULT_FULL_TEST_CMD = "python skills/coding-compass/tests/run_full.py"


def run_batch(options: BatchOptions, ops: BatchOperations | None = None) -> tuple[int, str]:
    manifest = Path(options.manifest).expanduser().resolve()
    tickets = load_manifest(manifest)
    manifest_bytes = manifest.read_bytes()
    manifest_sha = hashlib.sha256(manifest_bytes).hexdigest()
    errors = validate_manifest(tickets)
    if errors:
        raise ManifestError(errors)

    worktree = Path(options.worktree).expanduser().resolve()
    into = (options.into or "").strip()
    runs_dir = Path(options.runs_dir or get_default_runs_dir()).expanduser().resolve()
    batch_id = hashlib.sha1((manifest_sha + str(worktree)).encode("utf-8")).hexdigest()[:8]
    state_file = (
        Path(options.state_file).expanduser().resolve()
        if options.state_file
        else runs_dir / "_batch" / batch_id / "state.json"
    )
    worktree_root = (
        Path(options.worktree_root).expanduser().resolve()
        if options.worktree_root
        else state_file.parent / "worktrees"
    )
    options.worktree = worktree
    options.into = into
    options.runs_dir = runs_dir
    options.state_file = state_file
    options.worktree_root = worktree_root

    if ops is None:
        ops = LocalOperations(options, tickets, batch_id, state_file, worktree_root, runs_dir)
    ops.preflight()
    for ticket in tickets:
        needed = len(ops.review_seats(ticket))
        if needed > options.max_parallel:
            raise BatchError(
                f"ticket {ticket.id}: review needs {needed} concurrent seats, above "
                f"--max-parallel {options.max_parallel}; raise --max-parallel to at least {needed}"
            )
    state = BatchState.load_or_init(state_file, manifest, manifest_sha, tickets, worktree, into)
    orchestrator = BatchOrchestrator(options, tickets, state, ops)
    code = orchestrator.run()
    return code, format_summary(state)
