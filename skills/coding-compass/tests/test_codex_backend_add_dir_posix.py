"""Linux codex command only passes --add-dir and writable roots that exist."""

import os
from pathlib import Path
import shutil
import sys
import tempfile
import tomllib
import unittest
from unittest import mock

_scripts_dir = Path(__file__).resolve().parent.parent / "scripts"
_tests_dir = Path(__file__).resolve().parent
sys.path.insert(0, str(_scripts_dir))
sys.path.insert(0, str(_tests_dir))

from codex_command_patch import codex_command_platform  # noqa: E402
from agy_task import runner  # noqa: E402


class CodexPosixAddDirTest(unittest.TestCase):
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_codex_add_dir_")).resolve()
        self.addCleanup(shutil.rmtree, self.temp_dir, True)
        self.workspace_dir = self.temp_dir / "workspace"
        self.workspace_dir.mkdir()
        self.child_temp = self.temp_dir / "temp"
        self.turn_dir = self.temp_dir / "turns" / "001"
        self.turn_dir.mkdir(parents=True)
        patcher = mock.patch.dict(os.environ, {
            "TEMP": str(self.child_temp), "TMP": str(self.child_temp), "AGY_REPORT_DIR": "",
        })
        patcher.start()
        self.addCleanup(patcher.stop)

    def _extra_dirs(self, cid):
        cmd = runner.get_backend("codex").build_cmd(
            prompt="test prompt", current_cid=cid, json_schema_file=None,
            timeout_sec=None, model="gpt-6.1-sol", effort=None,
            cwd=self.workspace_dir, run_dir=self.turn_dir.parent, turn_dir=self.turn_dir,
        )
        if not cid:
            return [cmd[i + 1] for i, arg in enumerate(cmd[:-1]) if arg == "--add-dir"]
        config = tomllib.loads("\n".join(cmd[i + 1] for i, arg in enumerate(cmd[:-1]) if arg == "-c"))
        return config["sandbox_workspace_write"]["writable_roots"]

    def test_linux_extra_dirs_must_exist(self):
        receipts = self.workspace_dir / "receipts"
        temp_dir = self.child_temp.resolve()
        for temp_exists, receipts_exists in ((False, False), (True, False), (True, True)):
            if temp_exists and not self.child_temp.exists():
                self.child_temp.mkdir()
            if receipts_exists and not receipts.exists():
                receipts.mkdir()
            expected = [str(temp_dir)] if temp_exists else []
            if receipts_exists:
                expected.append(str(receipts.resolve()))
            for cid in (None, "thread-posix"):
                with self.subTest(temp=temp_exists, receipts=receipts_exists, resume=bool(cid)), codex_command_platform("linux"):
                    self.assertEqual(self._extra_dirs(cid), expected)

    def test_windows_keeps_missing_dirs(self):
        receipts = (self.workspace_dir / "receipts").resolve()
        self.assertFalse(receipts.exists())
        with codex_command_platform("win32"):
            self.assertEqual(
                self._extra_dirs(None),
                [str(Path(os.environ["TEMP"]).resolve()), str(receipts)],
            )


class ExplicitModelGuardTest(unittest.TestCase):
    def test_backend_refuses_missing_model(self):
        from agy_task import runner
        backend = runner.get_backend("codex")
        with self.assertRaises(ValueError):
            backend.build_cmd("p", None, None, None, None, None, Path("."), Path("."), Path("."))
