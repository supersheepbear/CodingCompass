#!/usr/bin/env python3
"""Run fast test set for coding-compass, skipping tests marked @slow.

The output labels the run partial: it lists the start directory, discovery
pattern, -k filters and the excluded @slow category, and counts skips by reason
from the actual result. A fast run is never full coverage.
"""

import os
from pathlib import Path
import sys
import time
import unittest

# CODING_COMPASS_FAST is set in main() only: importing this module (test_fast_set does)
# must not make the full suite skip @slow tests.
os.environ["CODING_COMPASS_TEST"] = "1"
# Tests must not depend on the developer's ~/.codex/failover.toml; failover tests opt in with CODEX_FAILOVER=1.
os.environ["CODEX_FAILOVER"] = "0"
os.environ.setdefault("AGY_TASK_BRIEF_CHECK", "0")
# A test run inside a worker must not file hook events against that worker's real run folder.
os.environ.pop("AGY_TASK_RUN_ID", None)

TESTS_DIR = Path(__file__).resolve().parent
SCRIPTS_DIR = TESTS_DIR.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from suite_guard import RealHistoryGuard, RealHistoryViolationError



class TimedTextTestResult(unittest.TextTestResult):
    """TextTestResult that records duration of each executed test."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.test_times = []  # list of (test_str, elapsed_seconds)
        self._current_test_start = None

    def startTest(self, test):
        super().startTest(test)
        self._current_test_start = time.monotonic()

    def stopTest(self, test):
        super().stopTest(test)
        if self._current_test_start is not None:
            elapsed = time.monotonic() - self._current_test_start
            self.test_times.append((str(test), elapsed))
            self._current_test_start = None


class TimedTextTestRunner(unittest.TextTestRunner):
    """TextTestRunner that uses TimedTextTestResult."""

    resultclass = TimedTextTestResult


def evaluate_fast_budget(total_duration: float) -> tuple[int, str]:
    """Check fast-set runtime budget.

    Returns (exit_code, message):
      0: <= 20.0s OK; > 20.0s and <= 45.0s warning only
      1: > 45.0s (with FAIL message)
    """
    if total_duration > 45.0:
        return 1, f"FAIL: Fast set exceeded 45s budget ({total_duration:.2f}s > 45.0s)"
    if total_duration > 20.0:
        return 0, f"WARNING: Fast set exceeded 20s target ({total_duration:.2f}s > 20.0s; <= 45.0s budget)"
    return 0, f"OK: Fast set within 20s budget ({total_duration:.2f}s <= 20.0s)"


def format_slowest_tests(test_times: list[tuple[str, float]], n: int = 5) -> str:
    """Format the top N slowest tests."""
    slowest = sorted(test_times, key=lambda x: x[1], reverse=True)[:n]
    lines = [f"\n--- Top {len(slowest)} Slowest Tests ---"]
    for test_name, dur in slowest:
        lines.append(f"  {dur:6.2f}s  {test_name}")
    return "\n".join(lines)


import contextlib
import io


class DiscoveryProgram(unittest.TestProgram):
    """Parse once with unittest; defer collection/execution until guards are held.

    The parsed program is also the selection summary and record-eligibility source.
    Compass options are removed before construction, so short-option grouping,
    abbreviations and positional precedence stay upstream.
    """

    start: str
    pattern: str
    top: str | None

    def __init__(self, argv: list[str], default_start: Path) -> None:
        self.start = str(default_start)
        self.pattern = "test_*.py"
        self.top = None
        super().__init__(module=None, argv=argv, testRunner=TimedTextTestRunner,
                         testLoader=unittest.TestLoader(), verbosity=0, exit=False)

    def parseArgs(self, argv: list[str]) -> None:
        self._initArgParsers()
        self._discovery_parser.parse_args(argv[1:], self)

    def runTests(self) -> None:
        """Defer unittest's automatic execution during construction."""

    def execute(self) -> None:
        """Collect and execute using the already parsed attributes."""
        self.createTests(from_discovery=True)
        super().runTests()


