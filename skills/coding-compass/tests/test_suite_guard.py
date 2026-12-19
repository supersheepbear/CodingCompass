#!/usr/bin/env python3
"""Tests for RealHistoryGuard and runs_dir resolution."""

from helpers import slow

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

TESTS_DIR = Path(__file__).resolve().parent
SCRIPTS_DIR = TESTS_DIR.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))


class TestRunsDirResolution(unittest.TestCase):
    """Test get_default_runs_dir and run_history defaults respect AGY_TASK_RUNS_DIR."""

    def test_get_default_runs_dir_respects_env(self):
        from agy_task.run_folders import get_default_runs_dir

        old_val = os.environ.get("AGY_TASK_RUNS_DIR")
        try:
            os.environ.pop("AGY_TASK_RUNS_DIR", None)
            self.assertEqual(get_default_runs_dir(), Path.home() / ".agent-runs")

            os.environ["AGY_TASK_RUNS_DIR"] = "C:/tmp/test-runs"
            self.assertEqual(get_default_runs_dir(), Path("C:/tmp/test-runs").expanduser().resolve())
        finally:
            if old_val is not None:
                os.environ["AGY_TASK_RUNS_DIR"] = old_val
            else:
                os.environ.pop("AGY_TASK_RUNS_DIR", None)

    def test_run_history_index_imports_os(self):
        from run_history.index import build_history

        with tempfile.TemporaryDirectory() as td:
            old_runs = os.environ.get("AGY_TASK_RUNS_DIR")
            try:
                os.environ["AGY_TASK_RUNS_DIR"] = td
                build_history(runs_dir=None, claude_projects_dir=Path(td))
            except NameError as e:
                self.fail(f"NameError raised due to missing import os: {e}")
            finally:
                if old_runs is not None:
                    os.environ["AGY_TASK_RUNS_DIR"] = old_runs
                else:
                    os.environ.pop("AGY_TASK_RUNS_DIR", None)


