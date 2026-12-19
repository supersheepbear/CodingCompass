"""Tests for `agy-task.py leftovers-summary` counting one Markdown inventory table."""

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

CLI = Path(__file__).resolve().parents[1] / "scripts" / "agy-task.py"


def _table(rows: list[tuple[str, str]]) -> str:
    lines = ["| 编号 | 状态 | 说明 |", "| --- | --- | --- |"]
    lines.extend(f"| {item_id} | {status} | note |" for item_id, status in rows)
    return "\n".join(lines)


def _historical_rows() -> list[tuple[str, str]]:
    rows = [(f"F{i:02d}", "FIXED") for i in range(80)]
    rows.append(("D1", "FIXED（文档项，无测试）"))
    rows.append(("A1", "ACCEPTED"))
    rows.extend((f"S{i:02d}", "OUT-OF-SCOPE") for i in range(12))
    rows.append(("S99", "OUT-OF-SCOPE-BY-DESIGN"))
    rows.extend((f"O{i:02d}", "OPEN") for i in range(10))
    return rows


class LeftoversSummaryTest(unittest.TestCase):
    def setUp(self) -> None:
        holder = tempfile.TemporaryDirectory(prefix="test_leftovers_")
        self.addCleanup(holder.cleanup)
        self.root = Path(holder.name)

    def _run(
        self, text: str, name: str = "inventory.md"
    ) -> tuple[subprocess.CompletedProcess[str], Path, bytes]:
        path = self.root / name
        path.write_text(text, encoding="utf-8")
        before = path.read_bytes()
        proc = subprocess.run(
            [sys.executable, str(CLI), "leftovers-summary", "--file", str(path)],
            capture_output=True,
            check=False,
            text=True,
            encoding="utf-8",
        )
        return proc, path, before

    def test_counts_rows_and_ignores_prose_other_tables_and_totals(self) -> None:
        unrelated = "| 分类 | 数量 |\n| --- | --- |\n| 总计 | 109 |"
        text = (
            "# 清单\n\n手写总计：109 项。\n\n"
            + _table(_historical_rows())
            + "\n\n"
            + unrelated
            + "\n\n结尾说明：共 109 条。\n"
        )

        proc, path, before = self._run(text)

        self.assertEqual(proc.returncode, 0, proc.stderr)
        lines = proc.stdout.splitlines()
        self.assertEqual(
            lines[:4], ["FIXED: 81", "ACCEPTED: 1", "OUT-OF-SCOPE: 13", "OPEN: 10"]
        )
        self.assertIn("items: 105", lines)
        self.assertIn(
            "reconcile: 81 + 1 + 13 + 10 = 105, bucket total = 105, item total = 105",
            lines,
        )
        self.assertEqual(path.read_bytes(), before)

    def test_validation_errors_exit_2_and_name_the_offending_row_or_column(
        self,
    ) -> None:
        cases = {
            "unknown-status": (_table([("X1", "FIXED-ISH")]), ("line 3", "X1")),
            "unknown-suffix": (
                _table([("X2", "OUT-OF-SCOPE-BY-DESIGN-EXTRA")]),
                ("line 3", "X2"),
            ),
            "duplicate-id": (
                _table([("D1", "OPEN"), ("D1", "FIXED")]),
                ("line 4", "duplicate ID 'D1'"),
            ),
            "missing-id": (
                "| 编号 | 状态 |\n| --- | --- |\n|  | OPEN |",
                ("line 3", "missing ID"),
            ),
            "missing-status-cell": (
                "| 编号 | 状态 |\n| --- | --- |\n| E1 |  |",
                ("line 3", "E1"),
            ),
            "missing-status-column": (
                "| 编号 | 说明 |\n| --- | --- |\n| E1 | x |",
                ("missing status column", "line 1"),
            ),
            "empty-table": (
                "| 编号 | 状态 |\n| --- | --- |",
                ("no data rows", "line 1"),
            ),
            "malformed-row": (
                "| 编号 | 状态 |\n| --- | --- |\n| M1 | OPEN | extra |",
                ("line 3", "malformed"),
            ),
            "ambiguous-tables": (
                _table([("A1", "OPEN")]) + "\n\n" + _table([("A2", "OPEN")]),
                ("ambiguous", "lines 1, 5"),
            ),
        }
        for name, (text, needles) in cases.items():
            with self.subTest(name=name):
                proc, _, _ = self._run(text, f"{name}.md")
                self.assertEqual(proc.returncode, 2, proc.stderr)
                self.assertNotIn("FIXED:", proc.stdout)
                self.assertNotIn("items:", proc.stdout)
                for needle in needles:
                    self.assertIn(needle, proc.stderr)

    def test_fenced_code_example_is_not_an_inventory(self) -> None:
        example = "```markdown\n" + _table([("X1", "OPEN")]) + "\n```"
        real = _table([("A1", "OPEN")])

        with self.subTest(case="example plus real table"):
            proc, _, _ = self._run(example + "\n\n" + real, "both.md")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("items: 1", proc.stdout.splitlines())

        with self.subTest(case="only example"):
            proc, _, _ = self._run(example, "only-example.md")
            self.assertEqual(proc.returncode, 2, proc.stderr)
            self.assertIn("no inventory table", proc.stderr)

    def test_escaped_pipe_stays_inside_its_cell(self) -> None:
        text = (
            "| 编号 | 状态 | 说明 |\n"
            "| --- | --- | --- |\n"
            "| A1 | OPEN | before \\| after |\n"
        )

        proc, _, _ = self._run(text, "escaped-pipe.md")

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("OPEN: 1", proc.stdout.splitlines())
        self.assertIn("items: 1", proc.stdout.splitlines())

    def test_fence_forms_hide_examples_and_preserve_adjacent_inventory(self) -> None:
        example = _table([("EXAMPLE", "FIXED")])
        real = _table([("A1", "OPEN")])
        forms = [
            ("plain-backticks", "```", "", "```"),
            ("plain-tildes", "~~~", "", "~~~"),
            ("longer-backtick-close", "````markdown", "", "``````"),
            ("longer-tilde-close", "~~~~markdown", "", "~~~~~~"),
            ("backtick-info-pipe", "```text | example", "", "```"),
            ("tilde-info-backtick", "~~~text ` | example", "", "~~~"),
            ("four-space-false-close", "```markdown", "    ```\n", "```"),
            ("tab-false-close", "```markdown", "\t```\n", "```"),
            ("short-backtick-false-close", "````", "```\n", "````"),
            ("short-tilde-false-close", "~~~~", "~~~\n", "~~~~"),
            ("wrong-tilde-close", "```", "~~~\n", "```"),
            ("wrong-backtick-close", "~~~", "```\n", "~~~"),
            ("text-false-close", "```", "```text\n", "```"),
            ("pipe-false-close", "~~~", "~~~ | example\n", "~~~"),
            ("backtick-close-whitespace", "```", "", "``` \t"),
            ("tilde-close-whitespace", "~~~", "", "~~~\t "),
        ]
        for marker in ("```", "~~~"):
            for opening_indent in range(4):
                for closing_indent in range(4):
                    forms.append(
                        (
                            f"{marker}-{opening_indent}-{closing_indent}",
                            " " * opening_indent + marker + "markdown",
                            "",
                            " " * closing_indent + marker,
                        )
                    )
        for name, opening, false_close, closing in forms:
            fenced = f"{opening}\n{false_close}{example}\n{closing}"
            for position in ("before", "after", "only"):
                with self.subTest(form=name, position=position):
                    # No blank line: both header detection and row collection
                    # must share the scanner's block boundaries.
                    text = {
                        "before": fenced + "\n" + real,
                        "after": real + "\n" + fenced,
                        "only": fenced,
                    }[position]
                    proc, path, before = self._run(text)
                    self.assertEqual(path.read_bytes(), before)
                    if position == "only":
                        self.assertEqual(proc.returncode, 2, proc.stderr)
                        self.assertIn("no inventory table", proc.stderr)
                        self.assertEqual(proc.stdout, "")
                    else:
                        self.assertEqual(proc.returncode, 0, proc.stderr)
                        self.assertEqual(
                            proc.stdout.splitlines(),
                            [
                                "FIXED: 0",
                                "ACCEPTED: 0",
                                "OUT-OF-SCOPE: 0",
                                "OPEN: 1",
                                "items: 1",
                                "reconcile: 0 + 0 + 0 + 1 = 1, bucket total = 1, item total = 1",
                            ],
                        )

    def test_block_boundaries_preserve_public_results_and_source_lines(self) -> None:
        real = _table([("A1", "OPEN")])
        example = _table([("EXAMPLE", "FIXED")])
        cases = {
            "four-space-not-opener": ("    ```\n" + real, 0, "OPEN: 1"),
            "tab-not-opener": ("\t~~~\n" + real, 0, "OPEN: 1"),
            "two-backticks-not-opener": ("``\n" + real, 0, "OPEN: 1"),
            "two-tildes-not-opener": ("~~\n" + real, 0, "OPEN: 1"),
            "backtick-in-info-not-opener": ("```bad`info\n" + real, 0, "OPEN: 1"),
            "unclosed-backticks": ("```markdown\n" + example, 2, "no inventory table"),
            "unclosed-tildes": ("~~~markdown\n" + example, 2, "no inventory table"),
            "inventory-before-unclosed": (
                real + "\n```text | example\n" + example,
                0,
                "OPEN: 1",
            ),
            "table-cannot-cross-code": (
                "| id | status |\n```\nexample\n```\n| --- | --- |\n| A1 | OPEN |",
                2,
                "no inventory table",
            ),
            "rows-cannot-cross-code": (
                "| id | status |\n| --- | --- |\n~~~\nexample\n~~~\n| A1 | OPEN |",
                2,
                "no data rows",
            ),
            "second-table-after-code": (
                real + "\n```\n" + example + "\n```\n" + _table([("A2", "OPEN")]),
                2,
                "lines 1, 9",
            ),
            "error-after-code-keeps-line": (
                "~~~\n" + example + "\n~~~\n" + _table([("BAD", "UNKNOWN")]),
                2,
                "line 8",
            ),
            "escaped-pipe-adjacent-to-code": (
                "| id | status | note |\n| --- | --- | --- |\n| A1 | OPEN | before \\| after |\n"
                "```text | example\n" + example + "\n```",
                0,
                "OPEN: 1",
            ),
            "unrelated-table-after-code": (
                "~~~\n"
                + example
                + "\n~~~\n| other | count |\n| --- | --- |\n| total | 9 |\n\n"
                + real,
                0,
                "OPEN: 1",
            ),
        }
        for name, (text, code, message) in cases.items():
            with self.subTest(case=name):
                proc, path, before = self._run(text)
                self.assertEqual(proc.returncode, code, proc.stderr)
                self.assertEqual(path.read_bytes(), before)
                if code:
                    self.assertIn(message, proc.stderr)
                    self.assertEqual(proc.stdout, "")
                else:
                    self.assertIn(message, proc.stdout.splitlines())
                    self.assertIn("FIXED: 0", proc.stdout.splitlines())
                    self.assertIn("items: 1", proc.stdout.splitlines())

    def test_missing_file_reports_a_read_error(self) -> None:
        missing = self.root / "absent.md"

        proc = subprocess.run(
            [sys.executable, str(CLI), "leftovers-summary", "--file", str(missing)],
            capture_output=True,
            check=False,
            text=True,
            encoding="utf-8",
        )

        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn(str(missing), proc.stderr)
        self.assertNotIn("items:", proc.stdout)


if __name__ == "__main__":
    unittest.main()
