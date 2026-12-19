"""`agy-task.py contract check` subcommand: validate a repair-team contract."""

import json
from pathlib import Path
import sys

from ..repair_contract import load_and_check

NAME = "contract"


def register(subparsers):
    parser = subparsers.add_parser(NAME, help="Validate repair-team contract files")
    subs = parser.add_subparsers(dest="contract_command", required=True)
    check = subs.add_parser("check", help="Check a contract.json; list every problem and exit 2")
    check.add_argument("contract", help="Path to contract.json")
    check.add_argument("--cwd", required=True, help="Repository the baseline is checked against")
    check.add_argument("--json", action="store_true", default=False, help="Print a JSON result")


def _utf8(stream):
    if hasattr(stream, "reconfigure"):
        try:
            stream.reconfigure(encoding="utf-8")
        except (OSError, ValueError):
            pass


def run(args):
    _utf8(sys.stdout)
    _utf8(sys.stderr)
    result = load_and_check(Path(args.contract), Path(args.cwd))
    if getattr(args, "json", False):
        print(json.dumps(
            {"ok": result.ok, "errors": result.errors, "unresolved": result.unresolved},
            ensure_ascii=False,
        ))
    elif result.ok:
        print(f"contract check passed: {len(result.errors)} error(s), "
              f"{len(result.unresolved)} unresolved")
    else:
        for error in result.errors:
            print(f"error: {error}", file=sys.stderr)
        print(f"contract rejected: {len(result.errors)} error(s), "
              f"{len(result.unresolved)} unresolved", file=sys.stderr)
    if not result.ok:
        sys.exit(2)
