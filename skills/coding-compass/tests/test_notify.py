import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
TESTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

try:
    from .helpers import enable_aswap_config, slow
except ImportError:
    from helpers import enable_aswap_config, slow


class TestNotifyToast(unittest.TestCase):
    def setUp(self):
        self.orig_platform = sys.platform
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_notify_toast_"))

    def tearDown(self):
        sys.platform = self.orig_platform
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    @mock.patch("subprocess.run")
    @mock.patch("notify.send_ntfy")
    def test_send_toast_windows_calls_powershell(self, mock_ntfy, mock_run):
        import notify

        sys.platform = "win32"
        mock_proc = mock.MagicMock()
        mock_proc.returncode = 0
        mock_run.return_value = mock_proc

        ok = notify.send_notification("Test Title", "Test Message")
        self.assertTrue(ok)
        mock_run.assert_called_once()
        mock_ntfy.assert_not_called()

        args, kwargs = mock_run.call_args
        cmd = args[0]
        self.assertIn("powershell", str(cmd[0]).lower())
        self.assertIn("-WindowStyle", cmd)
        self.assertIn("Hidden", cmd)
        self.assertEqual(kwargs.get("timeout"), 10.0)

        # WinRT toast requirements
        cmd_str = " ".join(cmd)
        self.assertIn("Windows.UI.Notifications", cmd_str)
        self.assertIn("ToastNotificationManager", cmd_str)
        self.assertIn("ToastText02", cmd_str)
        self.assertIn("CreateToastNotifier", cmd_str)  # sender: PowerShell's registered app id

        env = kwargs.get("env", {})
        self.assertEqual(env.get("NOTIFY_TITLE"), "Test Title")
        self.assertEqual(env.get("NOTIFY_MSG"), "Test Message")

    @mock.patch("subprocess.run")
    @mock.patch("notify.send_ntfy")
    def test_headless_linux_skips_desktop_and_phone(self, mock_ntfy, mock_run):
        import notify

        sys.platform = "linux"
        with mock.patch.dict(os.environ, {}, clear=True):
            ok = notify.send_notification("Test Title", "Test Message")
        self.assertFalse(ok)
        mock_run.assert_not_called()
        mock_ntfy.assert_not_called()

    @mock.patch("subprocess.run")
    def test_send_toast_never_raises(self, mock_run):
        import notify

        sys.platform = "win32"
        mock_run.side_effect = Exception("PowerShell crash")

        with mock.patch("sys.stderr"):
            ok = notify.send_notification("Test Title", "Test Message")
        self.assertFalse(ok)

        # Test failure returncode
        mock_run.side_effect = None
        mock_proc = mock.MagicMock()
        mock_proc.returncode = 1
        mock_proc.stderr = "Error output"
        mock_run.return_value = mock_proc

        with mock.patch("sys.stderr"):
            ok = notify.send_notification("Test Title", "Test Message")
        self.assertFalse(ok)


