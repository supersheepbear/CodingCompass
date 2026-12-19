"""Argument parser and top-level CLI entry point for agy-task."""

import argparse
from collections.abc import Sequence
import sys
from typing import NoReturn

from compass_local import LocalConfigError
from . import commands
from .agent_config import AgentConfigError
from .decisions import cmd_note
from .detach import add_resume_arguments, add_spawn_arguments, apply_allow_dirs
from .dismiss import cmd_dismiss, report_usage_error
from .history import cmd_history
from .integrate import cmd_integrate
from .models import cmd_models
from .notify import cmd_notify
from .preflight import cmd_preflight
from .spawn import cmd_resume as _orig_cmd_resume
from .spawn import cmd_spawn
from .status import cmd_status
from .wait import cmd_wait
from .watch import cmd_watch
import platform_ops


def cmd_resume(args):
    apply_allow_dirs(args)
    _orig_cmd_resume(args)


class _AgyArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        if self.prog.rsplit(" ", 1)[-1] == "dismiss":
            report_usage_error(message)
        super().error(message)

    def parse_args(
        self,
        args: Sequence[str] | None = None,
        namespace: argparse.Namespace | None = None,
    ) -> argparse.Namespace:
        parsed, extras = self.parse_known_args(args, namespace)
        if extras:
            message = f"unrecognized arguments: {' '.join(extras)}"
            if getattr(parsed, "subcommand", None) == "dismiss":
                report_usage_error(message)
            if getattr(self, "exit_on_error", True):
                self.error(message)
            raise argparse.ArgumentError(None, message)
        return parsed


