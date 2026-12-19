"""Tests for scripts/lint_skills.py skill assets validator."""

import json
from pathlib import Path
import re
import shutil
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

try:
    from .helpers import slow
except ImportError:
    from helpers import slow

try:
    import lint_skills
except ImportError:
    lint_skills = None



class TestLintSkills(unittest.TestCase):
    def setUp(self):
        if lint_skills is None:
            self.fail("lint_skills.py does not exist yet")
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_lint_skills_"))
        self.skills_dir = self.temp_dir / "skills"
        self.skills_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_broken_relative_link_detected(self):
        skill_a = self.skills_dir / "skill-a"
        skill_a.mkdir(parents=True, exist_ok=True)
        (skill_a / "SKILL.md").write_text(
            "---\nname: skill-a\ndescription: Test skill A\n---\n\n"
            "See [broken doc](nonexistent.md) for details.\n",
            encoding="utf-8",
        )
        code, issues = lint_skills.lint_skills(
            skills_dir=self.skills_dir,
            scenarios_files=[],
            claude_skills_dir=self.temp_dir / "claude_skills",
        )
        self.assertEqual(code, 1)
        self.assertTrue(any("nonexistent.md" in issue for issue in issues))

    def test_bad_frontmatter_detected(self):
        skill_b = self.skills_dir / "skill-b"
        skill_b.mkdir(parents=True, exist_ok=True)
        (skill_b / "SKILL.md").write_text(
            "---\nname: skill-b\n---\nMissing description field\n",
            encoding="utf-8",
        )
        code, issues = lint_skills.lint_skills(
            skills_dir=self.skills_dir,
            scenarios_files=[],
            claude_skills_dir=self.temp_dir / "claude_skills",
        )
        self.assertEqual(code, 1)
        self.assertTrue(any("description" in issue.lower() for issue in issues))

    def test_missing_referenced_skill_detected(self):
        skill_c = self.skills_dir / "skill-c"
        skill_c.mkdir(parents=True, exist_ok=True)
        (skill_c / "SKILL.md").write_text(
            "---\nname: skill-c\ndescription: Test skill C\n---\nOK\n",
            encoding="utf-8",
        )
        scenarios_file = self.temp_dir / "scenarios.md"
        scenarios_file.write_text(
            "## Scenario 1\n**首选**：`nonexistent-skill`。\n请读取 nonexistent-skill。\n",
            encoding="utf-8",
        )
        code, issues = lint_skills.lint_skills(
            skills_dir=self.skills_dir,
            scenarios_files=[scenarios_file],
            claude_skills_dir=self.temp_dir / "claude_skills",
        )
        self.assertEqual(code, 1)
        self.assertTrue(any("nonexistent-skill" in issue for issue in issues))

    def test_valid_tree_passes(self):
        skill_ok = self.skills_dir / "skill-ok"
        skill_ok.mkdir(parents=True, exist_ok=True)
        doc = skill_ok / "doc.md"
        doc.write_text("# Doc\n", encoding="utf-8")
        (skill_ok / "SKILL.md").write_text(
            "---\nname: skill-ok\ndescription: A valid skill\n---\n\n"
            "See [doc](doc.md) or code `[example](fake.md)`.\n",
            encoding="utf-8",
        )
        scenarios_file = self.temp_dir / "scenarios.md"
        scenarios_file.write_text(
            "## Scenario 1\n**首选**：`skill-ok`。\n请读取 skill-ok。\n",
            encoding="utf-8",
        )
        code, issues = lint_skills.lint_skills(
            skills_dir=self.skills_dir,
            scenarios_files=[scenarios_file],
            claude_skills_dir=self.temp_dir / "claude_skills",
        )
        self.assertEqual(code, 0)
        self.assertEqual(issues, [])

    def test_lint_finds_broken_link_and_bad_frontmatter_in_temp_tree(self):
        bad_skill = self.skills_dir / "bad-skill"
        bad_skill.mkdir(parents=True, exist_ok=True)
        # Missing description frontmatter and broken relative link
        (bad_skill / "SKILL.md").write_text(
            "---\nname: bad-skill\n---\n[broken link](missing.md)\n",
            encoding="utf-8",
        )
        code, issues = lint_skills.lint_skills(
            skills_dir=self.skills_dir,
            scenarios_files=[],
            claude_skills_dir=self.temp_dir / "claude_skills",
        )
        self.assertEqual(code, 1)
        self.assertTrue(any("description" in iss.lower() for iss in issues))
        self.assertTrue(any("missing.md" in iss for iss in issues))

    @slow
    def test_real_repo_owned_skills_clean(self):
        # Run on the real repo and ensure no issues in files owned by coding-compass
        code, issues = lint_skills.run_lint(verbose=False)
        owned_issues = [
            iss for iss in issues
            if "coding-compass" in iss or "scenarios.md" in iss
        ]
        self.assertEqual(owned_issues, [], f"Issues found in owned files: {owned_issues}")


if __name__ == "__main__":
    unittest.main()
