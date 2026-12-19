"""``agy-task.py ask``: park one ticket on the board and ask the user to decide."""

from pathlib import Path
import sys

from ..board_bridge import is_bridge_enabled, read_row, update_row
from ..compass_config import ISSUE_WORKFLOW_STATE_LABELS, load_issue_workflow_settings
from ..ticket_actions import remove_state_label, set_state_label
from ..tickets import parse_ticket

NAME = "ask"


def register(subparsers) -> None:
    parser = subparsers.add_parser(NAME, help="Park a ticket as 等你拍板 and notify the user")
    parser.add_argument("--ticket", required=True, help="Ticket in owner/repo#N form")
    parser.add_argument("--question", required=True, help="The decision the user must make")
    parser.add_argument("--recommend", "--recommendation", dest="recommend", required=True,
                        help="Supervisor recommendation shown on the board")
    parser.add_argument("--cwd", default=".", help="Project directory (default: current directory)")


def _notify(ticket: str, question: str, recommend: str) -> None:
    try:
        import notify

        notify.send_phone_notification("等你拍板", f"{ticket}：{question}\n建议：{recommend}")
    except Exception as exc:
        sys.stderr.write(f"Warning: 手机通知失败：{exc}\n")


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
    row = read_row(parsed, parsed["repo"]) or {}
    update_row(parsed, {
        "status": "等你拍板",
        "blocker": args.question,
        "next_step": args.recommend,
        "ask_prev_stage": row.get("stage", ""),
        "ask_prev_status": row.get("status", "进行中"),
        "ask_prev_next_step": row.get("next_step", ""),
    }, cwd=cwd, repo=parsed["repo"])
    for label, func in ((in_progress_label, remove_state_label), (needs_label, set_state_label)):
        reason = func(parsed["repo"], parsed["number"], label)
        if reason:
            sys.stderr.write(f"Warning: 更新“{label}”标签失败：{reason}\n")
    _notify(args.ticket, args.question, args.recommend)
    print(f"已挂起等你拍板：{args.ticket}")
