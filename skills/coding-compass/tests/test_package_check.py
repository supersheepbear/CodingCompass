"""Tests for the python-package-development checker and its ship hook."""

import ast
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

COMPASS_DIR = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = COMPASS_DIR / "scripts"
PACKAGE_SCRIPTS_DIR = COMPASS_DIR.parent / "python-package-development" / "scripts"
for path in (SCRIPTS_DIR, PACKAGE_SCRIPTS_DIR):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

import check_package
from agy_task.ship_checks import check_python_package

CHECKER = PACKAGE_SCRIPTS_DIR / "check_package.py"
TABLE = '[tool.python-package-development]\npackage = "pkg"\n'
SIZED_TABLE = TABLE + "max_file_lines = 350\nmax_test_ratio = 1.3\n"
LIMITED_TABLE = SIZED_TABLE + "max_depth = 2\n"


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


class PackageCheckCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="test_package_check_"))

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)


class TestPackageChecker(PackageCheckCase):
    def _run(self) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(CHECKER), "--root", str(self.root)],
            capture_output=True,
            text=True,
            encoding="utf-8",
        )

    def test_clean_repo_passes_silently(self):
        _write(self.root / "pyproject.toml", TABLE)
        _write(self.root / "src/pkg/report/__init__.py", '"""Reports."""\n\n__all__ = ["render"]\n')
        _write(self.root / "src/pkg/report/render.py", "def render() -> str:\n    return 'x'\n")
        _write(self.root / "tests/test_report.py", "def test_render() -> None:\n    assert render\n")

        res = self._run()

        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertEqual(res.stdout.strip(), "")

    def test_each_violation_kind_is_reported(self):
        _write(self.root / "pyproject.toml", LIMITED_TABLE)
        exports = "".join(f'    "n{i}",\n' for i in range(6))
        _write(self.root / "src/pkg/report/__init__.py", f"__all__ = [\n{exports}]\n")
        _write(self.root / "src/pkg/report/long_file.py", "x = 1\n" * 351)
        _write(self.root / "src/pkg/report/deep/nested/leaf.py", "x = 1\n")
        _write(self.root / "src/pkg/report/utils.py", "x = 1\n")
        _write(self.root / "src/pkg/common/__init__.py", '"""Common."""\n\n__all__ = ["x"]\n')
        _write(self.root / "tests/test_io.py", "def test_reads(tmp_path) -> None:\n    assert tmp_path\n")
        _write(self.root / "tests/test_big.py", "x = 1\n" * 700)

        res = self._run()

        self.assertEqual(res.returncode, 1)
        for needle in (
            "src/pkg/report/__init__.py: missing module docstring",
            "__all__ has 6 names",
            "long_file.py: 351 lines",
            "3 folder levels under src/pkg",
            "no utils.py",
            "no common/",
            "test_reads uses tmp_path",
            "tests/test_big.py: 700 lines",
            "Warning: tests total",
            "8 violation(s)",
        ):
            self.assertIn(needle, res.stdout)

    def test_annotated_all_is_recognised(self):
        _write(self.root / "pyproject.toml", TABLE)
        _write(self.root / "src/pkg/report/__init__.py", '"""Reports."""\n\n__all__: list[str] = ["render"]\n')

        res = self._run()

        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

    def test_concatenated_all_is_recognised(self):
        _write(self.root / "pyproject.toml", TABLE)
        _write(self.root / "src/pkg/report/__init__.py", '"""Reports."""\n\n__all__ = ["render"] + ["Writer"]\n')

        res = self._run()

        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

    def test_unreadable_all_reports_a_violation_instead_of_crashing(self):
        _write(self.root / "pyproject.toml", TABLE)
        _write(self.root / "src/pkg/report/__init__.py", '"""Reports."""\n\n__all__ = [name for name in ("render",)]\n')

        res = self._run()

        self.assertEqual(res.returncode, 1)
        self.assertIn("__all__ is not a static list of names", res.stdout)
        self.assertNotIn("Traceback", res.stderr)

    def test_nested_subpackage_is_checked(self):
        _write(self.root / "pyproject.toml", TABLE)
        _write(self.root / "src/pkg/__init__.py", '"""Package."""\n')
        _write(self.root / "src/pkg/report/__init__.py", '"""Reports."""\n\n__all__ = ["render"]\n')
        _write(self.root / "src/pkg/report/formats/__init__.py", "")

        res = self._run()

        self.assertEqual(res.returncode, 1)
        self.assertIn("src/pkg/report/formats/__init__.py: missing module docstring", res.stdout)
        self.assertIn("src/pkg/report/formats/__init__.py: missing __all__", res.stdout)
        self.assertNotIn("src/pkg/__init__.py:", res.stdout)

    def test_rule_checks_module_level_tests_and_skips_class_methods(self):
        _write(self.root / "pyproject.toml", TABLE)
        _write(self.root / "src/pkg/report/__init__.py", '"""Reports."""\n\n__all__ = ["render"]\n')
        _write(self.root / "tests/test_io.py", "\n".join((
            "import pytest",
            "",
            "",
            "def test_reads(tmp_path) -> None:",
            "    assert tmp_path",
            "",
            "",
            "@pytest.mark.file_io",
            "def test_marked(tmp_path) -> None:",
            "    assert tmp_path",
            "",
            "",
            "class TestReader:",
            "    def test_reads_in_class(self, tmp_path) -> None:",
            "        assert tmp_path",
            "",
        )))

        res = self._run()

        self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
        self.assertIn("test_reads uses tmp_path", res.stdout)
        self.assertNotIn("test_marked", res.stdout)
        self.assertNotIn("test_reads_in_class", res.stdout)

    def test_file_length_warns_without_blocking_when_unset(self):
        _write(self.root / "pyproject.toml", TABLE)
        _write(self.root / "src/pkg/report/__init__.py", '"""Reports."""\n\n__all__ = ["render"]\n')
        _write(self.root / "src/pkg/report/render.py", "x = 1\n" * 350)
        self.assertEqual(self._run().returncode, 0)
        _write(self.root / "src/pkg/report/render.py", "x = 1\n" * 351)
        res = self._run()
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("Warning: src/pkg/report/render.py: 351 lines", res.stdout)

    def test_project_max_file_lines_and_invalid_config(self):
        _write(self.root / "src/pkg/report/__init__.py", '"""Reports."""\n\n__all__ = ["render"]\n')
        for limit in (350, 700):
            _write(self.root / "pyproject.toml", TABLE + f"max_file_lines = {limit}\n")
            _write(self.root / "src/pkg/report/render.py", "x = 1\n" * limit)
            self.assertEqual(self._run().returncode, 0)
            _write(self.root / "src/pkg/report/render.py", "x = 1\n" * (limit + 1))
            res = self._run()
            self.assertEqual(res.returncode, 1)
            self.assertIn(f"src/pkg/report/render.py: {limit + 1} lines (max {limit})", res.stdout)
        for bad in ("[bad\n", TABLE + 'max_file_lines = "350"\n', TABLE + "max_file_lines = 0\n", TABLE + "max_file_lines = true\n"):
            _write(self.root / "pyproject.toml", bad)
            res = self._run()
            self.assertEqual(res.returncode, 1)
            self.assertIn("Error:", res.stderr)
            self.assertNotIn("Traceback", res.stderr)

    def test_length_check_covers_pyi_and_rs_sources(self):
        _write(self.root / "pyproject.toml", TABLE + "max_file_lines = 350\n")
        _write(self.root / "src/pkg/report/__init__.py", '"""Reports."""\n\n__all__ = ["render"]\n')
        _write(self.root / "src/pkg/report/_api.pyi", "x: int\n" * 351)
        _write(self.root / "src/pkg/report/_native.rs", "fn f() {}\n" * 351)

        res = self._run()

        self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
        self.assertIn("src/pkg/report/_api.pyi: 351 lines (max 350)", res.stdout)
        self.assertIn("src/pkg/report/_native.rs: 351 lines (max 350)", res.stdout)

    def test_test_ratio_warns_without_blocking_when_configured(self):
        _write(self.root / "pyproject.toml", TABLE)
        _write(self.root / "src/pkg/report/__init__.py", '"""Reports."""\n\n__all__ = ["render"]\n')
        _write(self.root / "src/pkg/report/render.py", "x = 1\n" * 100)
        _write(self.root / "tests/test_big.py", "x = 1\n" * 300)
        unset_res = self._run()
        self.assertEqual(unset_res.returncode, 0, unset_res.stdout + unset_res.stderr)
        self.assertEqual(unset_res.stdout.strip(), "")
        _write(self.root / "pyproject.toml", TABLE + 'max_test_ratio = "1.3"\n')
        res = self._run()
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        lines = res.stdout.strip().splitlines()
        self.assertEqual(len(lines), 1, res.stdout)
        self.assertIn("Warning:", lines[0])
        self.assertIn("ratio 2.91 > 1.3", lines[0])
        self.assertIn("由架构审查找重复测试，不许为了凑比例删掉守独立风险的测试", lines[0])
        self.assertTrue(check_python_package(self.root)[0])

    def test_deep_nesting_passes_without_a_configured_limit(self):
        _write(self.root / "pyproject.toml", TABLE)
        _write(self.root / "src/pkg/report/__init__.py", '"""Reports."""\n\n__all__ = ["render"]\n')
        _write(self.root / "src/pkg/report/formats/legacy/old/leaf.py", "x = 1\n")

        res = self._run()

        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

    def test_deep_nesting_fails_with_a_configured_limit(self):
        _write(self.root / "pyproject.toml", TABLE + 'max_depth = "1"\n')
        _write(self.root / "src/pkg/report/__init__.py", '"""Reports."""\n\n__all__ = ["render"]\n')
        _write(self.root / "src/pkg/report/formats/__init__.py", '"""Formats."""\n\n__all__ = ["render"]\n')

        res = self._run()

        self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
        self.assertIn("src/pkg/report/formats: 2 folder levels under src/pkg (max 1)", res.stdout)

    def test_internal_package_with_empty_all_passes(self):
        _write(self.root / "pyproject.toml", TABLE)
        _write(self.root / "src/pkg/report/__init__.py", '"""Reports."""\n\n__all__ = ["render"]\n')
        _write(self.root / "src/pkg/report/_formats/__init__.py",
               '"""Format conversion, internal to reports."""\n\n__all__ = []\n')

        res = self._run()

        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

    def test_internal_package_rejects_a_future_import(self):
        _write(self.root / "pyproject.toml", TABLE)
        _write(self.root / "src/pkg/report/__init__.py", '"""Reports."""\n\n__all__ = ["render"]\n')
        _write(self.root / "src/pkg/report/_formats/__init__.py",
               '"""Format conversion, internal to reports."""\n\n'
               "from __future__ import annotations\n\n__all__ = []\n")

        res = self._run()

        self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
        self.assertIn("internal package __init__ may hold only a docstring", res.stdout)
        self.assertIn("from __future__ import annotations", res.stdout)

    def test_internal_package_rejects_the_reviewers_chained_assignment(self):
        _write(self.root / "pyproject.toml", TABLE)
        _write(self.root / "src/pkg/report/__init__.py", '"""Reports."""\n\n__all__ = ["render"]\n')
        _write(self.root / "src/pkg/report/_formats/__init__.py",
               '"""Internal responsibility."""\n'
               '__all__ = globals()[print("INITIALIZATION_EXECUTED") or "extra"] = []\n')

        res = self._run()

        self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
        self.assertIn("internal package __init__ may hold only a docstring", res.stdout)
        self.assertIn("__all__ = globals()", res.stdout)

    def test_internal_package_rejects_other_declaration_forms(self):
        bodies = {
            "tuple": "__all__ = ()\n",
            "annotated": "__all__: list[str] = []\n",
            "augmented": "__all__ += []\n",
            "comprehension": "__all__ = [name for name in ()]\n",
            "call": "__all__ = list()\n",
            "multiple targets": "__all__ = other = []\n",
            "type comment": "__all__ = []  # type: list[str]\n",
        }
        for label, body in bodies.items():
            with self.subTest(label=label):
                _write(self.root / "pyproject.toml", TABLE)
                _write(self.root / "src/pkg/report/__init__.py",
                       '"""Reports."""\n\n__all__ = ["render"]\n')
                _write(self.root / "src/pkg/report/_formats/__init__.py", body)
                res = self._run()

                self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
                self.assertIn("internal package __init__ may hold only a docstring", res.stdout)

    def test_internal_package_without_a_docstring_keeps_the_body_rule_silent(self):
        body = "__all__ = []\n"
        self.assertEqual(check_package._internal_init_problems(ast.parse(body), "init"), [])
        _write(self.root / "pyproject.toml", TABLE)
        _write(self.root / "src/pkg/report/__init__.py", '"""Reports."""\n\n__all__ = ["render"]\n')
        _write(self.root / "src/pkg/report/_formats/__init__.py", body)

        res = self._run()

        self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
        self.assertIn("missing module docstring", res.stdout)
        self.assertNotIn("internal package __init__ may hold only", res.stdout)

    def test_internal_package_rejects_a_non_empty_all(self):
        _write(self.root / "pyproject.toml", TABLE)
        _write(self.root / "src/pkg/report/__init__.py", '"""Reports."""\n\n__all__ = ["render"]\n')
        _write(self.root / "src/pkg/report/_formats/__init__.py",
               '"""Format conversion, internal to reports."""\n\n__all__ = ["publish"]\n')

        res = self._run()

        self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
        self.assertIn("internal package __init__ may hold only a docstring", res.stdout)
        self.assertIn("found `__all__ = ['publish']`", res.stdout)

    def test_internal_package_rejects_extra_statements(self):
        _write(self.root / "pyproject.toml", TABLE)
        _write(self.root / "src/pkg/report/__init__.py", '"""Reports."""\n\n__all__ = ["render"]\n')
        _write(self.root / "src/pkg/report/_formats/__init__.py",
               '"""Format conversion, internal to reports."""\n\n__all__ = []\n\n'
               'raise RuntimeError("init runs")\n')

        res = self._run()

        self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
        self.assertIn("internal package __init__ may hold only a docstring", res.stdout)
        self.assertIn("raise RuntimeError('init runs')", res.stdout)

    def test_public_package_still_exports_one_to_five_names(self):
        _write(self.root / "pyproject.toml", TABLE)
        _write(self.root / "src/pkg/report/__init__.py", '"""Reports."""\n\n__all__ = []\n')

        res = self._run()

        self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
        self.assertIn("src/pkg/report/__init__.py: __all__ has 0 names (expected 1-5)", res.stdout)


