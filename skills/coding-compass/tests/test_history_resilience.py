"""A malformed worker must not prevent other history from loading (#86)."""
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
from run_history.index import build_history
from run_history.stream_parsers import parse_pi_stream


class TestHistoryResilience(unittest.TestCase):
    def test_pi_read_string_structured_content(self):
        event = {
            "type": "tool_execution_end", "toolName": "read",
            "result": {"content": [{"type": "text", "text": "synthetic file text"}],
                       "structuredContent": "synthetic file text"},
            "isError": False,
        }
        with tempfile.TemporaryDirectory() as tmp:
            stream = Path(tmp) / "stream.ndjson"
            stream.write_text(json.dumps(event) + "\n", encoding="utf-8")
            steps, commands, errors = parse_pi_stream(stream)
        self.assertEqual(len(steps), 1)
        self.assertEqual(steps[0]["tool_name"], "read")
        self.assertEqual(steps[0]["state"], "DONE")
        self.assertIsNone(steps[0]["error"])
        self.assertEqual(errors, [])
        self.assertEqual(commands, [])

    def test_broken_detail_stream_does_not_hide_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runs = root / "runs"
            for run_id in ("broken", "healthy"):
                run = runs / run_id
                turn = run / "turns" / "001"
                turn.mkdir(parents=True)
                (run / "run.json").write_text(json.dumps({
                    "run_id": run_id, "agent": "pi", "latest_status": "SUCCESS",
                }), encoding="utf-8")
                (turn / "result.json").write_text(json.dumps({"status": "SUCCESS"}), encoding="utf-8")
                event = {"type": "tool_execution_end", "toolName": "read",
                         "result": {"structuredContent": {}}, "isError": False}
                if run_id == "broken":
                    event["durationMs"] = "invalid duration"
                (turn / "stream.ndjson").write_text(json.dumps(event) + "\n", encoding="utf-8")
            history = build_history(runs, root / "projects")
            self.assertEqual(set(history["runs"]), {"healthy", "broken"})
            self.assertEqual(set(history["sessions"]["unlinked"]["run_ids"]), {"healthy", "broken"})
