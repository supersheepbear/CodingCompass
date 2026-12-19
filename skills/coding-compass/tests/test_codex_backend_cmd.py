"""Tests for Codex backend command building, network flags, and fixture replay."""

import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
from unittest import mock

_tests_dir = Path(__file__).resolve().parent
_scripts_dir = _tests_dir.parent / "scripts"
for _p in (_scripts_dir, _tests_dir):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from agy_task import cli, runner
from codex_command_patch import codex_command_platform
from test_codex_backend import CodexBackendSetupMixin


class CodexBackendCmdTest(CodexBackendSetupMixin, unittest.TestCase):
    def test_codex_command_has_unelevated_flag(self):
        backend = runner.get_backend("codex")
        turn_dir = self.runs_dir / "cmd_test" / "turns" / "001"
        turn_dir.mkdir(parents=True)
        (turn_dir / "brief.md").write_text("orig brief", encoding="utf-8")
        with codex_command_platform("win32"):
            cmd = backend.build_cmd(
                prompt="test prompt", current_cid=None, json_schema_file=None,
                timeout_sec=None, model="gpt-6.1-sol", effort="high",
                cwd=self.workspace_dir, run_dir=turn_dir.parent, turn_dir=turn_dir,
            )
        self.assertIn("-s", cmd)
        self.assertIn("workspace-write", cmd)
        self.assertIn('windows.sandbox="unelevated"', cmd)

    def test_network_command_is_opt_in_for_new_and_resumed_turns(self) -> None:
        backend = runner.get_backend("codex")
        option = "sandbox_workspace_write.network_access=true"
        for cid in (None, "thread-network"):
            with self.subTest(cid=cid):
                original = backend.build_cmd(
                    "test", cid, None, None, "gpt-6.1-sol", None,
                    self.workspace_dir, self.runs_dir, self.temp_dir,
                )
                self.assertNotIn(option, original)
                for network in (False, True):
                    cmd = backend.build_cmd(
                        "test", cid, None, None, "gpt-6.1-sol", None,
                        self.workspace_dir, self.runs_dir, self.temp_dir, network=network,
                    )
                    if network:
                        index = cmd.index(option)
                        self.assertEqual(cmd[index - 1], "-c")
                        self.assertEqual(cmd[:index - 1] + cmd[index + 1:], original)
                    else:
                        self.assertEqual(cmd, original)

    def test_network_survives_spawn_resume_and_appears_in_receipt(self) -> None:
        env = {"CODEX_BIN": f"{sys.executable} {self.fake_codex.resolve()}",
               "FAKE_CODEX_RECORD": str(self.record_file), "FAKE_CODEX_MODE": "success",
               "AGY_TASK_ACCOUNT_SETTLE": "0"}
        parser = cli.build_parser()
        for network in (False, True):
            task_id = f"network-{network}"
            args = parser.parse_args([
                "spawn", "--id", task_id, "--brief", str(self.brief_file),
                "--cwd", str(self.workspace_dir), "--why", "test network",
                "--runs-dir", str(self.runs_dir), "--agent", "codex", "--group", "smoke",
                *(["--network"] if network else []), "--foreground",
            ])
            with self.subTest(network=network), mock.patch.dict(os.environ, env):
                with self.assertRaises(SystemExit) as spawned:
                    cli.cmd_spawn(args)
                self.assertEqual(spawned.exception.code, 0)
                resume_args = parser.parse_args([
                    "resume", "--id", task_id, "--brief", "continue work",
                    "--why", "test resume", "--runs-dir", str(self.runs_dir),
                    "--foreground",
                ])
                with self.assertRaises(SystemExit) as resumed:
                    cli.cmd_resume(resume_args)
                self.assertEqual(resumed.exception.code, 0)
                data = json.loads((self.runs_dir / task_id / "run.json").read_text(encoding="utf-8"))
                self.assertIs(data["network"], network)
                calls = [json.loads(line)["args"] for line in self.record_file.read_text(encoding="utf-8").splitlines()][-2:]
                self.assertIn("resume", calls[1])
                for call in calls:
                    self.assertEqual("sandbox_workspace_write.network_access=true" in call, network)
                receipt = subprocess.run([
                    sys.executable, str(_scripts_dir / "agy-task.py"), "receipt",
                    "--id", task_id, "--runs-dir", str(self.runs_dir),
                ], capture_output=True, text=True, encoding="utf-8")
                self.assertEqual(receipt.returncode, 0, receipt.stderr)
                self.assertIn(f"network: {str(network).lower()}", receipt.stdout)

    def test_network_is_ignored_with_warning_for_other_backends(self) -> None:
        for agent in ("agy", "pi"):
            args = cli.build_parser().parse_args([
                "spawn", "--id", f"network-{agent}", "--brief", str(self.brief_file),
                "--cwd", str(self.workspace_dir), "--why", "test network ignored",
                "--runs-dir", str(self.runs_dir), "--agent", agent, "--group", "smoke", "--network",
                "--task-role", "smoke",
                *(["--model", "gemini-3.8-flash-medium"] if agent == "agy" else []),
                "--foreground",
            ])
            with self.subTest(agent=agent), mock.patch("agy_task.spawn.run_headless_agy", return_value=0) as worker, mock.patch(
                "agy_task.concurrency.check_spawn_concurrency", return_value=(True, None)
            ), contextlib.redirect_stderr(io.StringIO()) as err:
                with self.assertRaises(SystemExit) as spawned:
                    cli.cmd_spawn(args)
                self.assertEqual(spawned.exception.code, 0)
                self.assertIn(f"--network ignored for {agent}", err.getvalue())
                self.assertIs(worker.call_args.kwargs["network"], False)
                data = json.loads((self.runs_dir / args.id / "run.json").read_text(encoding="utf-8"))
                self.assertIs(data["network"], False)
                (self.runs_dir / args.id / "result.json").write_text('{"status":"SUCCESS"}', encoding="utf-8")

    def test_codex_command_has_add_dir_flags(self):
        backend = runner.get_backend("codex")
        turn_dir = self.runs_dir / "cmd_test_add_dir" / "turns" / "001"
        turn_dir.mkdir(parents=True)
        receipt_path = self.temp_dir / "receipts" / "v6-review-codex.md"
        receipt_path.parent.mkdir(parents=True, exist_ok=True)  # POSIX drops add-dir roots that do not exist
        prompt = f"## Goal\ntest\nReport: save Receipt to {receipt_path}\n"
        cmd = backend.build_cmd(prompt=prompt, current_cid=None, json_schema_file=None, timeout_sec=None, model="gpt-6.1-sol", effort="high", cwd=self.workspace_dir, run_dir=turn_dir.parent, turn_dir=turn_dir)
        self.assertEqual(cmd.count("--add-dir"), 2)
        idx1, idx2 = cmd.index("--add-dir"), cmd.index("--add-dir", cmd.index("--add-dir") + 2)
        added_dirs = [cmd[idx1 + 1].lower(), cmd[idx2 + 1].lower()]
        temp_dir = str(Path(os.environ.get("TEMP", os.environ.get("TMP", tempfile.gettempdir()))).resolve()).lower()
        self.assertTrue(any(temp_dir in d or d in temp_dir for d in added_dirs))
        self.assertTrue(any("receipts" in d for d in added_dirs))

    def test_codex_tool_environment_uses_writable_temp_cache(self):
        backend = runner.get_backend("codex")
        temp_root = self.temp_dir / "temp cache 中文"
        temp_root.mkdir()
        turn_dir = self.runs_dir / "env_test" / "turns" / "001"
        turn_dir.mkdir(parents=True)
        for platform in ("win32", "linux"):
            for cid in (None, "thread-env-resume"):
                with self.subTest(platform=platform, resume=bool(cid)), codex_command_platform(platform), mock.patch.dict(os.environ, {
                    "TEMP": str(temp_root), "UV_CACHE_DIR": "unwritable-cache",
                    "POLARS_SKIP_CPU_CHECK": "0",
                }):
                    cmd = backend.build_cmd(
                        prompt="test prompt", current_cid=cid, json_schema_file=None,
                        timeout_sec=None, model="gpt-6.1-sol", effort=None,
                        cwd=self.workspace_dir, run_dir=turn_dir.parent, turn_dir=turn_dir,
                    )
                config = tomllib.loads("\n".join(
                    cmd[i + 1] for i, arg in enumerate(cmd[:-1]) if arg == "-c"
                ))
                settings = config["shell_environment_policy"]["set"]
                cache = Path(settings["UV_CACHE_DIR"])
                self.assertEqual(cache, temp_root / "coding-compass-uv-cache")
                self.assertEqual(settings["POLARS_SKIP_CPU_CHECK"], "1")
                if cid:
                    roots = config["sandbox_workspace_write"]["writable_roots"]
                else:
                    roots = [cmd[i + 1] for i, arg in enumerate(cmd[:-1]) if arg == "--add-dir"]
                self.assertIn(str(temp_root), roots)
                if platform == "win32":
                    self.assertEqual(Path(settings["PYTHONPATH"]),
                                     _scripts_dir / "agy_task" / "backends" / "codex_shim")

    def test_codex_fixture_replay_success_with_warning(self):
        fixture_dir = _tests_dir / "fixtures" / "v6_review_codex"
        turn_dir = self.runs_dir / "v6_review_replay" / "turns" / "001"
        turn_dir.mkdir(parents=True)
        shutil.copy2(fixture_dir / "stream.ndjson", turn_dir / "stream.ndjson")
        shutil.copy2(fixture_dir / "last_message.txt", turn_dir / "last_message.txt")
        backend = runner.get_backend("codex")
        proc_obj = runner.StreamProcessor(task_id="v6_review_replay", run_dir=turn_dir.parent, output_dir=turn_dir, cwd=self.workspace_dir, backend=backend)
        for line in (turn_dir / "stream.ndjson").read_text(encoding="utf-8").splitlines():
            proc_obj.feed_line(line)
        res = proc_obj.finalize(exit_code=0)
        self.assertEqual(res.get("status"), "SUCCESS")
        self.assertFalse((turn_dir.parent / "approval_request.json").exists())
        self.assertIsNotNone(getattr(proc_obj, "warning", None) or getattr(backend, "last_warning", None))

    def test_is_real_path_rejects_nonexistent_parent(self):
        from agy_task.backends.codex import is_real_path
        nonexistent = r"C:\nonexistent_dir_12345\fake_sub\test.txt" if sys.platform == "win32" else "/nonexistent_dir_12345/fake_sub/test.txt"
        self.assertFalse(is_real_path(nonexistent))
        nonexistent_root_child = r"C:\definitely_missing_review_parent_47382\out.md" if sys.platform == "win32" else "/definitely_missing_review_parent_47382/out.md"
        self.assertFalse(is_real_path(nonexistent_root_child))

    def test_extract_written_targets_ignores_python_traceback_paths(self):
        from agy_task.backends.codex import extract_written_targets
        traceback_cmd = 'python -B -m unittest skills/coding-compass/tests/test_ticket_requirement.py'
        self.assertEqual(extract_written_targets(traceback_cmd), [])

    def test_extract_written_targets_with_spaces_and_quotes(self):
        from agy_task.backends.codex import extract_written_targets
        report_dir = self.temp_dir / "My Reports"
        target = report_dir / "out.md"
        destination = report_dir / "dest.txt"
        targets = extract_written_targets(f"Set-Content -LiteralPath '{target}' -Value 'hello'")
        self.assertIn(str(target), targets)
        copy_targets = extract_written_targets(f"Copy-Item 'src.txt' -Destination '{destination}'")
        self.assertIn(str(destination), copy_targets)
        self.assertNotIn("src.txt", copy_targets)

    def test_extract_report_dir_handles_the_receipt_and_spaces(self):
        from agy_task.backends.codex import extract_report_dir
        receipt_path = self.temp_dir / "My Reports" / "receipt.md"
        prompt = f'Report: your ## Receipt (below) is the report; save the Receipt to "{receipt_path}"'
        rep_dir = extract_report_dir(prompt)
        self.assertEqual(str(rep_dir).lower(), str(receipt_path.parent).lower())

    def test_report_dir_uses_path_prompt_not_handoff_text(self):
        backend = runner.get_backend("codex")
        turn_dir = self.runs_dir / "path_test" / "turns" / "001"
        turn_dir.mkdir(parents=True)
        current = self.temp_dir / "current-report"
        current.mkdir()
        old = self.temp_dir / "old-report"
        old.mkdir()
        cmd = backend.build_cmd(
            prompt=f'Report: save to "{old}/out.md"', current_cid=None,
            json_schema_file=None, timeout_sec=None, model="gpt-6.1-sol", effort=None,
            cwd=self.workspace_dir, run_dir=turn_dir.parent, turn_dir=turn_dir,
            path_prompt=f'Report: save to "{current}/out.md"',
        )
        self.assertIn(str(current.resolve()), cmd)
        self.assertNotIn(str(old.resolve()), cmd)


class ExplicitModelGuardTest(unittest.TestCase):
    def test_backend_refuses_missing_model(self):
        from agy_task import runner
        backend = runner.get_backend("codex")
        with self.assertRaises(ValueError):
            backend.build_cmd("p", None, None, None, None, None, Path("."), Path("."), Path("."))


if __name__ == "__main__":
    unittest.main()
