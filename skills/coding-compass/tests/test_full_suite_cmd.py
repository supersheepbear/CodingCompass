"""Host command evidence is accepted only after a successful, stable run."""

import json
import os
from pathlib import Path
import selectors
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

from agy_task.ship_checks import check_full_suite_record
from agy_task.briefs import append_project_review_rules
from agy_task.compass_config import load_compass_config_value
from agy_task.spawn_checks import collect_spawn_checks


NODE_PASS = """const test = require('node:test');
const assert = require('node:assert/strict');

test('addition', () => {
  assert.equal(1 + 1, 2);
});

test('truth', () => {
  assert.ok(true);
});
"""

NODE_COMMAND = 'node --test --test-reporter=junit --test-reporter-destination="$COMPASS_TEST_REPORT" pass.test.cjs'

SHIP_BODY = """## 大白话
- 要做什么：用真实 Node 报告生成全测凭据。
- 为什么做：非 Python 仓库也要走同一条交付检查。
- 怎么算做完：两项 Node 测试通过且当前提交有凭据。

## 概要
Added Node JUnit full-suite evidence.

## 证据（修改前→修改后）
- **修改前:** full-suite 只追加 pytest 参数。
- **修改后:** 项目命令自己写 JUnit 报告，工具核对真实计数。

## 合并风险（单向或双向门、影响范围）
- **Door:** 双向门 (two-way)
- **Blast Radius:** 影响全测凭据与 ship 子门禁

Closes #1
Closes #2
"""


