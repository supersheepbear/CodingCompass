"""Unit tests for desktop paths, shortcuts, browsers, and notifications."""

import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import platform_desktop


class DesktopDirTest(unittest.TestCase):
    def test_windows_desktop_dir_fallback(self):
        with mock.patch.object(platform_desktop.sys, "platform", "win32"), \
             mock.patch.dict(os.environ, {"USERPROFILE": r"C:\Users\FakeUser"}, clear=True):
            p = platform_desktop.desktop_dir()
            self.assertIsNotNone(p)

    def test_posix_desktop_dir_xdg_env(self):
        with tempfile.TemporaryDirectory() as td:
            dt = Path(td) / "CustomDesktop"
            dt.mkdir()
            with mock.patch.object(platform_desktop.sys, "platform", "linux"), \
                 mock.patch.dict(os.environ, {"XDG_DESKTOP_DIR": str(dt)}):
                self.assertEqual(platform_desktop.desktop_dir(), dt)

    def test_posix_desktop_dir_user_dirs_file(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / ".config"
            cfg.mkdir()
            dt = Path(td) / "XdgDesk"
            dt.mkdir()
            dirs_file = cfg / "user-dirs.dirs"
            dirs_file.write_text(f'XDG_DESKTOP_DIR="{dt}"\n', encoding="utf-8")
            with mock.patch.object(platform_desktop.sys, "platform", "linux"), \
                 mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(cfg), "HOME": td}):
                self.assertEqual(platform_desktop.desktop_dir(), dt)

    def test_posix_desktop_dir_missing_returns_none(self):
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.object(platform_desktop.sys, "platform", "linux"), \
                 mock.patch.dict(os.environ, {"HOME": td, "XDG_CONFIG_HOME": td}, clear=True), \
                 mock.patch.object(platform_desktop.Path, "home", return_value=Path(td)):
                self.assertIsNone(platform_desktop.desktop_dir())


class ShortcutStyleTest(unittest.TestCase):
    def test_shortcut_style_per_platform(self):
        with mock.patch.object(platform_desktop.sys, "platform", "win32"):
            self.assertEqual(platform_desktop.shortcut_style(), "cmd+vbs")
        with mock.patch.object(platform_desktop.sys, "platform", "linux"):
            self.assertEqual(platform_desktop.shortcut_style(), "desktop")


class FindBrowserTest(unittest.TestCase):
    def test_find_browser_on_current_host(self):
        # Must return str or None without raising
        res = platform_desktop.find_browser()
        self.assertTrue(res is None or isinstance(res, str))

    def test_posix_find_browser_finds_which_match(self):
        with mock.patch.object(platform_desktop.sys, "platform", "linux"), \
             mock.patch("shutil.which", side_effect=lambda name: "/usr/bin/brave-browser" if name == "brave-browser" else None), \
             mock.patch("os.path.isfile", return_value=True), \
             mock.patch("os.access", return_value=True):
            self.assertEqual(platform_desktop.find_browser(), "/usr/bin/brave-browser")

    def test_firefox_only_is_unsupported_in_discovery_and_doctor(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "s5_doctor", Path(__file__).resolve().parents[3] / "scripts" / "doctor.py")
        doctor = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(doctor)
        with mock.patch.object(platform_desktop.sys, "platform", "linux"), \
             mock.patch("shutil.which", side_effect=lambda name: "/snap/bin/firefox" if name == "firefox" else None), \
             mock.patch("os.path.isfile", side_effect=lambda p: str(p) == "/snap/bin/firefox"), \
             mock.patch("os.access", return_value=True):
            self.assertIsNone(platform_desktop.find_browser())
            ok, message, hint = doctor.check_browser()
        self.assertFalse(ok)
        self.assertIn("no supported browser", message.lower())
        self.assertIn("sudo snap install chromium", hint)

    def test_discovery_oserror_returns_none(self):
        for platform in ("linux", "win32"):
            with self.subTest(platform=platform), \
                 mock.patch.object(platform_desktop.sys, "platform", platform), \
                 mock.patch("shutil.which", side_effect=OSError("discovery failed")):
                self.assertIsNone(platform_desktop.find_browser())

    def test_posix_find_browser_none_when_empty(self):
        with mock.patch.object(platform_desktop.sys, "platform", "linux"), \
             mock.patch("shutil.which", return_value=None), \
             mock.patch("os.path.isfile", return_value=False):
            self.assertIsNone(platform_desktop.find_browser())


class TestDesktopNotify(unittest.TestCase):
    def test_linux_without_display_is_silent(self):
        with mock.patch.object(platform_desktop.sys, "platform", "linux"), \
                mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch.object(platform_desktop.subprocess, "run") as run:
            self.assertFalse(platform_desktop.notify("t", "m"))
        run.assert_not_called()

    def test_linux_with_display_uses_notify_send(self):
        with mock.patch.object(platform_desktop.sys, "platform", "linux"), \
                mock.patch.dict(os.environ, {"DISPLAY": ":0"}), \
                mock.patch.object(platform_desktop.subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=0)
            self.assertTrue(platform_desktop.notify("标题", "消息"))
        self.assertEqual(run.call_args[0][0], ["notify-send", "标题", "消息"])


if __name__ == "__main__":
    unittest.main()
