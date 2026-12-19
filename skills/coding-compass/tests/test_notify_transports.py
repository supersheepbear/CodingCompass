"""Desktop and ntfy transports: Linux desktop gating and offline ntfy publishing."""

import io
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import notify  # noqa: E402
import platform_desktop  # noqa: E402


class TestNtfy(unittest.TestCase):
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_ntfy_"))
        self.topic_file = self.temp_dir / "ntfy-topic"
        self.topic_file.write_text("unit-test-topic\n", encoding="utf-8")

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_missing_topic_skips_silently(self):
        sent = []
        with mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            ok = notify.send_ntfy(
                "t", "m", topic_file=self.temp_dir / "missing",
                sender=lambda request, timeout: sent.append(request) or 200,
            )
        self.assertFalse(ok)
        self.assertEqual(sent, [])
        self.assertEqual(err.getvalue(), "")

    def test_unreadable_topic_skips_silently(self):
        broken = self.temp_dir / "broken-topic"
        broken.write_bytes(b"\xff\xfe\x00")
        with mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            ok = notify.send_ntfy("t", "m", topic_file=broken)
        self.assertFalse(ok)
        self.assertEqual(err.getvalue(), "")

    def test_publishes_json_body_to_ntfy_root(self):
        sent = []
        ok = notify.send_ntfy(
            "标题", "任务 run-1 SUCCESS", topic_file=self.topic_file,
            sender=lambda request, timeout: sent.append((request, timeout)) or 200,
        )
        self.assertTrue(ok)
        request, timeout = sent[0]
        self.assertEqual(timeout, notify.TIMEOUT_SECONDS)
        self.assertEqual(request.full_url, "https://ntfy.sh/")
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(request.get_header("Content-type"), "application/json; charset=utf-8")
        raw = request.data.decode("utf-8")
        self.assertEqual(json.loads(raw), {
            "topic": "unit-test-topic",
            "title": "标题",
            "message": "任务 run-1 SUCCESS",
        })
        self.assertIn("标题", raw)

    def test_http_error_warns_without_the_topic(self):
        with mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            ok = notify.send_ntfy(
                "t", "m", topic_file=self.topic_file,
                sender=lambda request, timeout: 500,
            )
        self.assertFalse(ok)
        self.assertIn("HTTP 500", err.getvalue())
        self.assertNotIn("unit-test-topic", err.getvalue())

    def test_network_error_warns_and_never_raises(self):
        def broken(request, timeout):
            raise OSError("network down")

        with mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            ok = notify.send_ntfy("t", "m", topic_file=self.topic_file, sender=broken)
        self.assertFalse(ok)
        self.assertIn("network down", err.getvalue())
        self.assertNotIn("unit-test-topic", err.getvalue())

    def test_worker_event_does_not_publish_but_supervisor_push_does(self):
        from agy_task.notify import notify_needs_approval

        seen = []
        with mock.patch.object(platform_desktop, "notify", return_value=True) as desktop, \
                mock.patch.dict(os.environ, {"AGY_TASK_NOTIFY": "1"}, clear=True), \
                mock.patch("notify.send_ntfy") as phone:
            ok = notify_needs_approval("run-1", self.temp_dir, runs_dir=self.temp_dir)
            self.assertTrue(ok)
            desktop.assert_called_once_with(
                "需要你批准", "run-1",
                app_id=notify.APP_ID, timeout=notify.TIMEOUT_SECONDS,
            )
            phone.assert_not_called()

        ok = notify.send_phone_notification(
            "要你拍板", "两条路选一条", topic_file=self.topic_file,
            sender=lambda request, timeout: seen.append(request) or 200,
        )
        self.assertTrue(ok)
        raw = seen[0].data.decode("utf-8")
        self.assertEqual(json.loads(raw), {
            "topic": "unit-test-topic",
            "title": "要你拍板",
            "message": "两条路选一条",
        })

    def test_supervisor_push_missing_topic_skips_silently(self):
        sent = []
        with mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            ok = notify.send_phone_notification(
                "t", "m", topic_file=self.temp_dir / "missing",
                sender=lambda request, timeout: sent.append(request) or 200,
            )
        self.assertFalse(ok)
        self.assertEqual(sent, [])
        self.assertEqual(err.getvalue(), "")

    def test_supervisor_push_network_error_warns_and_never_raises(self):
        def broken(request, timeout):
            raise OSError("network down")

        with mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            ok = notify.send_phone_notification(
                "t", "m", topic_file=self.topic_file, sender=broken
            )
        self.assertFalse(ok)
        self.assertIn("network down", err.getvalue())
        self.assertNotIn("unit-test-topic", err.getvalue())

    def test_default_topic_uses_local_notify_path(self):
        home = self.temp_dir / "home"
        config_dir = home / ".config" / "compass"
        config_dir.mkdir(parents=True)
        (config_dir / "local.json").write_text(json.dumps({
            "schema_version": 1,
            "notify": {"topic_file": "~/topic.txt"},
        }), encoding="utf-8")
        (home / "topic.txt").write_text("local-topic\n", encoding="utf-8")
        with mock.patch.dict(os.environ, {"HOME": str(home)}, clear=False):
            self.assertEqual(notify.read_ntfy_topic(), "local-topic")

    def test_bad_local_notify_section_warns_and_returns_none(self):
        home = self.temp_dir / "home-bad"
        config_dir = home / ".config" / "compass"
        config_dir.mkdir(parents=True)
        (config_dir / "local.json").write_text(json.dumps({
            "schema_version": 1,
            "notify": {"topic_file": "relative/topic.txt"},
        }), encoding="utf-8")
        sent = []
        with mock.patch.dict(os.environ, {"HOME": str(home)}, clear=False), \
                mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            ok = notify.send_ntfy("t", "m", sender=lambda request, timeout: sent.append(request) or 200)
        self.assertFalse(ok)
        self.assertEqual(sent, [])
        self.assertIn("local notify configuration unusable", err.getvalue())


if __name__ == "__main__":
    unittest.main()
