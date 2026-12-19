"""`agy-task.py plan-summary` subcommand: read-only counts for a known ticket list.

The original cap is the parent-spec baseline from references/plan-format.md (at most 4
implementation tickets); exceptions record that baseline and never rewrite it.
"""

import json
from pathlib import Path
import sys

from ..tickets import parse_ticket

NAME = "plan-summary"

COUNTING_BASIS = (
    "显式清单：tickets[] 中 kind=implementation 的唯一 ID；"
    "planned 含 done，done 是 planned 的子集；不从运行记录或工单状态推断"
)
SPEC_TICKET_LIMIT = 4
KINDS = ("implementation", "investigation", "review")
STATES = ("planned", "done")
EXCLUDED_KINDS = ("investigation", "review")


def register(subparsers) -> None:
    parser = subparsers.add_parser(
        NAME,
        help="Read-only counts for a known implementation-ticket list (schema 1 JSON manifest)",
    )
    parser.add_argument("--file", required=True, help="Manifest JSON supplied by the caller from the known plan")


def _ticket_identity(value: object, label: str, errors: list[str]) -> dict | None:
    parsed = parse_ticket(value) if isinstance(value, str) else None
    if not parsed:
        errors.append(f"{label}: 需要 owner/repo#N，实际 {value!r}")
        return None
    return {"id": f"{parsed['repo']}#{parsed['number']}", "key": (parsed["repo"].lower(), parsed["number"])}


def _positive_int(value: object) -> bool:
    return type(value) is int and value > 0


def _nonempty_text(value: object) -> bool:
    if not isinstance(value, str) or not value.strip():
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _summarize(data: dict) -> tuple[dict | None, list[str]]:
    errors = []
    schema = data.get("schema")
    if type(schema) is not int or schema != 1:
        errors.append(f"schema: 需要 1，实际 {schema!r}")
    spec = _ticket_identity(data.get("spec"), "spec", errors)

    cap = data.get("cap")
    if not _positive_int(cap):
        errors.append(f"cap: 需要正整数，实际 {cap!r}")

    tickets = data.get("tickets")
    if not isinstance(tickets, list):
        errors.append("tickets: 需要列表")
        tickets = []

    records = {}
    duplicates = 0
    for index, ticket in enumerate(tickets):
        label = f"tickets[{index}]"
        if not isinstance(ticket, dict):
            errors.append(f"{label}: 需要对象")
            continue
        parsed = _ticket_identity(ticket.get("id"), f"{label}.id", errors)
        kind, state = ticket.get("kind"), ticket.get("state")
        if kind not in KINDS:
            errors.append(f"{label}.kind: 需要 {'、'.join(KINDS)} 之一，实际 {kind!r}")
        if state not in STATES:
            errors.append(f"{label}.state: 需要 {'、'.join(STATES)} 之一，实际 {state!r}")
        if parsed is None:
            continue
        record = {"id": parsed["id"], "kind": kind, "state": state}
        previous = records.get(parsed["key"])
        if previous is None:
            records[parsed["key"]] = record
        elif previous == record:
            duplicates += 1
        else:
            errors.append(
                f"{label}: {parsed['id']} 与前面的重复记录冲突："
                f"{previous['kind']}/{previous['state']} 对 {kind}/{state}"
            )

    raw_exceptions = data.get("exceptions")
    if not isinstance(raw_exceptions, list):
        errors.append("exceptions: 需要列表")
        raw_exceptions = []

    exceptions = []
    for index, item in enumerate(raw_exceptions):
        label = f"exceptions[{index}]"
        if not isinstance(item, dict):
            errors.append(f"{label}: 需要对象")
            continue
        original_cap = item.get("original_cap")
        if not _positive_int(original_cap):
            errors.append(f"{label}.original_cap: 需要正整数，实际 {original_cap!r}")
        elif original_cap != SPEC_TICKET_LIMIT:
            errors.append(f"{label}.original_cap: 需要父规格基准 {SPEC_TICKET_LIMIT}，实际 {original_cap}")
        fields = {}
        for field in ("scope", "source", "approved_words"):
            value = item.get(field)
            if not _nonempty_text(value):
                errors.append(f"{label}.{field}: 需要可编码为 UTF-8 的非空文本，实际 {value!r}")
                value = ""
            fields[field] = value
        exceptions.append({"original_cap": original_cap, **fields})

    if _positive_int(cap) and cap > SPEC_TICKET_LIMIT and not raw_exceptions:
        errors.append(f"cap: {cap} 超过父规格基准 {SPEC_TICKET_LIMIT}，需要带来源的例外")

    if errors:
        return None, errors

    implementation = [r for r in records.values() if r["kind"] == "implementation"]
    return {
        "spec": spec["id"],
        "cap": cap,
        "planned": len(implementation),
        "done": sum(1 for r in implementation if r["state"] == "done"),
        "exceptions": exceptions,
        "excluded": [r for r in records.values() if r["kind"] in EXCLUDED_KINDS],
        "duplicates": duplicates,
    }, []


def _print_summary(summary: dict) -> None:
    print(f"Spec: {summary['spec']}")
    print(f"计数口径: {COUNTING_BASIS}")
    print(f"实施票: 已规划 {summary['planned']} / 已完成 {summary['done']} / 上限 {summary['cap']}")
    print(f"原上限: {SPEC_TICKET_LIMIT}（父规格基准，例外不改写）")
    for index, item in enumerate(summary["exceptions"], 1):
        print(f"例外 {index}: 范围={item['scope']}; 来源={item['source']}; 批准原话={item['approved_words']}")
    if summary["excluded"]:
        parts = []
        for kind in EXCLUDED_KINDS:
            ids = [r["id"] for r in summary["excluded"] if r["kind"] == kind]
            if ids:
                parts.append(f"{kind} {len(ids)}（{'、'.join(ids)}）")
        print(f"排除非实施记录: {'; '.join(parts)}")
    if summary["duplicates"]:
        print(f"去重: {summary['duplicates']} 条完全相同的重复记录")
    over_cap = summary["planned"] > summary["cap"]
    over_original = summary["planned"] > SPEC_TICKET_LIMIT
    if over_cap or over_original:
        if over_cap and over_original:
            detail = f"超过当前上限 {summary['cap']} 和原上限 {SPEC_TICKET_LIMIT}"
        elif over_cap:
            detail = f"超过当前上限 {summary['cap']}"
        else:
            detail = f"超过原上限 {SPEC_TICKET_LIMIT}（当前上限 {summary['cap']} 依赖带来源的例外）"
        print(
            f"警告: 已规划 {summary['planned']} 张实施票，{detail}。"
            "这是提示，不是继续的授权；范围变更按 plan-format.md 的累计规则处理。"
        )


def run(args) -> None:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    path = Path(args.file).expanduser()
    try:
        raw = path.read_bytes()
    except OSError as exc:
        sys.stderr.write(f"Error: 无法读取计划清单 '{path}': {exc}\n")
        sys.exit(2)
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        sys.stderr.write(f"Error: 计划清单不是合法的 UTF-8 JSON '{path}': {exc}\n")
        sys.exit(2)
    if not isinstance(data, dict):
        sys.stderr.write(f"Error: 计划清单顶层需要 JSON 对象 '{path}'\n")
        sys.exit(2)
    summary, errors = _summarize(data)
    if errors:
        sys.stderr.write(f"Error: 计划清单无效 '{path}':\n")
        for error in errors:
            sys.stderr.write(f"  - {error}\n")
        sys.exit(2)
    _print_summary(summary)