def build_parser() -> argparse.ArgumentParser:
    parser = _AgyArgumentParser(description="Deterministic agy task supervisor CLI")
    subparsers = parser.add_subparsers(dest="subcommand", required=True)

    # Spawn subcommand
    p_spawn = subparsers.add_parser("spawn", help="Spawn a new headless agy task")
    p_spawn.add_argument("--id", required=True, help="Unique task/worker ID")
    p_spawn.add_argument("--brief", required=True, help="Path to brief file")
    p_spawn.add_argument("--cwd", required=True, help="Working directory for worker")
    add_spawn_arguments(p_spawn)
    p_spawn.add_argument("--parent", default=None, help="Parent task ID")
    p_spawn.add_argument("--title", default=None, help="Short run title source (first 8 Unicode chars); group prefix is added automatically")
    p_spawn.add_argument("--timeout", default=None, help="Timeout (e.g. 90m, 30s)")
    p_spawn.add_argument("--json-schema", default=None, help="Optional JSON schema file")
    p_spawn.add_argument("--budget", default=None, help="Worker time budget (e.g. 30m, 1h)")
    p_spawn.add_argument("--size", choices=["small", "medium", "large"], default=None, help="Worker task size (default: medium / 40m)")
    p_spawn.add_argument("--tier", choices=["轻", "标准", "高级"], default=None, help="Worker task tier (轻, 标准, 高级)")
    p_spawn.add_argument("--runs-dir", default=None, help="Runs output root directory")
    p_spawn.add_argument(
        "--guard",
        dest="guard",
        action="store_true",
        default=True,
        help="Enable safety guard hook (default)",
    )
    p_spawn.add_argument(
        "--no-guard",
        dest="guard",
        action="store_false",
        help="Disable safety guard hook",
    )
    p_spawn.add_argument(
        "--ticket",
        action="append",
        default=[],
        help="Tracker ticket implemented by this run (owner/repo#N, repeatable)",
    )
    p_spawn.add_argument("--new-ticket", default=None, help="用 --ticket-body 的正文创建工单，加 ready-for-agent 标签并关联当前规格；项目开启 require_milestone 时必须同时传 --milestone")
    p_spawn.add_argument("--ticket-body", default=None, help="--new-ticket 的工单正文文件；按 human-speak 写，发布前会机械检查开头")
    p_spawn.add_argument("--milestone", default=None, help="新工单挂的里程碑名称；项目开启 require_milestone 时必填，缺里程碑先加路线图阶段")
    p_spawn.add_argument("--spec", default=None, help="Explicit spec (owner/repo#N)")
    p_spawn.add_argument("--why", required=True, help="Reason for spawning this worker")
    p_spawn.add_argument("--group", default=None, help="Group label; selects title shape: worker '#N short', review '审查 #N', investigation '调查：short', smoke '冒烟：short'")
    p_spawn.add_argument("--block", default=None, help="Optional block/stage name for segmented repair clock (e.g. design, 1A, 1B, 2B)")
    p_spawn.add_argument("--review", default=None, help="Review sequence k/m for --group review (1 <= k <= m, m >= 1)")
    p_spawn.add_argument("--replaces-seat", default=None, help="Original formal review seat a permitted strong-model swap replaces (agent/model)")
    p_spawn.add_argument("--task-role", default=None, help="Task purpose for this dispatch (worker, pr_writer, reviewer, roundtable, investigation, smoke, repair_diagnose, repair_synthesis, ...)")
    p_spawn.add_argument("--review-activity", default=None, help="Existing review activity id to join")
    p_spawn.add_argument("--review-risk", default=None, help="Review risk tier: high, medium, low, structural")
    p_spawn.add_argument(
        "--brief-header",
        default=None,
        help="Header template path, or 'none' to skip the default header for writable tasks",
    )
    p_spawn.add_argument(
        "--var",
        action="append",
        default=[],
        help="Variable substitution for brief header (name=value, repeatable)",
    )
    p_spawn.add_argument(
        "--no-account-check",
        dest="no_account_check",
        action="store_true",
        default=False,
        help="Skip agy/aswap account checks and agy failover (no-op when use_aswap is false); codex quota failover is unchanged",
    )
    p_spawn.add_argument(
        "--no-brief-check",
        dest="no_brief_check",
        action="store_true",
        default=False,
        help="Skip brief structure check",
    )
    p_spawn.add_argument(
        "--no-reply-contract",
        dest="no_reply_contract",
        action="store_true",
        default=False,
        help="Skip appending reply contract to brief",
    )
    p_spawn.add_argument(
        "--no-deepseek-note",
        dest="no_deepseek_note",
        action="store_true",
        default=False,
        help="Skip appending the DeepSeek intern note to DeepSeek briefs",
    )
    p_spawn.add_argument(
        "--no-human-speak-note",
        dest="no_human_speak_note",
        action="store_true",
        default=False,
        help="Skip appending the human-speak body and PR body template to pr_writer briefs",
    )
    p_spawn.add_argument("--agent", default=None, help="Agent to run worker with (from agents.json)")
    p_spawn.add_argument("--model", default=None, help="Model to run worker with (from agents.json)")
    p_spawn.add_argument("--network", action="store_true", help="Allow codex/opencode sandbox network access (preserved on resume; ignored by other backends)")
    p_spawn.add_argument("--codex-channel", default=None, metavar="auto|official|relay", help="Codex channel: auto (default), official only, or relay only")

    # Resume subcommand
    p_resume = subparsers.add_parser("resume", help="Resume an existing agy conversation")
    p_resume.add_argument("--id", required=True, help="Task ID to resume")
    p_resume.add_argument("--why", required=True, help="Reason for resuming this worker")
    p_resume.add_argument(
        "--allow-strong-recheck",
        dest="allow_strong_recheck",
        action="store_true",
        default=False,
        help="Allow resuming a strong reviewer after two consecutive non-PASS turns",
    )
    add_resume_arguments(p_resume)
    p_resume.add_argument("--brief", default=None, help="Brief text or path to brief file")
    p_resume.add_argument("--prompt", default=None, help=argparse.SUPPRESS)
    p_resume.add_argument("--cwd", default=None, help="Working directory")
    p_resume.add_argument("--timeout", default=None, help="Timeout")
    p_resume.add_argument("--codex-channel", default=None, metavar="auto|official|relay", help="Codex channel: inherit, official only, or relay only")
    p_resume.add_argument("--runs-dir", default=None, help="Runs root directory")
    p_resume.add_argument("--brief-header", default=None, help="Path to brief header template file")
    p_resume.add_argument(
        "--var",
        action="append",
        default=[],
        help="Variable substitution for brief header (name=value, repeatable)",
    )
    p_resume.add_argument(
        "--guard",
        dest="guard",
        action="store_true",
        default=True,
        help="Enable safety guard hook (default)",
    )
    p_resume.add_argument(
        "--no-guard",
        dest="guard",
        action="store_false",
        help="Disable safety guard hook",
    )
    p_resume.add_argument(
        "--no-account-check",
        dest="no_account_check",
        action="store_true",
        default=False,
        help="Skip aswap account preflight check and failover",
    )
    p_resume.add_argument(
        "--no-reply-contract",
        dest="no_reply_contract",
        action="store_true",
        default=False,
        help="Skip appending reply contract to brief",
    )
    p_resume.add_argument(
        "--no-deepseek-note",
        dest="no_deepseek_note",
        action="store_true",
        default=False,
        help="Skip appending the DeepSeek intern note to DeepSeek briefs",
    )
    p_resume.add_argument(
        "--no-human-speak-note",
        dest="no_human_speak_note",
        action="store_true",
        default=False,
        help="Skip appending the human-speak body and PR body template to pr_writer briefs",
    )
    p_resume.add_argument(
        "--allow-dir",
        action="append",
        default=[],
        help="Add allowed directory for this resumed turn only (repeatable)",
    )

    # Status subcommand
    p_status = subparsers.add_parser("status", help="Show task status")
    p_status.add_argument("--id", action="extend", nargs="+", default=None, help="Task ID(s) (shows all if omitted)")
    p_status.add_argument("--group", default=None, help="Filter runs by group label and show compact group table")
    p_status.add_argument("--verbose", action="store_true", default=False, help="Show full verbose details")
    p_status.add_argument("--runs-dir", default=None, help="Runs root directory")
    p_status.add_argument("--history", action="store_true", default=False, help="Show scoped run history")
    p_status.add_argument("--format", choices=["text", "json"], default="text", help="Output format (default: text)")
    p_status.add_argument("--max-chars", type=int, default=1000, help="Max characters per brief/reply in text format (default: 1000, 0 for unlimited)")

    # History subcommand (delegated to status --history)
    p_hist = subparsers.add_parser("history", help="Show scoped run history for an agy task (delegated to status)")
    p_hist.add_argument("--id", default=None, help="Task/worker run ID (defaults to AGY_TASK_RUN_ID env var)")
    p_hist.add_argument("--runs-dir", default=None, help="Runs output root directory")
    p_hist.add_argument("--format", choices=["text", "json"], default="text", help="Output format (default: text)")
    p_hist.add_argument("--max-chars", type=int, default=1000, help="Max characters per brief/reply in text format")
    p_hist.set_defaults(history=True)

    # Wait subcommand
    p_wait = subparsers.add_parser(
        "wait",
        help="Wait for worker runs to finish",
        epilog=(
            "Exit codes: 0 = requested terminal state observed (read the printed status; "
            "not necessarily success); 1 = unknown or invalid run ID; 2 = timeout; "
            "5 = watch alert (over budget, stalled or looping)."
        ),
    )
    p_wait.add_argument("--id", action="extend", nargs="+", default=None, help="Task/worker run ID(s) to wait for")
    p_wait.add_argument("--any", action="store_true", default=False, help="Return after the first run finishes")
    p_wait.add_argument("--timeout", default=None, help="Timeout (e.g. 30m, 60s)")
    p_wait.add_argument(
        "--poll-interval",
        "--poll",
        dest="poll_interval",
        default="2s",
        help="Polling interval (default: 2s)",
    )
    p_wait.add_argument(
        "--start-grace",
        default="60s",
        help="Grace period for runs whose folder does not exist yet (default: 60s)",
    )
    p_wait.add_argument("--watch", dest="watch", action="store_true", default=True, help="Also wake on over-budget, stalled or looping runs (default)")
    p_wait.add_argument("--no-watch", dest="watch", action="store_false", help="Only wait for the runs to finish")
    p_wait.add_argument("--extend", default=None, help="Extend time budget (e.g. 10m, 600s)")
    p_wait.add_argument("--runs-dir", default=None, help="Runs output root directory")
    p_wait.add_argument("--verbose", action="store_true", default=False, help="Show full output")

    # Integrate subcommand
    p_integ = subparsers.add_parser("integrate", help="Integrate a task branch into target worktree")
    p_integ.add_argument("--worktree", required=True, help="Target worktree path")
    p_integ.add_argument("--branch", required=True, help="Task branch to merge")
    p_integ.add_argument("--why", required=True, help="Reason for integrating this branch")
    p_integ.add_argument("--into", required=True, help="Expected target branch name (cannot be task/*)")
    p_integ.add_argument("--message", "-m", default=None, help="Custom merge commit message")
    p_integ.add_argument("--push", action="store_true", default=False, help="Push target branch after green tests")
    default_test_cmd = (
        f"{platform_ops.python_command()} skills/coding-compass/tests/run_fast.py"
    )
    p_integ.add_argument(
        "--test-cmd",
        default=default_test_cmd,
        help=f"Test command to run after merge (default: {default_test_cmd})",
    )
    p_integ.add_argument(
        "--keep",
        action="store_true",
        default=False,
        help="Skip removal of task worktree and deletion of task branch after merge",
    )
    p_integ.add_argument("--runs-dir", default=None, help="Runs root directory")
    p_integ.add_argument("--id", default=None, help="Task/worker run ID")
    p_integ.add_argument("--parent", default=None, help="Parent session or run ID")
    p_integ.add_argument(
        "--ticket",
        action="append",
        default=[],
        help="Tracker ticket(s) implemented (owner/repo#N, repeatable)",
    )
    p_integ.add_argument("--verbose", action="store_true", default=False, help="Show full test output")

    # Note subcommand
    p_note = subparsers.add_parser("note", help="Record a supervisor decision")
    p_note.add_argument("--why", required=True, help="Reason/decision description")
    p_note.add_argument("--id", default=None, help="Task/worker run ID (optional)")
    p_note.add_argument("--parent", default=None, help="Parent session or run ID (optional)")
    p_note.add_argument(
        "--ticket",
        action="append",
        default=[],
        help="Tracker ticket(s) (owner/repo#N, repeatable)",
    )
    p_note.add_argument("--block", default=None, help="Block/stage name for subsequent runs in repair clock (switching block starts a new segment)")
    p_note.add_argument(
        "--new-segment",
        "--roundtable",
        dest="new_segment",
        action="store_true",
        default=False,
        help="Mark a roundtable or new repair-clock segment boundary for the linked ticket(s)",
    )
    p_note.add_argument("--runs-dir", default=None, help="Runs output root directory")

    # Preflight subcommand
    p_pref = subparsers.add_parser("preflight", help="Run account preflight check")
    p_pref.add_argument(
        "--status-only",
        "--read-only",
        dest="status_only",
        action="store_true",
        default=False,
        help="Only check status without switching",
    )
    p_pref.add_argument("--round", action="store_true", default=False, help="Run round preflight: upgrade, smoke, rollback, refresh")
    p_pref.add_argument("--runs-dir", default=None, help="Runs root directory")

    # Notify subcommand
    p_notif = subparsers.add_parser("notify", help="Configure notifications, or push a supervisor-only phone message")
    p_notif.add_argument("--title", default=None, help="Notification title")
    p_notif.add_argument("--message", default=None, help="Notification message")
    p_notif.add_argument("--phone", action="store_true", default=False, help="Supervisor-only: push to the phone via ntfy")
    p_notif.add_argument("--enable", action="store_true", default=False, help="Enable notifications")
    p_notif.add_argument("--disable", action="store_true", default=False, help="Disable notifications")
    p_notif.add_argument("--runs-dir", default=None, help="Runs output root directory")

    # Dismiss subcommand
    p_dismiss = subparsers.add_parser("dismiss", help="Mark attention item handled")
    p_dismiss.add_argument("--id", action="append", nargs="+", required=True, help="Task/worker run ID (repeatable)")
    p_dismiss.add_argument("--why", "--reason", dest="why", required=True, help="Reason for marking handled (--reason is an alias)")
    p_dismiss.add_argument("--parent", default=None, help="Parent session or run ID (optional)")
    p_dismiss.add_argument("--runs-dir", default=None, help="Runs output root directory")

    # Models subcommand
    subparsers.add_parser("models", help="Print the model pool configured in agents.json")

    # Watch subcommand
    p_watch = subparsers.add_parser("watch", help="Watch running workers for budget, stall or loop")
    p_watch.add_argument("--id", action="extend", nargs="+", required=True, help="Worker run ID(s) to watch")
    p_watch.add_argument("--poll", "--poll-interval", dest="poll", default="30s", help="Polling interval (default: 30s)")
    p_watch.add_argument("--stall", default="3m", help="Stall timeout threshold (default: 3m)")
    p_watch.add_argument("--repeat", type=int, default=3, help="Repeat threshold (default: 3)")
    p_watch.add_argument("--extend", default=None, help="Extend time budget (e.g. 10m, 600s)")
    p_watch.add_argument("--runs-dir", default=None, help="Runs output root directory")
    p_watch.add_argument("--verbose", action="store_true", default=False, help="Show full output")

    for mod in commands.load():
        mod.register(subparsers)
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)

    handlers = {
        "spawn": cmd_spawn,
        "resume": cmd_resume,
        "status": cmd_status,
        "history": cmd_history,
        "wait": cmd_wait,
        "watch": cmd_watch,
        "integrate": cmd_integrate,
        "preflight": cmd_preflight,
        "notify": cmd_notify,
        "note": cmd_note,
        "models": cmd_models,
        "dismiss": cmd_dismiss,
    }
    handlers.update({mod.NAME: mod.run for mod in commands.load()})
    handler = handlers.get(args.subcommand)
    if handler:
        try:
            handler(args)
        except (AgentConfigError, LocalConfigError) as exc:
            sys.stderr.write(f"Error: {' '.join(str(exc).splitlines())}\n")
            sys.exit(2)


if __name__ == "__main__":
    main()
