#!/usr/bin/env python3
"""Mechanical python-package-development checks for a repository.

Reads [tool.python-package-development] from <repo>/pyproject.toml:
package (import folder under src/), and optional max_file_lines, max_test_ratio
and max_depth. File length over `.py`, `.pyi` and `.rs` files under the four
code folders blocks only when `max_file_lines` is set (warns above 350 if unset).
Depth blocks when `max_depth` is set; `max_test_ratio` warns only (non-blocking).
A public subpackage `__init__` exports 1-5 names; an `_`-prefixed internal
package's module body is exactly an optional docstring followed by the single
assignment `__all__ = []`.
Prints every violation and exits 1; prints warnings and exits 0 when only warnings
apply; prints a skip note when the table is absent.
"""

import argparse
import ast
import os
from pathlib import Path
import sys
import tomllib

CODE_DIRS = ("src", "tests", "benchmarks", "apps")
SOURCE_SUFFIXES = (".py", ".pyi", ".rs")
DEFAULT_MAX_FILE_LINES = 350
TMP_FIXTURES = {"tmp_path", "tmp_path_factory"}


def _config(root: Path) -> dict | None:
    pyproject = root / "pyproject.toml"
    if not pyproject.is_file():
        return None
    try:
        data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise ValueError(f"Invalid pyproject.toml: {e}") from e
    tool = data.get("tool")
    if tool is None:
        return None
    if not isinstance(tool, dict):
        raise ValueError("Invalid pyproject.toml: [tool] must be a table")
    cfg = tool.get("python-package-development")
    if cfg is not None and not isinstance(cfg, dict):
        raise ValueError("Invalid pyproject.toml: [tool.python-package-development] must be a table")
    return cfg


def _max_file_lines(cfg: dict) -> int | None:
    val = cfg.get("max_file_lines")
    if val is None:
        return None
    if isinstance(val, bool) or not isinstance(val, int) or val <= 0:
        raise ValueError(f"Invalid [tool.python-package-development].max_file_lines: {val!r}")
    return val


def _line_count(path: Path) -> int:
    return len(path.read_text(encoding="utf-8").splitlines())


def _tree(path: Path, *, type_comments: bool = False) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), type_comments=type_comments)


def _check_sizes(
    root: Path, limit: int | None, ratio: float | None, warnings: list[str] | None = None,
) -> list[str]:
    problems = []
    cap = limit if limit is not None else DEFAULT_MAX_FILE_LINES
    for folder in CODE_DIRS:
        for suffix in SOURCE_SUFFIXES:
            for path in sorted((root / folder).rglob(f"*{suffix}")):
                count = _line_count(path)
                if count > cap:
                    rel = path.relative_to(root).as_posix()
                    if limit is not None:
                        problems.append(f"{rel}: {count} lines (max {limit})")
                    elif warnings is not None:
                        warnings.append(
                            f"Warning: {rel}: {count} lines (advisory {cap}; "
                            "check responsibilities first — no max_file_lines configured)"
                        )
    if ratio is not None:
        src = sum(_line_count(path) for path in (root / "src").rglob("*.py"))
        tests = sum(_line_count(path) for path in (root / "tests").rglob("*.py"))
        if src and tests > ratio * src and warnings is not None:
            warnings.append(
                f"Warning: tests total {tests} lines vs src {src} (ratio {tests / src:.2f} > {ratio:g}; "
                "由架构审查找重复测试，不许为了凑比例删掉守独立风险的测试)"
            )
    return problems


def _module_assignment(body: list[ast.stmt], name: str) -> ast.Assign | ast.AnnAssign | None:
    for node in body:
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == name for target in node.targets
        ):
            return node
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id == name:
            return node
    return None


def _module_value(body: list[ast.stmt], name: str) -> ast.expr | None:
    node = _module_assignment(body, name)
    return node.value if node is not None else None


def _static_names(value: ast.expr | None) -> list[str] | None:
    """Read a literal list/tuple, including concatenation; None when dynamic."""
    if isinstance(value, (ast.List, ast.Tuple)):
        names = []
        for item in value.elts:
            if not (isinstance(item, ast.Constant) and isinstance(item.value, str)):
                return None
            names.append(item.value)
        return names
    if isinstance(value, ast.BinOp) and isinstance(value.op, ast.Add):
        left = _static_names(value.left)
        right = _static_names(value.right)
        if left is None or right is None:
            return None
        return left + right
    return None


def _exports(tree: ast.Module) -> tuple[bool, list[str] | None]:
    """Return (assigned, names); names is None when __all__ is not static."""
    node = _module_assignment(tree.body, "__all__")
    if node is None:
        return False, None
    return True, _static_names(node.value)


def _is_docstring(node: ast.stmt) -> bool:
    return (isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str))


def _is_empty_all(node: ast.stmt) -> bool:
    """Exactly `__all__ = []`: one name target, an empty list literal, no type comment."""
    return (
        isinstance(node, ast.Assign)
        and len(node.targets) == 1
        and isinstance(node.targets[0], ast.Name)
        and node.targets[0].id == "__all__"
        and isinstance(node.value, ast.List)
        and not node.value.elts
        and node.type_comment is None
    )


