"""Public resume must refuse before publishing a conflicting conversation's next turn."""
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
from unittest import mock
from types import SimpleNamespace

import test_account_pin as fixtures
from agy_task import cli, spawn, account_pin, fallback
from agy_task.backends.agy import AgyBackend


class PublicResumeAccountTest(fixtures.PinFixture):
    def setUp(self):
        super().setUp()
        self.run = self.runs / "legacy"
        turn = self.run / "turns" / "001"
        turn.mkdir(parents=True)
        self.path = self.run / "run.json"
        self.saved = {"agent": "agy", "model": "free", "account": "paid@x",
                      "conversation_id": "kept", "turn_count": 1, "latest_status": "SUCCESS",
                      "cwd": str(self.root), "group": "smoke"}
        self.path.write_text(json.dumps(self.saved, indent=3) + "\n", encoding="utf-8")
        payload = json.dumps({"status": "SUCCESS", "exit_code": 0,
                              "conversation_id": "kept", "response": "original successful reply"})
        (turn / "result.json").write_text(payload, encoding="utf-8")
        (self.run / "result.json").write_text(payload, encoding="utf-8")
        (self.run / "approval_request.json").write_text("keep me", encoding="utf-8")

    def args(self, *flags):
        return cli.build_parser().parse_args([
            "resume", "--id", "legacy", "--runs-dir", str(self.runs),
            "--brief", "continue work", "--why", "test public resume", "--no-guard",
            "--foreground", *flags])

    def assert_original_receipt(self):
        receipt = subprocess.run([sys.executable, str(Path(fixtures.__file__).parents[1] /
                                 "scripts" / "agy-task.py"), "receipt", "--id", "legacy",
                                 "--runs-dir", str(self.runs), "--response"],
                                 capture_output=True, encoding="utf-8", env=dict(os.environ, PYTHONIOENCODING="utf-8"))
        self.assertEqual(receipt.returncode, 0, receipt.stderr)
        self.assertIn("original successful reply", receipt.stdout)

    def test_public_resume_conflict_preserves_bytes_turns_status_and_receipt(self):
        for model, account in (("free", "paid@x"), ("paid", "free@x")):
            self.saved.update(model=model, account=account)
            self.path.write_text(json.dumps(self.saved, indent=3) + "\n", encoding="utf-8")
            before = self.path.read_bytes()
            with self.subTest(model=model), contextlib.redirect_stderr(io.StringIO()), \
                    mock.patch.object(spawn, "run_headless_agy") as execute, \
                    mock.patch.object(spawn, "record_decision") as record:
                with self.assertRaises(SystemExit) as raised:
                    cli.cmd_resume(self.args())
                self.assertEqual(raised.exception.code, 2)
                execute.assert_not_called()
                record.assert_not_called()
            self.assertEqual(self.path.read_bytes(), before)
            saved = json.loads(self.path.read_text(encoding="utf-8"))
            self.assertEqual((saved["latest_status"], saved["turn_count"]), ("SUCCESS", 1))
            panel = subprocess.run([sys.executable, str(Path(fixtures.__file__).parents[1] /
                                  "scripts" / "agy-task.py"), "status", "--id", "legacy",
                                  "--runs-dir", str(self.runs)], capture_output=True, encoding="utf-8",
                                  env=dict(os.environ, PYTHONIOENCODING="utf-8"))
            self.assertEqual(panel.returncode, 0, panel.stderr)
            self.assertIn("SUCCESS", panel.stdout)
            self.assertNotIn("RUNNING", panel.stdout)
            self.assertEqual([p.name for p in (self.run / "turns").iterdir()], ["001"])
            self.assertTrue((self.run / "approval_request.json").exists())
            self.assert_original_receipt()

    def test_unavailable_or_unknown_resume_also_refuses_without_publishing(self):
        for account in ("unknown", "missing@x"):
            self.saved["account"] = account
            self.path.write_text(json.dumps(self.saved), encoding="utf-8")
            before = self.path.read_bytes()
            with self.subTest(account=account), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as raised:
                    cli.cmd_resume(self.args())
                self.assertEqual(raised.exception.code, 2)
            self.assertEqual(self.path.read_bytes(), before)
            self.assertFalse((self.run / "turns/002").exists())

    def test_bypass_is_preserved_and_only_runner_publishes_the_turn(self):
        before = self.path.read_bytes()
        def execute(**kwargs):
            self.assertEqual(self.path.read_bytes(), before)
            self.assertFalse((self.run / "turns/002").exists())
            self.assertTrue(kwargs["no_account_check"])
            return 0
        with mock.patch.object(spawn, "run_headless_agy", side_effect=execute), \
                mock.patch.object(spawn, "record_decision"):
            with self.assertRaises(SystemExit) as raised:
                cli.cmd_resume(self.args("--no-account-check"))
            self.assertEqual(raised.exception.code, 0)

    def test_runner_rechecks_before_publication_if_rules_change_after_precheck(self):
        self.saved["account"] = "free@x"
        self.path.write_text(json.dumps(self.saved), encoding="utf-8")
        before = self.path.read_bytes()
        real_runner = spawn.run_headless_agy
        def changed(**kwargs):
            self.cfg["agents"]["agy"]["models"]["free"]["account"] = "paid"
            self.cfg_save()
            return real_runner(**kwargs)
        with mock.patch.object(spawn, "run_headless_agy", side_effect=changed), \
                mock.patch.object(spawn, "record_decision"), \
                contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as raised:
                cli.cmd_resume(self.args())
            self.assertEqual(raised.exception.code, 2)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertFalse((self.run / "turns/002").exists())
        self.assert_original_receipt()

    def test_quota_failover_checks_candidate_before_route_write_or_new_turn(self):
        self.saved["account"] = "free@x"
        self.path.write_text(json.dumps(self.saved), encoding="utf-8")
        before = self.path.read_bytes()
        self.state["accounts"][2]["usageStatus"] = "exhausted"
        self.state_save()
        with mock.patch.object(account_pin, "save_route") as publish, \
                mock.patch.object(fallback, "_notify_quota"), contextlib.redirect_stderr(io.StringIO()):
            retry, *_ = fallback.handle_quota_exhaustion(
                "legacy", self.run, self.runs, self.run / "turns/001", 1, "agy", "free",
                self.saved, {}, AgyBackend(), current_account="free@x", current_cid="kept",
                run_json_path=self.path)
        self.assertFalse(retry)
        publish.assert_not_called()
        self.assertEqual(self.path.read_bytes(), before)
        self.assertFalse((self.run / "turns/002").exists())

    def switched_route_then_public_resume(self, interrupt):
        self.saved.update(account="free@x")
        self.path.write_text(json.dumps(self.saved), encoding="utf-8")
        original_result = (self.run / "result.json").read_bytes()
        save = account_pin.save_route

        def publish_then_interrupt(*args):
            save(*args)
            raise KeyboardInterrupt()

        with mock.patch.object(fallback, "sys", SimpleNamespace(
                platform="linux", stderr=sys.stderr, modules=sys.modules)), \
                mock.patch.object(account_pin, "os", SimpleNamespace(name="posix")):
            kwargs = dict(current_account="free@x", current_cid="kept", run_json_path=self.path)
            if interrupt:
                with mock.patch.object(account_pin, "save_route", side_effect=publish_then_interrupt):
                    with self.assertRaises(KeyboardInterrupt):
                        fallback.handle_quota_exhaustion(
                            "legacy", self.run, self.runs, self.run / "turns/001", 1,
                            "agy", "free", self.saved, {}, AgyBackend(), **kwargs)
            else:
                self.assertTrue(fallback.handle_quota_exhaustion(
                    "legacy", self.run, self.runs, self.run / "turns/001", 1,
                    "agy", "free", self.saved, {}, AgyBackend(), **kwargs)[0])
                self.state["accounts"][2]["usageStatus"] = "expired"
                self.state_save()
                # The retry loop passes its newly selected B to this real preflight
                # before publishing turn 002. Its refusal leaves A's result in place.
                ok, reason = account_pin.prepare_account(
                    "free", self.runs, "legacy", self.path, None, selected="other@x")
                self.assertFalse(ok)
                self.assertIn("expired", reason)
                self.state["accounts"][2]["usageStatus"] = "ok"
                self.state_save()
        saved = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(saved["account"], "other@x")
        self.assertIsNone(saved["conversation_id"])
        with mock.patch.object(spawn, "run_headless_agy") as execute, \
                contextlib.redirect_stderr(io.StringIO()) as stderr:
            with self.assertRaises(SystemExit) as raised:
                cli.cmd_resume(self.args())
            self.assertEqual(raised.exception.code, 1)
            self.assertIn("conversation_id not found", stderr.getvalue())
            execute.assert_not_called()
        self.assertEqual((self.run / "result.json").read_bytes(), original_result)
        self.assertFalse((self.run / "turns/002").exists())

    def test_public_resume_does_not_resurrect_cid_after_switch_interrupt(self):
        self.switched_route_then_public_resume(interrupt=True)

    def test_public_resume_does_not_resurrect_cid_after_switch_precheck_refusal(self):
        self.switched_route_then_public_resume(interrupt=False)

    def test_legacy_result_cid_requires_matching_account_and_backend(self):
        self.saved.pop("conversation_id")
        self.saved["account"] = "free@x"
        self.path.write_text(json.dumps(self.saved), encoding="utf-8")
        for identity, allowed in (({"agent": "agy", "account": "free@x"}, True),
                                  ({"backend": "agy", "account": "free@x"}, True),
                                  ({"agent": "agy", "account": "other@x"}, False),
                                  ({"agent": "codex", "account": "free@x"}, False), ({}, False)):
            with self.subTest(identity=identity), mock.patch.object(spawn, "run_headless_agy", return_value=0) as execute, \
                    mock.patch.object(spawn, "record_decision"), contextlib.redirect_stderr(io.StringIO()):
                (self.run / "result.json").write_text(json.dumps({"conversation_id": "kept", **identity}), encoding="utf-8")
                with self.assertRaises(SystemExit) as raised:
                    cli.cmd_resume(self.args("--no-account-check"))
                self.assertEqual(raised.exception.code, 0 if allowed else 1)
                if allowed:
                    self.assertEqual(execute.call_args.kwargs["resume_cid"], "kept")
                else:
                    execute.assert_not_called()
