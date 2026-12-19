"""agy_task package - modular headless agy task runner and tools."""

from .accounts import (
    check_account_preflight,
    get_aswap_cmd,
    is_quota_exhausted,
    perform_aswap_switch,
    query_aswap_status,
)
from .briefs import (
    append_deepseek_intern_note,
    append_human_speak_note,
    append_reply_contract,
    append_review_verdict,
    apply_brief_header,
    get_deepseek_intern_note,
    get_human_speak_note,
    get_reply_contract,
    get_review_verdict_rule,
    is_deepseek_worker,
    is_pr_writer,
    parse_var_args,
    render_brief_header,
)
from .cli import build_parser, main
from .guard import HOOK_SCRIPT_NAME, GuardHookInstaller
from .history import (
    cmd_history,
    format_scoped_history_text,
    get_scoped_history,
    load_run_history_module,
    truncate_text,
)
from .integrate import cmd_integrate, integrate_branch
from .notify import (
    cmd_notify,
    is_notify_enabled,
    notify_if_enabled,
    notify_needs_approval,
    notify_quota_exhausted,
    set_notify_enabled,
)
from .preflight import cmd_preflight
from .run_folders import (
    check_and_mark_interrupted,
    check_run_interrupted,
    check_turn_interrupted,
    derive_parent_transcript_hint,
    get_default_runs_dir,
    get_git_github_repo,
    get_git_info,
    is_pid_alive,
    is_reserved_runs_entry,
    parse_github_remote,
    sync_run_json_turn_start,
    update_run_json_turn_end,
)
from .runner import run_headless_agy
from .spawn import cmd_resume, cmd_spawn
from .status import cmd_status
from .stream import StreamProcessor
from .tickets import format_ticket_labels, parse_ticket, parse_timeout
from .wait import check_run_done, cmd_wait, wait_for_runs

__all__ = [
    "HOOK_SCRIPT_NAME",
    "parse_ticket",
    "format_ticket_labels",
    "parse_timeout",
    "derive_parent_transcript_hint",
    "get_default_runs_dir",
    "is_reserved_runs_entry",
    "get_git_info",
    "parse_github_remote",
    "get_git_github_repo",
    "sync_run_json_turn_start",
    "update_run_json_turn_end",
    "get_aswap_cmd",
    "query_aswap_status",
    "perform_aswap_switch",
    "check_account_preflight",
    "is_quota_exhausted",
    "GuardHookInstaller",
    "StreamProcessor",
    "run_headless_agy",
    "render_brief_header",
    "parse_var_args",
    "apply_brief_header",
    "get_reply_contract",
    "append_reply_contract",
    "append_deepseek_intern_note",
    "append_human_speak_note",
    "get_deepseek_intern_note",
    "get_human_speak_note",
    "is_deepseek_worker",
    "is_pr_writer",
    "get_review_verdict_rule",
    "append_review_verdict",
    "cmd_spawn",
    "cmd_resume",
    "cmd_status",
    "load_run_history_module",
    "get_scoped_history",
    "truncate_text",
    "format_scoped_history_text",
    "cmd_history",
    "check_run_done",
    "wait_for_runs",
    "cmd_wait",
    "integrate_branch",
    "cmd_integrate",
    "cmd_preflight",
    "cmd_notify",
    "is_notify_enabled",
    "notify_if_enabled",
    "notify_needs_approval",
    "notify_quota_exhausted",
    "set_notify_enabled",
    "build_parser",
    "main",
]


def __getattr__(name: str):
    if name in ("DEFAULT_MODEL", "DEFAULT_EFFORT"):
        from . import run_folders
        return getattr(run_folders, name)
    raise AttributeError(name)
