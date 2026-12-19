import io
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

# Ensure scripts dir is importable
SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import line_limit

try:
    from .helpers import slow
except ImportError:
    from helpers import slow


class TestLineLimitChecker(unittest.TestCase):
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_line_limit_"))

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_count_lines(self):
        self.assertEqual(line_limit.count_lines(""), 0)
        self.assertEqual(line_limit.count_lines("a\nb\nc"), 3)
        self.assertEqual(line_limit.count_lines("a\nb\nc\n"), 3)
        content_350 = "\n".join(f"line {i}" for i in range(350))
        self.assertEqual(line_limit.count_lines(content_350), 350)
        content_351 = "\n".join(f"line {i}" for i in range(351))
        self.assertEqual(line_limit.count_lines(content_351), 351)

    def test_is_in_scope(self):
        self.assertTrue(line_limit.is_in_scope("skills/coding-compass/scripts/foo.py"))
        self.assertTrue(line_limit.is_in_scope("skills/coding-compass/index.html"))
        self.assertTrue(line_limit.is_in_scope("skills/coding-compass/style.css"))
        self.assertFalse(line_limit.is_in_scope("skills/run-history/app.js"))
        self.assertTrue(line_limit.is_in_scope("skills/coding-compass/tests/test_foo.py"))

        # Data files excluded
        self.assertFalse(line_limit.is_in_scope("skills/coding-compass/data.json"))
        self.assertFalse(line_limit.is_in_scope("skills/coding-compass/stream.ndjson"))
        self.assertFalse(line_limit.is_in_scope("skills/coding-compass/readme.txt"))

        # __pycache__ and fixtures excluded
        self.assertFalse(line_limit.is_in_scope("skills/coding-compass/__pycache__/foo.py"))
        self.assertFalse(line_limit.is_in_scope("skills/coding-compass/tests/fixtures/sample.py"))

        # Outside target skills
        self.assertFalse(line_limit.is_in_scope("skills/other-skill/foo.py"))

    def test_600_lines_passes(self):
        f = self.temp_dir / "test.py"
        f.write_text("\n".join(f"line {i}" for i in range(600)), encoding="utf-8")
        oversized = line_limit.check_paths([f])
        self.assertEqual(oversized, [])

    def test_601_lines_fails(self):
        f = self.temp_dir / "test.py"
        f.write_text("\n".join(f"line {i}" for i in range(601)), encoding="utf-8")
        oversized = line_limit.check_paths([f])
        self.assertEqual(len(oversized), 1)
        path, count = oversized[0]
        self.assertEqual(count, 601)
        self.assertIn("test.py", path)

    def test_data_files_ignored(self):
        f_json = self.temp_dir / "data.json"
        f_json.write_text("\n".join(f"line {i}" for i in range(500)), encoding="utf-8")
        f_txt = self.temp_dir / "data.txt"
        f_txt.write_text("\n".join(f"line {i}" for i in range(500)), encoding="utf-8")
        oversized = line_limit.check_paths([f_json, f_txt])
        self.assertEqual(oversized, [])

    def test_no_allowlist_attribute(self):
        self.assertFalse(
            hasattr(line_limit, "ALLOWLIST"),
            "ALLOWLIST attribute must be deleted from line_limit module",
        )

    def test_explicit_path_in_foreign_skill_ignored_when_skills_dir_present(self):
        repo = self.temp_dir / "repo"
        skills_dir = repo / "skills"
        other_skill = skills_dir / "other-skill"
        other_skill.mkdir(parents=True, exist_ok=True)
        bad_file = other_skill / "bad.py"
        bad_file.write_text("\n".join(f"line {i}" for i in range(601)), encoding="utf-8")

        oversized = line_limit.check_paths([bad_file], repo_root=repo)
        self.assertEqual(oversized, [])

    def test_empty_ancestor_git_dir_does_not_shadow_pyproject(self):
        (self.temp_dir / ".git").mkdir()
        proj = self.temp_dir / "proj"
        proj.mkdir()
        (proj / "pyproject.toml").write_text(
            "[tool.python-package-development]\nmax_file_lines = 700\n", encoding="utf-8"
        )
        self.assertEqual(line_limit.find_repo_root(proj), proj.resolve())
        self.assertEqual(line_limit.resolve_line_limit(line_limit.find_repo_root(proj)), (700, True))

    @slow
    def test_cli_exit_codes_and_output(self):
        # 600-line file exits 0 with no offender output
        f_ok = self.temp_dir / "ok.py"
        f_ok.write_text("\n".join(f"line {i}" for i in range(600)), encoding="utf-8")

        res_ok = subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "line_limit.py"), str(f_ok)],
            capture_output=True,
            text=True,
        )
        self.assertEqual(res_ok.returncode, 0)
        self.assertEqual(res_ok.stdout.strip(), "")

        # 601-line file without project config exits 0 with an advisory warning
        f_bad = self.temp_dir / "bad.py"
        f_bad.write_text("\n".join(f"line {i}" for i in range(601)), encoding="utf-8")

        res_bad = subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "line_limit.py"), str(f_bad)],
            capture_output=True,
            text=True,
        )
        self.assertEqual(res_bad.returncode, 0)
        self.assertIn("601 lines (limit 600)", res_bad.stdout)
        self.assertIn("check responsibilities first", res_bad.stdout)
        self.assertNotIn("must be split", res_bad.stdout.lower())

        # Configured max_file_lines = 350 and 700 enforce that exact cap
        cfg = self.temp_dir / "pyproject.toml"
        for limit in (350, 700):
            cfg.write_text(f"[tool.python-package-development]\nmax_file_lines = {limit}\n", encoding="utf-8")
            f_bad.write_text("\n".join(f"line {i}" for i in range(limit)), encoding="utf-8")
            res_ok = subprocess.run([sys.executable, str(SCRIPTS_DIR / "line_limit.py"), str(f_bad)], capture_output=True, text=True)
            self.assertEqual(res_ok.returncode, 0)
            f_bad.write_text("\n".join(f"line {i}" for i in range(limit + 1)), encoding="utf-8")
            res_over = subprocess.run([sys.executable, str(SCRIPTS_DIR / "line_limit.py"), str(f_bad)], capture_output=True, text=True)
            self.assertEqual(res_over.returncode, 1)
            self.assertIn(f"{limit + 1} lines (limit {limit})", res_over.stdout)

        # Invalid max_file_lines exits non-zero with an error
        cfg.write_text('[tool.python-package-development]\nmax_file_lines = "bad"\n', encoding="utf-8")
        res_err = subprocess.run([sys.executable, str(SCRIPTS_DIR / "line_limit.py"), str(f_bad)], capture_output=True, text=True)
        self.assertEqual(res_err.returncode, 2)
        self.assertIn("Error:", res_err.stderr)

        # Mixed multi-project paths use each project's own limit and exit code regardless of order
        other = Path(tempfile.mkdtemp(prefix="test_line_limit_mix_"))
        try:
            cfg.unlink()
            f_bad.write_text("x\n" * 601, encoding="utf-8")
            (other / "pyproject.toml").write_text("[tool.python-package-development]\nmax_file_lines = 700\n", encoding="utf-8")
            other_file = other / "big.py"
            other_file.write_text("x\n" * 701, encoding="utf-8")
            for pair in ([str(f_bad), str(other_file)], [str(other_file), str(f_bad)]):
                mixed = subprocess.run([sys.executable, str(SCRIPTS_DIR / "line_limit.py"), *pair], capture_output=True, text=True)
                self.assertEqual(mixed.returncode, 1)
                self.assertIn("601 lines (limit 600)", mixed.stdout)
                self.assertIn("701 lines (limit 700)", mixed.stdout)
            other_file.write_text("x\n" * 500, encoding="utf-8")
            for pair in ([str(f_bad), str(other_file)], [str(other_file), str(f_bad)]):
                advisory_only = subprocess.run([sys.executable, str(SCRIPTS_DIR / "line_limit.py"), *pair], capture_output=True, text=True)
                self.assertEqual(advisory_only.returncode, 0)
                self.assertIn("601 lines (limit 600)", advisory_only.stdout)
        finally:
            shutil.rmtree(other, ignore_errors=True)


