"""Tests for automatic ZCode updates during round preflight."""

import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from agy_task import round_preflight, zcode_update

FAKE_SCRIPT = r'''#!/usr/bin/env python3
import json, os, subprocess, sys, time
from pathlib import Path

log = Path(os.environ["FAKE_ZCODE_LOG"])
name = Path(sys.argv[0]).stem
args = sys.argv[1:]
with log.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({"tool": name, "args": args}) + "\n")

if name == "git":
    if args[0] == "ls-remote":
        if os.environ.get("FAKE_ZCODE_LSREMOTE_FAIL") == "1":
            sys.exit(1)
        print(Path(os.environ["FAKE_ZCODE_TAGS"]).read_text(encoding="utf-8").strip())
        sys.exit(0)
    if "rev-parse" in args:
        print("abc1234")
        sys.exit(0)
    dest = Path(args[-1])
    dist = dest / "apps/zcode-cli/packages/cli/dist"
    dist.mkdir(parents=True)
    if os.environ.get("FAKE_ZCODE_CHECK_FAIL") == "1":
        content = "// fail-check"
    elif os.environ.get("FAKE_ZCODE_CHECK_HANG") == "1":
        content = "// check-hang\n" + os.environ["FAKE_ZCODE_HANG_MARKER"]
    else:
        content = "// zcode"
    (dist / "zcode.cjs").write_text(content, encoding="utf-8")
    sys.exit(0)
if name == "curl":
    if os.environ.get("FAKE_ZCODE_CURL_FAIL") == "1":
        sys.exit(1)
    Path("node-v24.14.0-linux-x64.tar.xz").write_text("x", encoding="utf-8")
    sys.exit(0)
if name == "tar":
    out = Path(args[args.index("-C") + 1])
    (out / "bin").mkdir(parents=True)
    node = out / "bin/node"
    node.write_text('#!/bin/sh\necho "$HOME|$XDG_CONFIG_HOME|$DEEPSEEK_API_KEY" > "$(dirname "$0")/seen_env"\n'
                    'grep -q fail-check "$1" && exit 1\n'
                    'if grep -q check-hang "$1"; then\n'
                    '  marker=$(sed -n 2p "$1")\n'
                    '  sh -c "sleep 3; echo late > $marker" &\n'
                    '  sleep 10\n'
                    'fi\n'
                    'echo 4.0.0\n', encoding="utf-8")
    node.chmod(0o755)
    sys.exit(0)
if name == "npm":
    prefix = Path(args[args.index("--prefix") + 1])
    (prefix / "bin").mkdir(parents=True, exist_ok=True)
    payload = Path(os.environ["FAKE_ZCODE_PNPM"]).read_text(encoding="utf-8")
    pnpm = prefix / "bin/pnpm"
    pnpm.write_text(payload, encoding="utf-8")
    pnpm.chmod(0o755)
    sys.exit(0)
if name == "pnpm":
    if os.environ.get("FAKE_ZCODE_BUILD_HANG") == "1" and "build" in args:
        marker = os.environ["FAKE_ZCODE_HANG_MARKER"]
        subprocess.Popen(["/bin/sh", "-c", "sleep 3; echo late > " + marker])
        time.sleep(10)
    if os.environ.get("FAKE_ZCODE_BUILD_FAIL") == "1" and "build" in args:
        sys.stderr.write("build failed\n")
        sys.exit(1)
    sys.exit(0)
sys.exit(0)
'''