class FullSuiteCommandTest(unittest.TestCase):
    def setUp(self) -> None:
        holder = tempfile.TemporaryDirectory(prefix="compass-test-full-suite-")
        self.addCleanup(holder.cleanup)
        self.root = Path(holder.name)
        self.git = self.root / "fake_git.py"
        self.git.write_text(
            "from pathlib import Path\nimport sys\n"
            "root = Path(__file__).parent\nargs = sys.argv[1:]\n"
            "if args and args[-1] == '--git-common-dir':\n"
            "    print(root / 'common')\n"
            "elif 'status' in args:\n"
            "    if (root / 'dirty').exists():\n"
            "        print(' M tracked.py')\n"
            "else:\n"
            "    print((root / 'head').read_text())\n", encoding="utf-8",
        )
        (self.root / "head").write_text("abc123", encoding="utf-8")
        self.runner = self.root / "suite.py"
        self.runner.write_text(
            "from pathlib import Path\nimport sys\n"
            "root = Path(__file__).parent\nmode = sys.argv[1]\n"
            "report = Path(next(a.split('=', 1)[1] for a in sys.argv if a.startswith('--junitxml=')))\n"
            "if mode == 'missing': sys.exit(0)\n"
            "if mode == 'interrupt': sys.exit(130)\n"
            "if mode == 'head': (root / 'head').write_text('changed')\n"
            "xml = (root / 'input.xml').read_text()\n"
            "report.write_text(xml, encoding='utf-8')\n"
            "sys.exit(1 if mode == 'exit' else 0)\n", encoding="utf-8",
        )
        self.env = {**os.environ, "AGY_TASK_GIT_BIN": str(self.git), "PYTHONIOENCODING": "utf-8"}
        self.env.update(CODING_COMPASS_TEST="1", AGY_TASK_TEST_HEAVY_LOCK=str(self.root / "heavy.lock"))
        self.env.pop("AGY_TASK_HEAVY_LEASE", None)
        self.record = self.root / "common/compass/full-suite/abc123.json"

    def runner_command(self, mode: str) -> str:
        argv = [sys.executable, str(self.runner), mode]
        return subprocess.list2cmdline(argv) if os.name == "nt" else shlex.join(argv)

    def write_runner_config(self, allowed_skips: list[str] | None = None) -> None:
        text = "test_command = " + json.dumps(self.runner_command("ok")) + "\n"
        if allowed_skips is not None:
            text += "allowed_skips = " + json.dumps(allowed_skips) + "\n"
        (self.root / ".coding-compass.toml").write_text(text, encoding="utf-8")

    def ship_result(self, commit: str) -> tuple[bool, str]:
        from unittest.mock import patch
        with patch.dict(os.environ, self.env):
            return check_full_suite_record(self.root, commit)

    def skipped_xml(self, *names: str, classname: str = "tests.test_sample.Sample") -> str:
        cases = "".join(
            f'<testcase classname="{classname}" name="{name}"><skipped/></testcase>' for name in names
        )
        return (f'<testsuite tests="{len(names) + 1}">'
                f'<testcase classname="{classname}" name="test_ok"/>{cases}</testsuite>')

    def invoke(self, xml: str, *args: str, cwd: Path | None = None,
               env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        (self.root / "input.xml").write_text(xml, encoding="utf-8")
        return subprocess.run(
            [sys.executable, str(SCRIPTS / "agy-task.py"), "full-suite", "--cwd", str(cwd or self.root), *args],
            capture_output=True, text=True, encoding="utf-8", env=env or self.env, check=False,
        )

    def cli(self, mode: str, xml: str, *extra_args: str) -> subprocess.CompletedProcess[str]:
        return self.invoke(xml, "--cmd", self.runner_command(mode), *extra_args)

    def _ship_accepts(self, commit: str) -> bool:
        from unittest.mock import patch
        with patch.dict(os.environ, self.env):
            return check_full_suite_record(self.root, commit)[0]

    def _git(self, repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True, encoding="utf-8",
        )

    def _head(self, repo: Path) -> str:
        return self._git(repo, "rev-parse", "HEAD").stdout.strip()

    def _common(self, repo: Path) -> Path:
        raw = self._git(repo, "rev-parse", "--git-common-dir").stdout.strip()
        common = Path(raw)
        return common if common.is_absolute() else (repo / common).resolve()

    def _node_env(self, lock: str) -> dict[str, str]:
        env = {
            **os.environ, "CODING_COMPASS_TEST": "1", "PYTHONIOENCODING": "utf-8",
            "AGY_TASK_TEST_HEAVY_LOCK": str(self.root / lock),
        }
        for key in ("AGY_TASK_GIT_BIN", "AGY_TASK_GH_BIN", "AGY_TASK_HEAVY_LEASE", "AGY_TASK_RUNS_DIR"):
            env.pop(key, None)
        return env

    def _node_cli(self, repo: Path, env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(SCRIPTS / "agy-task.py"), "full-suite", "--cwd", str(repo), *args],
            cwd=str(repo), capture_output=True, text=True, encoding="utf-8", env=env, check=False,
        )

    def _make_node_repo(self, name: str, source: str | None, command: str = NODE_COMMAND) -> Path:
        repo = self.root / name
        subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True)
        self._git(repo, "config", "user.name", "Test Worker")
        self._git(repo, "config", "user.email", "worker@example.com")
        self._write_node_config(repo, command)
        if source is not None:
            (repo / "pass.test.cjs").write_text(source, encoding="utf-8")
        self._git(repo, "add", "-A")
        self._git(repo, "commit", "-m", "test: node project")
        return repo

    def _write_node_config(self, repo: Path, command: str = NODE_COMMAND, extra: str = "") -> None:
        (repo / ".coding-compass.toml").write_text(
            'test_report_format = "junit"\n' + "test_command = " + json.dumps(command) + "\n" + extra,
            encoding="utf-8",
        )

    def _node_record(self, repo: Path, commit: str) -> Path:
        return self._common(repo) / "compass" / "full-suite" / f"{commit}.json"

    def _write_passing_record(self, finished_at: str = "2026-12-16T00:00:00+00:00", **overrides) -> dict:
        data = {
            "commit": "abc123", "ran": 1, "failures": 0, "errors": 0, "skipped": 0,
            "allowed_skips": [], "ok": True, "finished_at": finished_at, "duration_s": 1.0,
        }
        data.update(overrides)
        self.record.parent.mkdir(parents=True, exist_ok=True)
        self.record.write_text(json.dumps(data), encoding="utf-8")
        return data

    def _node_ship_accepts(self, repo: Path, commit: str) -> bool:
        from unittest.mock import patch
        with patch.dict(os.environ, {"AGY_TASK_GIT_BIN": ""}):
            return check_full_suite_record(repo, commit)[0]

    def test_success_records_counts_accepted_by_ship_and_preserves_report(self) -> None:
        xml = '<testsuites><testsuite tests="1" failures="0" errors="0"><testcase name="ok"/></testsuite></testsuites>'
        result = self.cli("ok", xml)

        self.assertEqual(result.returncode, 0, result.stderr)
        record = json.loads(self.record.read_text(encoding="utf-8"))
        self.assertEqual((record["ran"], record["failures"], record["errors"], record["skipped"]), (1, 0, 0, 0))
        self.assertEqual(Path(record["junitxml"]).read_text(encoding="utf-8"), xml)
        self.assertIn("passed=1", result.stdout)
        self.assertIn('"purpose": "full-suite"', result.stdout)
        from unittest.mock import patch
        with patch.dict(os.environ, self.env):
            self.assertEqual(check_full_suite_record(self.root, "abc123"), (True, ""))

    def test_refuses_bad_exit_report_counts_or_changed_head_and_removes_old_record(self) -> None:
        success = '<testsuite tests="1"><testcase/></testsuite>'
        cases = [
            ("exit", success), ("missing", success), ("head", success),
            ("ok", "broken XML"), ("ok", '<testsuite tests="0"/>'),
            ("ok", '<testsuite tests="1" failures="1"><testcase><failure/></testcase></testsuite>'),
            ("ok", '<testsuite tests="1" errors="1"><testcase><error/></testcase></testsuite>'),
            ("ok", '<testsuite tests="2"><testcase/></testsuite>'),
            ("ok", '<testsuites tests="3"><testcase/><testcase/></testsuites>'),
            ("ok", '<testsuite tests="-1"><testcase/></testsuite>'),
            ("ok", '<testsuite tests="abc"><testcase/></testsuite>'),
        ]
        for mode, xml in cases:
            with self.subTest(mode=mode, xml=xml):
                (self.root / "head").write_text("abc123", encoding="utf-8")
                self.record.parent.mkdir(parents=True, exist_ok=True)
                self.record.write_text('{"ok": true}', encoding="utf-8")

                result = self.cli(mode, xml)

                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn("Refusal:", result.stderr)
                self.assertFalse(self.record.exists())

    def test_nested_suites_do_not_double_count_and_skips_remain_subject_to_ship(self) -> None:
        xml = ('<testsuites><testsuite tests="2"><testsuite tests="2" skipped="1">'
               '<testcase/><testcase><skipped/></testcase></testsuite></testsuite></testsuites>')
        result = self.cli("ok", xml)

        self.assertEqual(result.returncode, 0, result.stderr)
        record = json.loads(self.record.read_text(encoding="utf-8"))
        self.assertEqual((record["ran"], record["skipped"], record["allowed_skips"]), (2, 1, []))

    def test_declared_exact_skip_is_accepted_by_ship(self) -> None:
        test_id = "tests.test_sample.Sample.test_optional"
        self.write_runner_config([test_id])
        result = self.invoke(self.skipped_xml("test_optional"))

        self.assertEqual(result.returncode, 0, result.stderr)
        record = json.loads(self.record.read_text(encoding="utf-8"))
        self.assertEqual((record["skipped"], record["skipped_tests"]), (1, [test_id]))
        self.assertEqual(record["allowed_skips"], [test_id])
        self.assertEqual(self.ship_result("abc123"), (True, ""))

    def test_report_is_parsed_once_and_returns_skipped_ids(self) -> None:
        from unittest.mock import patch

        from agy_task import full_suite_report

        report = self.root / "report.xml"
        report.write_text(self.skipped_xml("test_optional"), encoding="utf-8")
        calls = []
        real_parse = full_suite_report.ET.parse

        def counting_parse(path):
            calls.append(path)
            return real_parse(path)

        with patch.object(full_suite_report.ET, "parse", side_effect=counting_parse):
            counts, skipped = full_suite_report.read_report_counts(report)

        self.assertEqual(len(calls), 1)
        self.assertEqual(counts["skipped"], 1)
        self.assertEqual(skipped, ["tests.test_sample.Sample.test_optional"])

    def test_uncommitted_allow_list_does_not_affect_record(self) -> None:
        test_id = "tests.test_sample.Sample.test_optional"
        self.write_runner_config([test_id])
        committed = self.root / "committed"
        committed.mkdir()
        (committed / ".coding-compass.toml").write_text("", encoding="utf-8")
        (self.root / ".git").mkdir()
        (self.root / ".git" / "HEAD").write_text("abc123", encoding="utf-8")
        git = self.root / "committed_git.py"
        git.write_text(
            "from pathlib import Path\nimport sys\n"
            "root = Path(__file__).parent\n"
            "args = sys.argv[1:]\n"
            "if args and args[-1] == '--git-common-dir':\n"
            "    print(root / 'common'); sys.exit()\n"
            "if len(args) >= 2 and args[-2] == 'show':\n"
            "    path = root / 'committed' / args[-1].split(':', 1)[1]\n"
            "    if path.is_file():\n"
            "        print(path.read_text(), end='')\n"
            "        sys.exit()\n"
            "    sys.exit(1)\n"
            "print((root / 'head').read_text())\n", encoding="utf-8",
        )
        env = {**self.env, "AGY_TASK_GIT_BIN": str(git)}
        result = self.invoke(self.skipped_xml("test_optional"), env=env)

        self.assertEqual(result.returncode, 0, result.stderr)
        record = json.loads(self.record.read_text(encoding="utf-8"))
        self.assertEqual((record["skipped"], record["allowed_skips"]), (1, []))
        self.assertNotIn("skipped_tests", record)
        accepted, reason = self.ship_result("abc123")
        self.assertFalse(accepted)
        self.assertIn("1 skipped tests not named", reason)

    def test_exact_bracketed_param_id_is_accepted_by_ship(self) -> None:
        test_ids = [
            "tests.test_sample.test_optional",
            "tests.test_sample.test_param[2]",
        ]
        self.write_runner_config(test_ids)
        result = self.invoke(self.skipped_xml(
            "test_optional", "test_param[2]", classname="tests.test_sample",
        ))

        self.assertEqual(result.returncode, 0, result.stderr)
        record = json.loads(self.record.read_text(encoding="utf-8"))
        self.assertEqual((record["skipped"], record["skipped_tests"]), (2, test_ids))
        self.assertEqual(record["allowed_skips"], test_ids)
        self.assertEqual(self.ship_result("abc123"), (True, ""))

    def test_undeclared_skip_is_refused_by_ship_and_named(self) -> None:
        test_id = "tests.test_sample.Sample.test_unlisted"
        self.write_runner_config(["tests.test_sample.Sample.test_other"])
        result = self.invoke(self.skipped_xml("test_unlisted"))

        self.assertEqual(result.returncode, 0, result.stderr)
        record = json.loads(self.record.read_text(encoding="utf-8"))
        self.assertEqual((record["skipped"], record["skipped_tests"]), (1, [test_id]))
        self.assertEqual(record["allowed_skips"], [])
        accepted, reason = self.ship_result("abc123")
        self.assertFalse(accepted)
        self.assertIn(test_id, reason)

    def test_wildcard_declaration_matches_parametrized_skips(self) -> None:
        test_ids = [
            "tests.test_sample.Sample.test_param[1]",
            "tests.test_sample.Sample.test_param[2]",
        ]
        self.write_runner_config(["tests.test_sample.Sample.test_param*"])
        result = self.invoke(self.skipped_xml("test_param[1]", "test_param[2]"))

        self.assertEqual(result.returncode, 0, result.stderr)
        record = json.loads(self.record.read_text(encoding="utf-8"))
        self.assertEqual((record["skipped"], record["skipped_tests"]), (2, test_ids))
        self.assertEqual(record["allowed_skips"], test_ids)
        self.assertEqual(self.ship_result("abc123"), (True, ""))

    def test_project_without_key_still_refuses_any_skip(self) -> None:
        self.write_runner_config()
        result = self.invoke(self.skipped_xml("test_unlisted"))

        self.assertEqual(result.returncode, 0, result.stderr)
        record = json.loads(self.record.read_text(encoding="utf-8"))
        self.assertEqual((record["skipped"], record["allowed_skips"]), (1, []))
        self.assertNotIn("skipped_tests", record)
        accepted, reason = self.ship_result("abc123")
        self.assertFalse(accepted)
        self.assertIn("1 skipped tests not named", reason)

    def test_finish_reads_declared_skips_as_numeric_counts(self) -> None:
        import contextlib
        import io
        from unittest.mock import patch

        from agy_task.commands import finish_cmd

        test_id = "tests.test_sample.Sample.test_optional"
        self.record.parent.mkdir(parents=True, exist_ok=True)
        self.record.write_text(json.dumps({
            "commit": "abc123", "ran": 2, "failures": 0, "errors": 0, "skipped": 1,
            "allowed_skips": [test_id], "skipped_tests": [test_id], "ok": True,
            "finished_at": "2026-12-12T00:00:00Z", "duration_s": 1.0,
        }), encoding="utf-8")
        body = self.root / "body.md"
        body.write_text("完整测试：待补\n", encoding="utf-8")
        stderr = io.StringIO()
        with patch.dict(os.environ, self.env), patch("agy_task.board_bridge.update_row") as update_row:
            with contextlib.redirect_stderr(stderr):
                finish_cmd._write_suite_board(self.root, ["#1"], "abc123")
            self.assertEqual(stderr.getvalue(), "")
            self.assertEqual(update_row.call_args.args[1]["tests_passed"], 1)
            self.assertIsNone(finish_cmd._fill_suite_placeholder(self.root, body, "abc123"))

        self.assertIn("完整测试：1 个测试全过（跳过 1 个）", body.read_text(encoding="utf-8"))
        self.assertNotIn("skipped=['", body.read_text(encoding="utf-8"))

    def test_project_config_supplies_command_and_format_with_explicit_override(self) -> None:
        success = '<testsuite tests="1"><testcase/></testsuite>'
        config = self.root / ".coding-compass.toml"
        config.write_text("test_command = " + json.dumps(self.runner_command("ok")) + "\n", encoding="utf-8")

        result = self.invoke(success)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.record.is_file())

        result = self.invoke(success, "--cmd", self.runner_command("exit"), "--force")
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertFalse(self.record.exists())

        config.unlink()
        result = self.invoke(success)
        self.assertEqual(result.returncode, 1)
        self.assertIn("no test command", result.stderr)

        config.write_text(
            "test_command = " + json.dumps(self.runner_command("ok")) + '\ntest_report_format = "node"\n',
            encoding="utf-8",
        )
        result = self.invoke(success)
        self.assertEqual(result.returncode, 1)
        self.assertIn("Invalid test_report_format", result.stderr)
        self.assertFalse(self.record.exists())

    def test_receipt_event_sequence_success_failure_and_retry(self) -> None:
        success = '<testsuite tests="1"><testcase/></testsuite>'
        self.assertEqual(self.cli("ok", success).returncode, 0)
        self.assertTrue(self._ship_accepts("abc123"))

        for mode in ("missing", "exit", "interrupt", "head"):
            with self.subTest(mode=mode):
                (self.root / "head").write_text("abc123", encoding="utf-8")
                self.record.parent.mkdir(parents=True, exist_ok=True)
                self.record.write_text('{"ok": true}', encoding="utf-8")
                result = self.cli(mode, success)

                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn("Refusal:", result.stderr)
                self.assertFalse(self.record.exists())
                self.assertFalse(self._ship_accepts("abc123"))

        (self.root / "head").write_text("abc123", encoding="utf-8")
        self.assertEqual(self.cli("ok", success).returncode, 0)
        self.assertTrue(self._ship_accepts("abc123"))

    def test_head_change_before_receipt_write_refuses(self) -> None:
        late_git = self.root / "late_git.py"
        late_git.write_text(
            "from pathlib import Path\nimport sys\n"
            "root = Path(__file__).parent\nargs = sys.argv[1:]\n"
            "if args and args[-1] == '--git-common-dir':\n"
            "    print(root / 'common'); sys.exit()\n"
            "if 'status' in args: sys.exit()\n"
            "if 'rev-parse' in args and args[-1] == 'HEAD':\n"
            "    counter = root / 'git_calls'\n"
            "    calls = int(counter.read_text()) + 1 if counter.exists() else 1\n"
            "    counter.write_text(str(calls))\n"
            "    print('changed' if calls == 3 else (root / 'head').read_text())\n"
            "    sys.exit()\n"
            "print((root / 'head').read_text())\n", encoding="utf-8",
        )
        env = {**self.env, "AGY_TASK_GIT_BIN": str(late_git)}
        self.record.parent.mkdir(parents=True, exist_ok=True)
        self.record.write_text('{"ok": true}', encoding="utf-8")
        result = self.invoke(
            '<testsuite tests="1"><testcase/></testsuite>', "--cmd", self.runner_command("ok"), env=env,
        )

        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("Refusal:", result.stderr)
        self.assertFalse(self.record.exists())

    @unittest.skipUnless(shutil.which("node"), "node is not installed")
    def test_node_junit_report_generates_current_commit_receipt(self) -> None:
        repo = self._make_node_repo("node-pass", NODE_PASS)
        head = self._head(repo)
        result = self._node_cli(repo, self._node_env("node-pass.lock"))

        self.assertEqual(result.returncode, 0, result.stderr)
        record = json.loads(self._node_record(repo, head).read_text(encoding="utf-8"))
        self.assertEqual((record["commit"], record["ran"], record["failures"], record["errors"], record["skipped"]),
                         (head, 2, 0, 0, 0))
        report = Path(record["junitxml"])
        self.assertTrue(report.is_file())
        text = report.read_text(encoding="utf-8")
        self.assertIn("<testsuites>", text)
        self.assertEqual(text.count("<testcase "), 2)
        self.assertTrue(self._node_ship_accepts(repo, head))

    @unittest.skipUnless(shutil.which("node"), "node is not installed")
    def test_node_failure_missing_report_and_retry_replace_receipt(self) -> None:
        repo = self._make_node_repo("node-failure", NODE_PASS)
        head = self._head(repo)
        env = self._node_env("node-failure.lock")

        self.assertEqual(self._node_cli(repo, env).returncode, 0)
        self.assertTrue(self._node_ship_accepts(repo, head))

        (repo / "pass.test.cjs").write_text(NODE_PASS.replace("1 + 1, 2", "1 + 1, 3"), encoding="utf-8")
        result = self._node_cli(repo, env, "--force")
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("Refusal:", result.stderr)
        self.assertFalse(self._node_record(repo, head).exists())
        self.assertFalse(self._node_ship_accepts(repo, head))

        (repo / "pass.test.cjs").write_text(NODE_PASS, encoding="utf-8")
        self.assertEqual(self._node_cli(repo, env).returncode, 0)
        self.assertTrue(self._node_ship_accepts(repo, head))

        self._write_node_config(repo, 'node -e "process.exit(0)"')
        result = self._node_cli(repo, env, "--force")
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("Refusal:", result.stderr)
        self.assertFalse(self._node_record(repo, head).exists())
        self.assertFalse(self._node_ship_accepts(repo, head))

        self._write_node_config(repo)
        self.assertEqual(self._node_cli(repo, env).returncode, 0)
        self.assertTrue(self._node_ship_accepts(repo, head))

    @unittest.skipUnless(shutil.which("node"), "node is not installed")
    def test_node_zero_tests_report_is_refused(self) -> None:
        repo = self._make_node_repo(
            "node-zero", None,
            'node --test --test-reporter=junit --test-reporter-destination="$COMPASS_TEST_REPORT"',
        )
        head = self._head(repo)
        result = self._node_cli(repo, self._node_env("node-zero.lock"))

        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("no test cases", result.stderr)
        self.assertFalse(self._node_record(repo, head).exists())

    @unittest.skipUnless(shutil.which("node"), "node is not installed")
    def test_real_git_node_receipt_passes_complete_ship_dry_run(self) -> None:
        from unittest.mock import patch
        from agy_task.agent_config import load_agent_config
        from agy_task.review_snapshot import open_review_activity
        from agy_task.ship import ship_commit
        from agy_task.ship_review_checks import formal_review_lineup

        repo = self.root / "node-ship"
        subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True)
        self._git(repo, "config", "user.name", "Test Worker")
        self._git(repo, "config", "user.email", "worker@example.com")
        (repo / "README.md").write_text("Node project\n", encoding="utf-8")
        self._git(repo, "add", "-A")
        self._git(repo, "commit", "-m", "feat: initial")
        self._git(repo, "checkout", "-b", "task/node")
        self._write_node_config(
            repo,
            extra='preflight_command = "python3 --version"\nreview_rules = ["docs/review.md"]\n',
        )
        (repo / "docs").mkdir()
        (repo / "docs" / "review.md").write_text("review rule body: check declared review rules once\n",
                                                 encoding="utf-8")
        (repo / "pass.test.cjs").write_text(NODE_PASS, encoding="utf-8")
        self._git(repo, "add", "-A")
        self._git(repo, "commit", "-m", "test: node full suite")
        self._git(repo, "remote", "add", "origin", "https://github.com/acme/widgets.git")
        head = self._head(repo)

        raw, source, err = load_compass_config_value(repo, "preflight_command")
        self.assertIsNone(err, err)
        self.assertEqual(raw, "python3 --version")
        _prompt, preflight_errors, _warnings = collect_spawn_checks(
            "## Goal\nNode project preflight\n", repo, "codex", None,
            check_brief=False, check_headings=False,
        )
        self.assertEqual(preflight_errors, [])
        subprocess.run(raw, shell=True, cwd=repo, check=True, capture_output=True)
        brief = append_project_review_rules("## Review brief\n", repo)
        self.assertEqual(brief.count("review rule body"), 1)
        self.assertEqual(append_project_review_rules(brief, repo).count("review rule body"), 1)

        result = self._node_cli(repo, self._node_env("node-ship.lock"))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self._node_ship_accepts(repo, head))

        runs_dir = self.root / "ship-runs"
        runs_dir.mkdir()
        cfg = load_agent_config()
        lineup = formal_review_lineup(cfg["roles"], "high")
        review_ids = []
        for index, target in enumerate(lineup, 1):
            review_id = f"review_{index}"
            review_ids.append(review_id)

            def writer(snapshot, _decision, review_id=review_id, target=target, index=index):
                agent, model = target.split("/", 1)
                run_dir = runs_dir / review_id
                run_dir.mkdir()
                turn_dir = run_dir / "turns" / "001"
                turn_dir.mkdir(parents=True)
                payload = {
                    "turn": 1, "status": "SUCCESS", "verdict": "PASS",
                    "response": "Review ok\n\nVERDICT: PASS", "head_sha": head,
                }
                (turn_dir / "result.json").write_text(json.dumps(payload), encoding="utf-8")
                (run_dir / "result.json").write_text(json.dumps(payload), encoding="utf-8")
                (run_dir / "run.json").write_text(json.dumps({
                    "run_id": review_id, "agent": agent, "backend": agent, "model": model,
                    "group": "review", "task_role": "reviewer",
                    "status": "SUCCESS", "latest_status": "SUCCESS", "turn_count": 1,
                    "review_activity_id": snapshot["activity_id"],
                    "review_snapshot": snapshot,
                    "review_config_fingerprint": snapshot["config_fingerprint"],
                    "review_sequence": {"k": index, "m": len(lineup)},
                    "model_config_version": 2,
                    "conversation_id": f"cid-{review_id}",
                    "ticket_links": [{"repo": "acme/widgets", "number": 2}],
                }), encoding="utf-8")

            open_review_activity(
                runs_dir, config=cfg, target=target,
                ticket={"repo": "acme/widgets", "number": 2},
                review_sequence=(index, len(lineup)), risk="high",
                run_id=review_id, write_run=writer,
            )

        fake_gh = self.root / "fake_gh.py"
        fake_gh.write_text(
            "import sys\nprint('true' if sys.argv[1:2] == ['api'] else '')\n", encoding="utf-8",
        )
        with patch.dict(os.environ, {"AGY_TASK_GH_BIN": str(fake_gh), "AGY_TASK_GIT_BIN": ""}):
            rc, message = ship_commit(
                repo, SHIP_BODY, spec="1", tickets=["2"], reviews=review_ids,
                runs_dir=runs_dir, dry_run=True,
            )

        self.assertEqual(rc, 0, message)
        self.assertIn("no blockers", message)

    @unittest.skipIf(os.name == "nt", "POSIX signal test")
    def test_interrupt_of_running_suite_exits_130_and_removes_old_record(self) -> None:
        slow = self.root / "slow_suite.py"
        slow.write_text("import time\nprint('ready', flush=True)\ntime.sleep(30)\n", encoding="utf-8")
        self.record.parent.mkdir(parents=True, exist_ok=True)
        self.record.write_text('{"ok": true}', encoding="utf-8")
        command = shlex.join([sys.executable, str(slow)])
        proc = subprocess.Popen(
            [sys.executable, str(SCRIPTS / "agy-task.py"), "full-suite", "--cwd", str(self.root),
             "--cmd", command],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", env=self.env,
        )
        selector = selectors.DefaultSelector()
        selector.register(proc.stdout, selectors.EVENT_READ)
        started = False
        deadline = time.monotonic() + 15
        try:
            while not started and time.monotonic() < deadline and proc.poll() is None:
                for key, _event in selector.select(timeout=1):
                    if "ready" in key.fileobj.readline():
                        started = True
                        break
            self.assertTrue(started, "slow suite did not start")
            proc.send_signal(signal.SIGINT)
            stdout, stderr = proc.communicate(timeout=15)
        finally:
            selector.close()
            if proc.poll() is None:
                proc.kill()
                proc.wait()
        self.assertEqual(proc.returncode, 130, (stdout, stderr))
        self.assertFalse(self.record.exists())

    def test_wait_minutes_timeout_exits_124_with_holder_info(self) -> None:
        from agy_task.heavy_job import HeavyLease

        with HeavyLease("golden", path=self.root / "heavy.lock", command=["bench.py"], cwd=self.root):
            result = self.cli("ok", '<testsuite tests="1"><testcase/></testsuite>', "--wait-minutes", "0")

        self.assertEqual(result.returncode, 124)
        self.assertIn("Refusal (timeout):", result.stderr)
        self.assertIn("bench.py", result.stderr)
        self.assertIn("正在等：持有者", result.stdout)
        self.assertFalse(self.record.exists())

    def test_passing_record_is_reused_unless_forced(self) -> None:
        finished_at = "2026-12-16T00:00:00+00:00"
        original = self._write_passing_record(finished_at)
        success = '<testsuite tests="1"><testcase/></testsuite>'

        result = self.cli("exit", success)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(
            f"这个提交 abc123 已在 {finished_at} 通过完整测试，直接复用；要重跑加 --force",
            result.stdout,
        )
        self.assertEqual(json.loads(self.record.read_text(encoding="utf-8")), original)

        result = self.cli("exit", success, "--force")
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("Refusal:", result.stderr)
        self.assertFalse(self.record.exists())

    def test_dirty_tracked_worktree_is_not_reused(self) -> None:
        self._write_passing_record()
        (self.root / "dirty").write_text("", encoding="utf-8")
        success = '<testsuite tests="1"><testcase/></testsuite>'

        result = self.cli("exit", success)

        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertNotIn("直接复用", result.stdout)
        self.assertFalse(self.record.exists())

    def test_record_rejected_by_ship_is_not_reused(self) -> None:
        self._write_passing_record(skipped=1, skipped_tests=["tests.sample.test_unlisted"])
        self.assertFalse(self.ship_result("abc123")[0])
        success = '<testsuite tests="1"><testcase/></testsuite>'

        result = self.cli("exit", success)

        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertNotIn("直接复用", result.stdout)
        self.assertFalse(self.record.exists())

    def test_untrusted_record_is_not_reused(self) -> None:
        success = '<testsuite tests="1"><testcase/></testsuite>'
        for name, overrides in {
            "commit content mismatch": {"commit": "0" * 40},
            "non-boolean ok": {"ok": "false"},
        }.items():
            with self.subTest(case=name):
                self._write_passing_record(**overrides)

                result = self.cli("exit", success)

                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertNotIn("直接复用", result.stdout)
                self.assertFalse(self.record.exists())


if __name__ == "__main__":
    unittest.main()
