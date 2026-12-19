"""Fast coverage for shared argv and boundaries exercised by slow integrations."""
import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

try:
    from .helpers import spawn_cmd
except ImportError:
    from helpers import spawn_cmd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import capture_model_baseline
import platform_ops
from agy_task.integrate import integrate_branch
from run_history.auto_finish import check_auto_finished
from run_history.timing import derive_run_status


class TestFastContracts(unittest.TestCase):
    def test_spawn_builder_pins_agent_and_encodes_options(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            args = spawn_cmd(id="worker", brief=root / "brief.md", cwd=root,
                             runs_dir=root / "runs", no_guard=True,
                             var=["branch=main", "name=two words"],
                             no_account_check=False, ticket=None)
            self.assertEqual(args[0], sys.executable)
            self.assertEqual(Path(args[1]), Path(__file__).resolve().parent.parent / "scripts" / "agy-task.py")
            self.assertEqual(args[2], "spawn")
            self.assertEqual(args[args.index("--agent") + 1], "agy")
            self.assertEqual(args[args.index("--why") + 1], "test")
            self.assertIn(str(root / "runs"), args)
            self.assertIn("--no-guard", args)
            self.assertEqual([args[i + 1] for i, arg in enumerate(args) if arg == "--var"],
                             ["branch=main", "name=two words"])
            self.assertNotIn("--no-account-check", args)
            self.assertNotIn("--ticket", args)
            explicit = spawn_cmd(id="w", brief="b", cwd=root, agent="codex")
            self.assertEqual(explicit.count("--agent"), 1)
            self.assertEqual(explicit[explicit.index("--agent") + 1], "codex")

    def test_integrate_failure_summary_and_verbose(self):
        output = "\n".join(f"Noise line {i:03d} padding text long enough to fill output size" for i in range(100))
        output += "\nFAIL: assertion: 42 != 43\n"
        with tempfile.TemporaryDirectory() as temp:
            for verbose in (False, True):
                with self.subTest(verbose=verbose):
                    responses = [subprocess.CompletedProcess([], 0, "main\n", ""),
                                 subprocess.CompletedProcess([], 0, "", ""),
                                 subprocess.CompletedProcess([], 1, output, "")]
                    out, err = io.StringIO(), io.StringIO()
                    with mock.patch("agy_task.integrate.subprocess.run", side_effect=responses) as command, \
                         contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                        code = integrate_branch(Path(temp), "task", into="main", test_cmd="fake-tests", keep=True, verbose=verbose)
                    text = out.getvalue() + err.getvalue()
                    self.assertEqual(code, 4)
                    self.assertIn("assertion: 42 != 43", text)
                    self.assertIn("git revert -m 1 --no-edit HEAD", text)
                    self.assertEqual("Noise line 010" in text, verbose)
                    self.assertEqual(len(text.encode("utf-8")) > 2048, verbose)
                    self.assertEqual(command.call_count, 3)

    def test_integrate_fast_budget_warning_passes_and_failure_blocks(self):
        from run_fast import evaluate_fast_budget

        with tempfile.TemporaryDirectory() as temp:
            for duration, expected in ((25, 0), (50, 4)):
                with self.subTest(duration=duration):
                    budget_code, message = evaluate_fast_budget(duration)
                    responses = [subprocess.CompletedProcess([], 0, "main\n", ""),
                                 subprocess.CompletedProcess([], 0, "", ""),
                                 subprocess.CompletedProcess([], budget_code, message + "\n", "")]
                    out, err = io.StringIO(), io.StringIO()
                    with mock.patch("agy_task.integrate.subprocess.run", side_effect=responses) as command, \
                         contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                        code = integrate_branch(Path(temp), "task", into="main", keep=True)
                    self.assertEqual(code, expected)
                    self.assertEqual(
                        command.call_args.args[0],
                        f"{platform_ops.python_command()} skills/coding-compass/tests/run_fast.py",
                    )
                    self.assertEqual("Integration tests passed." in out.getvalue(), duration == 25)
                    self.assertEqual("Tests failed." in err.getvalue(), duration == 50)

    def test_branch_merge_signal_and_status(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / ".git").mkdir()
            run = root / "runs" / "worker"
            run.mkdir(parents=True)
            for merged in (False, True):
                branch = f"task/merged-{merged}"
                (run / "run.json").write_text(json.dumps({"cwd": temp, "branch": branch}), encoding="utf-8")
                with self.subTest(merged=merged), mock.patch("run_history.auto_finish.subprocess.run") as git:
                    git.return_value.returncode = 0 if merged else 1
                    self.assertEqual(check_auto_finished(run), (True, "branch_merged") if merged else (False, None))
                    status = derive_run_status(run)
                    self.assertEqual(status == "done", merged)
                    self.assertEqual(git.call_args_list[0].args[0],
                                     ["git", "merge-base", "--is-ancestor", branch, "HEAD"])


class TestModelBaselineContracts(unittest.TestCase):
    def test_compare_matches_fixed_answers(self):
        with tempfile.TemporaryDirectory() as temp:
            code = capture_model_baseline.main(
                ["--mode", "compare", "--output", str(Path(temp))]
            )
            self.assertEqual(code, 0)

    def test_compare_reports_drift_and_writes_diff(self):
        with tempfile.TemporaryDirectory() as temp:
            fixtures = Path(temp) / "fixtures"
            shutil.copytree(capture_model_baseline.DEFAULT_FIXTURES, fixtures)
            roles = fixtures / "roles.stdout.json"
            roles.write_text(roles.read_text(encoding="utf-8") + "\n", encoding="utf-8")
            output = Path(temp) / "out"
            code = capture_model_baseline.main(
                ["--mode", "compare", "--output", str(output), "--fixtures", str(fixtures)]
            )
            self.assertEqual(code, 1)
            self.assertTrue((output / "diff" / "roles.stdout.json.diff").is_file())

    def test_compare_accepts_known_defect_rejection(self):
        expected = (capture_model_baseline.DEFAULT_FIXTURES / "seat_cases.json").read_bytes()
        actual = json.loads(expected)
        known = next(case for case in actual["cases"]
                     if case["id"] == "known_defect_all_strong_seats_removed")
        known["expected"] = {"authorized": {}, "check_reviews": True, "refusal": "ok"}
        reduced = next(case for case in actual["cases"]
                       if case["id"] == "known_defect_reduced_lineup_erases_fail")
        reduced["expected"] = {"authorized": {}, "check_reviews": False,
                               "refusal": "known_defect_rejected"}
        failures = capture_model_baseline._compare_seat_cases(
            json.dumps(actual, ensure_ascii=False).encode("utf-8"),
            expected,
            capture_model_baseline._load_config(),
        )
        self.assertEqual(failures, [])

    def test_compare_rejects_reduced_lineup_known_defect_result(self):
        expected = (capture_model_baseline.DEFAULT_FIXTURES / "seat_cases.json").read_bytes()
        actual = json.loads(expected)
        reduced = next(case for case in actual["cases"]
                       if case["id"] == "known_defect_reduced_lineup_erases_fail")
        reduced["expected"] = {"authorized": {}, "check_reviews": True, "refusal": "ok"}
        failures = capture_model_baseline._compare_seat_cases(
            json.dumps(actual, ensure_ascii=False).encode("utf-8"),
            expected,
            capture_model_baseline._load_config(),
        )
        self.assertTrue(any(
            "known_defect_reduced_lineup_erases_fail" in item and "was not rejected" in item
            for item in failures
        ))

    def test_compare_fails_when_known_defect_is_not_rejected(self):
        expected = (capture_model_baseline.DEFAULT_FIXTURES / "seat_cases.json").read_bytes()
        actual = json.loads(expected)
        actual["cases"].append({
            "id": "known_defect_not_rejected", "kind": "known_defect", "risk": "high",
            "review_ids": [], "runs": {}, "head": "1", "expected": {},
        })
        failures = capture_model_baseline._compare_seat_cases(
            json.dumps(actual, ensure_ascii=False).encode("utf-8"),
            json.dumps(actual, ensure_ascii=False).encode("utf-8"),
            capture_model_baseline._load_config(),
        )
        self.assertTrue(any("known_defect_not_rejected" in item and "not rejected" in item
                            for item in failures))

    def test_compare_checks_legacy_fingerprint_not_current_config_hash(self):
        config = capture_model_baseline._load_config()
        config["legacy_review_policy"]["config_fingerprint"] = "0" * 64
        with tempfile.TemporaryDirectory() as temp, \
                mock.patch.object(capture_model_baseline, "_load_config", return_value=config):
            code = capture_model_baseline.main(
                ["--mode", "compare", "--output", str(Path(temp) / "out")]
            )
        self.assertEqual(code, 1)

    def test_capture_refuses_existing_answer_files(self):
        with tempfile.TemporaryDirectory() as temp, \
                mock.patch.object(capture_model_baseline, "_assert_baseline"):
            output = Path(temp) / "fixtures"
            output.mkdir()
            (output / "roles.stdout.json").write_text("{}", encoding="utf-8")
            with self.assertRaises(SystemExit) as raised:
                capture_model_baseline.main(["--mode", "capture", "--output", str(output)])
            self.assertNotEqual(raised.exception.code, 0)

    def test_capture_refuses_non_baseline_head(self):
        with tempfile.TemporaryDirectory() as temp, \
                mock.patch.object(capture_model_baseline, "_git_head", return_value="deadbeef"):
            with self.assertRaises(SystemExit):
                capture_model_baseline.main(
                    ["--mode", "capture", "--output", str(Path(temp) / "fixtures")]
                )


class TestReviewSeatChecker(unittest.TestCase):
    """Wrappers for the independent review-seat event checker (02c)."""

    def _temp_root(self):
        try:
            from . import review_seat_checker
        except ImportError:
            import review_seat_checker
        return review_seat_checker, Path(review_seat_checker._temp_root())

    def test_review_seat_sensitivity_catches_ffa4980_defects(self):
        checker, root = self._temp_root()
        root.mkdir(parents=True, exist_ok=True)
        report = checker.sensitivity_ffa4980(root)
        self.assertEqual(report["loaded"]["commit"], "ffa4980")
        self.assertEqual(sorted(report["caught"]), ["K01", "K02", "K03"])
        self.assertTrue(all(len(value) == 64 for value in report["loaded"]["digests"].values()))

    def test_review_seat_coverage_self_check_and_shrinking(self):
        checker, _root = self._temp_root()
        report = checker.coverage_self_check()
        self.assertEqual(report["failed"]["observed"], 0)
        self.assertEqual(report["failed"]["construct_failed"], 1)
        self.assertIn("K02", report["failed_missing"])
        self.assertEqual(report["normal"]["observed"], 1)
        events = checker.events
        chain = [events.Event("open", target=events.STRONG, run_id="s"),
                 events.Event("open", target=events.EXECUTOR, basis=events.STRONG, run_id="d"),
                 events.Event("open", target=events.REPLACE_STRONG, run_id="f")]

        def predicate(candidate):
            return any(item.target == events.STRONG for item in candidate) and \
                any(item.target == events.EXECUTOR for item in candidate)

        minimum = checker.shrink(chain, predicate)
        self.assertEqual([item.target for item in minimum], [events.STRONG, events.EXECUTOR])
        self.assertFalse(predicate([minimum[0]]))

    def test_review_seat_checker_u1_scope(self):
        checker, root = self._temp_root()
        root.mkdir(parents=True, exist_ok=True)
        scope = os.environ.get("AGY_SEAT_CHECK_SCOPE", "u1")
        report = checker.run_u1(scope=scope, temp_root=root)
        self.assertEqual(report["scope"], scope)
        self.assertEqual(report["failures"], [])
        self.assertEqual(report["missing"], [])
