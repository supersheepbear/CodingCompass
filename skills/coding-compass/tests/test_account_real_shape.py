"""Account spreading against the real `aswap list/status --json` shape (no "managed" key, usage windows)."""
import os
import sys
import unittest
import tempfile
from types import SimpleNamespace
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
from agy_task import account_pin as pin, accounts  # noqa: E402
from helpers_aswap import enable_aswap_config, with_model_pins

STATUS = {"email": "a@x", "managed": True, "activeAccountNumber": 1,
          "runningInstances": [{"accountNumber": 1, "account": "a@x [a]"}]}
LIST = {"accounts": [
    {"number": 1, "email": "a@x", "alias": "a", "usageStatus": "ok", "usage": {"w": {"usedPct": 0.0}}},
    {"number": 2, "email": "b@x", "alias": "b", "usageStatus": "ok", "usage": {"w": {"usedPct": 60.0}}},
    {"number": 3, "email": "c@x", "alias": "c", "usageStatus": "ok", "usage": {"w": {"usedPct": 10.0}}},
    {"number": 4, "email": "d@x", "alias": "d", "usageStatus": "exhausted", "usage": {"w": {"usedPct": 0.0}}},
]}


class RealShapeTest(unittest.TestCase):
    def test_picks_unused_account_with_most_quota(self):
        with tempfile.TemporaryDirectory() as temp:
            env = {"AGY_TASK_ASWAP": "fake-aswap",
                   "AGY_TASK_AGENTS_CONFIG": str(enable_aswap_config(Path(temp)))}
            with mock.patch.dict(os.environ, env), \
                mock.patch.object(pin, "os", SimpleNamespace(name="posix", environ=os.environ)), \
                mock.patch.object(accounts, "get_aswap_cmd", return_value=["fake"]), \
                mock.patch.object(accounts, "query_aswap_status", return_value=(True, STATUS, "")), \
                mock.patch.object(accounts, "query_aswap_list", return_value=(True, {"accounts": with_model_pins(LIST["accounts"])}, "")), \
                mock.patch.object(accounts, "perform_aswap_switch", return_value=(True, "c@x")) as sw:
                ok, email = accounts.check_account_preflight(runs_dir=Path(temp))
            self.assertTrue(ok)
            self.assertEqual(email, "c@x")  # a is in use, d is exhausted, c has more quota than b
            sw.assert_not_called()  # Linux launches with aswap run --no-failover instead of a global switch


if __name__ == "__main__":
    unittest.main()
