import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest import mock

# Ensure scripts dir is importable
SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import importlib.util

spec_hook = importlib.util.spec_from_file_location(
    "agy_guard_hook", SCRIPTS_DIR / "agy-guard-hook.py"
)
agy_guard = importlib.util.module_from_spec(spec_hook)
spec_hook.loader.exec_module(agy_guard)

spec_task = importlib.util.spec_from_file_location("agy_task", SCRIPTS_DIR / "agy-task.py")
agy_task = importlib.util.module_from_spec(spec_task)
spec_task.loader.exec_module(agy_task)


class TestLineLimitHookPostInvocation(unittest.TestCase):
    def setUp(self):
        self.temp_ws = Path(tempfile.mkdtemp(prefix="test_hook_pi_"))
        self.skill_dir = self.temp_ws / "skills" / "coding-compass"
        self.skill_dir.mkdir(parents=True, exist_ok=True)
        self.orig_env = os.environ.copy()
        os.environ["AGY_TASK_RUNS_DIR"] = str(self.temp_ws / "runs")
        os.environ["AGY_TASK_RUN_ID"] = "test-pi-run"
        os.environ.pop("AGY_GUARD_ALLOWED_DIRS", None)
        os.environ.pop("AGY_TASK_LINE_LIMIT_BASELINE", None)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.orig_env)
        shutil.rmtree(self.temp_ws, ignore_errors=True)

    def test_post_invocation_under_limit(self):
        f = self.skill_dir / "clean.py"
        f.write_text("\n".join(f"line {i}" for i in range(600)), encoding="utf-8")
        payload = {"workspacePaths": [str(self.temp_ws)], "invocationNum": 1}
        res = agy_guard.evaluate_post_invocation(payload)
        inject_steps = res.get("injectSteps", [])
        self.assertEqual(len(inject_steps), 0)

    def test_post_invocation_oversized_triggers_ephemeral_message(self):
        f = self.skill_dir / "big.py"
        f.write_text("\n".join(f"line {i}" for i in range(601)), encoding="utf-8")
        payload = {"workspacePaths": [str(self.temp_ws)], "invocationNum": 1}
        res = agy_guard.evaluate_post_invocation(payload)
        inject_steps = res.get("injectSteps", [])
        self.assertEqual(len(inject_steps), 1)
        msg = inject_steps[0].get("ephemeralMessage", "")
        self.assertIn("big.py", msg)
        self.assertIn("601 lines (limit 600)", msg)
        self.assertIn("responsibilities", msg.lower())
        self.assertNotIn("must be split", msg.lower())

        # Configured max_file_lines = 700 ignores 351 lines and warns at 701
        (self.temp_ws / "pyproject.toml").write_text(
            "[tool.python-package-development]\nmax_file_lines = 700\n", encoding="utf-8"
        )
        self.assertEqual(agy_guard.evaluate_post_invocation(payload).get("injectSteps", []), [])
        f.write_text("\n".join(f"line {i}" for i in range(701)), encoding="utf-8")
        msg_700 = agy_guard.evaluate_post_invocation(payload)["injectSteps"][0]["ephemeralMessage"]
        self.assertIn("701 lines (limit 700)", msg_700)
        self.assertIn("responsibilities", msg_700.lower())
        self.assertNotIn("must be split", msg_700.lower())


    def test_post_invocation_fast_skip_when_no_skills_dir(self):
        empty_ws = Path(tempfile.mkdtemp(prefix="test_hook_empty_"))
        try:
            (empty_ws / "other").mkdir()
            (empty_ws / "other" / "big.py").write_text("\n".join(f"line {i}" for i in range(500)), encoding="utf-8")
            payload = {"workspacePaths": [str(empty_ws)], "invocationNum": 1}
            res = agy_guard.evaluate_post_invocation(payload)
            self.assertEqual(res.get("injectSteps", []), [])
        finally:
            shutil.rmtree(empty_ws, ignore_errors=True)


