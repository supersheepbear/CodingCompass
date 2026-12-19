"""Structured quota diagnostics must survive run --no-failover without reading prose."""
import json
import os

from test_account_pin import PinFixture
import test_account_pin_batch5 as routing
from agy_task import accounts


class StructuredQuotaTest(PinFixture):
    run_case = routing.NoFailoverRoutingTest.run_case

    def worker(self, payload, exit_code):
        script = self.root / "agy.py"
        script.write_text(
            "import json, sys\n"
            "model = sys.argv[sys.argv.index('--model') + 1]\n"
            f"payload = {payload!r} if model == 'paid' else {{'status': 'SUCCESS', 'response': 'done'}}\n"
            "print(json.dumps({'event': 'result', 'result': payload}))\n"
            f"sys.exit({exit_code} if model == 'paid' else 0)\n", encoding="utf-8")
        os.environ["AGY_BIN"] = str(script)

    def test_structured_quota_error_with_stale_ok_cache_enters_fallback(self):
        for diagnostic in ({"error": "quota exceeded"},
                           {"error_details": {"message": "quota exceeded"}},
                           {"error_details": {"code": "RESOURCE_EXHAUSTED"}},
                           {"errors": [{"message": "429 quota exhausted"}]}):
            with self.subTest(diagnostic=diagnostic):
                self.worker({"status": "ERROR", **diagnostic}, 1)
                code, path = self.run_case("paid")
                self.assertEqual(code, 0)
                saved = json.loads((path / "run.json").read_text(encoding="utf-8"))
                self.assertEqual(saved["quota_fallbacks"][0]["to_model"], "free")
                self.assertEqual((path / "turns/001/stderr.txt").read_text(), "")
                self.assertTrue(all(row["usageStatus"] == "ok" for row in
                                    json.loads(self.state_path.read_text())["accounts"]))
                self.assertTrue(accounts.is_quota_exhausted("ERROR", 1, result_payload=diagnostic))

    def test_assistant_quota_prose_and_successful_stale_error_never_fallback(self):
        for payload, exit_code in (({"status": "SUCCESS", "response": "quota exceeded: RESOURCE_EXHAUSTED 429"}, 0),
                                   ({"status": "ERROR", "response": "quota exceeded"}, 1),
                                   ({"status": "ERROR", "error": "quota exceeded"}, 0),
                                   ({"status": "ERROR", "error_details": {"message": "HTTP 429 network error"}}, 1)):
            with self.subTest(payload=payload, exit_code=exit_code):
                self.worker(payload, exit_code)
                code, path = self.run_case("paid")
                self.assertEqual(code, exit_code)
                saved = json.loads((path / "run.json").read_text(encoding="utf-8"))
                self.assertFalse(saved.get("quota_fallbacks"))
                self.assertFalse((path / "turns/002").exists())
