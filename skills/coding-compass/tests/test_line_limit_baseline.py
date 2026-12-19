from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import line_limit

try:
    from .helpers import slow
except ImportError:
    from helpers import slow


@slow
class TestLineLimitBaseline(unittest.TestCase):
    def _git(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(["git", *args], cwd=str(self.temp_dir), capture_output=True, text=True, check=True)

    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_line_limit_base_"))
        self.skill_dir = self.temp_dir / "skills" / "coding-compass"
        self.skill_dir.mkdir(parents=True, exist_ok=True)
        self._git("init")
        self._git("config", "user.email", "tester@example.com")
        self._git("config", "user.name", "Tester")

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_scan_changed_files_skips_untouched_and_shrunk_snapshot_flags_grown(self):
        untouched = self.skill_dir / "untouched_big.py"
        untouched.write_text("\n".join(f"line {i}" for i in range(650)), encoding="utf-8")
        baseline_big = self.skill_dir / "baseline_big.py"
        baseline_big.write_text("\n".join(f"line {i}" for i in range(640)), encoding="utf-8")
        normal = self.skill_dir / "normal.py"
        normal.write_text("line 1\n", encoding="utf-8")
        self._git("add", ".")
        self._git("commit", "-m", "baseline")

        snap_shrink = self.skill_dir / "snap_shrink.py"
        snap_shrink.write_text("\n".join(f"line {i}" for i in range(640)), encoding="utf-8")
        baseline = line_limit.capture_changed_baseline(self.temp_dir)

        snap_shrink.write_text("\n".join(f"line {i}" for i in range(638)), encoding="utf-8")
        baseline_big.write_text("\n".join(f"line {i}" for i in range(645)), encoding="utf-8")
        normal.write_text("\n".join(f"line {i}" for i in range(605)), encoding="utf-8")
        new_big = self.skill_dir / "new_big.py"
        new_big.write_text("\n".join(f"line {i}" for i in range(602)), encoding="utf-8")

        flagged = {p for p, _ in line_limit.scan_changed_files(self.temp_dir, baseline=baseline)}
        self.assertNotIn("skills/coding-compass/untouched_big.py", flagged)
        self.assertNotIn("skills/coding-compass/snap_shrink.py", flagged)
        self.assertIn("skills/coding-compass/baseline_big.py", flagged)
        self.assertIn("skills/coding-compass/normal.py", flagged)
        self.assertIn("skills/coding-compass/new_big.py", flagged)

    def test_scan_changed_files_ignores_preexisting_untouched_untracked_650_lines(self):
        (self.skill_dir / "init.py").write_text("x = 1\n", encoding="utf-8")
        self._git("add", ".")
        self._git("commit", "-m", "init")

        pre_650 = self.skill_dir / "preexisting_650.py"
        pre_650.write_text("\n".join(f"line {i}" for i in range(650)) + "\n", encoding="utf-8")
        pre_590 = self.skill_dir / "preexisting_590.py"
        pre_590.write_text("\n".join(f"line {i}" for i in range(590)) + "\n", encoding="utf-8")

        baseline = line_limit.capture_changed_baseline(self.temp_dir)
        self.assertEqual(line_limit.scan_changed_files(self.temp_dir, baseline=baseline), [])

        pre_590.write_text("\n".join(f"line {i}" for i in range(620)) + "\n", encoding="utf-8")
        new_602 = self.skill_dir / "new_602.py"
        new_602.write_text("\n".join(f"line {i}" for i in range(602)) + "\n", encoding="utf-8")

        flagged = {p for p, _ in line_limit.scan_changed_files(self.temp_dir, baseline=baseline)}
        self.assertNotIn("skills/coding-compass/preexisting_650.py", flagged)
        self.assertIn("skills/coding-compass/preexisting_590.py", flagged)
        self.assertIn("skills/coding-compass/new_602.py", flagged)

    def test_scan_changed_files_flags_600_line_baseline_with_trailing_newline_at_601(self):
        exact = self.skill_dir / "exact600.py"
        exact.write_text("\n".join(f"line {i}" for i in range(600)) + "\n", encoding="utf-8")
        self._git("add", ".")
        self._git("commit", "-m", "exact600")

        baseline = line_limit.capture_changed_baseline(self.temp_dir)
        exact.write_text("\n".join(f"line {i}" for i in range(601)) + "\n", encoding="utf-8")

        flagged = dict(line_limit.scan_changed_files(self.temp_dir, baseline=baseline))
        self.assertEqual(flagged, {"skills/coding-compass/exact600.py": 601})

    def test_scan_changed_files_rename_601_line_file_staged_and_unstaged(self):
        orig = self.skill_dir / "big_601.py"
        text_601 = "\n".join(f"line {i}" for i in range(601)) + "\n"
        orig.write_text(text_601, encoding="utf-8")
        self._git("add", ".")
        self._git("commit", "-m", "601")

        baseline = line_limit.capture_changed_baseline(self.temp_dir)
        renamed = self.skill_dir / "big_601_renamed.py"
        orig.rename(renamed)
        self.assertEqual(line_limit.scan_changed_files(self.temp_dir, baseline=baseline), [])

        self._git("add", "-A")
        self.assertEqual(line_limit.scan_changed_files(self.temp_dir, baseline=baseline), [])

        renamed.write_text(text_601 + "line 601\n", encoding="utf-8")
        self.assertEqual(
            line_limit.scan_changed_files(self.temp_dir, baseline=baseline),
            [("skills/coding-compass/big_601_renamed.py", 602)],
        )

        self._git("add", "-A")
        self.assertEqual(
            line_limit.scan_changed_files(self.temp_dir, baseline=baseline),
            [("skills/coding-compass/big_601_renamed.py", 602)],
        )

        # Unstaged rename + extra line must also be flagged
        self._git("reset", "--hard", "HEAD")
        renamed.unlink(missing_ok=True)
        orig.rename(renamed)
        renamed.write_text(text_601 + "line 601\n", encoding="utf-8")
        self.assertEqual(
            line_limit.scan_changed_files(self.temp_dir, baseline=baseline),
            [("skills/coding-compass/big_601_renamed.py", 602)],
        )

    def test_scan_changed_files_consecutive_renames_and_snapshot_rename(self):
        orig = self.skill_dir / "big.py"
        text_601 = "\n".join(f"line {i}" for i in range(601)) + "\n"
        orig.write_text(text_601, encoding="utf-8")
        self._git("add", ".")
        self._git("commit", "-m", "601")

        snap_src = self.skill_dir / "snap_601.py"
        snap_src.write_text(text_601.replace("line 0", "snap 0"), encoding="utf-8")
        baseline = line_limit.capture_changed_baseline(self.temp_dir)

        middle = self.skill_dir / "middle.py"
        final = self.skill_dir / "final.py"
        self._git("mv", "skills/coding-compass/big.py", "skills/coding-compass/middle.py")
        middle.rename(final)
        snap_mid = self.skill_dir / "snap_mid.py"
        snap_end = self.skill_dir / "snap_end.py"
        snap_src.rename(snap_mid)
        snap_mid.rename(snap_end)
        self.assertEqual(line_limit.scan_changed_files(self.temp_dir, baseline=baseline), [])

        self._git("add", "-A")
        self.assertEqual(line_limit.scan_changed_files(self.temp_dir, baseline=baseline), [])

        final.write_text(text_601 + "line 601\n", encoding="utf-8")
        self.assertEqual(
            line_limit.scan_changed_files(self.temp_dir, baseline=baseline),
            [("skills/coding-compass/final.py", 602)],
        )


if __name__ == "__main__":
    unittest.main()
