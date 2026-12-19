import contextlib
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
TESTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

try:
    from .helpers import slow
except ImportError:
    from helpers import slow


class TestSlowDecorator(unittest.TestCase):
    def test_method_marker_only_skips_in_fast_mode(self):
        for mode in (None, "0", "1"):
            with self.subTest(mode=mode), mock.patch.dict(os.environ):
                if mode is None:
                    os.environ.pop("CODING_COMPASS_FAST", None)
                else:
                    os.environ["CODING_COMPASS_FAST"] = mode
                executed = []

                class SampleTest(unittest.TestCase):
                    @slow
                    def test_slow(self):
                        executed.append("slow")

                    def test_fast(self):
                        executed.append("fast")

                result = unittest.TextTestRunner(stream=io.StringIO()).run(
                    unittest.defaultTestLoader.loadTestsFromTestCase(SampleTest)
                )
                self.assertEqual(result.testsRun, 2)
                self.assertTrue(result.wasSuccessful())
                self.assertEqual(len(result.skipped), int(mode == "1"))
                self.assertEqual(executed, ["fast"] if mode == "1" else ["fast", "slow"])

    def test_slow_decorator_marks_attribute(self):
        def dummy_test():
            pass

        decorated = slow(dummy_test)
        self.assertTrue(getattr(decorated, "__slow__", False))

    def test_slow_decorator_runs_when_fast_not_set(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CODING_COMPASS_FAST", None)

            @slow
            def dummy_method(s):
                return 42

            self.assertEqual(dummy_method(self), 42)

    def test_slow_decorator_skips_when_fast_is_set(self):
        with mock.patch.dict(os.environ, {"CODING_COMPASS_FAST": "1"}):
            class SampleTest(unittest.TestCase):
                @slow
                def test_to_skip(self):
                    self.fail("Should have been skipped")

            suite = unittest.defaultTestLoader.loadTestsFromTestCase(SampleTest)
            import io
            runner = unittest.TextTestRunner(stream=io.StringIO(), verbosity=0)
            res = runner.run(suite)
            self.assertEqual(len(res.skipped), 1)
            self.assertEqual(len(res.failures), 0)

    def test_slow_decorator_on_testcase_class(self):
        with mock.patch.dict(os.environ, {"CODING_COMPASS_FAST": "1"}):
            @slow
            class SampleClassTest(unittest.TestCase):
                def test_method1(self):
                    self.fail("Should have been skipped")

            suite = unittest.defaultTestLoader.loadTestsFromTestCase(SampleClassTest)
            import io
            runner = unittest.TextTestRunner(stream=io.StringIO(), verbosity=0)
            res = runner.run(suite)
            self.assertEqual(len(res.skipped), 1)
            self.assertEqual(len(res.failures), 0)


class TestRunFastEntryPoint(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.suite_dir = Path(self.temp_dir.name)
        (self.suite_dir / "test_tiny_fast.py").write_text(
            "import unittest\nclass TinyTest(unittest.TestCase):\n"
            "    def test_slow_decorator_marks_attribute(self): pass\n", encoding="utf-8",
        )
        # Isolate Path.home() in the child, so the real history is never scanned.
        self.child_env = dict(os.environ, USERPROFILE=str(self.suite_dir), HOME=str(self.suite_dir))

    @slow
    def test_run_fast_script_exists_and_runs(self):
        run_fast_path = TESTS_DIR / "run_fast.py"
        self.assertTrue(run_fast_path.exists(), f"{run_fast_path} must exist")

        cmd = [sys.executable, str(run_fast_path), "-s", str(self.suite_dir), "-k", "test_slow_decorator_marks_attribute"]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=15, env=self.child_env)
        self.assertEqual(proc.returncode, 0, f"run_fast failed: {proc.stderr}")
        combined = proc.stderr + proc.stdout
        self.assertIn("OK", combined)
        self.assertIn("Slowest Tests", combined)
        self.assertIn("Fast set duration:", combined)

    def test_budget_thresholds(self):
        import run_fast

        code, msg = run_fast.evaluate_fast_budget(15.5)
        self.assertEqual(code, 0)
        self.assertIn("OK", msg)

        code, msg = run_fast.evaluate_fast_budget(20.0)
        self.assertEqual(code, 0)
        self.assertIn("OK", msg)

        for duration in (20.001, 25.0, 45.0):
            with self.subTest(duration=duration):
                code, msg = run_fast.evaluate_fast_budget(duration)
                self.assertEqual(code, 0)
                self.assertIn("WARNING", msg)
                self.assertNotIn("FAIL", msg)

        for duration in (45.001, 50.0):
            with self.subTest(duration=duration):
                code, msg = run_fast.evaluate_fast_budget(duration)
                self.assertEqual(code, 1)
                self.assertIn("FAIL: Fast set exceeded 45s budget", msg)

    @slow
    def test_run_fast_warning_and_failure_subprocess(self):
        run_fast_path = TESTS_DIR / "run_fast.py"
        env = self.child_env
        cmd = [sys.executable, str(run_fast_path), "-s", str(self.suite_dir), "-k", "test_slow_decorator_marks_attribute"]
        for duration, expected_code in ((25, 0), (50, 1)):
            with self.subTest(duration=duration):
                env["CODING_COMPASS_FAST_FAKE_DURATION"] = str(duration)
                proc = subprocess.run(cmd, capture_output=True, text=True, timeout=15, env=env)
                self.assertEqual(proc.returncode, expected_code, proc.stdout + proc.stderr)
                combined = proc.stderr + proc.stdout
                if duration == 25:
                    self.assertEqual(sum("WARNING:" in line for line in combined.splitlines()), 1)
                    self.assertIn("Fast set exceeded 20s target", combined)
                    self.assertNotIn("FAIL", combined)
                    self.assertEqual(proc.stderr, "")
                else:
                    self.assertIn("FAIL: Fast set exceeded 45s budget", combined)

    def test_format_slowest_tests(self):
        import run_fast

        times = [
            ("test_a", 0.1),
            ("test_b", 2.5),
            ("test_c", 1.2),
            ("test_d", 0.5),
            ("test_e", 3.0),
            ("test_f", 0.8),
        ]
        formatted = run_fast.format_slowest_tests(times, n=5)
        self.assertIn("test_e", formatted)
        self.assertIn("test_b", formatted)
        self.assertNotIn("test_a", formatted)


class TestSelectionSummary(unittest.TestCase):
    def test_fast_run_reports_partial_scope_exclusion_and_skip_reasons(self):
        import run_fast

        with tempfile.TemporaryDirectory() as temp, mock.patch(
            "run_fast.RealHistoryGuard", side_effect=contextlib.nullcontext
        ), mock.patch.dict(os.environ, {"CODING_COMPASS_FAST": "1"}):
            suite_dir = Path(temp)
            (suite_dir / "test_b9_selection.py").write_text(
                "import unittest\n"
                "class TinyTest(unittest.TestCase):\n"
                "    def test_ok(self):\n"
                "        pass\n"
                "    def test_skipped(self):\n"
                "        self.skipTest('deliberate skip')\n",
                encoding="utf-8",
            )
            alt_dir = suite_dir / "alt"
            alt_dir.mkdir()
            (alt_dir / "test_b9_alt.py").write_text(
                "import unittest\n"
                "class AltTest(unittest.TestCase):\n"
                "    def test_alt(self):\n"
                "        pass\n",
                encoding="utf-8",
            )
            (suite_dir / "test_b9_second.py").write_text(
                "import unittest\nclass SecondTest(unittest.TestCase):\n"
                "    def test_second(self): pass\n", encoding="utf-8",
            )
            cases = {
                "default": ([], ["Ran 3 tests", "pattern=test_*.py", "-k=none"]),
                "execution flags": (["-qfb"], ["Ran 3 tests", "-k=none"]),
                "separate keyword": (
                    ["-k", "test_"],
                    [f"start={suite_dir}", "-k=*test_*", "skips=1 (deliberate skip=1)"],
                ),
                "compact keyword": (
                    ["-ktest_"],
                    [f"start={suite_dir}", "-k=*test_*", "skips=1 (deliberate skip=1)"],
                ),
                "compact pattern": (
                    ["-ptest_b9_selection.py"],
                    ["pattern=test_b9_selection.py", "skips=1 (deliberate skip=1)"],
                ),
                "equals start directory": (
                    [f"--start-directory={alt_dir}"],
                    [f"start={alt_dir}", "skips=0"],
                ),
            }
            for option in ("--catch", "--locals"):
                for length in range(3, len(option) + 1):
                    flag = option[:length]
                    cases[flag] = ([flag], ["Ran 3 tests", "-k=none"])
            for flags in (["-ktest_ok"], ["-k=test_ok"], ["-vktest_ok"], ["-vk", "test_ok"]):
                cases[str(flags)] = (flags, ["-k=*test_ok*", "skips=0", "Ran 1 test"])
            cases["repeated keywords"] = (
                ["-k", "test_ok", "-ktest_second"],
                ["Ran 2 tests", "-k=*test_ok*,*test_second*"],
            )
            for flags in (["-p", "test_b9_selection.py"], ["-p=test_b9_selection.py"],
                          ["--pattern", "test_b9_selection.py"], ["--pat", "test_b9_selection.py"],
                          ["--pattern=test_b9_selection.py"], ["--pat=test_b9_selection.py"],
                          ["-vptest_b9_selection.py"]):
                cases[str(flags)] = (flags, ["pattern=test_b9_selection.py", "deliberate skip=1"])
            for flags in (["-s", str(alt_dir)], [f"-s{alt_dir}"], [f"-s={alt_dir}"],
                          ["--start-directory", str(alt_dir)], ["--start-dir", str(alt_dir)],
                          [f"--start-dir={alt_dir}"], [f"-vs{alt_dir}"],
                          ["-s", str(suite_dir), f"--start-directory={alt_dir}"],
                          [f"--start-directory={suite_dir}", "-s", str(alt_dir)],
                          ["-s", str(suite_dir), "-s", str(alt_dir)]):
                cases[str(flags)] = (flags, [f"start={alt_dir}", "Ran 1 test", "skips=0"])
            cases["directory restored"] = (
                [f"--start-directory={alt_dir}", "-s", str(suite_dir)],
                [f"start={suite_dir}", "deliberate skip=1"],
            )
            cases["positional discovery"] = (
                [str(suite_dir), "test_b9_selection.py", str(suite_dir)],
                [f"start={suite_dir}", "pattern=test_b9_selection.py", "deliberate skip=1"],
            )
            cases["top abbreviation"] = (
                ["--top-level-dir", str(suite_dir)], ["Ran 3 tests", "-k=none"],
            )
            cases["short top"] = (["-t", str(suite_dir)], ["Ran 3 tests", "-k=none"])
            cases["long top"] = (["--top-level-directory", str(suite_dir)], ["Ran 3 tests", "-k=none"])
            for name, (extra, fragments) in cases.items():
                with self.subTest(case=name):
                    try:
                        out, err = io.StringIO(), io.StringIO()
                        with mock.patch("run_fast.TESTS_DIR", suite_dir), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                            code = run_fast.run_fast_suite(
                                ["run_fast.py", *extra]
                            )
                    finally:
                        sys.modules.pop("test_b9_selection", None)
                        sys.modules.pop("test_b9_alt", None)
                        sys.modules.pop("test_b9_second", None)

                    text = out.getvalue() + err.getvalue()
                    self.assertEqual(code, 0, err.getvalue())
                    self.assertIn("Selection: PARTIAL (fast set, never full coverage)", text)
                    self.assertIn("excluded=@slow", text)
                    for fragment in fragments:
                        self.assertIn(fragment, text)


    def test_argument_errors_and_help_exit_before_guards_or_records(self):
        import run_fast
        import run_full

        cases = [(["--unknown"], 2), (["-k"], 2), (["-s"], 2),
                 (["-p"], 2), (["-t"], 2), (["--start-directory"], 2),
                 (["--p"], 2), (["a", "b", "c", "d"], 2), (["--help"], 0)]
        for module, entry in ((run_fast, run_fast.run_fast_suite),
                              (run_full, run_full.run_full_suite)):
            entry_cases = list(cases)
            if module is run_full:
                entry_cases.extend(([option], 2) for option in (
                    "--commit", "--lock-path", "--record-file", "--record-dir",
                    "--real-runs-dir", "--record-commit", "--record-lock-path",
                ))
                entry_cases.extend(([option, "value"], 2) for option in (
                    "--comm", "--lock-p", "--record-f", "--record-d", "--real-runs-d",
                ))
                entry_cases.append((["--no-w"], 2))
            for extra, expected in entry_cases:
                with self.subTest(entry=entry.__name__, args=extra):
                    out, err = io.StringIO(), io.StringIO()
                    with mock.patch.object(module, "RealHistoryGuard") as guard, mock.patch(
                        "run_full.FullSuiteLock"
                    ) as lock, mock.patch("run_full.write_record_atomically") as write, contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                        with self.assertRaises(SystemExit) as caught:
                            entry(["runner.py", *extra])

                    self.assertEqual(caught.exception.code, expected)
                    self.assertIn("usage:", out.getvalue() + err.getvalue())
                    guard.assert_not_called()
                    lock.assert_not_called()
                    write.assert_not_called()

class TestImportDoesNotEnableFastMode(unittest.TestCase):
    @slow
    def test_importing_run_fast_leaves_full_suite_unskipped(self):
        # Regression: an import-time CODING_COMPASS_FAST=1 made the full suite skip 189 @slow tests.
        env = {k: v for k, v in os.environ.items() if k != "CODING_COMPASS_FAST"}
        code = "import os, run_fast; print(os.environ.get('CODING_COMPASS_FAST'))"
        out = subprocess.run([sys.executable, "-c", code], cwd=TESTS_DIR, env=env,
                             capture_output=True, text=True, check=True).stdout.strip()
        self.assertEqual(out, "None")


if __name__ == "__main__":
    unittest.main()

