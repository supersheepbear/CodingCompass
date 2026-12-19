"""Approve only skips whose exact source condition explains this environment."""

import ast
import inspect
import os
from pathlib import Path
import sys
import unittest


def _syntax(source: str) -> str:
    return ast.dump(ast.parse(source, mode="eval").body)


def _platform_conditions() -> dict[str, bool]:
    return {
        _syntax('sys.platform == "win32"'): sys.platform == "win32",
        _syntax('os.name == "nt"'): os.name == "nt",
        _syntax('sys.platform.startswith("linux")'): sys.platform.startswith("linux"),
    }


def _platform_decorator(node: ast.expr, reason: str, conditions: dict[str, bool]) -> bool:
    if not isinstance(node, ast.Call) or len(node.args) != 2 or node.keywords:
        return False
    if (not isinstance(node.args[1], ast.Constant) or not isinstance(reason, str)
            or not reason.strip() or node.args[1].value != reason):
        return False
    condition = conditions.get(ast.dump(node.args[0]))
    if condition is None:
        return False
    decorator = ast.dump(node.func)
    return ((decorator == _syntax("unittest.skipUnless") and not condition)
            or (decorator == _syntax("unittest.skipIf") and condition))


def _runtime_guard(test: unittest.TestCase, method: ast.FunctionDef, reason: str) -> bool:
    """Known body guards have fixed test identities and exact AST shapes."""
    if test.id() == (
        "test_heavy_job_windows.WindowsChildTest."
        "test_interrupt_during_child_wait_kills_child_and_releases_lease"
    ):
        expected = 'if os.name != "nt":\n    self.skipTest("Windows Job Object path")'
        active = os.name != "nt" and reason == "Windows Job Object path"
    elif test.id() == "test_matt_staleness.TestMattStaleness.test_shared_skills_staleness":
        module = inspect.getmodule(type(test))
        if module is None:
            return False
        expected = ('if not MATT_REPO.exists():\n'
                    '    raise unittest.SkipTest(f"Matt repo {MATT_REPO} is absent")')
        active = not module.MATT_REPO.exists() and reason == f"Matt repo {module.MATT_REPO} is absent"
    elif test.id() == "test_repair_enforcement.TestRepairEnforcement.test_zero_pytest_injection_on_fake_project":
        module = inspect.getmodule(type(test))
        if module is None:
            return False
        expected = 'if not py:\n    self.skipTest("pytest is not installed in current Python environment or repo .venv")'
        active = (
            module._find_pytest_python() is None
            and reason == "pytest is not installed in current Python environment or repo .venv"
        )
    else:
        return False
    guard = ast.dump(ast.parse(expected).body[0])
    return active and any(ast.dump(node) == guard for node in method.body)


def allowed_environment_skips(skipped: list[tuple[unittest.TestCase, str]]) -> list[str]:
    """Return exact test ids; unknown source, reasons and conditions stay unapproved.

    Platform support is deliberately limited to the three expressions used by
    this suite. No test code or arbitrary condition is evaluated here.
    """
    conditions = _platform_conditions()
    sources: dict[str, ast.Module] = {}
    allowed = []
    for test, reason in skipped:
        cls = type(test)
        try:
            source = inspect.getsourcefile(cls)
            if source is None or cls.__qualname__ != cls.__name__:
                continue
            if source not in sources:
                sources[source] = ast.parse(Path(source).read_text(encoding="utf-8"))
        except (OSError, TypeError, SyntaxError, UnicodeError):
            continue
        definition = next((node for node in sources[source].body
                           if isinstance(node, ast.ClassDef) and node.name == cls.__name__), None)
        if definition is None:
            continue
        method = next((node for node in definition.body
                       if isinstance(node, ast.FunctionDef) and node.name == test.id().rsplit(".", 1)[-1]), None)
        decorators = definition.decorator_list + (method.decorator_list if method else [])
        if (any(_platform_decorator(node, reason, conditions) for node in decorators)
                or (method is not None and _runtime_guard(test, method, reason))):
            allowed.append(test.id())
    return allowed
