import json
import os
import unittest

import sys
from pathlib import Path

# Add scripts directory to sys.path
SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import platform_ops  # noqa: E402


def outside_file(*parts: str) -> str:
    """Build an absolute path outside the workspace and every allowed root.

    A Windows literal such as ``C:\\Windows`` is a relative path on POSIX, so
    the test must pick the root that the host treats as absolute.
    """
    root = Path("C:/Windows/System32") if os.name == "nt" else Path("/etc")
    path = str(root.joinpath(*parts))
    assert platform_ops.is_absolute_path_literal(path), path
    return path

import importlib.util
spec = importlib.util.spec_from_file_location("agy_guard_hook", SCRIPTS_DIR / "agy-guard-hook.py")
agy_guard = importlib.util.module_from_spec(spec)
try:
    spec.loader.exec_module(agy_guard)
except FileNotFoundError:
    agy_guard = None


import tempfile
import shutil
from unittest import mock
from helpers import use_temp_home


class TestGuardHookPolicy(unittest.TestCase):
    def setUp(self):
        if agy_guard is None:
            self.fail("agy-guard-hook.py does not exist yet")
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_guard_hook_"))
        self.runs_dir = self.temp_dir / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.run_id = "test-hook-run"
        self.run_dir = self.runs_dir / self.run_id
        self.run_dir.mkdir(parents=True, exist_ok=True)

        self.workspace = r"C:\project\worktree"
        self.payload_base = {
            "conversationId": "test-uuid",
            "workspacePaths": [self.workspace],
        }

        self.orig_env = os.environ.copy()
        use_temp_home(self)
        guard_tmp = self.temp_dir / "tmp"
        guard_tmp.mkdir(parents=True, exist_ok=True)
        os.environ["TEMP"] = str(guard_tmp)
        os.environ["TMP"] = str(guard_tmp)
        os.environ["AGY_TASK_RUNS_DIR"] = str(self.runs_dir)
        os.environ["AGY_TASK_RUN_ID"] = self.run_id
        os.environ.pop("AGY_GUARD_ALLOWED_DIRS", None)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.orig_env)
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_write_outside_workspace_denied(self):
        payload = {
            **self.payload_base,
            "toolCall": {
                "name": "write_to_file",
                "args": {"TargetFile": outside_file("drivers", "etc", "hosts")}
            }
        }
        res = agy_guard.evaluate_pre_tool_use(payload)
        self.assertEqual(res.get("decision"), "deny")
        self.assertIn("outside workspace", res.get("reason", "").lower())

    def test_write_inside_workspace_allowed(self):
        payload = {
            **self.payload_base,
            "toolCall": {
                "name": "write_to_file",
                "args": {"TargetFile": r"C:\project\worktree\src\hello.py"}
            }
        }
        with mock.patch("sys.platform", "win32"):
            res = agy_guard.evaluate_pre_tool_use(payload)
        self.assertEqual(res, {"decision": "ask"})

    def test_write_to_allowed_dir_allowed(self):
        payload = {
            **self.payload_base,
            "toolCall": {
                "name": "write_to_file",
                "args": {"TargetFile": r"C:\extra_allowed\temp.txt"}
            }
        }
        with mock.patch("sys.platform", "win32"):
            res = agy_guard.evaluate_pre_tool_use(payload, allowed_dirs=[r"C:\extra_allowed"])
        self.assertEqual(res, {"decision": "ask"})

    def test_write_to_agent_specs_always_allowed(self):
        specs_file = Path.home() / ".agent-specs" / "compass-v2" / "reports" / "report.md"
        payload = {
            **self.payload_base,
            "toolCall": {
                "name": "write_to_file",
                "args": {"TargetFile": str(specs_file)}
            }
        }
        res = agy_guard.evaluate_pre_tool_use(payload)
        self.assertEqual(res, {"decision": "ask"})

    def test_write_to_brain_scratch_current_conversation_allowed(self):
        scratch_file = Path.home() / ".gemini" / "antigravity-cli" / "brain" / "test-uuid" / "scratch" / "inspect_v4.py"
        payload = {
            **self.payload_base,
            "toolCall": {
                "name": "write_to_file",
                "args": {"TargetFile": str(scratch_file)}
            }
        }
        res = agy_guard.evaluate_pre_tool_use(payload)
        self.assertEqual(res, {"decision": "ask"})

    def test_write_to_brain_scratch_other_conversation_denied(self):
        scratch_file = Path.home() / ".gemini" / "antigravity-cli" / "brain" / "other-uuid" / "scratch" / "inspect_v4.py"
        payload = {
            **self.payload_base,
            "toolCall": {
                "name": "write_to_file",
                "args": {"TargetFile": str(scratch_file)}
            }
        }
        res = agy_guard.evaluate_pre_tool_use(payload)
        self.assertEqual(res.get("decision"), "deny")


    def test_git_push_denied(self):
        payload = {
            **self.payload_base,
            "toolCall": {
                "name": "run_command",
                "args": {"CommandLine": "git push origin main"}
            }
        }
        res = agy_guard.evaluate_pre_tool_use(payload)
        self.assertEqual(res.get("decision"), "deny")

    def test_git_reset_hard_denied(self):
        payload = {
            **self.payload_base,
            "toolCall": {
                "name": "run_command",
                "args": {"CommandLine": "git reset --hard HEAD~1"}
            }
        }
        res = agy_guard.evaluate_pre_tool_use(payload)
        self.assertEqual(res.get("decision"), "deny")
        self.assertIn("under Left:", res["reason"])  # deny says what to do instead of waiting

    def test_git_clean_denied(self):
        payload = {
            **self.payload_base,
            "toolCall": {
                "name": "run_command",
                "args": {"CommandLine": "git clean -fdx"}
            }
        }
        res = agy_guard.evaluate_pre_tool_use(payload)
        self.assertEqual(res.get("decision"), "deny")

    def test_git_branch_force_delete_denied(self):
        payload = {
            **self.payload_base,
            "toolCall": {
                "name": "run_command",
                "args": {"CommandLine": "git branch -D feat"}
            }
        }
        res = agy_guard.evaluate_pre_tool_use(payload)
        self.assertEqual(res.get("decision"), "deny")

    def test_force_flag_denied(self):
        payload = {
            **self.payload_base,
            "toolCall": {
                "name": "run_command",
                "args": {"CommandLine": "git checkout -f main"}
            }
        }
        res = agy_guard.evaluate_pre_tool_use(payload)
        self.assertEqual(res.get("decision"), "deny")

    def test_settings_json_tamper_denied(self):
        payload = {
            **self.payload_base,
            "toolCall": {
                "name": "write_to_file",
                "args": {"TargetFile": r"C:\project\worktree\.gemini\settings.json"}
            }
        }
        res = agy_guard.evaluate_pre_tool_use(payload)
        self.assertEqual(res.get("decision"), "deny")

    def test_hooks_json_tamper_denied(self):
        payload = {
            **self.payload_base,
            "toolCall": {
                "name": "replace_file_content",
                "args": {"TargetFile": r"C:\project\worktree\.agents\hooks.json"}
            }
        }
        res = agy_guard.evaluate_pre_tool_use(payload)
        self.assertEqual(res.get("decision"), "deny")

    def test_env_file_denied(self):
        payload = {
            **self.payload_base,
            "toolCall": {
                "name": "write_to_file",
                "args": {"TargetFile": r"C:\project\worktree\.env"}
            }
        }
        res = agy_guard.evaluate_pre_tool_use(payload)
        self.assertEqual(res.get("decision"), "deny")

    def test_aswap_switch_run_exec_denied(self):
        for subcmd in ["switch", "run", "exec"]:
            payload = {
                **self.payload_base,
                "toolCall": {
                    "name": "run_command",
                    "args": {"CommandLine": f"aswap {subcmd} ..."}
                }
            }
            res = agy_guard.evaluate_pre_tool_use(payload)
            self.assertEqual(res.get("decision"), "deny", f"Failed for aswap {subcmd}")

    def test_aswap_status_allowed(self):
        payload = {
            **self.payload_base,
            "toolCall": {
                "name": "run_command",
                "args": {"CommandLine": "aswap status --json"}
            }
        }
        res = agy_guard.evaluate_pre_tool_use(payload)
        self.assertEqual(res, {"decision": "ask"})

    def test_pre_tool_use_decision_key_always_present(self):
        # Empty toolCall or arbitrary benign tool call must still have decision key
        payload = {
            **self.payload_base,
            "toolCall": {
                "name": "view_file",
                "args": {"AbsolutePath": r"C:\project\worktree\README.md"}
            }
        }
        res = agy_guard.evaluate_pre_tool_use(payload)
        self.assertIn("decision", res)
        self.assertEqual(res["decision"], "ask")

    def test_process_hook_input_dispatch(self):
        # When process_hook_input is called with PreToolUse payload, decision is always present
        pre_tool_json = json.dumps({
            **self.payload_base,
            "toolCall": {"name": "run_command", "args": {"CommandLine": "dir"}}
        })
        res_str = agy_guard.process_hook_input(pre_tool_json)
        res = json.loads(res_str)
        self.assertEqual(res.get("decision"), "ask")

        # When input is invalid JSON but contains toolCall keyword
        malformed_pre_tool = '{"toolCall": broken'
        res_malformed = json.loads(agy_guard.process_hook_input(malformed_pre_tool))
        self.assertEqual(res_malformed.get("decision"), "ask")

        # Unknown/empty payload returns {}
        res_empty = json.loads(agy_guard.process_hook_input(""))
        self.assertEqual(res_empty, {})


    def test_dangerously_skip_permissions_denied(self):
        payload = {
            **self.payload_base,
            "toolCall": {
                "name": "run_command",
                "args": {"CommandLine": "agy --dangerously-skip-permissions"}
            }
        }
        res = agy_guard.evaluate_pre_tool_use(payload)
        self.assertEqual(res.get("decision"), "deny")

    def test_stop_hook_continue_when_not_idle(self):
        payload = {
            "terminationReason": "NO_TOOL_CALL",
            "fullyIdle": False,
            "executionNum": 1
        }
        res = agy_guard.evaluate_stop(payload)
        self.assertEqual(res.get("decision"), "continue")

    def test_stop_hook_exit_when_fully_idle(self):
        payload = {
            "terminationReason": "NO_TOOL_CALL",
            "fullyIdle": True,
            "executionNum": 1
        }
        res = agy_guard.evaluate_stop(payload)
        self.assertEqual(res.get("decision", ""), "")

    def test_guard_hook_with_parent_env_does_not_touch_parent_run_folder(self):
        parent_dir = self.temp_dir / "simulated_parent_runs" / "parent_run"
        parent_dir.mkdir(parents=True, exist_ok=True)

        with mock.patch.dict(os.environ, {
            "AGY_TASK_RUNS_DIR": str(parent_dir.parent),
            "AGY_TASK_RUN_ID": "parent_run",
        }):
            test_runs = self.temp_dir / "isolated_test_runs"
            test_runs.mkdir(parents=True, exist_ok=True)
            test_run_dir = test_runs / "test_run_1"
            test_run_dir.mkdir(parents=True, exist_ok=True)

            with mock.patch.dict(os.environ, {
                "AGY_TASK_RUNS_DIR": str(test_runs),
                "AGY_TASK_RUN_ID": "test_run_1",
                "AGY_GUARD_ALLOWED_DIRS": "",
            }):
                payload = {
                    **self.payload_base,
                    "toolCall": {
                        "name": "write_to_file",
                        "args": {"TargetFile": outside_file("forbidden", "outside.txt")},
                    },
                }
                res = agy_guard.evaluate_pre_tool_use(payload)
                self.assertEqual(res.get("decision"), "deny")
                self.assertTrue((test_run_dir / "approval_request.json").exists())
                self.assertFalse((parent_dir / "approval_request.json").exists())


if __name__ == "__main__":
    unittest.main()