class TestRealHistoryGuard(unittest.TestCase):
    """Tests for RealHistoryGuard detecting leaks and ignoring live worker writes."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.fake_real_runs = Path(self.temp_dir.name) / "fake-agent-runs"
        self.fake_real_runs.mkdir(parents=True)
        seed_run = self.fake_real_runs / "2026-10-18-seed-worker"
        seed_run.mkdir()
        (seed_run / "run.json").write_text(
            json.dumps({"run_id": "seed-worker", "cwd": "C:/Projects/repo"}),
            encoding="utf-8",
        )

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_guard_sets_env_and_cleans_up(self):
        from suite_guard import RealHistoryGuard

        old_env = os.environ.get("AGY_TASK_RUNS_DIR")
        try:
            with RealHistoryGuard(real_runs_dir=self.fake_real_runs) as guard:
                temp_runs = Path(os.environ["AGY_TASK_RUNS_DIR"])
                self.assertTrue(temp_runs.exists())
                self.assertNotEqual(temp_runs, self.fake_real_runs)
            self.assertFalse(temp_runs.exists())
        finally:
            if old_env is not None:
                os.environ["AGY_TASK_RUNS_DIR"] = old_env
            else:
                os.environ.pop("AGY_TASK_RUNS_DIR", None)

    @slow
    def test_helpers_import_does_not_clear_guard_isolation(self):
        from suite_guard import RealHistoryGuard

        with RealHistoryGuard(real_runs_dir=self.fake_real_runs):
            temp_env = os.environ.get("AGY_TASK_RUNS_DIR")
            self.assertIsNotNone(temp_env)
            code = (
                f"import sys; sys.path.insert(0, {repr(str(TESTS_DIR))}); "
                "import helpers, os; "
                "val = os.environ.get('AGY_TASK_RUNS_DIR'); "
                f"assert val == {repr(temp_env)}, f'Lost isolation: {{val}}'"
            )
            res = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, f"helpers import wiped isolation: {res.stderr}")

    def test_guard_ignores_live_worker_writes(self):
        from suite_guard import RealHistoryGuard

        with RealHistoryGuard(real_runs_dir=self.fake_real_runs):
            live_run = self.fake_real_runs / "2026-10-18-live-worker-42"
            live_run.mkdir()
            (live_run / "run.json").write_text(
                json.dumps({"run_id": "live-worker-42", "cwd": "C:/Work/compass"}),
                encoding="utf-8",
            )
            (live_run / "receipt.md").write_text("Completed ticket #42", encoding="utf-8")

    def test_guard_ignores_preexisting_temp_dirs(self):
        from suite_guard import RealHistoryGuard

        old_temp_run = self.fake_real_runs / "v5-codex-smoke-live-2"
        old_temp_run.mkdir()
        (old_temp_run / "run.json").write_text(
            json.dumps({"cwd": f"{tempfile.gettempdir()}\\test"}),
            encoding="utf-8",
        )

        with RealHistoryGuard(real_runs_dir=self.fake_real_runs):
            (old_temp_run / "stream.log").write_text("external update", encoding="utf-8")

    def test_guard_detects_test_folder_leak(self):
        from suite_guard import RealHistoryGuard, RealHistoryViolationError

        with self.assertRaises(RealHistoryViolationError) as ctx:
            with RealHistoryGuard(real_runs_dir=self.fake_real_runs):
                rogue_run = self.fake_real_runs / "test-rogue-run"
                rogue_run.mkdir()
                (rogue_run / "run.json").write_text(
                    json.dumps({
                        "run_id": "test-rogue-run",
                        "cwd": f"{tempfile.gettempdir()}/scratch",
                    }),
                    encoding="utf-8",
                )
        self.assertIn("test-rogue-run", str(ctx.exception))

    def test_guard_detects_test_marker_content_leak(self):
        from suite_guard import RealHistoryGuard, RealHistoryViolationError

        with self.assertRaises(RealHistoryViolationError) as ctx:
            with RealHistoryGuard(real_runs_dir=self.fake_real_runs):
                rogue_plan = self.fake_real_runs / "_plans" / "unlinked"
                rogue_plan.mkdir(parents=True)
                (rogue_plan / "decisions.jsonl").write_text(
                    f'{{"why": "dummy_guard test in {tempfile.gettempdir()}"}}\n',
                    encoding="utf-8",
                )
        self.assertIn("decisions.jsonl", str(ctx.exception))

    def test_guard_detects_json_escaped_temp_root(self):
        from suite_guard import RealHistoryGuard, RealHistoryViolationError

        with self.assertRaises(RealHistoryViolationError):
            with RealHistoryGuard(real_runs_dir=self.fake_real_runs) as guard:
                plan_file = self.fake_real_runs / "_plans" / "plan1.json"
                plan_file.parent.mkdir(parents=True, exist_ok=True)
                escaped = json.dumps({"runs_dir": str(guard.temp_runs_dir)})
                plan_file.write_text(escaped, encoding="utf-8")


class TestBlockRealModels(unittest.TestCase):
    def test_stubs_resolve_before_real_commands(self):
        import shutil
        import suite_guard

        suite_guard.block_real_models()
        for name in ("codex", "pi", "agy", "command-code", "claude"):
            with self.subTest(name=name):
                resolved = shutil.which(name)
                self.assertIsNotNone(resolved, f"{name} did not resolve to a stub")
                path = Path(resolved)
                self.assertTrue(os.access(path, os.X_OK), resolved)
                if sys.platform == "win32":
                    self.assertEqual(
                        path.parent,
                        Path(suite_guard.__file__).resolve().parent / "fixtures" / "no_model_bin",
                    )
                else:
                    self.assertTrue(
                        path.parent.name.startswith("compass-no-model-bin-"), resolved
                    )
                    proc = subprocess.run([resolved], capture_output=True, text=True)
                    self.assertEqual(proc.returncode, 3, resolved)

    @unittest.skipIf(sys.platform == "win32", "POSIX stub install")
    def test_stub_install_failure_refuses_to_run(self):
        import no_model_stubs

        saved = no_model_stubs._STUB_DIR
        no_model_stubs._STUB_DIR = None
        try:
            with mock.patch.object(
                no_model_stubs.tempfile, "mkdtemp", side_effect=OSError("read-only temp")
            ):
                with self.assertRaises(RuntimeError):
                    no_model_stubs.install_posix_stubs()
        finally:
            no_model_stubs._STUB_DIR = saved

    @unittest.skipIf(sys.platform == "win32", "POSIX stub install")
    def test_no_model_stubs_reject_unexecutable_stub(self):
        import no_model_stubs

        saved = no_model_stubs._STUB_DIR
        no_model_stubs._STUB_DIR = None
        try:
            with mock.patch.object(no_model_stubs.os, "access", return_value=False):
                with self.assertRaises(RuntimeError) as caught:
                    no_model_stubs.install_posix_stubs()
            self.assertIsNone(no_model_stubs._STUB_DIR)
        finally:
            no_model_stubs._STUB_DIR = saved
        self.assertIn("not executable", str(caught.exception))

    @unittest.skipIf(sys.platform == "win32", "POSIX stub install")
    def test_import_refuses_to_run_when_stub_install_fails(self):
        code = (
            "import sys, tempfile; "
            f"sys.path.insert(0, {str(TESTS_DIR)!r}); "
            "tempfile.mkdtemp = lambda **kw: (_ for _ in ()).throw(OSError('read-only temp')); "
            "import suite_guard"
        )
        res = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("Failed to install model-blocking test stubs", res.stderr)


if __name__ == "__main__":
    unittest.main()
