"""Account preflight diagnostics: unusable statuses vs. all accounts at the running limit.

Behaviour is entered through the public `agy_task.check_account_preflight`. Internal
access is limited to `agy_task.accounts`, only to replace the aswap CLI boundary
(`get_aswap_cmd`, `query_aswap_status`, `query_aswap_list`); no internal helper is called directly.
"""

import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
from agy_task import check_account_preflight  # noqa: E402
from agy_task import accounts as aswap_boundary  # noqa: E402
from helpers_aswap import with_model_pins
from model_config_fixtures import build_model_config


class AccountStatusMessageTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.runs_dir = Path(self._tmp.name)
        self._orig_env = os.environ.copy()
        cfg = build_model_config()
        cfg["agents"]["agy"]["max_per_account"] = 6
        config_path = self.runs_dir / "agents.json"
        config_path.write_text(json.dumps(cfg), encoding="utf-8")
        os.environ["AGY_TASK_AGENTS_CONFIG"] = str(config_path)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._orig_env)
        self._tmp.cleanup()

    def _error(self, rows, running_instances):
        payload = {
            "email": "a",
            "managed": True,
            "accounts": with_model_pins(rows),
            "runningInstances": running_instances,
        }
        stderr = io.StringIO()
        with (
            mock.patch.dict(os.environ, {"AGY_TASK_ASWAP": "fake-aswap"}),
            mock.patch.object(aswap_boundary, "get_aswap_cmd", return_value=["fake"]),
            mock.patch.object(
                aswap_boundary, "query_aswap_status", return_value=(True, payload, "")
            ),
            mock.patch.object(aswap_boundary, "query_aswap_list", return_value=(True, payload, "")),
            redirect_stderr(stderr),
        ):
            result = check_account_preflight(runs_dir=self.runs_dir)
        self.assertEqual(result, (False, "unknown"))
        return stderr.getvalue()

    def test_unusable_statuses_report_refresh_instead_of_running_limit(self):
        message = self._error(
            [
                {"email": "a", "managed": True, "usageStatus": "token_expired"},
                {"email": "b", "managed": True, "usageStatus": "no_login"},
            ],
            [],
        )
        self.assertIn("2 agy account(s) not usable", message)
        self.assertIn("token_expired", message)
        self.assertIn("no_login", message)
        self.assertIn("aswap refresh", message)
        self.assertIn("sign in with agy", message)
        self.assertIn("aswap add", message)
        self.assertLess(message.index("sign in with agy"), message.index("aswap add"))
        self.assertNotIn("reached the limit", message)

    def test_all_usable_accounts_busy_reports_running_limit(self):
        message = self._error(
            [{"email": "a", "managed": True, "usageStatus": "ok"}], ["a"] * 6
        )
        self.assertIn(
            "All accounts have reached the limit of 6 running runs per account",
            message,
        )
        self.assertNotIn("not usable", message)

    def test_mixed_unusable_and_busy_reports_both_counts(self):
        message = self._error(
            [
                {"email": "a", "managed": True, "usageStatus": "token_expired"},
                {"email": "b", "managed": True, "usageStatus": "ok"},
            ],
            ["b"] * 6,
        )
        self.assertIn("1 agy account(s) not usable (status: token_expired)", message)
        self.assertIn("1 account(s) at the limit of 6 running runs per account", message)
        self.assertIn("aswap refresh", message)


if __name__ == "__main__":
    unittest.main()
