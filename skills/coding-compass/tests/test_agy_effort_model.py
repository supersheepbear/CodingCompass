"""agy rejects --model gemini-3.8-flash-high with --effort medium; the backend picks the matching model id."""

from helpers import slow
from pathlib import Path
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from agy_task.backends.agy import AgyBackend, model_for_effort  # noqa: E402
from agy_task.cli import build_parser
from agy_task.spawn import cmd_spawn


class TestAgyEffortModel(unittest.TestCase):
    @slow
    def test_model_effort_precedes_every_tier_including_empty(self):
        for tier in ("轻", "标准", "高级"):
            for effort in ("medium", "high", ""):
                with self.subTest(tier=tier, effort=effort):
                    self._check_spawn_effort({"effort": effort}, tier, effort)

    def test_only_missing_effort_uses_tier_default(self):
        for tier, expected in (("轻", "medium"), ("标准", "high"), ("高级", "high")):
            with self.subTest(tier=tier):
                self._check_spawn_effort({}, tier, expected)

    def _check_spawn_effort(self, model_info, tier, expected):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            brief = root / "brief.md"
            brief.write_text("test prompt", encoding="utf-8")
            config = root / "agents.json"
            from model_config_fixtures import build_model_config
            cfg = build_model_config()
            cfg["roles"]["worker"] = "agy/fake-model"
            cfg["agents"]["agy"]["models"]["fake-model"] = {
                "channel": "test", "role": "worker", "bench": "test",
                "task_roles": ["worker", "worker_hard", "investigation"], "review_class": "none",
                "review_identity": None, "executor_note_roles": [], "network": False,
                "account_tier": "cheap", "anonymous_tokens": [], **model_info,
            }
            config.write_text(json.dumps(cfg), encoding="utf-8")
            args = build_parser().parse_args([
                "spawn", "--id", "effort-test", "--title", "effort test", "--brief", str(brief), "--cwd", td,
                "--runs-dir", str(root / "runs"), "--why", "test effort", "--tier", tier,
                "--no-brief-check", "--no-reply-contract", "--no-account-check", "--no-guard",
                "--foreground",
            ])
            with mock.patch.dict(os.environ, AGY_TASK_AGENTS_CONFIG=str(config)), \
                 mock.patch("agy_task.spawn.enforce_ticket_rule", return_value=([], None)), \
                 mock.patch("agy_task.spawn.create_new_ticket_if_requested"), \
                 mock.patch("agy_task.spawn.record_decision"), \
                 mock.patch("agy_task.accounts.AccountLock"), \
                 mock.patch("agy_task.concurrency.check_spawn_concurrency", return_value=(True, "")), \
                 mock.patch("agy_task.spawn.run_headless_agy", return_value=0) as run:
                with self.assertRaises(SystemExit) as exc:
                    cmd_spawn(args)
                self.assertEqual(exc.exception.code, 0)
            self.assertEqual(run.call_args.kwargs["effort"], expected)
            data = json.loads((root / "runs/effort-test/run.json").read_text(encoding="utf-8"))
            self.assertEqual(data["effort"], expected)
            with mock.patch("agy_task.backends.agy._locate_agy_cmd", return_value=["fake-agy"]):
                cmd = AgyBackend().build_cmd("p", None, None, None, "fake-model", expected, root, root, root)
            if expected:
                self.assertEqual(cmd[cmd.index("--effort") + 1], expected)
            else:
                self.assertNotIn("--effort", cmd)

    def test_suffix_follows_effort(self):
        self.assertEqual(model_for_effort("gemini-3.8-flash-high", "medium"), "gemini-3.8-flash-medium")
        self.assertEqual(model_for_effort("gemini-3.8-flash-high", "high"), "gemini-3.8-flash-high")
        self.assertEqual(model_for_effort("claude-sonnet-4-6", "medium"), "claude-sonnet-4-6")
        self.assertEqual(model_for_effort("gemini-3.8-flash-high", None), "gemini-3.8-flash-high")

    def test_build_cmd_uses_matching_model(self):
        tmp = Path(".")
        cmd = AgyBackend().build_cmd("p", None, None, None, "gemini-3.8-flash-high", "medium", tmp, tmp, tmp)
        self.assertEqual(cmd[cmd.index("--model") + 1], "gemini-3.8-flash-medium")
        self.assertEqual(cmd[cmd.index("--effort") + 1], "medium")


class ExplicitModelGuardTest(unittest.TestCase):
    def test_backend_refuses_missing_model(self):
        from agy_task import runner
        backend = runner.get_backend("agy")
        with self.assertRaises(ValueError):
            backend.build_cmd("p", None, None, None, None, None, Path("."), Path("."), Path("."))


if __name__ == "__main__":
    unittest.main()
