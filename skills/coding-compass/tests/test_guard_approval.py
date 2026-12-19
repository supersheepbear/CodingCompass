import importlib.util
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest

from helpers import use_temp_home

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

spec = importlib.util.spec_from_file_location("agy_guard_hook", SCRIPTS_DIR / "agy-guard-hook.py")
agy_guard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(agy_guard)


class TestGuardApproval(unittest.TestCase):
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_guard_approval_"))
        self.runs_dir = self.temp_dir / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.run_id = "test-run-1"
        self.run_dir = self.runs_dir / self.run_id
        self.run_dir.mkdir(parents=True, exist_ok=True)

        self.orig_env = os.environ.copy()
        use_temp_home(self)
        guard_tmp = self.temp_dir / "tmp"
        guard_tmp.mkdir(parents=True, exist_ok=True)
        os.environ["TEMP"] = str(guard_tmp)
        os.environ["TMP"] = str(guard_tmp)
        os.environ["AGY_TASK_RUNS_DIR"] = str(self.runs_dir)
        os.environ["AGY_TASK_RUN_ID"] = self.run_id
        os.environ.pop("AGY_GUARD_ALLOWED_DIRS", None)

        self.workspace = self.temp_dir / "workspace"
        self.workspace.mkdir(parents=True, exist_ok=True)
        self.payload_base = {
            "conversationId": "test-uuid",
            "workspacePaths": [str(self.workspace)],
        }

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.orig_env)
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def _req_file(self) -> Path:
        return self.run_dir / "approval_request.json"

    def test_out_of_folder_write_denies_and_writes_request(self):
        target = Path(r"C:\unauthorized_external_folder\forbidden.txt")
        payload = {
            **self.payload_base,
            "toolCall": {
                "name": "write_to_file",
                "args": {"TargetFile": str(target)},
            },
        }
        res = agy_guard.evaluate_pre_tool_use(payload)
        self.assertEqual(res.get("decision"), "deny")
        self.assertTrue(self._req_file().exists(), "approval_request.json must be written")
        data = json.loads(self._req_file().read_text(encoding="utf-8"))
        self.assertEqual(data.get("type"), "path_out_of_bounds")
        self.assertEqual(data.get("tool"), "write_to_file")
        self.assertEqual(data.get("target"), str(target))
        self.assertIn("timestamp", data)

    def test_brain_scratch_current_conversation_allowed_and_no_request(self):
        target = Path.home() / ".gemini" / "antigravity-cli" / "brain" / "test-uuid" / "scratch" / "inspect_v4.py"
        payload = {
            **self.payload_base,
            "toolCall": {
                "name": "write_to_file",
                "args": {"TargetFile": str(target)},
            },
        }
        res = agy_guard.evaluate_pre_tool_use(payload)
        self.assertEqual(res, {"decision": "ask"})
        self.assertFalse(self._req_file().exists())

    def test_brain_scratch_other_conversation_denies_and_writes_request(self):
        target = Path.home() / ".gemini" / "antigravity-cli" / "brain" / "other-uuid" / "scratch" / "inspect_v4.py"
        payload = {
            **self.payload_base,
            "toolCall": {
                "name": "write_to_file",
                "args": {"TargetFile": str(target)},
            },
        }
        res = agy_guard.evaluate_pre_tool_use(payload)
        self.assertEqual(res.get("decision"), "deny")
        self.assertTrue(self._req_file().exists())
        data = json.loads(self._req_file().read_text(encoding="utf-8"))
        self.assertEqual(data.get("target"), str(target))

    def test_sensitive_file_write_denies_and_no_request(self):
        # Rule 1: sensitive file write
        payload = {
            **self.payload_base,
            "toolCall": {
                "name": "write_to_file",
                "args": {"TargetFile": str(self.workspace / "settings.json")},
            },
        }
        res = agy_guard.evaluate_pre_tool_use(payload)
        self.assertEqual(res.get("decision"), "deny")
        self.assertFalse(self._req_file().exists())

    def test_git_push_denies_and_no_request(self):
        # Rule 3: dangerous git
        payload = {
            **self.payload_base,
            "toolCall": {
                "name": "run_command",
                "args": {"CommandLine": "git push origin main"},
            },
        }
        res = agy_guard.evaluate_pre_tool_use(payload)
        self.assertEqual(res.get("decision"), "deny")
        self.assertFalse(self._req_file().exists())

    def test_git_reset_hard_denies_and_no_request(self):
        # Rule 3: git reset --hard
        payload = {
            **self.payload_base,
            "toolCall": {
                "name": "run_command",
                "args": {"CommandLine": "git reset --hard HEAD~1"},
            },
        }
        res = agy_guard.evaluate_pre_tool_use(payload)
        self.assertEqual(res.get("decision"), "deny")
        self.assertFalse(self._req_file().exists())

    def test_aswap_switch_denies_and_no_request(self):
        # Rule 4: prohibited command
        payload = {
            **self.payload_base,
            "toolCall": {
                "name": "run_command",
                "args": {"CommandLine": "aswap switch other@example.com"},
            },
        }
        res = agy_guard.evaluate_pre_tool_use(payload)
        self.assertEqual(res.get("decision"), "deny")
        self.assertFalse(self._req_file().exists())

    def test_cmd_sensitive_file_denies_and_no_request(self):
        # Rule 5: sensitive file pattern in command
        payload = {
            **self.payload_base,
            "toolCall": {
                "name": "run_command",
                "args": {"CommandLine": "type .env"},
            },
        }
        res = agy_guard.evaluate_pre_tool_use(payload)
        self.assertEqual(res.get("decision"), "deny")
        self.assertFalse(self._req_file().exists())

    def test_stop_hook_background_tasks_no_request(self):
        # Rule 6: background task still running
        payload = {
            "terminationReason": "NO_TOOL_CALL",
            "fullyIdle": False,
            "executionNum": 1,
        }
        res = agy_guard.evaluate_stop(payload)
        self.assertEqual(res.get("decision"), "continue")
        self.assertFalse(self._req_file().exists())

    def test_post_invocation_terminates_when_request_exists(self):
        # Create approval_request.json
        self._req_file().write_text(json.dumps({"type": "path_out_of_bounds"}), encoding="utf-8")
        payload = {
            "workspacePaths": [str(self.workspace)],
            "invocationNum": 1,
        }
        res = agy_guard.evaluate_post_invocation(payload)
        self.assertEqual(res.get("terminationBehavior"), "terminate")

    def test_post_invocation_normal_when_no_request(self):
        payload = {
            "workspacePaths": [str(self.workspace)],
            "invocationNum": 1,
        }
        res = agy_guard.evaluate_post_invocation(payload)
        self.assertNotEqual(res.get("terminationBehavior"), "terminate")


if __name__ == "__main__":
    unittest.main()
