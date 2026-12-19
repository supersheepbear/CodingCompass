#!/usr/bin/env python3
"""Run full test suite for coding-compass with machine lock, real history guard, and record writing.

Only an unfiltered run over this tests directory is labelled FULL. -k, --pattern and
--start-directory runs are labelled PARTIAL, and an explicit --record-file is marked
as an override rather than full-suite evidence. The output counts skips by reason
from the actual result instead of treating them as covered.

Detection rule for real-history guard:
  1. Snapshot ~/.agent-runs before the run (path -> mtime_ns, size) and top-level directory names.
  2. During the run, AGY_TASK_RUNS_DIR points to an isolated temp folder (%TEMP%/compass-suite-runs-*)
     which get_default_runs_dir() in agy_task and run_history defaults respect.
  3. After the run, scan ~/.agent-runs for new or modified files. A change is flagged as a test leak ONLY if:
     - it appears in a directory created during the run whose run.json has a test-only ID/title or a
       cwd under %TEMP% (or whose directory name contains test markers like test/temp/fake/dummy/mock), OR
     - its content mentions the system %TEMP% directory path or test markers (dummy_guard, fake-agy,
       compass-suite-runs, compass-test).
  Normal activity from concurrent live worker sessions (real repos, non-temp cwds, timestamp run IDs,
  non-test content) is ignored and will never trigger false alarms.
"""

import argparse
import atexit
import contextlib
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time

# Ensure CODING_COMPASS_FAST is not set: full suite must run all tests
os.environ.pop("CODING_COMPASS_FAST", None)
os.environ["CODING_COMPASS_TEST"] = "1"
# Tests must not depend on the developer's ~/.codex/failover.toml; failover tests opt in with CODEX_FAILOVER=1.
os.environ["CODEX_FAILOVER"] = "0"
os.environ.setdefault("AGY_TASK_BRIEF_CHECK", "0")
os.environ.pop("AGY_TASK_RUN_ID", None)

TESTS_DIR = Path(__file__).resolve().parent
SCRIPTS_DIR = TESTS_DIR.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from suite_guard import (
    FullSuiteLock,
    LockHeldError,
    RealHistoryGuard,
    RealHistoryViolationError,
)
from run_fast import (
    DiscoveryProgram,
    format_selection_summary,
    format_slowest_tests,
)
from suite_skips import allowed_environment_skips
from agy_task.full_suite_reuse import reusable_record


def is_full_selection(start_dir: Path | str, is_filtered: bool) -> bool:
    """Full coverage requires the default tests directory and no filter."""
    return Path(start_dir).resolve() == TESTS_DIR.resolve() and not is_filtered


def get_git_commit_sha(cwd: Path | None = None) -> str:
    """Resolve current HEAD commit SHA."""
    proc = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=str(cwd or Path.cwd()),
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def get_record_path(
    cwd: Path | None = None,
    commit_sha: str | None = None,
    record_file: Path | str | None = None,
    record_dir: Path | str | None = None,
) -> Path:
    """Resolve record file destination according to ship contract."""
    if record_file:
        return Path(record_file).expanduser().resolve()

    root = cwd or Path.cwd()
    commit = commit_sha or get_git_commit_sha(root)

    if record_dir:
        base_dir = Path(record_dir).expanduser().resolve()
    else:
        proc = subprocess.run(
            ["git", "rev-parse", "--git-common-dir"],
            cwd=str(root),
            capture_output=True,
            text=True,
            check=True,
        )
        common_dir = Path(proc.stdout.strip())
        if not common_dir.is_absolute():
            common_dir = (root / common_dir).resolve()
        base_dir = common_dir / "compass" / "full-suite"

    return base_dir / f"{commit}.json"


def write_record_atomically(record_path: Path, data: dict):
    """Write test record atomically to avoid partial reads by ship."""
    record_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_file = record_path.with_suffix(f".tmp.{os.getpid()}")
    try:
        tmp_file.write_text(json.dumps(data, indent=2), encoding="utf-8")
        os.replace(tmp_file, record_path)
    finally:
        if tmp_file.exists():
            try:
                tmp_file.unlink()
            except Exception:
                pass