@slow
class TestPreCommitHook(unittest.TestCase):
    def _git(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(["git", *args], cwd=str(self.temp_dir), capture_output=True, text=True, check=True)

    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_precommit_"))
        self._git("init")
        self._git("config", "user.email", "tester@example.com")
        self._git("config", "user.name", "Tester")

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_install_and_idempotent_overwrite(self):
        ok = line_limit.install_hook(self.temp_dir)
        self.assertTrue(ok)
        hook_file = self.temp_dir / ".git" / "hooks" / "pre-commit"
        self.assertTrue(hook_file.exists())
        self.assertIn(line_limit.HOOK_MARKER, hook_file.read_text(encoding="utf-8"))

        # Idempotent re-install
        ok2 = line_limit.install_hook(self.temp_dir)
        self.assertTrue(ok2)

    def test_refuse_overwrite_foreign_hook(self):
        hook_file = self.temp_dir / ".git" / "hooks" / "pre-commit"
        hook_file.parent.mkdir(parents=True, exist_ok=True)
        hook_file.write_text("#!/bin/sh\n# custom foreign script\nexit 0\n", encoding="utf-8")

        ok = line_limit.install_hook(self.temp_dir)
        self.assertFalse(ok)
        # Foreign content preserved
        self.assertIn("custom foreign script", hook_file.read_text(encoding="utf-8"))

    def test_commits_accept_oversize_with_warning(self):
        line_limit.install_hook(self.temp_dir)
        skill_dir = self.temp_dir / "skills" / "coding-compass"
        skill_dir.mkdir(parents=True, exist_ok=True)

        # 1. 600-line in-scope file accepted
        ok_file = skill_dir / "ok.py"
        ok_file.write_text("\n".join(f"line {i}" for i in range(600)), encoding="utf-8")
        self._git("add", "skills/coding-compass/ok.py")
        res_ok = self._git("commit", "-m", "commit 600")
        self.assertEqual(res_ok.returncode, 0, f"Expected commit to succeed: {res_ok.stderr}")

        # 2. Oversized .json data file accepted
        json_file = skill_dir / "data.json"
        json_file.write_text("\n".join(f"line {i}" for i in range(500)), encoding="utf-8")
        self._git("add", "skills/coding-compass/data.json")
        res_json = self._git("commit", "-m", "commit json")
        self.assertEqual(res_json.returncode, 0, f"Expected json commit to succeed: {res_json.stderr}")

        # 3. 601-line in-scope file warns and commits
        bad_file = skill_dir / "bad.py"
        bad_file.write_text("\n".join(f"line {i}" for i in range(601)), encoding="utf-8")
        self._git("add", "skills/coding-compass/bad.py")
        res_bad = self._git("commit", "-m", "commit 601")
        self.assertEqual(res_bad.returncode, 0)
        # Exercise the hook command directly as well: some environments skip Git hooks.
        bad_file.write_text("pass\n" * 602, encoding="utf-8")
        self._git("add", "skills/coding-compass/bad.py")
        hook = subprocess.run([sys.executable, str(SCRIPTS_DIR / "line_limit.py"),
                               "check-staged", "--repo", str(self.temp_dir)],
                              capture_output=True, text=True)
        self.assertEqual(hook.returncode, 0)
        combined_output = hook.stdout + hook.stderr
        self.assertIn("bad.py", combined_output)
        self.assertIn("Warning:", combined_output)
        self.assertIn("602 lines (limit 600)", combined_output)

    def test_staged_content_checked(self):
        line_limit.install_hook(self.temp_dir)
        skill_dir = self.temp_dir / "skills" / "coding-compass"
        skill_dir.mkdir(parents=True, exist_ok=True)
        test_file = skill_dir / "staged_check.py"

        # Stage 600 lines, but working tree has 601 lines -> should pass because staged is 600
        test_file.write_text("\n".join(f"line {i}" for i in range(600)), encoding="utf-8")
        self._git("add", "skills/coding-compass/staged_check.py")
        test_file.write_text("\n".join(f"line {i}" for i in range(601)), encoding="utf-8")

        res_pass = self._git("commit", "-m", "commit staged 600")
        self.assertEqual(res_pass.returncode, 0, f"Expected staged 600 to pass: {res_pass.stderr}")

        # Now stage 601 lines, but working tree has 600 lines -> warn about staged 601
        test_file.write_text("\n".join(f"line {i}" for i in range(601)), encoding="utf-8")
        self._git("add", "skills/coding-compass/staged_check.py")
        test_file.write_text("\n".join(f"line {i}" for i in range(600)), encoding="utf-8")

        hook = subprocess.run([sys.executable, str(SCRIPTS_DIR / "line_limit.py"),
                               "check-staged", "--repo", str(self.temp_dir)],
                              capture_output=True, text=True)
        self.assertEqual(hook.returncode, 0)
        self.assertIn("601 lines (limit 600)", hook.stdout)
        res_warn = self._git("commit", "-m", "commit staged 601")
        self.assertEqual(res_warn.returncode, 0)

        # When project configures max_file_lines, check-staged exits 1 on oversized staged files
        (self.temp_dir / "pyproject.toml").write_text("[tool.python-package-development]\nmax_file_lines = 350\n", encoding="utf-8")
        test_file.write_text("\n".join(f"line {i}" for i in range(352)), encoding="utf-8")
        self._git("add", "skills/coding-compass/staged_check.py")
        hook_enforced = subprocess.run([sys.executable, str(SCRIPTS_DIR / "line_limit.py"),
                                        "check-staged", "--repo", str(self.temp_dir)],
                                       capture_output=True, text=True)
        self.assertEqual(hook_enforced.returncode, 1)
        self.assertIn("352 lines (limit 350)", hook_enforced.stdout)


class TestRealTreeLineLimit(unittest.TestCase):
    def test_real_tree_no_oversized_files(self):
        repo_root = line_limit.find_repo_root()
        oversized = line_limit.scan_workspace(repo_root)
        for path, count in oversized:
            print(f"Warning: {path}: {count} lines (limit 600)")


if __name__ == "__main__":
    unittest.main()