def format_selection_summary(
    *,
    label: str,
    start_dir: str,
    pattern: str,
    keywords: list[str],
    excluded: str,
    skipped: list[tuple[str, str]],
) -> str:
    """One-line summary of what a run selected, excluded, and skipped.

    Args:
        label: FULL or PARTIAL, with the reason.
        start_dir: Discovery start directory passed to unittest.
        pattern: Effective discovery pattern.
        keywords: Effective unittest -k glob expressions (substrings gain '*').
        excluded: Categories the selection leaves out, or an explicit unknown.
        skipped: (test, reason) pairs from the actual result.

    Returns:
        The summary line.
    """
    reasons: dict[str, int] = {}
    for _test, reason in skipped:
        reasons[reason] = reasons.get(reason, 0) + 1
    reason_text = ", ".join(f"{reason}={count}" for reason, count in reasons.items())
    skip_text = f"skips={len(skipped)}" + (f" ({reason_text})" if reason_text else "")
    return " | ".join(
        [
            f"Selection: {label}",
            f"start={start_dir}",
            f"pattern={pattern}",
            f"-k={','.join(keywords) if keywords else 'none'}",
            f"excluded={excluded}",
            skip_text,
        ]
    )


def run_fast_suite(argv: list[str] | None = None) -> int:
    """Run the fast test suite and enforce budget."""
    if argv is None:
        argv = sys.argv

    prog = DiscoveryProgram(argv, TESTS_DIR)
    verbose = prog.verbosity > 1
    fast_mode = os.environ.get("CODING_COMPASS_FAST") == "1"

    start_time = time.monotonic()
    violation_err = None
    try:
        with RealHistoryGuard():
            if verbose:
                prog.execute()
            else:
                buf_out, buf_err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(buf_out), contextlib.redirect_stderr(buf_err):
                    prog.execute()
    except RealHistoryViolationError as err:
        violation_err = err
        sys.stderr.write(f"\n{err}\n")

    if not hasattr(prog, "result"):
        return 1

    total_duration = time.monotonic() - start_time

    fake_duration = os.environ.get("CODING_COMPASS_FAST_FAKE_DURATION")
    if fake_duration is not None:
        try:
            total_duration = float(fake_duration)
        except ValueError:
            pass

    if not verbose:
        skipped_count = len(getattr(prog.result, "skipped", []))
        tests_run = getattr(prog.result, "testsRun", 0)
        status_word = "OK" if prog.result.wasSuccessful() else "FAILED"
        print(f"Ran {tests_run} tests in {total_duration:.3f}s (skipped={skipped_count}) - {status_word}")

        failures = getattr(prog.result, "failures", [])
        errors = getattr(prog.result, "errors", [])
        if failures or errors:
            print(f"\n--- Failures ({len(failures)} failures, {len(errors)} errors) ---")
            for test, tb in failures + errors:
                tb_lines = [l for l in tb.strip().splitlines() if l.strip()]
                tail = "\n".join(tb_lines[-10:])
                print(f"\nFAIL: {test}\n{tail}")

    result = getattr(prog, "result", None)
    if result is not None:
        print(
            format_selection_summary(
                label="PARTIAL (fast set, never full coverage)",
                start_dir=prog.start,
                pattern=prog.pattern,
                keywords=prog.testNamePatterns,
                excluded="@slow" if fast_mode else "none (@slow tests run)",
                skipped=getattr(result, "skipped", []),
            )
        )

    test_times = getattr(prog.result, "test_times", [])
    if test_times:
        print(format_slowest_tests(test_times, n=5))

    code, msg = evaluate_fast_budget(total_duration)
    print(f"\nFast set duration: {total_duration:.2f}s | {msg}")
    if code != 0:
        sys.stderr.write(f"\n{msg}\n")

    if violation_err is not None or not prog.result.wasSuccessful():
        return 1
    return code


def main():
    os.environ["CODING_COMPASS_FAST"] = "1"
    sys.exit(run_fast_suite())


if __name__ == "__main__":
    main()
