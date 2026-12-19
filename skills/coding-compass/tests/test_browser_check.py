import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

try:
    from .helpers import slow
except ImportError:
    from helpers import slow

import browser_check


class TestBrowserCheckRefusal(unittest.TestCase):
    @slow
    def test_refuse_when_coding_compass_test_set_without_allow_flag(self):
        env = dict(os.environ)
        env["CODING_COMPASS_TEST"] = "1"
        proc = subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "browser_check.py"), "http://localhost:8000"],
            capture_output=True,
            text=True,
            env=env,
        )
        self.assertEqual(proc.returncode, 3)
        self.assertIn("CODING_COMPASS_TEST", proc.stderr + proc.stdout)

    def test_refuse_via_main_exit_code(self):
        old_val = os.environ.get("CODING_COMPASS_TEST")
        try:
            os.environ["CODING_COMPASS_TEST"] = "1"
            code = browser_check.main(["http://localhost:8000"])
            self.assertEqual(code, 3)
        finally:
            if old_val is None:
                os.environ.pop("CODING_COMPASS_TEST", None)
            else:
                os.environ["CODING_COMPASS_TEST"] = old_val


class TestStepValidation(unittest.TestCase):
    def test_valid_steps(self):
        valid = [
            {"click": "#btn"},
            {"type": ["#inp", "test text"]},
            {"key": "Enter"},
            {"wait": 1.5},
            {"wait": 2},
            {"wait_for": ".item"},
            {"hover": ".dropdown"},
            {"eval": "document.title", "as": "title"},
            {"count": "li.item", "as": "item_count"},
        ]
        parsed = browser_check.validate_steps(valid)
        self.assertEqual(len(parsed), 9)

    def test_invalid_steps_raises(self):
        invalids = [
            "not a list",
            [{"unknown": 1}],
            [{"click": 123}],
            [{"type": "#inp"}],
            [{"type": ["#inp"]}],
            [{"type": [123, "text"]}],
            [{"wait": "one"}],
            [{"wait": -1}],
            [{"wait_for": 123}],
            [{"hover": 123}],
            [{"eval": "1+1"}],  # missing 'as'
            [{"eval": "1+1", "as": 123}],
            [{"count": ".item"}],  # missing 'as'
            [{"count": 123, "as": "cnt"}],
        ]
        for inv in invalids:
            with self.subTest(inv=inv):
                with self.assertRaises(ValueError):
                    browser_check.validate_steps(inv)

    def test_load_steps_from_file_and_string(self):
        temp_dir = tempfile.mkdtemp()
        try:
            steps_file = Path(temp_dir) / "steps.json"
            steps_file.write_text(json.dumps([{"click": "#submit"}]), encoding="utf-8")
            steps = browser_check.load_steps(str(steps_file))
            self.assertEqual(steps, [{"click": "#submit"}])

            # Also support direct JSON string
            steps_from_str = browser_check.load_steps('[{"wait": 0.5}]')
            self.assertEqual(steps_from_str, [{"wait": 0.5}])
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)


