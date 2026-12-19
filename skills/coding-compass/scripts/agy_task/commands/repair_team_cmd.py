"""Self-registering read-only repair-team command."""

from ..repair_team import cmd_diagnose

NAME = "repair-team"


def register(subparsers):
    parser = subparsers.add_parser(NAME, help="Investigate hard bugs without implementation")
    phases = parser.add_subparsers(dest="repair_phase", required=True)
    diagnose = phases.add_parser("diagnose", help="Three investigations and one contract synthesis")
    for name in ("brief", "cwd", "baseline", "id", "why"):
        diagnose.add_argument(f"--{name}", required=True)
    diagnose.add_argument("--seats", default=None, help="Three comma-separated agent/model targets")
    diagnose.add_argument("--synthesis", default=None, help="Synthesis agent/model (default from repair_diagnosis.synthesis)")
    diagnose.add_argument("--network", action="store_true", help="Request network for Codex calls")
    diagnose.add_argument("--runs-dir", default=None)
    diagnose.add_argument("--timeout", default=None, help="Timeout per call (e.g. 90s, 10m)")


def run(args):
    raise SystemExit(cmd_diagnose(args))
