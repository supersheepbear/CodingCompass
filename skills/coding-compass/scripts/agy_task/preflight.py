"""Account preflight CLI subcommand."""

import os
import sys

from .accounts import check_account_preflight, get_aswap_cmd, query_aswap_status
from .agent_config import is_aswap_enabled


def cmd_preflight(args):
    if getattr(args, "round", False):
        from .round_preflight import run_round_preflight
        sys.exit(run_round_preflight(args))

    if not is_aswap_enabled():
        print("agy uses the current logged-in account directly (no account check needed).")
        sys.exit(0)

    status_only = getattr(args, "status_only", False)
    cmd = get_aswap_cmd()
    if not cmd:
        aswap_bin = os.environ.get("AGY_TASK_ASWAP", "aswap")
        sys.stderr.write(f"Warning: aswap executable '{aswap_bin}' not found\n")
        print("account: unknown, managed: False")
        sys.exit(1)

    if status_only:
        ok, data, err = query_aswap_status()
        if not ok:
            sys.stderr.write(f"aswap status failed: {err}\n")
            print("account: unknown, managed: False")
            sys.exit(1)
        email = data.get("email") or "unknown"
        managed = bool(data.get("managed"))
        print(f"account: {email}, managed: {managed}")
        sys.exit(0)
    else:
        ok, account = check_account_preflight()
        print(f"account: {account}, managed: {ok}")
        sys.exit(0 if ok else 1)
