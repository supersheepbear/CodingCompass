"""doc_check: only changed docs are read; broken paths and missing existing tests warn, --strict fails."""

import io
from contextlib import redirect_stdout
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import doc_check

GOOD = """# Rules
See `src/fill.py` and [tests](tests/test_fill.py).

| 规则 | 现有测试 | 计划测试 |
|---|---|---|
| fee | `tests/test_fill.py::test_fee` | `tests/test_later.py::test_x` |

现有测试：`tests/test_fill.py::TestFill::test_gap`
```text
python missing/script.py
```
"""


class TestDocCheck(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        (self.repo / "src").mkdir()
        (self.repo / "tests").mkdir()
        (self.repo / "src/fill.py").write_text("x = 1\n", encoding="utf-8")
        (self.repo / "tests/test_fill.py").write_text(
            "def test_fee():\n    pass\n\nclass TestFill:\n    def test_gap(self):\n        pass\n", encoding="utf-8")
        (self.repo / "old.md").write_text("`gone/old.py`\n", encoding="utf-8")
        for cmd in (["init", "-q"], ["add", "."], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base"]):
            subprocess.run(["git", *cmd], cwd=self.repo, check=True)

    def run_check(self, *flags):
        out = io.StringIO()
        with redirect_stdout(out):
            code = doc_check.main(["--repo", str(self.repo), "--base", "HEAD", *flags])
        return code, out.getvalue()

    def test_valid_doc_has_no_warnings_and_unchanged_docs_are_skipped(self):
        (self.repo / "rules.md").write_text(GOOD, encoding="utf-8")
        subprocess.run(["git", "add", "rules.md"], cwd=self.repo, check=True)
        self.assertEqual(self.run_check("--strict"), (0, "doc_check: 0 warning(s)\n"))

    def test_broken_path_and_missing_existing_test_warn_and_strict_fails(self):
        (self.repo / "rules.md").write_text(
            "See `src/gone.py`.\n\n| 规则 | 现有测试 |\n|---|---|\n| a | `tests/test_fill.py::test_nope` |\n"
            "| b | `tests/test_absent.py` |\n", encoding="utf-8")
        subprocess.run(["git", "add", "rules.md"], cwd=self.repo, check=True)
        code, out = self.run_check()
        self.assertEqual(code, 0)
        self.assertIn("rules.md:1: cited path not found: src/gone.py", out)
        self.assertIn("rules.md:5: 现有测试 function not found: tests/test_fill.py::test_nope", out)
        self.assertIn("rules.md:6: 现有测试 file not found: tests/test_absent.py", out)
        self.assertEqual(self.run_check("--strict")[0], 1)


if __name__ == "__main__":
    unittest.main()