class TestShipPackageHook(PackageCheckCase):
    def test_repo_without_opt_in_is_not_checked(self):
        _write(self.root / "pyproject.toml", '[project]\nname = "pkg"\n')

        ok, message = check_python_package(self.root)

        self.assertTrue(ok)
        self.assertEqual(message, "")

    def test_opted_in_violation_refuses_with_checker_output(self):
        _write(self.root / "pyproject.toml", TABLE)
        _write(self.root / "src/pkg/report/utils.py", "x = 1\n")

        ok, message = check_python_package(self.root)

        self.assertFalse(ok)
        self.assertIn("python-package-development checks failed", message)
        self.assertIn("no utils.py", message)

    def test_malformed_pyproject_refuses_instead_of_skipping(self):
        _write(self.root / "pyproject.toml", "[tool.python-package-development\n")

        ok, message = check_python_package(self.root)

        self.assertFalse(ok)
        self.assertIn("Refusal:", message)
        self.assertIn("pyproject.toml", message)

    def test_unreadable_pyproject_refuses_instead_of_skipping(self):
        pyproject = self.root / "pyproject.toml"
        _write(pyproject, TABLE)
        pyproject.chmod(0)
        try:
            ok, message = check_python_package(self.root)
        finally:
            pyproject.chmod(0o644)

        self.assertFalse(ok)
        self.assertIn("Refusal:", message)
        self.assertIn("pyproject.toml", message)

    def test_enabled_check_with_missing_checker_refuses(self):
        _write(self.root / "pyproject.toml", TABLE)
        missing = self.root / "missing_checker.py"

        with mock.patch("agy_task.ship_checks.PACKAGE_CHECK", missing):
            ok, message = check_python_package(self.root)

        self.assertFalse(ok)
        self.assertIn("Refusal:", message)
        self.assertIn(str(missing), message)

    def test_enabled_check_launch_denied_refuses_instead_of_crashing(self):
        _write(self.root / "pyproject.toml", TABLE)

        with mock.patch("agy_task.ship_checks.subprocess.run", side_effect=PermissionError("denied")):
            ok, message = check_python_package(self.root)

        self.assertFalse(ok)
        self.assertIn("Refusal:", message)
        self.assertIn("denied", message)


if __name__ == "__main__":
    unittest.main()
