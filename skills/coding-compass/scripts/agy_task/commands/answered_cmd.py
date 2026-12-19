"""``agy-task.py answered``: clear a parked ticket and resume its old stage."""

from pathlib import Path
import sys

from ..board_bridge import is_bridge_enabled, read_row, update_row
from ..compass_config import ISSUE_WORKFLOW_STATE_LABELS, load_issue_workflow_settings
from ..ticket_actions import remove_state_label, set_state_label
from ..tickets import parse_ticket

NAME = "answered"


def register(subparsers) -> None:
    parser = subparsers.add_parser(NAME, help="Clear 等你拍板 after the user answers")
    parser.add_argument("--ticket", required=True, help="Ticket in owner/repo#N form")
    parser.add_argument("--stage", default=None, help="Optional stage override to restore")
    parser.add_argument("--cwd", default=".", help="Project directory (default: current directory)")


def run(args) -> None:
    parsed = parse_ticket(args.ticket)
    if not parsed:
        sys.stderr.write(f"Error: invalid ticket '{args.ticket}'\n")
        sys.exit(2)
    cwd = Path(args.cwd).expanduser()
    if not is_bridge_enabled(cwd, parsed["repo"], allow_mapped=True):
        print(f"进度板未启用，跳过：{args.ticket}")
        return
    try:
        labels = load_issue_workflow_settings(cwd).get("state_labels", {})
    except (OSError, ValueError):
        labels = ISSUE_WORKFLOW_STATE_LABELS
    needs_label, in_progress_label = labels.get("needs_decision", "等你拍板"), labels.get("in_progress", "进行中")
    row = read_row(parsed, parsed["repo"])
    fields = {"status": "进行中", "blocker": ""}
    if row is not None:
        fields.update({
            "status": str(row.get("ask_prev_status") or "进行中"),
            "stage": args.stage or str(row.get("ask_prev_stage") or row.get("stage") or ""),
            "next_step": str(row.get("ask_prev_next_step") or row.get("next_step") or ""),
            "ask_prev_stage": "",
            "ask_prev_status": "",
            "ask_prev_next_step": "",
        })
    elif args.stage:
        fields["stage"] = args.stage
    update_row(parsed, fields, cwd=cwd, repo=parsed["repo"])
    for label, func in ((needs_label, remove_state_label), (in_progress_label, set_state_label)):
        reason = func(parsed["repo"], parsed["number"], label)
        if reason:
            sys.stderr.write(f"Warning: 更新“{label}”标签失败：{reason}\n")
    print(f"已解除等拍板：{args.ticket}")
