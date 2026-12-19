"""run_history package - shared run-history, stream parsing, and ticket cache helpers for agy-task.

The local web panel was removed in #342; this package is kept solely as a
shared internal library for ``agy_task``.
"""

import git_remotes

from .common import (
    _INDEX_LOCK,
    _TRANSCRIPT_CACHE,
    _TRANSCRIPT_COMMANDS_CACHE,
    is_reserved_runs_entry,
    with_index_lock,
)
from .index import build_history
from .transcripts import (
    command_matches_run,
    extract_transcript_commands,
    parse_claude_transcript,
)
from .runs import (
    extract_key_arg,
    parse_tool_steps_from_stream,
    parse_worker_run,
)
from .tickets import (
    TICKETS_GRAPHQL_QUERY,
    find_cached_repos_with_ticket,
    get_ticket_cache_file,
    get_ticket_cache_path,
    infer_ticket_links,
    is_gh_available,
    load_cached_spec,
    load_ticket_cache,
    lookup_spec,
    parse_parent_from_body,
    save_cached_spec,
    sync_tickets,
)
from .timing import (
    TurnTiming,
    derive_run_status,
    derive_turn_status,
    derive_turn_timing,
    make_turn_dict,
)

# Git remote resolution helpers
parse_github_remote = git_remotes.parse_github_remote
resolve_git_github_repo = git_remotes.resolve_git_github_repo
get_git_github_repo = git_remotes.resolve_git_github_repo
_GIT_REMOTE_REPO_CACHE = git_remotes._GIT_REMOTE_REPO_CACHE

__all__ = [
    "_INDEX_LOCK",
    "_TRANSCRIPT_CACHE",
    "_TRANSCRIPT_COMMANDS_CACHE",
    "_GIT_REMOTE_REPO_CACHE",
    "with_index_lock",
    "is_reserved_runs_entry",
    "parse_github_remote",
    "resolve_git_github_repo",
    "get_git_github_repo",
    "TurnTiming",
    "derive_turn_status",
    "derive_run_status",
    "derive_turn_timing",
    "make_turn_dict",
    "extract_key_arg",
    "parse_tool_steps_from_stream",
    "parse_worker_run",
    "extract_transcript_commands",
    "command_matches_run",
    "parse_claude_transcript",
    "find_cached_repos_with_ticket",
    "infer_ticket_links",
    "get_ticket_cache_path",
    "get_ticket_cache_file",
    "load_ticket_cache",
    "load_cached_spec",
    "save_cached_spec",
    "lookup_spec",
    "parse_parent_from_body",
    "is_gh_available",
    "TICKETS_GRAPHQL_QUERY",
    "sync_tickets",
    "build_history",
]