class TestNotifySwitchAndCli(unittest.TestCase):
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_notify_"))
        self.runs_dir = self.temp_dir / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.orig_env = os.environ.copy()
        os.environ.pop("CODING_COMPASS_TEST", None)
        os.environ.pop("AGY_TASK_NOTIFY", None)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.orig_env)
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_switch_off_by_default(self):
        from agy_task.notify import is_notify_enabled

        self.assertFalse(is_notify_enabled(self.runs_dir))

    def test_switch_enabled_by_file(self):
        from agy_task.notify import is_notify_enabled

        panel_dir = self.runs_dir / "_panel"
        panel_dir.mkdir(parents=True, exist_ok=True)
        (panel_dir / "notify.json").write_text(json.dumps({"enabled": True}), encoding="utf-8")

        self.assertTrue(is_notify_enabled(self.runs_dir))

    def test_switch_enabled_by_env(self):
        from agy_task.notify import is_notify_enabled

        os.environ["AGY_TASK_NOTIFY"] = "1"
        self.assertTrue(is_notify_enabled(self.runs_dir))

    def test_switch_env_0_forces_off(self):
        from agy_task.notify import is_notify_enabled

        panel_dir = self.runs_dir / "_panel"
        panel_dir.mkdir(parents=True, exist_ok=True)
        (panel_dir / "notify.json").write_text(json.dumps({"enabled": True}), encoding="utf-8")

        os.environ["AGY_TASK_NOTIFY"] = "0"
        self.assertFalse(is_notify_enabled(self.runs_dir))

    def test_switch_suppressed_by_coding_compass_test(self):
        from agy_task.notify import is_notify_enabled

        panel_dir = self.runs_dir / "_panel"
        panel_dir.mkdir(parents=True, exist_ok=True)
        (panel_dir / "notify.json").write_text(json.dumps({"enabled": True}), encoding="utf-8")
        os.environ["AGY_TASK_NOTIFY"] = "1"

        os.environ["CODING_COMPASS_TEST"] = "1"
        self.assertFalse(is_notify_enabled(self.runs_dir))

    def test_cli_enable_disable_writes_file(self):
        from agy_task.notify import cmd_notify

        class ArgsEnable:
            enable = True
            disable = False
            title = None
            message = None
            runs_dir = str(self.runs_dir)

        cmd_notify(ArgsEnable)
        settings_file = self.runs_dir / "_panel" / "notify.json"
        self.assertTrue(settings_file.exists())
        data = json.loads(settings_file.read_text(encoding="utf-8"))
        self.assertEqual(data.get("enabled"), True)

        class ArgsDisable:
            enable = False
            disable = True
            title = None
            message = None
            runs_dir = str(self.runs_dir)

        cmd_notify(ArgsDisable)
        data = json.loads(settings_file.read_text(encoding="utf-8"))
        self.assertEqual(data.get("enabled"), False)

    @mock.patch("notify.send_notification")
    def test_cli_notify_respects_switch(self, mock_send):
        from agy_task.notify import cmd_notify

        class ArgsNotify:
            enable = False
            disable = False
            title = "My Title"
            message = "My Message"
            runs_dir = str(self.runs_dir)

        # Off by default -> should not notify
        cmd_notify(ArgsNotify)
        mock_send.assert_not_called()

        # Turn on
        os.environ["AGY_TASK_NOTIFY"] = "1"
        cmd_notify(ArgsNotify)
        mock_send.assert_called_once_with("My Title", "My Message")

    @mock.patch("notify.send_phone_notification")
    def test_cli_phone_push_is_explicit_supervisor_entry(self, mock_phone):
        from agy_task.notify import cmd_notify

        class ArgsPhone:
            enable = False
            disable = False
            phone = True
            title = "Compile done"
            message = "All green"
            runs_dir = str(self.runs_dir)

        cmd_notify(ArgsPhone)
        mock_phone.assert_called_once_with("Compile done", "All green")


