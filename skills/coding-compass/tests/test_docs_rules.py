"""Tests for lean docs rules, glossary terms, and real-history protection."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

TESTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TESTS_DIR.parent.parent.parent
COMPASS_DIR = TESTS_DIR.parent
REFERENCES_DIR = COMPASS_DIR / "references"
SCRIPTS_DIR = COMPASS_DIR / "scripts"
AGY_TASK_PY = SCRIPTS_DIR / "agy-task.py"

if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

try:
    from helpers import slow
except ImportError:
    from .helpers import slow

PROD_LINE_LIMIT = 600
TEST_LINE_LIMIT = 800
OWNED_PROD_DIRS = ("scripts", "user_hooks")

FROZEN_OWNED_PY_LINES = {
    "scripts/agy_task/agent_config.py": 813,
    "scripts/agy_task/fallback.py": 610,
    "scripts/agy_task/model_policy.py": 796,
    "scripts/agy_task/review_snapshot.py": 691,
    "scripts/agy_task/runner.py": 1169,
    "scripts/agy_task/ship_review_checks.py": 1011,
    "scripts/board.py": 696,
    "tests/review_seat_checker.py": 2001,
    "tests/review_seat_events.py": 1339,
    "tests/test_agent_config.py": 2157,
    "tests/test_codex_failover_relay.py": 1253,
    "tests/test_fallback.py": 1503,
    "tests/test_opencode_backend.py": 932,
    "tests/test_ship_reviewers.py": 1350,
}


def owned_py_cap(rel: str, frozen: dict[str, int]) -> int | None:
    parts = rel.split("/")
    if parts[0] == "tests":
        limit = TEST_LINE_LIMIT
    elif parts[0] in OWNED_PROD_DIRS:
        limit = PROD_LINE_LIMIT
    else:
        return None
    return frozen.get(rel, limit)


def owned_py_offenders(root: Path, frozen: dict[str, int]) -> list[tuple[str, int, int]]:
    offenders = []
    for path in sorted(root.rglob("*.py")):
        rel = path.relative_to(root).as_posix()
        parts = rel.split("/")
        if "fixtures" in parts or "__pycache__" in parts:
            continue
        cap = owned_py_cap(rel, frozen)
        if cap is None:
            continue
        lines = len(path.read_text(encoding="utf-8").splitlines())
        if lines > cap:
            offenders.append((rel, lines, cap))
    return offenders


class TestDocsRules(unittest.TestCase):
    def assert_rules(self, filename, required=(), forbidden=()):
        path = COMPASS_DIR / filename
        text = path.read_text(encoding="utf-8")
        for needle in required:
            with self.subTest(file=filename, required=needle):
                self.assertIn(needle, text)
        for needle in forbidden:
            with self.subTest(file=filename, forbidden=needle):
                self.assertNotIn(needle, text)

    def test_context_glossary_terms(self):
        context_path = COMPASS_DIR / "CONTEXT.md"
        self.assertTrue(context_path.is_file())
        text = context_path.read_text(encoding="utf-8")

        required_terms = [
            "Agent config",
            "Model pool",
            "Roundtable",
            "Decision log",
        ]
        for term in required_terms:
            self.assertIn(f"**{term}**:", text, f"Missing term: {term} in CONTEXT.md")

    def test_brief_header_sections_match_validate_brief(self):
        from agy_task.briefs import REQUIRED_HEADINGS

        header_path = REFERENCES_DIR / "worker-brief-header.md"
        self.assertTrue(header_path.is_file())
        text = header_path.read_text(encoding="utf-8")

        for heading in REQUIRED_HEADINGS:
            self.assertIn(heading, text, f"Missing required heading {heading} in worker-brief-header.md")

    def test_worker_sessions_contains_v5_concepts(self):
        sessions_path = REFERENCES_DIR / "worker-sessions.md"
        self.assertTrue(sessions_path.is_file())
        text = sessions_path.read_text(encoding="utf-8")

        self.assertIn("--parent", text)
        self.assertIn("RUN id", text)
        self.assertIn("session id", text)
        self.assertIn("--why", text)
        self.assertIn("--group", text)
        self.assertIn("note", text)
        self.assertIn("doctor.py", text)

    def test_scope_rule_and_directory(self):
        scope_md = COMPASS_DIR / "SCOPE.md"
        self.assertTrue(scope_md.is_file(), "SCOPE.md must exist in coding-compass")
        scope_text = scope_md.read_text(encoding="utf-8")
        self.assertIn("recorded real failure or user request", scope_text)

        # Assert rule is stated in exactly one place in coding-compass
        matches = []
        for p in COMPASS_DIR.rglob("*.md"):
            txt = p.read_text(encoding="utf-8")
            if "recorded real failure or user request" in txt:
                matches.append(str(p.relative_to(COMPASS_DIR)))
        self.assertEqual(matches, ["SCOPE.md"], f"SCOPE rule must be stated in exactly one place: {matches}")

    def test_workflow_references_scope_md(self):
        plan_format_text = (REFERENCES_DIR / "plan-format.md").read_text(encoding="utf-8")
        gates_text = (REFERENCES_DIR / "gates.md").read_text(encoding="utf-8")
        has_scope_ref = "SCOPE.md" in plan_format_text or "SCOPE.md" in gates_text
        self.assertTrue(has_scope_ref, "Workflow (plan-format.md or gates.md) must reference SCOPE.md")

    def test_owned_python_files_within_line_limits(self):
        offenders = owned_py_offenders(COMPASS_DIR, FROZEN_OWNED_PY_LINES)
        self.assertEqual(
            offenders,
            [],
            "owned .py files exceeded production 600 / test 800 or grew past frozen counts",
        )

    def test_owned_python_line_limit_boundaries(self):
        with tempfile.TemporaryDirectory(prefix="test_owned_py_limits_") as td:
            root = Path(td)

            def write(rel: str, lines: int) -> None:
                path = root / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("\n".join(f"line {i}" for i in range(lines)), encoding="utf-8")

            frozen = {"tests/frozen_810.py": 810}
            write("scripts/prod_601.py", 601)
            write("tests/test_801.py", 801)
            write("tests/frozen_810.py", 811)
            self.assertEqual(
                owned_py_offenders(root, frozen),
                [
                    ("scripts/prod_601.py", 601, 600),
                    ("tests/frozen_810.py", 811, 810),
                    ("tests/test_801.py", 801, 800),
                ],
            )

            (root / "scripts/prod_601.py").unlink()
            (root / "tests/test_801.py").unlink()
            write("scripts/prod_600.py", 600)
            write("tests/test_800.py", 800)
            write("tests/frozen_810.py", 810)
            self.assertEqual(owned_py_offenders(root, frozen), [])

    def test_owned_docs_under_350_lines(self):
        owned_docs = [
            REFERENCES_DIR / "verification.md",
            REFERENCES_DIR / "manual/verification-details.md",
        ]
        for f in owned_docs:
            lines = len(f.read_text(encoding="utf-8").splitlines())
            self.assertLessEqual(lines, 350, f"File {f.name} has {lines} lines (> 350)")

class TestRealHistoryGuard(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="test_history_home_")))
        self.enterContext(mock.patch.object(Path, "home", return_value=self.home))

    @slow
    def test_representative_integrate_leaves_real_plans_untouched(self):
        real_runs = (Path.home() / ".agent-runs").resolve()
        real_plans = real_runs / "_plans"

        # Snapshot existing files and mtimes in real_plans if it exists
        def snapshot_plans():
            if not real_plans.exists():
                return None
            snap = {}
            for p in real_plans.rglob("*"):
                try:
                    snap[str(p.relative_to(real_plans))] = p.stat().st_mtime_ns
                except Exception:
                    pass
            return snap

        before = snapshot_plans()

        cmd = [sys.executable, str(AGY_TASK_PY), "integrate", "--why", "guard test asserting real history untouched",
               "--worktree", "dummy_guard_wt", "--branch", "dummy_guard_br", "--into", "main"]
        env = os.environ.copy()
        env["CODING_COMPASS_TEST"] = "1"
        env.update(HOME=str(self.home), USERPROFILE=str(self.home),
                   AGY_TASK_RUNS_DIR=str(real_runs), CODING_COMPASS_SUITE_RUNS_DIR=str(real_runs))
        res = subprocess.run(cmd, capture_output=True, text=True, env=env, cwd=self.home)
        self.assertNotEqual(res.returncode, 2, f"--why was rejected: {res.stderr}")

        after = snapshot_plans()

        if before is None:
            self.assertFalse(real_plans.exists(), "real ~/.agent-runs/_plans was created by test integrate call!")
        else:
            self.assertEqual(before, after, "real ~/.agent-runs/_plans changed after test integrate call!")

    def test_guard_logic_blocks_real_runs_dir(self):
        from agy_task.decisions import _is_real_runs_dir, record_decision

        real_runs = (Path.home() / ".agent-runs").resolve()
        self.assertTrue(_is_real_runs_dir(real_runs))

        # With CODING_COMPASS_TEST set, record_decision does not touch disk
        test_session = "_test_guard_session_never_written"
        target_file = real_runs / "_plans" / test_session / "decisions.jsonl"
        self.assertFalse(target_file.exists())

        orig_env = os.environ.get("CODING_COMPASS_TEST")
        try:
            os.environ["CODING_COMPASS_TEST"] = "1"
            res_path = record_decision(real_runs, "test_guard", "should not write", session_id=test_session)
            self.assertEqual(res_path.resolve(), target_file.resolve())
            self.assertFalse(target_file.exists())
            self.assertFalse(target_file.parent.exists())
        finally:
            if orig_env is not None:
                os.environ["CODING_COMPASS_TEST"] = orig_env
            else:
                os.environ.pop("CODING_COMPASS_TEST", None)

    def test_guard_fails_when_guard_removed(self):
        """Verifies that removing the CODING_COMPASS_TEST guard causes writes to disk."""
        from unittest import mock
        from agy_task.decisions import record_decision

        with tempfile.TemporaryDirectory(prefix="test_guard_rem_") as td:
            simulated_real = Path(td) / "simulated_real_runs"
            target_file = simulated_real / "_plans" / "test_session" / "decisions.jsonl"

            with mock.patch("agy_task.decisions._is_real_runs_dir", return_value=True):
                orig_env = os.environ.get("CODING_COMPASS_TEST")
                try:
                    # Remove the guard
                    os.environ.pop("CODING_COMPASS_TEST", None)
                    record_decision(simulated_real, "test", "should write without guard", session_id="test_session")
                    self.assertTrue(target_file.exists(), "Expected file to be written when guard is absent")
                finally:
                    if orig_env is not None:
                        os.environ["CODING_COMPASS_TEST"] = orig_env


if __name__ == "__main__":
    unittest.main()
