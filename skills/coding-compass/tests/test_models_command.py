"""Tests for 'agy-task models' CLI subcommand."""

import io
import os
from pathlib import Path
import sys
import unittest
from unittest import mock

os.environ["CODING_COMPASS_TEST"] = "1"
os.environ.setdefault("AGY_TASK_BRIEF_CHECK", "0")
for _v in ("AGY_TASK_RUN_ID", "AGY_TASK_RUNS_DIR"):
    os.environ.pop(_v, None)

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
from agy_task import agent_config, cli  # noqa: E402


class ModelsCommandTest(unittest.TestCase):
    def test_models_subcommand_output(self):
        parser = cli.build_parser()
        parser.parse_args(["models"])
        cfg = agent_config.load_agent_config()

        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            cli.main(["models"])

        output = buf.getvalue()
        # Header or columns should be present
        self.assertIn("agent", output.lower())
        self.assertIn("model", output.lower())
        self.assertIn("role", output.lower())
        self.assertIn("effort", output.lower())
        self.assertIn("channel", output.lower())

        # Every configured agent, model, and role is printed from agents.json
        for agent_name, agent_info in cfg["agents"].items():
            self.assertIn(agent_name, output)
            for model_name, model_info in agent_info["models"].items():
                self.assertIn(model_name, output)
                self.assertIn(model_info["role"], output)

        reviewer_agent, reviewer_model = cfg["roles"]["reviewer"].split("/", 1)
        self.assertIn(cfg["agents"][reviewer_agent]["models"][reviewer_model]["role"], output)

    def test_roles_subcommand_output(self):
        import json
        cfg = agent_config.load_agent_config()

        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            cli.main(["roles"])
        output = buf.getvalue()
        for role_name in cfg["roles"]:
            self.assertIn(role_name, output)
        self.assertIn("5x opencode/relay/deepseek-v4.1-flash-1214", output)
        round1_line = next(
            line for line in output.splitlines()
            if line.split()[0] == "round1_reviewers"
        )
        self.assertIn("2x opencode/relay/deepseek-v4.1-flash-1214, 1x codex/gpt-6.2-sol", round1_line)
        self.assertIn("2x opencode/relay/deepseek-v4.1-flash-1214", output)
        self.assertNotIn("2x codex/gpt-6.2-sol", output)
        roundtable_line = next(
            line for line in output.splitlines()
            if line.startswith("roundtable") and not line.startswith("roundtable_optional")
        )
        self.assertIn("5x opencode/relay/deepseek-v4.1-flash-1214", roundtable_line)
        self.assertIn("codex/gpt-6.2-sol, codex/gpt-6.1-sol", output)
        self.assertIn(f"max_parallel_tickets: {cfg.get('max_parallel_tickets', 5)}", output)
        table = output.split("Note:", 1)[0]
        self.assertIn("codex/gpt-6.2-sol -> codex/gpt-6.1-sol; agy/gemini-4-neon-high -> ", table)
        non_backup_rows = "\n".join(
            ln for ln in table.splitlines()
            if not ln.startswith(("strong_models", "fallback_reviewers", "fallback_architecture_reviewers", "seat_fallbacks", "card_writer_fallbacks"))
        )
        self.assertNotIn("codex/gpt-6.1-sol", non_backup_rows)

        sf_buf = io.StringIO()
        with mock.patch("sys.stdout", sf_buf):
            cli.main(["roles", "--role", "seat_fallbacks"])
        self.assertEqual(sf_buf.getvalue().splitlines(), [
            "codex/gpt-6.2-sol -> codex/gpt-6.1-sol",
            "agy/gemini-4-neon-high -> ",
        ])

        role_buf = io.StringIO()
        with mock.patch("sys.stdout", role_buf):
            cli.main(["roles", "--role", "round1_reviewers"])
        self.assertEqual(role_buf.getvalue().splitlines(), cfg["roles"]["round1_reviewers"])

        json_buf = io.StringIO()
        with mock.patch("sys.stdout", json_buf):
            cli.main(["roles", "--json"])
        self.assertEqual(json.loads(json_buf.getvalue()), cfg["roles"])

        baseline = Path(__file__).resolve().parent / "fixtures" / "model_baseline" / "roles.stdout.json"
        baseline_buf = io.StringIO()
        with mock.patch("sys.stdout", baseline_buf):
            cli.main(["roles", "--json"])
        self.assertEqual(baseline_buf.getvalue().encode("utf-8"), baseline.read_bytes())

        note_buf = io.StringIO()
        with mock.patch("sys.stdout", note_buf):
            cli.main(["roles"])
        self.assertNotIn("Note:", note_buf.getvalue())

    def test_models_output_includes_capabilities_without_private_values(self):
        cfg = agent_config.load_agent_config()
        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            cli.main(["models"])
        output = buf.getvalue()
        for header in ("review_class",):
            self.assertIn(header, output)
        for agent_name, agent_info in cfg["agents"].items():
            for model_name, model_info in agent_info["models"].items():
                self.assertIn(str(model_info["review_class"]), output)
        for model_info in cfg["agents"]["agy"]["models"].values():
            if model_info.get("account"):
                self.assertNotIn(model_info["account"], output)
        for tool_info in cfg.get("connections", {}).values():
            for value in tool_info.values():
                if isinstance(value, str) and value:
                    self.assertNotIn(value, output)


if __name__ == "__main__":
    unittest.main()