def run_full_suite(argv: list[str] | None = None, real_home: Path | None = None) -> int:
    """Execute full test suite under machine lock and history guard, writing record on finish."""
    if argv is None:
        argv = sys.argv

    # Strip only exact Compass names; unittest retains its own abbreviations
    # (notably --c/--catch and --l/--locals) and parses selection only once.
    parser = argparse.ArgumentParser(prog=argv[0], add_help=False, allow_abbrev=False)
    parser.add_argument("--no-wait", action="store_true")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--lock-path", "--record-lock-path", dest="lock_path", type=Path)
    parser.add_argument("--commit", "--record-commit", dest="commit")
    for option in ("record-file", "record-dir", "real-runs-dir"):
        parser.add_argument(f"--{option}", type=Path)
    compass, remaining = parser.parse_known_args(argv[1:])
    prog = DiscoveryProgram([argv[0], *remaining], TESTS_DIR)
    verbose = prog.verbosity > 1
    record_file = compass.record_file
    commit_sha = compass.commit
    is_filtered = bool(prog.testNamePatterns) or prog.pattern != "test_*.py"
    is_full_selection_run = is_full_selection(prog.start, is_filtered)

    try:
        dest_record_path = get_record_path(
            commit_sha=commit_sha,
            record_file=record_file,
            record_dir=compass.record_dir,
        )
    except Exception as e:
        sys.stderr.write(f"Failed resolving commit or record path: {e}\n")
        dest_record_path = None

    resolved_commit = commit_sha
    if not resolved_commit:
        try:
            resolved_commit = get_git_commit_sha()
        except Exception:
            resolved_commit = "unknown"
    head_commit = resolved_commit
    if commit_sha:
        try:
            head_commit = get_git_commit_sha()
        except Exception:
            head_commit = None

    if (is_full_selection_run and record_file is None and not compass.force
            and head_commit and resolved_commit == head_commit):
        reused = reusable_record(Path.cwd(), resolved_commit)
        if reused is not None:
            finished_at = reused["finished_at"]
            print(f"这个提交 {resolved_commit[:7]} 已在 {finished_at} 通过完整测试，直接复用；要重跑加 --force")
            return 0

    try:
        lock = FullSuiteLock(lock_path=compass.lock_path, no_wait=compass.no_wait)
        lock.acquire()
    except LockHeldError as e:
        sys.stderr.write(f"Refusing to run: {e}\n")
        return 1

    start_time = time.monotonic()
    violation_err = None
    real_runs_dir = compass.real_runs_dir
    if real_runs_dir is None and real_home is not None:
        real_runs_dir = real_home / ".agent-runs"

    try:
        with RealHistoryGuard(real_runs_dir=real_runs_dir):
            if verbose:
                prog.execute()
            else:
                buf_out, buf_err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(buf_out), contextlib.redirect_stderr(buf_err):
                    prog.execute()
    except RealHistoryViolationError as err:
        violation_err = err
        sys.stderr.write(f"\n{err}\n")
    finally:
        total_duration = time.monotonic() - start_time
        lock.release()

    result = getattr(prog, "result", None)
    tests_run = getattr(result, "testsRun", 0)
    failures = getattr(result, "failures", [])
    errors = getattr(result, "errors", [])
    skipped = getattr(result, "skipped", [])
    was_successful = (
        result.wasSuccessful() if result is not None else False
    )

    if violation_err is not None:
        was_successful = False

    if not verbose and result is not None:
        status_word = "OK" if was_successful else "FAILED"
        print(f"Ran {tests_run} tests in {total_duration:.3f}s (skipped={len(skipped)}) - {status_word}")
        if failures or errors:
            print(f"\n--- Failures ({len(failures)} failures, {len(errors)} errors) ---")
            for test, tb in failures + errors:
                tb_lines = [l for l in tb.strip().splitlines() if l.strip()]
                tail = "\n".join(tb_lines[-10:])
                print(f"\nFAIL: {test}\n{tail}")

        test_times = getattr(prog.result, "test_times", [])
        if test_times:
            print(format_slowest_tests(test_times, n=5))

    record_data = {
        "commit": resolved_commit,
        "ran": tests_run,
        "failures": len(failures),
        "errors": len(errors),
        "skipped": len(skipped),
        "allowed_skips": allowed_environment_skips(skipped),
        "ok": bool(was_successful),
        "finished_at": datetime.now(timezone.utc).isoformat(),
        "duration_s": round(total_duration, 3),
    }

    should_write_record = (
        is_full_selection_run
        or (record_file is not None and not is_filtered)
    )

    if result is not None:
        print(
            format_selection_summary(
                label=(
                    "FULL (unfiltered full-suite entry, record eligible)"
                    if is_full_selection_run
                    else "PARTIAL (filtered or alternate start directory; no full evidence)"
                ),
                start_dir=prog.start,
                pattern=prog.pattern,
                keywords=prog.testNamePatterns,
                excluded=(
                    "none known"
                    if is_full_selection_run
                    else "unselected by -k/pattern/start dir"
                ),
                skipped=skipped,
            )
        )

    if dest_record_path and should_write_record:
        try:
            write_record_atomically(dest_record_path, record_data)
            if is_full_selection_run:
                print(f"Full-suite record written to: {dest_record_path} (status: {'PASS' if was_successful else 'FAIL'})")
            else:
                print(
                    f"Record written to: {dest_record_path} "
                    "(explicit --record-file override; selection was partial, not full-suite evidence)"
                )
        except Exception as e:
            sys.stderr.write(f"Failed to write record {dest_record_path}: {e}\n")
            return 1
    elif not should_write_record:
        print("Partial or filtered test run; full-suite record was not written.")

    return 0 if was_successful else 1


def isolate_test_home() -> Path:
    """Point HOME at an empty temp dir and return the original home for the real-history guard."""
    original_home = Path.home()
    temp_home = Path(tempfile.mkdtemp(prefix="compass-suite-home-"))
    gitconfig = original_home / ".gitconfig"
    if gitconfig.is_file():
        shutil.copy2(gitconfig, temp_home / ".gitconfig")
    os.environ.setdefault("UV_CACHE_DIR", str(original_home / ".cache" / "uv"))
    os.environ.setdefault("XDG_CACHE_HOME", str(original_home / ".cache"))
    os.environ["HOME"] = str(temp_home)
    os.environ["USERPROFILE"] = str(temp_home)
    atexit.register(shutil.rmtree, temp_home, ignore_errors=True)
    return original_home


def main():
    original_home = isolate_test_home()
    sys.exit(run_full_suite(real_home=original_home))


if __name__ == "__main__":
    main()