class TestLineLimitHookStop(unittest.TestCase):
    def setUp(self):
        self.temp_ws = Path(tempfile.mkdtemp(prefix="test_hook_stop_"))
        self.skill_dir = self.temp_ws / "skills" / "coding-compass"
        self.skill_dir.mkdir(parents=True, exist_ok=True)
        self.orig_env = os.environ.copy()
        os.environ["AGY_TASK_RUNS_DIR"] = str(self.temp_ws / "runs")
        os.environ["AGY_TASK_RUN_ID"] = "test-stop-run"
        os.environ.pop("AGY_GUARD_ALLOWED_DIRS", None)
        os.environ.pop("AGY_TASK_LINE_LIMIT_BASELINE", None)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.orig_env)
        shutil.rmtree(self.temp_ws, ignore_errors=True)

    def test_stop_passes_when_within_limit_and_idle(self):
        f = self.skill_dir / "clean.py"
        f.write_text("\n".join(f"line {i}" for i in range(600)), encoding="utf-8")
        payload = {
            "workspacePaths": [str(self.temp_ws)],
            "terminationReason": "NO_TOOL_CALL",
            "fullyIdle": True,
        }
        res = agy_guard.evaluate_stop(payload)
        self.assertEqual(res.get("decision", ""), "")

    def test_stop_blocked_when_oversized_file_present(self):
        f = self.skill_dir / "oversized.py"
        f.write_text("\n".join(f"line {i}" for i in range(601)), encoding="utf-8")
        payload = {
            "workspacePaths": [str(self.temp_ws)],
            "terminationReason": "NO_TOOL_CALL",
            "fullyIdle": True,
        }
        # Unconfigured project: 601 lines only warns at post-invocation, does not block stop
        self.assertEqual(agy_guard.evaluate_stop(payload).get("decision", ""), "")

        # Configured 350 and 700 block at the configured limit with responsibility guidance
        cfg = self.temp_ws / "pyproject.toml"
        for limit in (350, 700):
            cfg.write_text(f"[tool.python-package-development]\nmax_file_lines = {limit}\n", encoding="utf-8")
            f.write_text("\n".join(f"line {i}" for i in range(limit)), encoding="utf-8")
            self.assertEqual(agy_guard.evaluate_stop(payload).get("decision", ""), "")
            f.write_text("\n".join(f"line {i}" for i in range(limit + 1)), encoding="utf-8")
            res = agy_guard.evaluate_stop(payload)
            self.assertEqual(res.get("decision"), "continue")
            reason = res.get("reason", "")
            self.assertIn("oversized.py", reason)
            self.assertIn(f"{limit + 1} lines (limit {limit})", reason)
            self.assertIn("responsibilities", reason.lower())
            self.assertNotIn("must be split", reason.lower())

        # Mixed multi-workspace: unconfigured stays advisory while configured (700) enforces separately
        other_ws = Path(tempfile.mkdtemp(prefix="test_hook_other_"))
        try:
            other_skill = other_ws / "skills" / "coding-compass"
            other_skill.mkdir(parents=True)
            (other_ws / "pyproject.toml").write_text("[tool.python-package-development]\nmax_file_lines = 700\n", encoding="utf-8")
            (other_skill / "big2.py").write_text("x\n" * 351, encoding="utf-8")
            f.write_text("x\n" * 601, encoding="utf-8")
            cfg.unlink()
            mixed_payload = {"workspacePaths": [str(self.temp_ws), str(other_ws)], "terminationReason": "NO_TOOL_CALL", "fullyIdle": True}
            post_mix = agy_guard.evaluate_post_invocation(mixed_payload)["injectSteps"][0]["ephemeralMessage"]
            self.assertIn("advisory, non-blocking", post_mix)
            self.assertNotIn("big2.py", post_mix)
            self.assertEqual(agy_guard.evaluate_stop(mixed_payload).get("decision", ""), "")
            (other_skill / "big2.py").write_text("x\n" * 701, encoding="utf-8")
            post_both = agy_guard.evaluate_post_invocation(mixed_payload)["injectSteps"][0]["ephemeralMessage"]
            self.assertIn("exceed configured project limit", post_both)
            self.assertIn("advisory, non-blocking", post_both)
            stop_mix = agy_guard.evaluate_stop(mixed_payload)
            self.assertEqual(stop_mix.get("decision"), "continue")
            self.assertIn("big2.py: 701 lines (limit 700)", stop_mix.get("reason", ""))
            self.assertNotIn("oversized.py", stop_mix.get("reason", ""))
        finally:
            shutil.rmtree(other_ws, ignore_errors=True)

        # Invalid max_file_lines surfaces configuration error
        cfg.write_text('[tool.python-package-development]\nmax_file_lines = "bad"\n', encoding="utf-8")
        err_res = agy_guard.evaluate_stop(payload)
        self.assertEqual(err_res.get("decision"), "continue")
        self.assertIn("Invalid line-limit configuration", err_res.get("reason", ""))

    def test_stop_combines_idle_and_oversized_reasons(self):
        (self.temp_ws / "pyproject.toml").write_text(
            "[tool.python-package-development]\nmax_file_lines = 350\n", encoding="utf-8"
        )
        f = self.skill_dir / "oversized.py"
        f.write_text("\n".join(f"line {i}" for i in range(351)), encoding="utf-8")
        payload = {
            "workspacePaths": [str(self.temp_ws)],
            "terminationReason": "NO_TOOL_CALL",
            "fullyIdle": False,
        }
        res = agy_guard.evaluate_stop(payload)
        self.assertEqual(res.get("decision"), "continue")
        reason = res.get("reason", "")
        self.assertIn("Background commands are still running", reason)
        self.assertIn("351 lines (limit 350)", reason)

    def test_read_only_groups_skip_line_limit_checks(self):
        f = self.skill_dir / "oversized.py"
        f.write_text("\n".join(f"line {i}" for i in range(601)), encoding="utf-8")
        for group in ("review", "roundtable", "investigation"):
            runs_dir = self.temp_ws / "runs"
            run_dir = runs_dir / f"run-{group}"
            run_dir.mkdir(parents=True, exist_ok=True)
            (run_dir / "run.json").write_text(json.dumps({"group": group}), encoding="utf-8")
            with self.subTest(group=group), mock.patch.dict(
                os.environ, {"AGY_TASK_RUN_ID": f"run-{group}", "AGY_TASK_RUNS_DIR": str(runs_dir)}
            ):
                self.assertEqual(agy_guard.evaluate_post_invocation({"workspacePaths": [str(self.temp_ws)]}), {})
                stop_res = agy_guard.evaluate_stop({"workspacePaths": [str(self.temp_ws)], "terminationReason": "NO_TOOL_CALL", "fullyIdle": True})
                self.assertEqual(stop_res.get("decision"), "")


