"""Run a host test command and save verified JUnit evidence for ship."""

import argparse
from datetime import datetime, timezone
from fnmatch import fnmatchcase
import os
from pathlib import Path
import shlex
import subprocess
import sys
import time
import uuid

from ..compass_config import load_compass_config_value
from ..full_suite_report import read_report_counts
from ..full_suite_reuse import reusable_record
from ..repair_guard import RepairPhaseRefusal, enforce_heavy_repair_gate
from ..ship_git import get_git_branch_sha, get_git_common_dir, write_commit_receipt
from ..heavy_job import DEFAULT_WAIT_MINUTES, HeavyLease, _lease_environment, run_child

NAME = "full-suite"
REPORT_FORMATS = ("pytest", "junit")


def register(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser(NAME, help="Run a host test command and record verified JUnit counts")
    parser.add_argument("--cwd", required=True, type=Path, help="Worktree to test")
    parser.add_argument("--cmd", default=None, help="Test command; defaults to the project test_command")
    parser.add_argument("--wait-minutes", type=float, default=DEFAULT_WAIT_MINUTES,
                        help=f"Queue wait limit in minutes (default: {DEFAULT_WAIT_MINUTES})")
    parser.add_argument("--allow-in-repair", action="store_true", default=False,
                        help="Allow running during repair phase and record an explicit override")
    parser.add_argument("--force", action="store_true", default=False,
                        help="Rerun even when this commit already has a passing record")
    parser.add_argument("--runs-dir", type=Path, default=None, help="Runs root directory for ticket phase lookup")
    parser.add_argument("--ticket", default=None, help="Optional owner/repo#N ticket override")


def _load_setting(cwd: Path, key: str) -> tuple[object | None, str]:
    value, source, error = load_compass_config_value(cwd, key)
    if error:
        raise ValueError(error)
    return value, source


def _load_allowed_skips(cwd: Path, commit_sha: str) -> list[str] | None:
    raw, source, error = load_compass_config_value(
        cwd, "allowed_skips", commit_sha=commit_sha, worktree_fallback=False,
    )
    if error:
        raise ValueError(error)
    if raw is None:
        return None
    if not isinstance(raw, list) or not all(
        isinstance(item, str) and item.strip() for item in raw
    ):
        raise ValueError(
            f"Invalid allowed_skips in {source or 'project config'}: "
            "expected a list of non-empty test ids"
        )
    return [item.strip() for item in raw]


def _resolve_invocation(args: argparse.Namespace, cwd: Path) -> tuple[str, str]:
    """Resolve the explicit command or project test_command and the report format."""
    command = args.cmd.strip() if isinstance(args.cmd, str) and args.cmd.strip() else None
    if command is None:
        raw, _source = _load_setting(cwd, "test_command")
        if not isinstance(raw, str) or not raw.strip():
            raise ValueError("no test command: pass --cmd or declare test_command in project config")
        command = raw
    raw_format, source = _load_setting(cwd, "test_report_format")
    report_format = "pytest" if raw_format is None else raw_format
    if not isinstance(report_format, str) or report_format not in REPORT_FORMATS:
        raise ValueError(
            f"Invalid test_report_format in {source or 'project config'}: expected 'pytest' or 'junit'"
        )
    return command, report_format


def _new_report_path(folder: Path, commit: str) -> Path:
    while True:
        report = folder / f"{commit}-{uuid.uuid4().hex}.xml"
        if not report.exists():
            return report


def run(args: argparse.Namespace) -> None:
    try:
        cwd = args.cwd.expanduser().resolve()
        command, report_format = _resolve_invocation(args, cwd)
        if not getattr(args, "force", False):
            commit = get_git_branch_sha(cwd, "HEAD")
            reused = reusable_record(cwd, commit)
            if reused is not None:
                finished_at = reused["finished_at"]
                print(f"这个提交 {commit[:7]} 已在 {finished_at} 通过完整测试，直接复用；要重跑加 --force")
                return
        enforce_heavy_repair_gate(
            entry=NAME, cwd=cwd, command=command,
            allow_in_repair=bool(getattr(args, "allow_in_repair", False)),
            runs_dir=getattr(args, "runs_dir", None),
            ticket=getattr(args, "ticket", None),
        )
        timeout = args.wait_minutes * 60.0
        with HeavyLease("full-suite", timeout=timeout, command=command, cwd=cwd) as lease, _lease_environment(lease):
            _run(cwd, command, report_format, getattr(args, "ticket", None),
                 getattr(args, "runs_dir", None))
    except KeyboardInterrupt:
        sys.exit(130)
    except RepairPhaseRefusal as exc:
        sys.stderr.write(f"Refusal: {exc}\n")
        sys.exit(exc.exit_code)
    except TimeoutError as exc:
        sys.stderr.write(f"Refusal (timeout): full-suite was not launched: {exc}\n")
        sys.exit(124)
    except (OSError, ValueError) as exc:
        sys.stderr.write(f"Refusal: full-suite was not launched: {exc}\n")
        sys.exit(1)


def _run(
    cwd: Path, project_command: str, report_format: str,
    ticket: str | None = None, runs_dir: Path | None = None,
) -> None:
    """Mark the ticket as running, execute the suite, then clear the marker."""
    env_tickets = [
        item.strip() for item in os.environ.get("AGY_TASK_SUITE_TICKETS", "").splitlines()
        if item.strip()
    ]
    tickets = [ticket] if ticket else env_tickets
    if tickets:
        try:
            from ..board_bridge import mark_full_suite
            for item in tickets:
                mark_full_suite(
                    item, "running", cwd=cwd, runs_dir=runs_dir, pid=os.getpid()
                )
        except Exception as exc:
            sys.stderr.write(f"Warning: 进度板自动动作失败：{exc}\n")
    try:
        _run_tests(cwd, project_command, report_format, ticket, runs_dir)
    finally:
        if tickets:
            try:
                from ..board_bridge import mark_full_suite
                for item in tickets:
                    mark_full_suite(item, "", cwd=cwd, runs_dir=runs_dir)
            except Exception as exc:
                sys.stderr.write(f"Warning: 进度板自动动作失败：{exc}\n")


def _run_tests(
    cwd: Path, project_command: str, report_format: str,
    ticket: str | None = None, runs_dir: Path | None = None,
) -> None:
    """Execute on the invoking host; refuse invalid evidence and preserve the report."""
    if report_format == "pytest" and "--junit" in project_command:
        sys.stderr.write("Refusal: omit --junitxml; full-suite requests its own fresh report.\n")
        sys.exit(1)
    started = time.monotonic()
    try:
        commit = get_git_branch_sha(cwd, "HEAD")
        declared_skips = _load_allowed_skips(cwd, commit)
        folder = get_git_common_dir(cwd) / "compass" / "full-suite"
        folder.mkdir(parents=True, exist_ok=True)
        record = folder / f"{commit}.json"
        record.unlink(missing_ok=True)
        report = _new_report_path(folder, commit)
        if report_format == "pytest":
            quote = subprocess.list2cmdline([str(report)]) if os.name == "nt" else shlex.quote(str(report))
            command = f"{project_command} --junitxml={quote}"
            child_env = None
        else:
            command = project_command
            child_env = {**os.environ, "COMPASS_TEST_REPORT": str(report)}
        print(f"Host full-suite: {command}", flush=True)
        returncode = run_child(command, cwd=cwd, env=child_env, shell=True)
        if get_git_branch_sha(cwd, "HEAD") != commit:
            raise ValueError("HEAD changed during full-suite; rerun on the final commit")
        counts, skipped_tests = read_report_counts(report)
        passed = counts["ran"] - counts["failures"] - counts["errors"] - counts["skipped"]
        print(f"JUnit: passed={passed}, failures={counts['failures']}, errors={counts['errors']}, "
              f"skipped={counts['skipped']}, count={counts['ran']}; report: {report}")
        if returncode != 0 or counts["failures"] or counts["errors"] or counts["ran"] <= 0:
            raise ValueError(f"suite did not pass (exit={returncode})")
        if declared_skips is None:
            allowed_skips = []
        else:
            allowed_skips = [
                test_id for test_id in skipped_tests
                if any(test_id == pattern or fnmatchcase(test_id, pattern)
                       for pattern in declared_skips)
            ]
        data = {
            "commit": commit, **counts, "allowed_skips": allowed_skips, "ok": True,
            "finished_at": datetime.now(timezone.utc).isoformat(),
            "duration_s": round(time.monotonic() - started, 3),
            "command": command, "junitxml": str(report), "executor": "host",
        }
        if declared_skips is not None and skipped_tests:
            data["skipped_tests"] = skipped_tests
        write_commit_receipt(cwd, commit, record, data)
        if ticket:
            try:
                from ..board_bridge import update_row

                update_row(ticket, {
                    "tests_passed": passed, "tests_sha": commit, "tests_ran": counts["ran"],
                    "tests_failed": counts["failures"] + counts["errors"],
                    "stage": "完整测试", "stage_key": "完整测试",
                    "result": f"完整测试通过 {passed}/{counts['ran']}",
                }, cwd=cwd, runs_dir=runs_dir)
            except Exception as exc:
                sys.stderr.write(f"Warning: 进度板自动动作失败：{exc}\n")
        print(f"Full-suite record written to: {record}")
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        sys.stderr.write(f"Refusal: full-suite evidence was not written: {exc}\n")
        sys.exit(1)