class TestNotifyHooks(unittest.TestCase):
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_notify_hooks_"))
        self.runs_dir = self.temp_dir / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.task_id = "worker-task-123"
        self.run_dir = self.runs_dir / self.task_id
        self.run_dir.mkdir(parents=True, exist_ok=True)
        self.orig_env = os.environ.copy()
        os.environ.pop("CODING_COMPASS_TEST", None)
        os.environ["AGY_TASK_NOTIFY"] = "1"
        patcher = mock.patch("agy_task.accounts.pick_best_account")  # never switch the real login
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.orig_env)
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    @mock.patch("notify.send_notification")
    def test_needs_approval_turn_end_calls_notifier_once(self, mock_send):
        from agy_task.notify import notify_needs_approval

        req_payload = {
            "type": "path_out_of_bounds",
            "tool": "write_to_file",
            "target": "C:/outside/secret.txt",
        }
        (self.run_dir / "approval_request.json").write_text(json.dumps(req_payload), encoding="utf-8")

        notify_needs_approval(self.task_id, self.run_dir, runs_dir=self.runs_dir)
        title, msg = mock_send.call_args[0]
        self.assertEqual(title, "需要你批准")
        self.assertIn(self.task_id, msg)
        self.assertIn("C:/outside/secret.txt", msg)
        mock_send.assert_called_once_with("需要你批准", msg)

    @mock.patch("notify.send_notification")
    def test_quota_exhausted_calls_notifier_once(self, mock_send):
        from agy_task.notify import notify_quota_exhausted

        notify_quota_exhausted(self.task_id, runs_dir=self.runs_dir)
        mock_send.assert_called_once_with(
            "额度全部用完", f"任务 {self.task_id} 额度全部用完"
        )

    @slow
    @mock.patch("notify.send_notification")
    @mock.patch("agy_task.runner._execute_turn_proc")
    def test_runner_turn_end_blocked_write_exits_6(self, mock_exec, mock_send):
        from agy_task.runner import run_headless_agy

        mock_exec.return_value = (0, False, None, "")
        req_payload = {"type": "path_out_of_bounds", "tool": "write", "target": "C:/outside/secret.txt"}
        (self.run_dir / "approval_request.json").write_text(json.dumps(req_payload), encoding="utf-8")

        code = run_headless_agy(
            task_id=self.task_id,
            prompt="test prompt",
            cwd=self.temp_dir,
            runs_dir=self.runs_dir,
            model="model-c",
            guard=False,
            no_account_check=True,
        )
        self.assertEqual(code, 6)
        mock_send.assert_not_called()

    @slow
    @mock.patch("notify.send_notification")
    @mock.patch("agy_task.runner._execute_turn_proc")
    @mock.patch("agy_task.account_pin.select_account")
    def test_runner_quota_exhausted_give_up_notifies(self, mock_switch, mock_exec, mock_send):
        from agy_task.runner import run_headless_agy

        def failed_turn(**kwargs):
            kwargs["on_started"]()
            return (1, False, "RESOURCE_EXHAUSTED", "error: quota exceeded")

        mock_exec.side_effect = failed_turn
        mock_switch.return_value = (False, "unknown")

        with mock.patch("agy_task.account_pin.prepare_account", return_value=(True, "acct1")), mock.patch.dict(os.environ, {"AGY_TASK_AGENTS_CONFIG": str(enable_aswap_config(self.temp_dir))}):
            code = run_headless_agy(
                task_id=self.task_id, prompt="test prompt", cwd=self.temp_dir,
                runs_dir=self.runs_dir, model="model-a", guard=False,
                no_account_check=False, resume_cid="conv-123",
            )
        self.assertEqual(code, 1)
        mock_switch.assert_called_once()
        mock_send.assert_called_once()
        title, msg = mock_send.call_args[0]
        self.assertEqual(title, "额度全部用完")


class TestNotifyCliIntegration(unittest.TestCase):
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_notify_cli_"))
        self.runs_dir = self.temp_dir / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.orig_env = os.environ.copy()
        os.environ.pop("CODING_COMPASS_TEST", None)
        os.environ["AGY_TASK_NOTIFY"] = "1"

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.orig_env)
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    @mock.patch("notify.send_notification")
    def test_cli_main_notify(self, mock_send):
        from agy_task.cli import main

        mock_send.return_value = True
        main(["notify", "--title", "Hello", "--message", "World", "--runs-dir", str(self.runs_dir)])
        mock_send.assert_called_once_with("Hello", "World")

    @mock.patch("notify.send_phone_notification")
    def test_cli_phone_subcommand(self, mock_phone):
        from agy_task.cli import main

        main(["notify", "--phone", "--title", "Hello", "--message", "World", "--runs-dir", str(self.runs_dir)])
        mock_phone.assert_called_once_with("Hello", "World")

    @mock.patch("notify.send_notification")
    def test_standalone_notify_main(self, mock_send):
        import notify

        mock_send.return_value = True
        rc = notify.main(["MyTitle", "MyMessage"])
        self.assertEqual(rc, 0)
        mock_send.assert_called_once_with("MyTitle", "MyMessage")


if __name__ == "__main__":
    unittest.main()