class TestReportShapingAndExitCode(unittest.TestCase):
    def test_clean_report_passes(self):
        rep = browser_check.build_report(
            url="http://localhost:8000/app",
            console_errors=[],
            page_errors=[],
            external_requests=[],
            facts={"count": 5},
            steps=[{"step": {"click": "#btn"}, "ok": True, "error": None}],
            duration_s=1.23,
        )
        self.assertEqual(rep["url"], "http://localhost:8000/app")
        self.assertTrue(rep["ok"])
        self.assertEqual(rep["console_errors"], [])
        self.assertEqual(rep["page_errors"], [])
        self.assertEqual(rep["external_requests"], [])
        self.assertEqual(rep["facts"], {"count": 5})
        self.assertEqual(len(rep["steps"]), 1)
        self.assertEqual(rep["duration_s"], 1.23)
        self.assertEqual(browser_check.get_exit_code(rep), 0)

    def test_console_error_fails(self):
        rep = browser_check.build_report(
            url="http://localhost:8000",
            console_errors=["Uncaught TypeError in bundle.js"],
            page_errors=[],
            external_requests=[],
            facts={},
            steps=[],
            duration_s=0.5,
        )
        self.assertFalse(rep["ok"])
        self.assertEqual(browser_check.get_exit_code(rep), 1)

    def test_page_error_fails(self):
        rep = browser_check.build_report(
            url="http://localhost:8000",
            console_errors=[],
            page_errors=["Error: crash"],
            external_requests=[],
            facts={},
            steps=[],
            duration_s=0.5,
        )
        self.assertFalse(rep["ok"])
        self.assertEqual(browser_check.get_exit_code(rep), 1)

    def test_external_request_fails(self):
        rep = browser_check.build_report(
            url="http://localhost:8000",
            console_errors=[],
            page_errors=[],
            external_requests=["https://fonts.googleapis.com/css"],
            facts={},
            steps=[],
            duration_s=0.5,
        )
        self.assertFalse(rep["ok"])
        self.assertEqual(browser_check.get_exit_code(rep), 1)

    def test_failed_step_fails(self):
        rep = browser_check.build_report(
            url="http://localhost:8000",
            console_errors=[],
            page_errors=[],
            external_requests=[],
            facts={},
            steps=[{"step": {"click": "#missing"}, "ok": False, "error": "Element not found"}],
            duration_s=0.5,
        )
        self.assertFalse(rep["ok"])
        self.assertEqual(browser_check.get_exit_code(rep), 1)


import http.server
import threading


class TestBrowserIntegration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Serve a tiny page in a local background thread
        cls.html_content = b"""<!DOCTYPE html>
<html>
<head><title>Test Page</title></head>
<body>
  <button id="test-btn" onclick="document.getElementById('status').innerText = 'Clicked!'; console.error('Simulated UI Error');">Click Me</button>
  <div id="status">Ready</div>
  <ul id="list">
    <li class="item">1</li>
    <li class="item">2</li>
    <li class="item">3</li>
  </ul>
</body>
</html>"""

        class TinyHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(TestBrowserIntegration.html_content)))
                self.end_headers()
                self.wfile.write(TestBrowserIntegration.html_content)

            def log_message(self, format, *args):
                pass

        cls.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), TinyHandler)
        cls.port = cls.httpd.server_address[1]
        cls.server_thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.server_thread.start()

    @classmethod
    def tearDownClass(cls):
        try:
            cls.httpd.shutdown()
            cls.httpd.server_close()
        except Exception:
            pass

    @slow
    def test_browser_check_slow_run(self):
        browser_bin = browser_check.find_browser()
        if not browser_bin:
            self.skipTest("No Chrome or Edge found")

        steps = [
            {"click": "#test-btn"},
            {"count": "li.item", "as": "item_count"},
            {"eval": "document.getElementById('status').innerText", "as": "status_text"},
        ]
        temp_dir = tempfile.mkdtemp()
        try:
            steps_file = Path(temp_dir) / "steps.json"
            steps_file.write_text(json.dumps(steps), encoding="utf-8")

            proc = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "browser_check.py"),
                    f"http://127.0.0.1:{self.port}/",
                    "--steps",
                    str(steps_file),
                    "--allow-in-tests",
                    "--timeout",
                    "15",
                    "--verbose",
                ],
                capture_output=True,
                text=True,
            )
            # Exit code should be 1 because of the simulated console error
            self.assertEqual(proc.returncode, 1, msg=f"stdout: {proc.stdout}\nstderr: {proc.stderr}")
            report = json.loads(proc.stdout)
            self.assertFalse(report["ok"])
            self.assertEqual(report["facts"]["item_count"], 3)
            self.assertEqual(report["facts"]["status_text"], "Clicked!")
            self.assertTrue(any("Simulated UI Error" in err for err in report["console_errors"]))
            self.assertEqual(len(report["steps"]), 3)
            self.assertTrue(all(s["ok"] for s in report["steps"]))
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
