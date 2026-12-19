"""`agy-task.py stop` subcommand."""

from ..stop import cmd_stop

NAME = "stop"


def register(subparsers):
    p = subparsers.add_parser(NAME, help="Stop a running worker process tree cleanly")
    p.add_argument("--id", required=True, help="Task/worker run ID to stop")
    p.add_argument("--why", default=None, help="Reason for stopping the worker")
    p.add_argument("--runs-dir", default=None, help="Runs output root directory")


def run(args):
    cmd_stop(args)