class TestGuardHookInstallerConfiguration(unittest.TestCase):
    def setUp(self):
        self.temp_ws = Path(tempfile.mkdtemp(prefix="test_installer_"))

    def tearDown(self):
        shutil.rmtree(self.temp_ws, ignore_errors=True)

    def test_installer_configures_post_invocation(self):
        installer = agy_task.GuardHookInstaller(self.temp_ws)
        installer.install()
        hooks_file = self.temp_ws / ".agents" / "hooks.json"
        self.assertTrue(hooks_file.exists())
        data = json.loads(hooks_file.read_text(encoding="utf-8"))
        guard_entry = data.get("agy-guard", {})
        self.assertIn("PreToolUse", guard_entry)
        self.assertIn("PostInvocation", guard_entry)
        self.assertIn("Stop", guard_entry)

        # PostInvocation must be a flat list of handler objects
        pi_handlers = guard_entry["PostInvocation"]
        self.assertIsInstance(pi_handlers, list)
        self.assertTrue(len(pi_handlers) > 0)
        self.assertEqual(pi_handlers[0].get("type"), "command")
        installer.cleanup()


class TestLineLimitHookTurnBaseline(unittest.TestCase):
    def setUp(self):
        self.temp_ws = Path(tempfile.mkdtemp(prefix="test_hook_base_"))
        self.skill_dir = self.temp_ws / "skills" / "coding-compass"
        self.skill_dir.mkdir(parents=True, exist_ok=True)
        self.orig_env = os.environ.copy()
        self.runs_dir = self.temp_ws / "runs"
        self.turn_dir = self.runs_dir / "run-1" / "turns" / "001"
        self.turn_dir.mkdir(parents=True, exist_ok=True)
        os.environ["AGY_TASK_RUNS_DIR"] = str(self.runs_dir)
        os.environ["AGY_TASK_RUN_ID"] = "run-1"
        os.environ.pop("AGY_GUARD_ALLOWED_DIRS", None)
        os.environ.pop("AGY_TASK_LINE_LIMIT_BASELINE", None)

        import subprocess
        subprocess.run(["git", "init"], cwd=str(self.temp_ws), capture_output=True, check=True)
        subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=str(self.temp_ws), capture_output=True, check=True)
        subprocess.run(["git", "config", "user.name", "T"], cwd=str(self.temp_ws), capture_output=True, check=True)
        self.exact = self.skill_dir / "exact350.py"
        self.exact.write_text("\n".join(f"line {i}" for i in range(350)) + "\n", encoding="utf-8")
        (self.temp_ws / "pyproject.toml").write_text(
            "[tool.python-package-development]\nmax_file_lines = 350\n", encoding="utf-8"
        )
        subprocess.run(["git", "add", "."], cwd=str(self.temp_ws), check=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=str(self.temp_ws), capture_output=True, check=True)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.orig_env)
        shutil.rmtree(self.temp_ws, ignore_errors=True)

    def test_hook_ignores_preexisting_500_untracked_and_flags_350_to_351(self):
        import line_limit
        pre_500 = self.skill_dir / "preexisting_500.py"
        pre_500.write_text("\n".join(f"line {i}" for i in range(500)) + "\n", encoding="utf-8")
        line_limit.save_turn_baseline(self.temp_ws, self.turn_dir)

        post_res = agy_guard.evaluate_post_invocation({"workspacePaths": [str(self.temp_ws)], "invocationNum": 1})
        self.assertEqual(post_res, {})
        stop_res = agy_guard.evaluate_stop({"workspacePaths": [str(self.temp_ws)], "terminationReason": "NO_TOOL_CALL", "fullyIdle": True})
        self.assertEqual(stop_res.get("decision"), "")

        self.exact.write_text("\n".join(f"line {i}" for i in range(351)) + "\n", encoding="utf-8")
        post_res2 = agy_guard.evaluate_post_invocation({"workspacePaths": [str(self.temp_ws)], "invocationNum": 2})
        post_msg = post_res2.get("injectSteps", [{}])[0].get("ephemeralMessage", "")
        self.assertIn("exact350.py: 351 lines (limit 350)", post_msg)
        self.assertNotIn("preexisting_500.py", post_msg)

        stop_res2 = agy_guard.evaluate_stop({"workspacePaths": [str(self.temp_ws)], "terminationReason": "NO_TOOL_CALL", "fullyIdle": True})
        self.assertEqual(stop_res2.get("decision"), "continue")
        self.assertIn("exact350.py: 351 lines (limit 350)", stop_res2.get("reason", ""))
        self.assertNotIn("preexisting_500.py", stop_res2.get("reason", ""))


if __name__ == "__main__":
    unittest.main()
