"""Run probe/smoke and the final full test on a frozen SHA."""

from pathlib import Path

from .evidence import _write_record, evidence_path, load_evidence
from .models import ValidationResult
from .worktree import (
    _cleanup_worktree,
    _run_command,
    _validation_env,
    _venv,
    ensure_disjoint,
    freeze_worktree,
    resolve_sha,
    restore_writable,
)


def validate_frozen(
    repo: Path,
    sha: str,
    *,
    records_dir: Path,
    kind: str,
    root: Path,
    probe_cmd: str | None = None,
    smoke_cmd: str | None = None,
    timeout: float | None = None,
    keep_worktree: bool = False,
) -> ValidationResult:
    """Run probe then smoke in a detached, read-only worktree and save same-SHA evidence."""
    repo = Path(repo).expanduser().resolve()
    full = resolve_sha(repo, sha)
    worktree, tmp_dir, cache_dir = _venv(repo, full, root)
    ensure_disjoint(repo, worktree)
    result = ValidationResult(sha=full, kind=kind, status="PASS", worktree=str(worktree))
    try:
        freeze_worktree(repo, full, worktree)
        env = _validation_env(tmp_dir, cache_dir)
        if probe_cmd:
            result.probe = _run_command(
                probe_cmd,
                worktree,
                Path(records_dir) / f"{full}-{kind}-probe.log".replace("/", "-"),
                env,
                timeout,
            )
            if not result.probe.ok:
                result.status = "FAIL"
                result.reason = "probe failed"
                return result
        if smoke_cmd:
            result.smoke = _run_command(
                smoke_cmd,
                worktree,
                Path(records_dir) / f"{full}-{kind}-smoke.log".replace("/", "-"),
                env,
                timeout,
            )
            if not result.smoke.ok:
                result.status = "FAIL"
                result.reason = "smoke failed"
        return result
    except Exception as exc:
        result.status = "FAIL"
        result.reason = str(exc)
        return result
    finally:
        if not keep_worktree:
            _cleanup_worktree(repo, worktree)
        else:
            restore_writable(worktree)
        result.record_path = str(_write_record(Path(records_dir), result).resolve())


def release_once(
    repo: Path,
    sha: str,
    *,
    records_dir: Path,
    root: Path,
    full_test_cmd: str,
    timeout: float | None = None,
) -> ValidationResult:
    """Run the final full test at most once per SHA; a failed SHA needs a new commit."""
    full = resolve_sha(Path(repo), sha)
    data = load_evidence(Path(records_dir), full, "release")
    if data is not None:
        return ValidationResult(
            sha=data.get("sha", full),
            kind="release",
            status=data.get("status", "FAIL"),
            record_path=str(evidence_path(Path(records_dir), full, "release")),
            worktree=data.get("worktree"),
            reason=data.get("reason", "existing release evidence"),
        )
    return validate_frozen(
        repo,
        full,
        records_dir=Path(records_dir),
        kind="release",
        root=root,
        probe_cmd=full_test_cmd,
        timeout=timeout,
    )
