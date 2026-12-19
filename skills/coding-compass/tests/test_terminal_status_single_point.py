"""Mechanical guard: terminal latest_status writes only inside finish_run."""

from __future__ import annotations

import ast
from pathlib import Path
import sys
import tempfile
import unittest

TESTS_DIR = Path(__file__).resolve().parent
SCRIPTS_DIR = TESTS_DIR.parent / "scripts"
for _path in (SCRIPTS_DIR, TESTS_DIR):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from agy_task.model_policy import TERMINAL_STATUSES as POLICY_TERMINALS
from agy_task.stop import _TERMINAL_STATUSES as STOP_TERMINALS

TERMINALS = set(POLICY_TERMINALS) | set(STOP_TERMINALS) | {"PARTIAL"}
AGY_TASK_DIR = SCRIPTS_DIR / "agy_task"


def _is_latest_status(target: ast.expr) -> bool:
    return (
        isinstance(target, ast.Subscript)
        and isinstance(target.slice, ast.Constant)
        and target.slice.value == "latest_status"
    )


def _literal(node: ast.expr) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _allowed_ids(tree: ast.AST, path: Path) -> set[int]:
    if path.name != "run_folders.py":
        return set()
    allowed: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "finish_run":
            allowed.update(id(child) for child in ast.walk(node))
    return allowed


def scan_terminal_writes(root: Path) -> list[tuple[str, int, str]]:
    offenders: list[tuple[str, int, str]] = []
    for path in sorted(root.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        allowed = _allowed_ids(tree, path)
        for node in ast.walk(tree):
            if id(node) in allowed:
                continue
            if isinstance(node, (ast.Assign, ast.AnnAssign)):
                targets = (
                    node.targets if isinstance(node, ast.Assign) else [node.target]
                )
                value = _literal(node.value) if node.value is not None else None
                if value in TERMINALS and any(_is_latest_status(t) for t in targets):
                    offenders.append((str(path), node.lineno, value))
            elif isinstance(node, ast.Dict):
                for key, value in zip(node.keys, node.values):
                    literal = _literal(value)
                    if (
                        isinstance(key, ast.Constant)
                        and key.value == "latest_status"
                        and literal in TERMINALS
                    ):
                        offenders.append((str(path), node.lineno, literal))
    return offenders


class TerminalStatusSinglePointTest(unittest.TestCase):
    def test_real_tree_has_no_direct_terminal_writes(self):
        self.assertEqual(scan_terminal_writes(AGY_TASK_DIR), [])

    def test_new_direct_terminal_write_is_detected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "sample.py").write_text(
                'def bad(data):\n    data["latest_status"] = "ERROR"\n',
                encoding="utf-8",
            )
            (root / "running.py").write_text(
                'def ok(data):\n    data["latest_status"] = "RUNNING"\n',
                encoding="utf-8",
            )
            offenders = scan_terminal_writes(root)
            self.assertEqual(len(offenders), 1)
            self.assertEqual(offenders[0][2], "ERROR")


if __name__ == "__main__":
    unittest.main()
