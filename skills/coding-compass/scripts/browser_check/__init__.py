import argparse
import json
import os
import sys

from pathlib import Path
import tempfile
import time

from .client import MiniWS, CDPClient
from .runner import (
    find_browser,
    find_free_port,
    validate_steps,
    load_steps,
    build_report,
    get_exit_code,
    run_check,
)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run headless browser check against a URL.")
    parser.add_argument("url", help="URL to inspect")
    parser.add_argument("--steps", default=None, help="Path to JSON steps file or JSON string")
    parser.add_argument("--timeout", type=float, default=30.0, help="Timeout in seconds")
    parser.add_argument("--headless", dest="headless", action="store_true", default=True, help="Run headless (default)")
    parser.add_argument("--show", dest="headless", action="store_false", help="Show browser window")
    parser.add_argument("--allow-in-tests", action="store_true", default=False, help="Allow running inside test suite")
    parser.add_argument("--verbose", action="store_true", default=False, help="Print full report")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if os.environ.get("CODING_COMPASS_TEST") and not args.allow_in_tests:
        sys.stderr.write(
            "Refusing to run browser check: CODING_COMPASS_TEST environment variable is set. "
            "Pass --allow-in-tests if this was intentional.\n"
        )
        return 3
    try:
        steps = load_steps(args.steps)
        report = run_check(args.url, steps, timeout=args.timeout, headless=args.headless)
        if args.verbose:
            print(json.dumps(report, separators=(",", ":"), ensure_ascii=False))
        else:
            report_dir = Path(tempfile.gettempdir())
            report_file = report_dir / f"browser_check_{os.getpid()}_{int(time.time() * 1000)}.json"
            try:
                report_file.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
            except Exception:
                pass
            failed_steps = [s for s in report.get("steps", []) if not s.get("ok")]
            ext_reqs = [r[:300] for r in report.get("external_requests", [])[:10]]
            summary = {
                "report_file": str(report_file),
                "url": report.get("url"),
                "ok": report.get("ok", False),
                "facts": report.get("facts", {}),
                "console_errors": report.get("console_errors", []),
                "page_errors": report.get("page_errors", []),
                "external_requests": ext_reqs,
                "steps": failed_steps,
            }
            print(f"Report: {report_file}")
            print(json.dumps(summary, separators=(",", ":"), ensure_ascii=False))
        return get_exit_code(report)
    except Exception as e:
        sys.stderr.write(f"browser_check error: {e}\n")
        return 1


__all__ = [
    "MiniWS",
    "CDPClient",
    "find_browser",
    "find_free_port",
    "validate_steps",
    "load_steps",
    "build_report",
    "get_exit_code",
    "run_check",
    "parse_args",
    "main",
]
