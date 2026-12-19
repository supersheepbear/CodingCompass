"""Path containment semantics for the guard hook on each host platform."""

import contextlib
import importlib.util
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import sys
import unittest
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

spec = importlib.util.spec_from_file_location("agy_guard_hook", SCRIPTS_DIR / "agy-guard-hook.py")
agy_guard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(agy_guard)


class _PosixPath(PurePosixPath):
    """PurePosixPath with the Path methods the guard calls while collecting roots."""

    @classmethod
    def home(cls):
        return cls(Path.home())

    def exists(self):
        return False


@contextlib.contextmanager
def posix_path_semantics():
    """Run the guard as POSIX, including the Path() it builds from arguments."""
    with mock.patch("sys.platform", "linux"):
        with mock.patch.object(agy_guard, "Path", _PosixPath):
            yield


@contextlib.contextmanager
def windows_path_semantics():
    """Run with Windows path semantics regardless of the host."""
    with mock.patch("sys.platform", "win32"):
        yield


class GuardPathSemanticsTest(unittest.TestCase):
    def test_posix_semantics_keep_backslash_as_filename_character(self):
        with posix_path_semantics():
            allowed = ["/data/work"]
            self.assertTrue(agy_guard._is_path_inside("/data/work", allowed))
            self.assertTrue(agy_guard._is_path_inside("/data/work/sub/file", allowed))
            self.assertTrue(agy_guard._is_path_inside("/data/work/../work/file", allowed))
            self.assertFalse(agy_guard._is_path_inside("/data/work\\file", allowed))
            self.assertFalse(agy_guard._is_path_inside("/data/work/../../etc/passwd", allowed))
            self.assertFalse(agy_guard._is_path_inside("/Data/work/file", allowed))
            self.assertFalse(agy_guard._is_path_inside("/data/wor", allowed))

    def test_backslash_file_under_allowed_prefix_is_denied(self):
        with posix_path_semantics(), mock.patch.dict(
            os.environ, {"AGY_GUARD_ALLOWED_DIRS": "/data/work"}
        ):
            payload = {
                "conversationId": "test-uuid",
                "workspacePaths": [],
                "toolCall": {
                    "name": "write_to_file",
                    "args": {"TargetFile": "/data/work\\file"}
                }
            }
            res = agy_guard.evaluate_pre_tool_use(payload)
        self.assertEqual(res.get("decision"), "deny")

    def test_windows_semantics_fold_separators_and_case(self):
        with windows_path_semantics():
            allowed = [PureWindowsPath(r"C:\data\work")]
            self.assertTrue(
                agy_guard._is_path_inside(PureWindowsPath(r"C:\DATA\Work\sub\file"), allowed)
            )
            self.assertFalse(
                agy_guard._is_path_inside(PureWindowsPath(r"C:\data\workshop\file"), allowed)
            )


if __name__ == "__main__":
    unittest.main()