class ZcodeUpdateTest(unittest.TestCase):
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_zcode_update_"))
        self.addCleanup(shutil.rmtree, self.temp_dir, ignore_errors=True)
        self.bin_dir = self.temp_dir / "bin"
        self.bin_dir.mkdir()
        self.call_log = self.temp_dir / "calls.log"
        self.call_log.write_text("", encoding="utf-8")
        pnpm_payload = self.temp_dir / "pnpm_payload"
        pnpm_payload.write_text(FAKE_SCRIPT, encoding="utf-8")
        for name in ("git", "curl", "tar", "npm"):
            script = self.bin_dir / name
            script.write_text(FAKE_SCRIPT, encoding="utf-8")
            script.chmod(0o755)
        self.tags_file = self.temp_dir / "tags.txt"
        self.root = self.temp_dir / "install"
        self.root.mkdir()
        self.env = {
            "PATH": f"{self.bin_dir}:/usr/bin:/bin",
            "FAKE_ZCODE_LOG": str(self.call_log),
            "FAKE_ZCODE_TAGS": str(self.tags_file),
            "FAKE_ZCODE_PNPM": str(pnpm_payload),
            "COMPASS_ZCODE_HOME": str(self.root),
        }
        self.notifications = []
        self.notifier = lambda tool, message, runs_dir=None: self.notifications.append((tool, message))
        self.old_dir = self.root / "v3.9.0-aaaaaaa"
        (self.old_dir / "node/bin").mkdir(parents=True)
        (self.old_dir / "dist").mkdir()
        (self.old_dir / "dist/zcode.cjs").write_text("// old", encoding="utf-8")
        (self.root / "v3.0.0-zzzzzzz").mkdir()
        os.symlink(self.old_dir.name, self.root / "current")

    def _update(self, **extra: str) -> str:
        env = dict(self.env)
        env.update(extra)
        return zcode_update.update_zcode(
            notifier=self.notifier, runs_dir=self.temp_dir / "runs", env=env, log=lambda _line: None)

    def _calls(self) -> list[dict]:
        return [json.loads(line) for line in self.call_log.read_text(encoding="utf-8").splitlines() if line]

    def _write_tags(self, *lines: str) -> None:
        self.tags_file.write_text("\n".join(lines), encoding="utf-8")

    def test_new_version_switches_current_and_keeps_two_builds(self):
        self._write_tags("abc1234deadbeef refs/tags/v4.0.0")
        parent_home = self.temp_dir / "parent-home"
        outcome = self._update(DEEPSEEK_API_KEY="sk-fake", HOME=str(parent_home))
        self.assertEqual(outcome, "updated")
        new_dir = self.root / "v4.0.0-abc1234"
        self.assertTrue(new_dir.is_dir())
        self.assertEqual((self.root / "current").resolve(), new_dir.resolve())
        self.assertEqual(sorted(p.name for p in self.root.iterdir() if p.is_dir() and not p.is_symlink()),
                         sorted([self.old_dir.name, new_dir.name]))
        self.assertEqual(self.notifications, [])
        self.assertTrue(any(call["tool"] == "git" and call["args"][0] == "clone" for call in self._calls()))
        seen = (new_dir / "node/bin/seen_env").read_text(encoding="utf-8").strip().split("|")
        self.assertEqual(seen[2], "")
        self.assertNotEqual(seen[0], str(parent_home))
        self.assertTrue(seen[1])
        from agy_task.backends.zcode import _locate_zcode_cmd
        with mock.patch.dict(os.environ, {"COMPASS_ZCODE_HOME": str(self.root),
                                          "ZCODE_INSTALL_DIR": "", "ZCODE_BIN": ""}):
            cmd, install_dir = _locate_zcode_cmd()
        self.assertEqual(install_dir, new_dir.resolve())
        self.assertEqual(cmd[0], str((new_dir / "node/bin/node").resolve()))

    def test_pinned_version_skips_update_and_keeps_the_fixed_build(self):
        self._write_tags("abc1234deadbeef refs/tags/v4.0.0")
        pinned = self.root / "v3.8.0-pinned"
        (pinned / "node/bin").mkdir(parents=True)
        (pinned / "dist").mkdir()
        (pinned / "node/bin/node").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        (pinned / "dist/zcode.cjs").write_text("// pinned", encoding="utf-8")
        for variable, value in (("ZCODE_BIN", str(pinned / "node/bin/node")),
                                ("ZCODE_INSTALL_DIR", str(pinned))):
            with self.subTest(variable=variable):
                outcome = self._update(**{variable: value})
                self.assertEqual(outcome, "skipped")
                self.assertTrue(pinned.is_dir())
                self.assertEqual((self.root / "current").resolve(), self.old_dir.resolve())
                self.assertEqual(self._calls(), [])
                self.assertEqual(self.notifications, [])

    def test_timeout_kills_the_process_group(self):
        self._write_tags("abc1234deadbeef refs/tags/v4.0.0")
        late_write = self.temp_dir / "late-write.txt"
        cases = (
            ("build", {"FAKE_ZCODE_BUILD_HANG": "1"}, "TOTAL_TIMEOUT_SEC", 2.0),
            ("self-check", {"FAKE_ZCODE_CHECK_HANG": "1"}, "SELF_CHECK_TIMEOUT_SEC", 1.5),
        )
        for stage, extra, patch_name, timeout in cases:
            with self.subTest(stage=stage):
                late_write.unlink(missing_ok=True)
                with mock.patch.object(zcode_update, patch_name, timeout):
                    outcome = self._update(FAKE_ZCODE_HANG_MARKER=str(late_write), **extra)
                self.assertEqual(outcome, "failed")
                self.assertIn("timed out", self.notifications[-1][1])
                if stage == "build":
                    self.assertTrue(any(call["tool"] == "pnpm" and "build" in call["args"]
                                        for call in self._calls()))
                time.sleep(2.5)
                self.assertFalse(late_write.exists())
                self.assertEqual((self.root / "current").resolve(), self.old_dir.resolve())
                self.assertFalse((self.root / ".zcode-update.tmp").exists())

    def test_build_failure_keeps_current_and_notifies(self):
        self._write_tags("abc1234deadbeef refs/tags/v4.0.0")
        outcome = self._update(FAKE_ZCODE_BUILD_FAIL="1")
        self.assertEqual(outcome, "failed")
        self.assertEqual((self.root / "current").resolve(), self.old_dir.resolve())
        self.assertFalse((self.root / "v4.0.0-abc1234").exists())
        self.assertFalse((self.root / ".zcode-update.tmp").exists())
        self.assertEqual(len(self.notifications), 1)
        self.assertIn("保留旧版", self.notifications[0][1])

    def test_self_check_failure_keeps_current_and_notifies(self):
        self._write_tags("abc1234deadbeef refs/tags/v4.0.0")
        outcome = self._update(FAKE_ZCODE_CHECK_FAIL="1")
        self.assertEqual(outcome, "failed")
        self.assertEqual((self.root / "current").resolve(), self.old_dir.resolve())
        self.assertFalse((self.root / "v4.0.0-abc1234").exists())
        self.assertEqual(len(self.notifications), 1)
        self.assertIn("保留旧版", self.notifications[0][1])

    def test_no_newer_formal_tag_does_nothing(self):
        self._write_tags("1111111 refs/tags/v9.9.9-rc1",
                         "2222222 refs/tags/v4.0.0-beta.100",
                         "3333333 refs/tags/v3.9.0")
        outcome = self._update()
        self.assertEqual(outcome, "current")
        self.assertEqual([call["tool"] for call in self._calls()], ["git"])
        self.assertEqual(self.notifications, [])

    def test_not_installed_is_skipped_without_commands(self):
        (self.root / "current").unlink()
        outcome = self._update()
        self.assertEqual(outcome, "skipped")
        self.assertEqual(self._calls(), [])
        self.assertEqual(self.notifications, [])

    def test_ls_remote_failure_is_skipped_without_notification(self):
        self._write_tags("abc1234deadbeef refs/tags/v4.0.0")
        outcome = self._update(FAKE_ZCODE_LSREMOTE_FAIL="1")
        self.assertEqual(outcome, "skipped")
        self.assertEqual(self.notifications, [])

    def test_round_preflight_keeps_exit_code_when_zcode_is_skipped(self):
        args = SimpleNamespace(runs_dir=self.temp_dir / "runs")
        ok = SimpleNamespace(returncode=0, stdout="", stderr="")
        with mock.patch.dict(os.environ, {"COMPASS_ZCODE_HOME": str(self.temp_dir / "absent")}), \
                mock.patch.object(round_preflight, "resolve_smoke_targets", return_value={}), \
                mock.patch.object(round_preflight, "get_tool_version", return_value="1.0.0"), \
                mock.patch.object(round_preflight, "build_smoke_checks", return_value=[]), \
                mock.patch.object(round_preflight, "locate_agy_binary", return_value=None), \
                mock.patch.object(round_preflight, "is_aswap_enabled", return_value=False), \
                mock.patch.object(round_preflight, "agy_env", return_value=None), \
                mock.patch.object(round_preflight.zcode_update, "update_zcode",
                                  wraps=zcode_update.update_zcode) as update, \
                mock.patch.object(round_preflight.subprocess, "run", return_value=ok):
            rc = round_preflight.run_round_preflight(args)
        self.assertEqual(rc, 0)
        update.assert_called_once()


if __name__ == "__main__":
    unittest.main()
