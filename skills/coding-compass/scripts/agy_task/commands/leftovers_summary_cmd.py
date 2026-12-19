"""`agy-task.py leftovers-summary`: count one Markdown inventory table by status.

Only the rows of the single table that has both ID and status columns are counted;
prose, other tables and hand-written totals are ignored.
"""

import argparse
import re
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import TextIO

NAME = "leftovers-summary"

CANONICAL_STATUSES = ("FIXED", "ACCEPTED", "OUT-OF-SCOPE", "OPEN")
ID_COLUMNS = {"编号", "id"}
STATUS_COLUMNS = {"状态", "status"}
STATUS_ALIASES = {"OUT-OF-SCOPE-BY-DESIGN": "OUT-OF-SCOPE"}
_FIXED_WITH_NOTE = re.compile(r"^FIXED\s*[（(][^()（）]*[）)]$")
_SEPARATOR = re.compile(r"^:?-+:?$")
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")


class InputError(Exception):
    """The supplied file is not one usable inventory table."""


@dataclass
class _Table:
    line: int
    header: list[str]
    rows: list[tuple[int, list[str]]]


def register(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser(
        NAME,
        help="Count rows of one Markdown inventory table by status",
        description=(
            "Count rows by the status column of the one table that has both columns. "
            "Prose, fenced code blocks, other tables and hand-written totals are ignored."
        ),
        epilog=(
            "Columns: 编号 or id, plus 状态 or status. Statuses: FIXED, ACCEPTED, "
            "OUT-OF-SCOPE, OPEN; FIXED may carry one parenthesized note; "
            "OUT-OF-SCOPE-BY-DESIGN maps to OUT-OF-SCOPE. Any other value exits 2."
        ),
    )
    parser.add_argument(
        "--file", required=True, type=Path, help="Markdown inventory file"
    )


def _split_row(text: str) -> list[str]:
    cells: list[str] = []
    current: list[str] = []
    index = 0
    while index < len(text):
        char = text[index]
        nxt = text[index + 1] if index + 1 < len(text) else ""
        if char == "\\" and nxt in ("|", "\\"):
            current.append(nxt)
            index += 2
            continue
        if char == "|":
            cells.append("".join(current))
            current = []
        else:
            current.append(char)
        index += 1
    cells.append("".join(current))
    return cells


def _cells(line: str) -> list[str]:
    cells = [cell.strip() for cell in _split_row(line.strip())]
    if cells and cells[0] == "":
        cells = cells[1:]
    if cells and cells[-1] == "":
        cells = cells[:-1]
    return cells


def _is_separator(cells: list[str]) -> bool:
    return bool(cells) and all(
        _SEPARATOR.match(cell.replace(" ", "")) for cell in cells
    )


def _markdown_blocks(lines: list[str]) -> Iterator[list[tuple[int, str]]]:
    """Yield contiguous lines outside fenced code, preserving source line numbers.

    CommonMark fences have at most three leading spaces. Backtick info strings
    cannot contain backticks; closing fences need the same character, at least
    the opening length, and only spaces or tabs after the fence. An unclosed
    fence consumes the rest of the file.
    """
    block: list[tuple[int, str]] = []
    fence = ""
    for number, line in enumerate(lines, 1):
        match = _FENCE.fullmatch(line)
        if fence:
            if match:
                marker, tail = match.groups()
                if (
                    marker[0] == fence[0]
                    and len(marker) >= len(fence)
                    and not tail.strip(" \t")
                ):
                    fence = ""
            continue
        if match:
            marker, info = match.groups()
            if marker[0] == "~" or "`" not in info:
                if block:
                    yield block
                    block = []
                fence = marker
                continue
        block.append((number, line))
    if block:
        yield block


def _tables(lines: list[str]) -> list[_Table]:
    tables: list[_Table] = []
    for block in _markdown_blocks(lines):
        index = 0
        while index + 1 < len(block):
            number, line = block[index]
            next_line = block[index + 1][1]
            header, separator = _cells(line), _cells(next_line)
            if (
                "|" in line
                and "|" in next_line
                and len(header) == len(separator)
                and len(header) >= 2
                and _is_separator(separator)
            ):
                rows: list[tuple[int, list[str]]] = []
                cursor = index + 2
                while (
                    cursor < len(block)
                    and block[cursor][1].strip()
                    and "|" in block[cursor][1]
                ):
                    row_number, row = block[cursor]
                    rows.append((row_number, _cells(row)))
                    cursor += 1
                tables.append(_Table(number, header, rows))
                index = cursor
                continue
            index += 1
    return tables


def _column(header: list[str], names: set[str]) -> int | None:
    for index, cell in enumerate(header):
        if cell.lower() in names:
            return index
    return None


def _pick_table(tables: list[_Table]) -> tuple[_Table, int, int]:
    matching: list[tuple[_Table, int, int]] = []
    for table in tables:
        id_index = _column(table.header, ID_COLUMNS)
        status_index = _column(table.header, STATUS_COLUMNS)
        if id_index is not None and status_index is not None:
            matching.append((table, id_index, status_index))
    if len(matching) > 1:
        lines = ", ".join(str(table.line) for table, _, _ in matching)
        raise InputError(
            f"ambiguous: {len(matching)} tables have ID and status columns (lines {lines}); keep exactly one"
        )
    if matching:
        return matching[0]
    id_only = [
        table for table in tables if _column(table.header, ID_COLUMNS) is not None
    ]
    if id_only:
        raise InputError(
            f"missing status column (状态 or status) in table at line {id_only[0].line}"
        )
    status_only = [
        table for table in tables if _column(table.header, STATUS_COLUMNS) is not None
    ]
    if status_only:
        raise InputError(
            f"missing ID column (编号 or id) in table at line {status_only[0].line}"
        )
    raise InputError(
        "no inventory table with ID (编号 or id) and status (状态 or status) columns"
    )


def _canonical(value: str) -> str | None:
    if value in CANONICAL_STATUSES:
        return value
    if _FIXED_WITH_NOTE.match(value):
        return "FIXED"
    return STATUS_ALIASES.get(value)


def _counts(table: _Table, id_index: int, status_index: int) -> dict[str, int]:
    if not table.rows:
        raise InputError(f"table at line {table.line} has no data rows")
    seen: dict[str, int] = {}
    counts: dict[str, int] = dict.fromkeys(CANONICAL_STATUSES, 0)
    for line, cells in table.rows:
        if len(cells) != len(table.header):
            raise InputError(
                f"line {line}: malformed row ({len(cells)} cells, header has {len(table.header)})"
            )
        item_id = cells[id_index]
        if not item_id:
            raise InputError(f"line {line}: missing ID")
        if item_id in seen:
            raise InputError(
                f"line {line}: duplicate ID '{item_id}' (first at line {seen[item_id]})"
            )
        seen[item_id] = line
        raw = cells[status_index]
        if not raw:
            raise InputError(f"line {line}: missing status for ID '{item_id}'")
        status = _canonical(raw)
        if status is None:
            raise InputError(f"line {line}: unknown status '{raw}' for ID '{item_id}'")
        counts[status] += 1
    return counts


def _utf8(stream: TextIO) -> None:
    reconfigure = getattr(stream, "reconfigure", None)
    if reconfigure is not None:
        reconfigure(encoding="utf-8")


def run(args: argparse.Namespace) -> None:
    _utf8(sys.stdout)
    _utf8(sys.stderr)
    path = args.file.expanduser()
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        sys.stderr.write(f"Error: cannot read '{path}': {exc}\n")
        sys.exit(1)
    try:
        table, id_index, status_index = _pick_table(_tables(text.splitlines()))
        counts = _counts(table, id_index, status_index)
    except InputError as exc:
        sys.stderr.write(f"Error: {exc}\n")
        sys.exit(2)
    bucket_total = sum(counts.values())
    item_total = len(table.rows)
    if bucket_total != item_total:
        sys.stderr.write(
            f"Error: reconciliation failed: bucket total {bucket_total} != item total {item_total}\n"
        )
        sys.exit(2)
    for status in CANONICAL_STATUSES:
        print(f"{status}: {counts[status]}")
    print(f"items: {item_total}")
    buckets = " + ".join(str(counts[status]) for status in CANONICAL_STATUSES)
    print(
        f"reconcile: {buckets} = {bucket_total}, bucket total = {bucket_total}, item total = {item_total}"
    )
