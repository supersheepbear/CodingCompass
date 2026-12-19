#!/usr/bin/env python3
"""Tests for full-suite runner, machine-wide lock, and record writing."""

import contextlib
import io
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


from helpers import slow


class TestRunFullSuiteRunner(unittest.TestCase):
    """Tests for run_full.py runner, record contract, and CLI behavior."""
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.temp_path = Path(self.temp_dir.name)
        self.test_dir = self.temp_path / "synthetic_tests"
        self.test_dir.mkdir()
        self.record_dir = self.temp_path / "records"
        self.record_dir.mkdir()
        self.lock_path = self.temp_path / "test-suite.lock"
        self.fake_real_runs = self.temp_path / "fake-runs"
        self.fake_real_runs.mkdir()
        test_file = self.test_dir / "test_sample.py"
        test_file.write_text(
            """
import unittest

class SampleTest(unittest.TestCase):
    def test_pass_one(self):
        self.assertTrue(True)

    def test_pass_two(self):
        self.assertEqual(1 + 1, 2)

    def test_skipped(self):
        self.skipTest("deliberate skip")
""",
            encoding="utf-8",
        )

    def tearDown(self):
        for m in list(sys.modules.keys()):
            if m in ("test_sample", "test_failing", "test_alt", "test_second"):
                sys.modules.pop(m, None)
        self.temp_dir.cleanup()

    def _git(self, repo, *args):
        return subprocess.run(
            ["git", "-C", str(repo), *args],
            check=True, capture_output=True, text=True, encoding="utf-8",
        )

    def _make_repo(self, name="repo"):
        repo = self.temp_path / name
        subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True)
        self._git(repo, "config", "user.name", "Reuse Test")
        self._git(repo, "config", "user.email", "reuse")
        (repo / "README.md").write_text("base\n", encoding="utf-8")
        self._git(repo, "add", "-A")
        self._git(repo, "commit", "-m", "base")
        return repo

    def _record_path(self, repo, commit):
        raw = self._git(repo, "rev-parse", "--git-common-dir").stdout.strip()
        common = Path(raw)
        if not common.is_absolute():
            common = (repo / common).resolve()
        return common / "compass" / "full-suite" / f"{commit}.json"

    def _write_passing_record(self, repo, sha, finished_at="2026-12-16T00:00:00+00:00", **overrides):
        record = self._record_path(repo, sha)
        record.parent.mkdir(parents=True, exist_ok=True)
        data = {
            "commit": sha, "ran": 3, "failures": 0, "errors": 0, "skipped": 0,
            "allowed_skips": [], "ok": True, "finished_at": finished_at, "duration_s": 1.0,
        }
        data.update(overrides)
        record.write_text(json.dumps(data), encoding="utf-8")
        return record, data

    def test_run_full_synthetic_suite_writes_record(self):
        import run_full
        record_file = self.record_dir / "test-commit-sha.json"
        argv = [
            "run_full.py",
            "-s", str(self.test_dir),
            "--lock-path", str(self.lock_path),
            "--record-file", str(record_file),
            "--commit", "abc123def456",
            "--real-runs-dir", str(self.fake_real_runs),
        ]
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            exit_code = run_full.run_full_suite(argv)
        self.assertEqual(exit_code, 0)
        self.assertTrue(record_file.is_file())
        self.assertIn(
            "Selection: PARTIAL (filtered or alternate start directory; no full evidence)",
            out.getvalue(),
        )
        self.assertIn("skips=1 (deliberate skip=1)", out.getvalue())
        self.assertIn("explicit --record-file override", out.getvalue())
        data = json.loads(record_file.read_text(encoding="utf-8"))
        expected_fields = {"commit", "ran", "failures", "errors", "skipped", "allowed_skips", "ok", "finished_at", "duration_s"}
        self.assertTrue(expected_fields.issubset(set(data.keys())), f"Missing contract fields in {data}")
        self.assertEqual(data["commit"], "abc123def456")
        self.assertEqual(data["ran"], 3)
        self.assertEqual(data["failures"], 0)
        self.assertEqual(data["errors"], 0)
        self.assertEqual(data["skipped"], 1)
        self.assertEqual(data["allowed_skips"], [])
        self.assertTrue(data["ok"])
        self.assertIsInstance(data["duration_s"], (int, float))
        self.assertIn("T", data["finished_at"])

    def test_run_full_synthetic_suite_record_on_failure(self):
        import run_full
        fail_file = self.test_dir / "test_failing.py"
        fail_file.write_text(
            """
import unittest

class FailTest(unittest.TestCase):
    def test_fail(self):
        self.fail("expected fail")
""",
            encoding="utf-8",
        )
        record_file = self.record_dir / "fail-commit-sha.json"
        argv = [
            "run_full.py",
            "-s", str(self.test_dir),
            "--lock-path", str(self.lock_path),
            "--record-file", str(record_file),
            "--commit", "failsha123",
            "--real-runs-dir", str(self.fake_real_runs),
        ]
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            exit_code = run_full.run_full_suite(argv)
        self.assertEqual(exit_code, 1)
        self.assertTrue(record_file.is_file())
        data = json.loads(record_file.read_text(encoding="utf-8"))
        self.assertEqual(data["commit"], "failsha123")
        self.assertFalse(data["ok"])
        self.assertEqual(data["failures"], 1)

    @slow
    def test_run_full_cli_no_wait_refuses_when_locked(self):
        from suite_guard import FullSuiteLock
        with FullSuiteLock(lock_path=self.lock_path):
            cmd = [
                sys.executable,
                str(TESTS_DIR / "run_full.py"),
                "--no-wait",
                "-s", str(self.test_dir),
                "--lock-path", str(self.lock_path),
            ]
            res = subprocess.run(cmd, capture_output=True, text=True)
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("lock is currently held", res.stderr + res.stdout)

    def test_run_full_filtered_run_does_not_write_record(self):
        import run_full
        (self.test_dir / "test_second.py").write_text(
            "import unittest\nclass SecondTest(unittest.TestCase):\n"
            "    def test_second(self): pass\n", encoding="utf-8",
        )
        alt_dir = self.temp_path / "alt_tests"
        alt_dir.mkdir()
        (alt_dir / "test_alt.py").write_text(
            "import unittest\n"
            "class AltTest(unittest.TestCase):\n"
            "    def test_alt(self):\n"
            "        pass\n",
            encoding="utf-8",
        )
        cases = {
            "separate keyword": (["-k", "test_pass_one"], ["-k=*test_pass_one*", "Ran 1 test"]),
            "compact keyword": (["-ktest_pass_one"], ["-k=*test_pass_one*", "Ran 1 test"]),
            "compact pattern": (["-ptest_sample.py"], ["pattern=test_sample.py"]),
            "equals start directory": (
                [f"--start-directory={alt_dir}"],
                [f"start={alt_dir}"],
            ),
        }
        for flags in (["-k=test_pass_one"], ["-vktest_pass_one"], ["-vk", "test_pass_one"]):
            cases[str(flags)] = (flags, ["-k=*test_pass_one*", "Ran 1 test"])
        cases["repeated keywords"] = (
            ["-k", "test_pass_one", "-ktest_pass_two"],
            ["-k=*test_pass_one*,*test_pass_two*", "Ran 2 tests"],
        )
        cases["filtered override"] = (
            ["-ktest_pass_one", "--record-file", str(self.record_dir / "filtered.json")],
            ["-k=*test_pass_one*", "Ran 1 test"],
        )
        for flags in (["-p", "test_sample.py"], ["-p=test_sample.py"], ["--pattern", "test_sample.py"], ["--pat", "test_sample.py"],
                      ["--pattern=test_sample.py"], ["--pat=test_sample.py"],
                      ["-vptest_sample.py"]):
            cases[str(flags)] = (flags, ["pattern=test_sample.py", "Ran 3 tests"])
        for flags in (["-s", str(alt_dir)], [f"-s{alt_dir}"], [f"-s={alt_dir}"], ["--start-directory", str(alt_dir)], ["--start-dir", str(alt_dir)],
                      [f"--start-dir={alt_dir}"], [f"-vs{alt_dir}"],
                      [f"--start-directory={self.test_dir}", "-s", str(alt_dir)],
                      ["-s", str(self.test_dir), f"--start-directory={alt_dir}"],
                      ["-s", str(self.test_dir), "-s", str(alt_dir)]):
            cases[str(flags)] = (flags, [f"start={alt_dir}", "Ran 1 test"])
        cases["positional discovery"] = (
            [str(alt_dir), "test_*.py", str(alt_dir)],
            [f"start={alt_dir}", "Ran 1 test"],
        )
        for name, (extra, fragments) in cases.items():
            with self.subTest(case=name):
                argv = [
                    "run_full.py",
                    *extra,
                    "--lock-path", str(self.lock_path),
                    "--commit", "filtered123",
                    "--real-runs-dir", str(self.fake_real_runs),
                ]
                out, err = io.StringIO(), io.StringIO()
                with mock.patch(
                    "run_full.write_record_atomically"
                ) as mock_write, mock.patch("run_full.TESTS_DIR", self.test_dir), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    exit_code = run_full.run_full_suite(argv)
                self.assertEqual(exit_code, 0)
                mock_write.assert_not_called()
                self.assertIn("Selection: PARTIAL", out.getvalue())
                for fragment in fragments:
                    self.assertIn(fragment, out.getvalue() + err.getvalue())

    def test_effective_default_selection_writes_full_record(self):
        import run_full
        cases = [[], ["--commit", "overridden"], ["--commit=overridden"],
                 ["--lock-path", str(self.temp_path / "unused.lock")],
                 [f"--lock-path={self.temp_path / 'unused.lock'}"],
                 ["--record-file", str(self.record_dir / "unused.json")],
                 ["--record-commit", "overridden"],
                 ["--record-lock-path", str(self.temp_path / "unused.lock")],
                 ["-s", str(self.temp_path), "-s", str(self.test_dir)], ["-v"], ["-qfb"], ["-t", str(self.test_dir)],
                 ["--top-level-dir", str(self.test_dir)], ["--top-level-directory", str(self.test_dir)],
                 [f"--start-directory={self.temp_path}", "-s", str(self.test_dir)],
                 [f"-s{self.temp_path}", f"--start-dir={self.test_dir}"],
                 ["--pat=other.py", "-p", "test_*.py"],
                 [str(self.test_dir), "test_*.py", str(self.test_dir)]]
        for option in ("--catch", "--locals"):
            cases.extend([[option[:length]] for length in range(3, len(option) + 1)])
        for index, extra in enumerate(cases):
            with self.subTest(args=extra):
                record = self.record_dir / f"default{index}.json"
                out, err = io.StringIO(), io.StringIO()
                with mock.patch("run_full.TESTS_DIR", self.test_dir), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    code = run_full.run_full_suite([
                        "run_full.py", *extra, "--commit", f"default{index}",
                        "--record-dir", str(self.record_dir),
                        *(["--record-file", str(record)] if "--record-file" in extra else []),
                        "--lock-path", str(self.lock_path),
                        "--real-runs-dir", str(self.fake_real_runs),
                    ])

                self.assertEqual(code, 0, out.getvalue() + err.getvalue())
                self.assertIn("Selection: FULL", out.getvalue())
                self.assertIn(f"start={self.test_dir}", out.getvalue())
                self.assertIn("pattern=test_*.py | -k=none", out.getvalue())
                data = json.loads(record.read_text(encoding="utf-8"))
                self.assertEqual(data["ran"], 3)
                self.assertEqual(data["commit"], f"default{index}")
                self.assertFalse((self.temp_path / "unused.lock").exists())
                self.assertFalse((self.record_dir / "unused.json").exists())
                self.assertFalse(self.lock_path.exists())

    def _write_failing_test(self):
        (self.test_dir / "test_failing.py").write_text(
            "import unittest\nclass FailTest(unittest.TestCase):\n"
            "    def test_fail(self):\n        self.fail('should not run')\n",
            encoding="utf-8",
        )

    def _run_reuse_probe(self, run_full, repo, commit, *extra):
        argv = [
            "run_full.py", "-s", str(self.test_dir),
            "--lock-path", str(self.lock_path),
            "--commit", commit,
            "--real-runs-dir", str(self.fake_real_runs),
            *extra,
        ]
        out = io.StringIO()
        with contextlib.chdir(repo), mock.patch("run_full.TESTS_DIR", self.test_dir), contextlib.redirect_stdout(out):
            exit_code = run_full.run_full_suite(argv)
        return exit_code, out.getvalue()

    def test_passing_record_is_reused_unless_forced(self):
        import run_full
        repo = self._make_repo()
        commit = self._git(repo, "rev-parse", "HEAD").stdout.strip()
        finished_at = "2026-12-16T00:00:00+00:00"
        record, _original = self._write_passing_record(repo, commit, finished_at)
        self._write_failing_test()

        exit_code, output = self._run_reuse_probe(run_full, repo, commit)
        self.assertEqual(exit_code, 0)
        self.assertIn(
            f"这个提交 {commit[:7]} 已在 {finished_at} 通过完整测试，直接复用；要重跑加 --force",
            output,
        )
        self.assertEqual(json.loads(record.read_text(encoding="utf-8"))["finished_at"], finished_at)
        self.assertFalse(self.lock_path.exists())

        exit_code, output = self._run_reuse_probe(run_full, repo, commit, "--force")
        self.assertEqual(exit_code, 1)
        self.assertNotIn("直接复用", output)
        data = json.loads(record.read_text(encoding="utf-8"))
        self.assertFalse(data["ok"])
        self.assertEqual(data["failures"], 1)

    def test_passing_record_is_reused_without_commit_flag(self):
        import run_full
        repo = self._make_repo()
        commit = self._git(repo, "rev-parse", "HEAD").stdout.strip()
        finished_at = "2026-12-16T00:00:00+00:00"
        record, _original = self._write_passing_record(repo, commit, finished_at)
        original_bytes = record.read_bytes()
        original_mtime = record.stat().st_mtime_ns
        self._write_failing_test()

        argv = [
            "run_full.py", "-s", str(self.test_dir),
            "--lock-path", str(self.lock_path),
            "--real-runs-dir", str(self.fake_real_runs),
        ]
        out = io.StringIO()
        with contextlib.chdir(repo), mock.patch("run_full.TESTS_DIR", self.test_dir), contextlib.redirect_stdout(out):
            exit_code = run_full.run_full_suite(argv)

        self.assertEqual(exit_code, 0)
        self.assertIn(
            f"这个提交 {commit[:7]} 已在 {finished_at} 通过完整测试，直接复用；要重跑加 --force",
            out.getvalue(),
        )
        self.assertEqual(record.read_bytes(), original_bytes)
        self.assertEqual(record.stat().st_mtime_ns, original_mtime)

    def test_dirty_tracked_worktree_is_not_reused(self):
        import run_full
        repo = self._make_repo()
        commit = self._git(repo, "rev-parse", "HEAD").stdout.strip()
        record, _original = self._write_passing_record(repo, commit)
        (repo / "README.md").write_text("changed\n", encoding="utf-8")
        self._write_failing_test()

        exit_code, output = self._run_reuse_probe(run_full, repo, commit)

        self.assertEqual(exit_code, 1)
        self.assertNotIn("直接复用", output)
        self.assertFalse(json.loads(record.read_text(encoding="utf-8"))["ok"])

    def test_record_rejected_by_ship_is_not_reused(self):
        import run_full
        from agy_task.ship_checks import check_full_suite_record
        repo = self._make_repo()
        commit = self._git(repo, "rev-parse", "HEAD").stdout.strip()
        record, _original = self._write_passing_record(
            repo, commit, skipped=1, skipped_tests=["tests.sample.test_unlisted"],
        )
        self.assertFalse(check_full_suite_record(repo, commit)[0])
        self._write_failing_test()

        exit_code, output = self._run_reuse_probe(run_full, repo, commit)

        self.assertEqual(exit_code, 1)
        self.assertNotIn("直接复用", output)
        self.assertFalse(json.loads(record.read_text(encoding="utf-8"))["ok"])

    def test_untrusted_record_is_not_reused(self):
        import run_full
        cases = {
            "commit content mismatch": {"commit": "0" * 40},
            "non-boolean ok": {"ok": "false"},
            "explicit --commit points at another SHA": None,
        }
        for name, overrides in cases.items():
            with self.subTest(case=name):
                repo = self._make_repo(name.replace(" ", "-").replace("--", ""))
                commit = self._git(repo, "rev-parse", "HEAD").stdout.strip()
                if overrides is None:
                    target = "2" * 40
                    record, _original = self._write_passing_record(repo, target)
                else:
                    target = commit
                    record, _original = self._write_passing_record(repo, target, **overrides)
                self._write_failing_test()

                exit_code, output = self._run_reuse_probe(run_full, repo, target)

                self.assertEqual(exit_code, 1)
                self.assertNotIn("直接复用", output)
                self.assertFalse(json.loads(record.read_text(encoding="utf-8"))["ok"])

if __name__ == "__main__":
    unittest.main()
