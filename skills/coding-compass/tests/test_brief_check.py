import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

AGY_TASK_PY = SCRIPTS_DIR / "agy-task.py"

try:
    from .helpers import create_fake_agy, slow, spawn_cmd
except ImportError:
    from helpers import create_fake_agy, slow, spawn_cmd


@slow
class TestBriefCheckOnSpawn(unittest.TestCase):
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_brief_check_"))
        self.runs_dir = self.temp_dir / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.fake_agy = create_fake_agy(self.temp_dir / "bin" / "agy.py")

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def _run_spawn(
        self, brief_content: str, extra_args: list[str] | None = None
    ) -> subprocess.CompletedProcess:
        brief_file = self.temp_dir / "brief.md"
        brief_file.write_text(brief_content, encoding="utf-8")
        cmd = spawn_cmd(
            id="test-run-1",
            brief=brief_file,
            cwd=self.temp_dir,
            runs_dir=self.runs_dir,
            why="testing brief check",
            no_account_check=True,
            no_guard=True,
            group="smoke",
        )
        if extra_args:
            cmd.extend(extra_args)
        env = {"AGY_BIN": str(self.fake_agy)}
        import os

        full_env = os.environ.copy()
        full_env["AGY_TASK_BRIEF_CHECK"] = "1"
        full_env["PYTHONIOENCODING"] = "utf-8"
        full_env.update(env)
        full_env.update({key: str(self.temp_dir / "scratch") for key in ("TMPDIR", "TEMP", "TMP")})
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=full_env,
            check=False,
        )

    def test_missing_headings_refused_exit_2(self):
        """Brief lacking required headings is refused with exit code 2 and lists missing headings."""
        brief = "## Goal\nDo something\n## Current state\nStarting\n"
        res = self._run_spawn(brief)
        self.assertEqual(res.returncode, 2)
        self.assertIn("## Why", res.stderr)
        self.assertIn("## Completion criteria", res.stderr)
        self.assertIn("## Validation", res.stderr)

    def test_brief_without_why_refused_exit_2(self):
        """Brief with other headings but missing ## Why is refused with exit code 2."""
        brief = (
            "## Goal\nDo something\n"
            "## Current state\nStarting\n"
            "## Completion criteria\n- Done\n"
            "## Validation\nbreadth: smallest - run fast tests\n"
        )
        res = self._run_spawn(brief)
        self.assertEqual(res.returncode, 2)
        self.assertIn("## Why", res.stderr)

    def test_validation_lacking_breadth_refused_exit_2(self):
        """Brief with all headings but lacking breadth in Validation is refused with exit code 2."""
        brief = (
            "## Goal\nDo something\n"
            "## Why\nTesting breadth validation\n"
            "## Current state\nStarting\n"
            "## Completion criteria\n- Done\n"
            "## Validation\nRun some tests\n"
        )
        res = self._run_spawn(brief)
        self.assertEqual(res.returncode, 2)
        self.assertTrue(
            "breadth: smallest" in res.stderr or "breadth" in res.stderr,
            f"Expected breadth requirement in stderr, got: {res.stderr}",
        )

    def test_complete_brief_spawns_success(self):
        """Complete brief with all 5 headings, sha in Current state, and breadth: smallest spawns successfully."""
        brief = (
            "## Goal\nDo something\n"
            "## Why\nTesting complete brief\n"
            "## Current state\nStarting from commit 463fb7b\n"
            "## Completion criteria\n- Done\n"
            "## Validation\nbreadth: smallest - run fast tests\n"
        )
        res = self._run_spawn(brief)
        self.assertEqual(res.returncode, 0, f"Spawn failed: {res.stderr}\n{res.stdout}")
        delivered = (self.runs_dir / "test-run-1/turns/001/brief.md").read_text(
            encoding="utf-8"
        )
        folder = self.temp_dir / "scratch" / "compass" / "_unlinked" / "test-run-1"
        self.assertIn(f"Temp dir: {folder.as_posix()}/", delivered)
        self.assertNotIn("<run-id>", delivered)
        self.assertTrue(folder.is_dir())

    def test_lists_brief_and_environment_errors_in_one_rejection(self):
        brief = (
            "## Goal\nDo something\n## Why\nCheck rejection\n"
            "## Current state\nNo baseline\n## Completion criteria\n- Done\n"
            "## Validation\nbreadth: full\n"
        )
        result = self._run_spawn(brief, ["--cwd", str(self.temp_dir / "missing")])

        self.assertEqual(result.returncode, 2)
        self.assertEqual(
            len(
                [
                    line
                    for line in result.stderr.splitlines()
                    if line.startswith("Error:")
                ]
            ),
            3,
        )
        for expected in ("baseline commit SHA", "breadth: full", "CWD not found"):
            self.assertIn(expected, result.stderr)
        self.assertFalse((self.runs_dir / "test-run-1/run.json").exists())

    def test_each_duplicate_constrained_heading_is_reported_once(self):
        from agy_task.briefs import validate_brief

        names = (
            "Goal",
            "Why",
            "Current state",
            "Files",
            "Completion criteria",
            "Validation",
            "Interface contract",
        )
        content = {
            "Current state": "Baseline: 1e0e60d",
            "Validation": "breadth: smallest",
        }
        brief = "".join(
            f"## {name} ##\r\n{content.get(name, 'Task')}\r\n" for name in names
        )
        for newline in ("\n", "\r\n", "\r"):
            with self.subTest(newline=newline):
                self.assertEqual(validate_brief(brief.replace("\r\n", newline)), [])
                errors = validate_brief(brief + brief + brief)
                self.assertEqual(
                    errors,
                    [f"Duplicate constrained heading: ## {name}" for name in names],
                )

    def test_no_brief_check_flag_skips_check(self):
        """Flag --no-brief-check skips brief structure validation."""
        brief = "Incomplete brief without any headings"
        res = self._run_spawn(brief, extra_args=["--no-brief-check"])
        self.assertEqual(
            res.returncode,
            0,
            f"Spawn failed with --no-brief-check: {res.stderr}\n{res.stdout}",
        )

    def test_resume_briefs_not_checked(self):
        """Resume briefs are not checked for required headings."""
        # First spawn with a complete brief
        complete_brief = (
            "## Goal\nDo something\n"
            "## Why\nTesting resume not checked\n"
            "## Current state\nStarting from commit 463fb7b\n"
            "## Completion criteria\n- Done\n"
            "## Validation\nbreadth: smallest\n"
        )
        res_spawn = self._run_spawn(complete_brief)
        self.assertEqual(res_spawn.returncode, 0)

        # Now resume with an arbitrary incomplete brief
        import os

        full_env = os.environ.copy()
        full_env["AGY_TASK_BRIEF_CHECK"] = "1"
        full_env["PYTHONIOENCODING"] = "utf-8"
        full_env["AGY_BIN"] = str(self.fake_agy)
        res_resume = subprocess.run(
            [
                sys.executable,
                str(AGY_TASK_PY),
                "resume",
                "--id",
                "test-run-1",
                "--brief",
                "Please continue working on this",
                "--cwd",
                str(self.temp_dir),
                "--runs-dir",
                str(self.runs_dir),
                "--why",
                "testing resume brief without headings",
                "--no-account-check",
                "--no-guard",
                "--foreground",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=full_env,
            check=False,
        )
        self.assertEqual(
            res_resume.returncode,
            0,
            f"Resume failed: {res_resume.stderr}\n{res_resume.stdout}",
        )

    def test_missing_baseline_commit_sha_refused_exit_2(self):
        """Brief without 7-40 hex SHA in Current state is refused with exact error line."""
        brief = (
            "## Goal\nDo something\n"
            "## Why\nTesting sha check\n"
            "## Current state\nStarting clean without sha\n"
            "## Completion criteria\n- Done\n"
            "## Validation\nbreadth: smallest - run fast tests\n"
        )
        res = self._run_spawn(brief)
        self.assertEqual(res.returncode, 2)
        self.assertIn(
            "Error: Current state must contain a baseline commit SHA (7-40 hex characters)",
            res.stderr,
        )

    def test_vague_completion_criteria_refused_exit_2(self):
        """Brief with vague completion criteria like 'looks good', '看起来不错', or 'works well' is refused."""
        for vague in ["looks good", "看起来不错", "works well"]:
            brief = (
                "## Goal\nDo something\n"
                "## Why\nTesting vague criteria\n"
                "## Current state\nStarting from commit 463fb7b\n"
                f"## Completion criteria\n- [ ] UI {vague}\n"
                "## Validation\nbreadth: smallest\n"
            )
            res = self._run_spawn(brief)
            self.assertEqual(res.returncode, 2)
            self.assertIn(
                f"Error: Completion criteria must be decidable from evidence (prohibited: '{vague}')",
                res.stderr,
            )

    def test_unresolved_items_in_completion_criteria_refused_exit_2(self):
        """Brief with TBD, 待定, or 未决定 in completion criteria is refused."""
        for item in ["TBD", "待定", "未决定"]:
            brief = (
                "## Goal\nDo something\n"
                "## Why\nTesting unresolved criteria\n"
                "## Current state\nStarting from commit 463fb7b\n"
                f"## Completion criteria\n- [ ] Feature {item}\n"
                "## Validation\nbreadth: smallest\n"
            )
            res = self._run_spawn(brief)
            self.assertEqual(res.returncode, 2)
            self.assertIn(
                f"Error: Brief cannot contain unresolved items (found: '{item}')",
                res.stderr,
            )
            self.assertIn(f"at line 8: - [ ] Feature {item}", res.stderr)
            self.assertIn("若是引述，换个说法即可", res.stderr)

    def test_breadth_full_refused_exit_2(self):
        """Brief specifying 'breadth: full' in Validation is rejected with exact error line."""
        brief = (
            "## Goal\nDo something\n"
            "## Why\nTesting breadth full rejection\n"
            "## Current state\nStarting from commit 463fb7b\n"
            "## Completion criteria\n- [ ] Done\n"
            "## Validation\nbreadth: full - run full suite\n"
        )
        res = self._run_spawn(brief)
        self.assertEqual(res.returncode, 2)
        self.assertIn(
            "Error: Validation section cannot specify 'breadth: full' (the supervisor runs the full suite)",
            res.stderr,
        )

    def test_unresolved_items_in_other_sections_refused_exit_2(self):
        """Unresolved items (TBD, 待定, 未决定) in Goal or Current state are also refused."""
        for item in ["TBD", "待定", "未决定"]:
            brief = (
                f"## Goal\nDo something ({item})\n"
                "## Why\nTesting unresolved criteria\n"
                "## Current state\nStarting from commit 463fb7b\n"
                "## Completion criteria\n- [ ] Done\n"
                "## Validation\nbreadth: smallest\n"
            )
            res = self._run_spawn(brief)
            self.assertEqual(res.returncode, 2)
            self.assertIn(
                f"Error: Brief cannot contain unresolved items (found: '{item}')",
                res.stderr,
            )
            self.assertIn(f"at line 2: Do something ({item})", res.stderr)
            self.assertIn("若是引述，换个说法即可", res.stderr)

    def test_breadth_smallest_with_explanatory_text_allowed(self):
        """Validation section mentioning 'breadth: full' in explanatory prose is not falsely rejected."""
        brief = (
            "## Goal\nDo something\n"
            "## Why\nTesting breadth phrasing\n"
            "## Current state\nStarting from commit 463fb7b\n"
            "## Completion criteria\n- [ ] Done\n"
            "## Validation\nbreadth: smallest (note: do not use breadth: full as supervisor runs full suite)\n"
        )
        res = self._run_spawn(brief)
        self.assertEqual(
            res.returncode, 0, f"Expected 0, got {res.returncode}: {res.stderr}"
        )

    def test_invalid_tier_in_brief_refused_exit_2(self):
        """Brief specifying an invalid tier (e.g. Tier: 轻量) is refused with exit code 2."""
        brief = (
            "## Goal\nDo something\n"
            "## Why\nTesting invalid tier\n"
            "## Current state\nStarting from commit 463fb7b\n"
            "Tier: 轻量\n"
            "## Completion criteria\n- [ ] Done\n"
            "## Validation\nbreadth: smallest\n"
        )
        res = self._run_spawn(brief)
        self.assertEqual(res.returncode, 2)
        self.assertIn(
            "Error: Invalid tier '轻量'. Must be one of: 轻, 标准, 高级", res.stderr
        )


if __name__ == "__main__":
    unittest.main()