def _snippet(node: ast.stmt) -> str:
    text = ast.unparse(node).splitlines()[0]
    return text if len(text) <= 60 else text[:57] + "..."


def _internal_init_problems(tree: ast.Module, where: str) -> list[str]:
    """Allow only: optional docstring, then one `__all__ = []`. Reject every other body."""
    start = 1 if tree.body and _is_docstring(tree.body[0]) else 0
    rest = tree.body[start:]
    if not rest:
        return [f"{where}: internal package __init__ must declare exactly `__all__ = []`"]
    rule = "internal package __init__ may hold only a docstring and exactly `__all__ = []`"
    if not _is_empty_all(rest[0]):
        return [f"{where}:{rest[0].lineno}: {rule}; found `{_snippet(rest[0])}`"]
    if len(rest) > 1:
        return [f"{where}:{rest[1].lineno}: {rule}; found `{_snippet(rest[1])}`"]
    return []


def _check_layout(root: Path, package: str, max_depth: int | None) -> list[str]:
    base = root / "src" / package
    if not base.is_dir():
        return [f"src/{package}: package folder not found"]
    problems = []
    for current, dirs, _ in os.walk(base):
        dirs[:] = [name for name in dirs if not name.startswith((".", "__"))]
        if max_depth is None:
            continue
        for name in dirs:
            path = Path(current) / name
            depth = len(path.relative_to(base).parts)
            if depth > max_depth:
                where = path.relative_to(root).as_posix()
                problems.append(f"{where}: {depth} folder levels under src/{package} (max {max_depth})")
    inits = [
        path
        for path in sorted(base.rglob("__init__.py"))
        if path.parent != base
        and not any(part.startswith((".", "__")) for part in path.parent.relative_to(base).parts)
    ]
    for init in inits:
        where = init.relative_to(root).as_posix()
        internal = any(part.startswith("_") for part in init.parent.relative_to(base).parts)
        tree = _tree(init, type_comments=internal)
        if not ast.get_docstring(tree):
            problems.append(f"{where}: missing module docstring")
        if internal:
            problems += _internal_init_problems(tree, where)
            continue
        assigned, exports = _exports(tree)
        if not assigned:
            problems.append(f"{where}: missing __all__")
        elif exports is None:
            problems.append(f"{where}: __all__ is not a static list of names; write a literal list")
        elif not 1 <= len(exports) <= 5:
            problems.append(f"{where}: __all__ has {len(exports)} names (expected 1-5)")
    return problems


def _check_names(root: Path) -> list[str]:
    problems = []
    for path in sorted((root / "src").rglob("*")):
        where = path.relative_to(root).as_posix()
        if path.name == "utils.py":
            problems.append(f"{where}: no utils.py; name the file by its job")
        if path.is_dir() and path.name == "common":
            problems.append(f"{where}: no common/; name the folder by its content")
    return problems


def _is_file_io(node: ast.AST) -> bool:
    target = node.func if isinstance(node, ast.Call) else node
    return isinstance(target, ast.Attribute) and target.attr == "file_io"


def _marked_pytestmark(body: list[ast.stmt]) -> bool:
    value = _module_value(body, "pytestmark")
    if value is None:
        return False
    marks = value.elts if isinstance(value, (ast.List, ast.Tuple)) else [value]
    return any(_is_file_io(mark) for mark in marks)


def _file_io_marked(decorators: list[ast.expr]) -> bool:
    return any(_is_file_io(item) for item in decorators)


def _check_file_io(root: Path) -> list[str]:
    """Report module-level test functions that use tmp_path without a file_io mark.

    Tests defined inside a class are out of scope; the rule targets plain test functions.
    """
    problems = []
    for path in sorted((root / "tests").rglob("test_*.py")):
        tree = _tree(path)
        if _marked_pytestmark(tree.body):
            continue
        for node in tree.body:
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            args = node.args
            names = {arg.arg for arg in args.posonlyargs + args.args + args.kwonlyargs}
            fixtures = names & TMP_FIXTURES
            if node.name.startswith("test_") and fixtures and not _file_io_marked(node.decorator_list):
                where = path.relative_to(root).as_posix()
                problems.append(f"{where}:{node.lineno}: {node.name} uses {sorted(fixtures)[0]}; mark it file_io")
    return problems


def check(root: Path, config: dict, warnings: list[str] | None = None) -> list[str]:
    limit = _max_file_lines(config)
    ratio = config.get("max_test_ratio")
    max_depth = config.get("max_depth")
    problems = _check_sizes(
        root, limit, float(ratio) if ratio is not None else None, warnings=warnings,
    )
    problems += _check_names(root) + _check_file_io(root)
    if config.get("package"):
        problems += _check_layout(root, str(config["package"]), int(max_depth) if max_depth is not None else None)
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.cwd(), help="Repository root")
    args = parser.parse_args(argv)
    root = args.root.resolve()
    try:
        config = _config(root)
        if config is None:
            print("No [tool.python-package-development] in pyproject.toml; nothing to check.")
            return 0
        warnings: list[str] = []
        problems = check(root, config, warnings=warnings)
    except ValueError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1
    if warnings:
        print("\n".join(warnings))
    if problems:
        print("\n".join(problems))
        print(f"{len(problems)} violation(s); rules: python-package-development sections 4, 8, 10.")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
