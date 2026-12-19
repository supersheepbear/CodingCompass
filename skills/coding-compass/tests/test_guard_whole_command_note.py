"""Deny messages say the whole command was skipped, including earlier file writes."""

import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path

HOOKS_DIR = Path(__file__).resolve().parent.parent / "user_hooks"
SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
for _path in (SCRIPTS_DIR, HOOKS_DIR):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

NOTE = "整条命令都没有执行，包括前面写文件的部分；请拆开重跑没问题的部分。"


def load(name):
    spec = importlib.util.spec_from_file_location(f"whole_command_{name}", HOOKS_DIR / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


guard = load("guard")
permission = load("permission")


def decide(command, home):
    out = guard.decide({"tool_name": "Bash", "tool_input": {"command": command}}, home=home) or {}
    return out.get("hookSpecificOutput", {})


def frozen_home(root):
    home = root / "home"
    config = home / ".config" / "compass" / "local.json"
    config.parent.mkdir(parents=True)
    config.write_text(json.dumps({"schema_version": 1, "hooks": {
        "frozen_paths": ["/data/dataset", "/data/sample/v6", "/data/sample/v8"],
    }}), encoding="utf-8")
    return home


class TestWholeCommandNote(unittest.TestCase):
    def test_guard_g3_and_g4_denials_end_with_the_note(self):
        with tempfile.TemporaryDirectory() as temp:
            home = frozen_home(Path(temp))
            for command in (
                "git reset --hard HEAD~1",
                "git push --force origin main",
                "cp out.parquet /data/dataset/x.parquet",
                "rm -rf /data/sample/v6/day1",
            ):
                with self.subTest(command=command):
                    spec = decide(command, home)
                    self.assertEqual(spec.get("permissionDecision"), "deny")
                    self.assertIn(NOTE, spec["permissionDecisionReason"])

    def test_guard_edit_and_broken_config_denials_end_with_the_note(self):
        with tempfile.TemporaryDirectory() as temp:
            home = frozen_home(Path(temp))
            edit = guard.decide(
                {"tool_name": "Edit", "tool_input": {"file_path": "/data/dataset/x.parquet"}},
                home=home,
            )["hookSpecificOutput"]
            self.assertEqual(edit["permissionDecision"], "deny")
            self.assertIn(NOTE, edit["permissionDecisionReason"])
            (home / ".config" / "compass" / "local.json").write_text("{not json", encoding="utf-8")
            spec = decide("echo hello", home)
            self.assertEqual(spec["permissionDecision"], "deny")
            self.assertIn(NOTE, spec["permissionDecisionReason"])

    def test_publish_denial_ends_with_the_note(self):
        with tempfile.TemporaryDirectory() as temp:
            spec = decide('gh issue create --title "创建工单" --body "直接写在命令里"', Path(temp))
            self.assertEqual(spec["permissionDecision"], "deny")
            self.assertIn(NOTE, spec["permissionDecisionReason"])

    def test_permission_denial_ends_with_the_note(self):
        with tempfile.TemporaryDirectory() as temp:
            marker = Path(temp) / "present"
            out = permission.decide({"tool_name": "Bash"}, present=marker)
            self.assertEqual(out["hookSpecificOutput"]["decision"]["behavior"], "deny")
            self.assertIn(NOTE, out["hookSpecificOutput"]["decision"]["message"])


if __name__ == "__main__":
    unittest.main()
