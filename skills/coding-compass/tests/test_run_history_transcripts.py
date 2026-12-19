
from helpers import slow
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path

# Add scripts dir to sys.path
SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
import sys
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import run_history


class TestRunHistoryTranscripts(unittest.TestCase):
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_rh_transcripts_"))
        self.runs_dir = self.temp_dir / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.claude_dir = self.temp_dir / "claude_projects"
        self.claude_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    @slow
    def test_transcript_parsing_and_human_filtering(self):
        # Create a supervisor session transcript in claude_dir
        proj_dir = self.claude_dir / "C--Projects-WebApp"
        proj_dir.mkdir(parents=True)
        session_id = "session-abc-123"
        transcript_file = proj_dir / f"{session_id}.jsonl"

        lines = [
            # Custom title (first)
            json.dumps({"type": "custom-title", "customTitle": "Initial Title", "sessionId": session_id}),
            # Human message 1: valid string
            json.dumps({
                "type": "user",
                "sessionId": session_id,
                "cwd": "C:/Projects/WebApp",
                "timestamp": "2026-10-17T01:00:00Z",
                "message": {"role": "user", "content": "Hello supervisor, please check the app."}
            }),
            # Filtered user message: isMeta = True
            json.dumps({
                "type": "user",
                "sessionId": session_id,
                "isMeta": True,
                "timestamp": "2026-10-17T01:01:00Z",
                "message": {"role": "user", "content": "Meta message"}
            }),
            # Filtered user message: toolUseResult present
            json.dumps({
                "type": "user",
                "sessionId": session_id,
                "toolUseResult": {"status": "ok"},
                "timestamp": "2026-10-17T01:02:00Z",
                "message": {"role": "user", "content": "Tool result message"}
            }),
            # Filtered user message: tool_result block in content list
            json.dumps({
                "type": "user",
                "sessionId": session_id,
                "timestamp": "2026-10-17T01:03:00Z",
                "message": {"role": "user", "content": [{"type": "tool_result", "content": "file contents"}]}
            }),
            # Filtered user message: starts with <command-
            json.dumps({
                "type": "user",
                "sessionId": session_id,
                "timestamp": "2026-10-17T01:04:00Z",
                "message": {"role": "user", "content": "<command-run>ls</command-run>"}
            }),
            # Filtered user message: starts with <system-reminder>
            json.dumps({
                "type": "user",
                "sessionId": session_id,
                "timestamp": "2026-10-17T01:05:00Z",
                "message": {"role": "user", "content": "<system-reminder>Remember to check rules</system-reminder>"}
            }),
            # Assistant message: thinking + tool_use + text
            json.dumps({
                "type": "assistant",
                "sessionId": session_id,
                "timestamp": "2026-10-17T01:06:00Z",
                "message": {
                    "content": [
                        {"type": "thinking", "text": "Deep thinking hidden from model"},
                        {"type": "tool_use", "name": "run_command", "input": {"cmd": "dir"}},
                        {"type": "text", "text": "I will delegate this to a worker run."}
                    ]
                }
            }),
            # Custom title (updated later)
            json.dumps({"type": "custom-title", "customTitle": "Final Super Title", "sessionId": session_id}),
            # Human message 2: valid text blocks
            json.dumps({
                "type": "user",
                "sessionId": session_id,
                "cwd": "C:/Projects/WebApp",
                "timestamp": "2026-10-17T01:10:00Z",
                "message": {"role": "user", "content": [{"type": "text", "text": "Great, let me know the result."}]}
            }),
        ]
        transcript_file.write_text("\n".join(lines), encoding="utf-8")

        # Also create a session that NEVER started a worker run (should be excluded)
        other_session_id = "session-no-worker"
        (proj_dir / f"{other_session_id}.jsonl").write_text(json.dumps({
            "type": "user",
            "sessionId": other_session_id,
            "cwd": "C:/Projects/WebApp",
            "timestamp": "2026-10-17T01:00:00Z",
            "message": {"role": "user", "content": "A lonely session"}
        }), encoding="utf-8")

        # Worker run linking to session_id
        run_folder = self.runs_dir / "worker-linked-1"
        run_folder.mkdir()
        (run_folder / "run.json").write_text(json.dumps({
            "run_id": "worker-linked-1",
            "title": "Linked Worker",
            "parent_session_id": session_id,
            "created_at": "2026-10-17T01:07:00Z",
            "latest_status": "SUCCESS"
        }), encoding="utf-8")

        model = run_history.build_history(self.runs_dir, self.claude_dir)

        # Ensure session-no-worker is NOT in sessions
        self.assertNotIn(other_session_id, model["sessions"])
        self.assertIn(session_id, model["sessions"])

        session = model["sessions"][session_id]
        self.assertEqual(session["id"], session_id)
        self.assertEqual(session["title"], "Final Super Title")
        self.assertEqual(session["project"], "C:/Projects/WebApp")



class TestSessionTitleFallback(unittest.TestCase):
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_rh_titles_"))
        self.proj_dir = self.temp_dir / "proj"
        self.proj_dir.mkdir(parents=True)

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def _parse(self, session_id, records):
        transcript_file = self.proj_dir / f"{session_id}.jsonl"
        transcript_file.write_text(
            "\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8"
        )
        return run_history.parse_claude_transcript(transcript_file)

    def test_ai_title_used_when_no_custom_title(self):
        data = self._parse("sess-ai", [
            {"type": "ai-title", "aiTitle": "SampleProject 6.3.3.2 路线图"},
        ])
        self.assertEqual(data["title"], "SampleProject 6.3.3.2 路线图")

    def test_custom_title_after_ai_title_wins(self):
        data = self._parse("sess-ai-then-custom", [
            {"type": "ai-title", "aiTitle": "AI Title"},
            {"type": "custom-title", "customTitle": "Custom Title"},
        ])
        self.assertEqual(data["title"], "Custom Title")

    def test_ai_title_after_custom_title_does_not_override(self):
        data = self._parse("sess-custom-then-ai", [
            {"type": "custom-title", "customTitle": "Custom Title"},
            {"type": "ai-title", "aiTitle": "AI Title"},
        ])
        self.assertEqual(data["title"], "Custom Title")

    def test_uuid_fallback_when_no_titles(self):
        data = self._parse("sess-uuid", [
            {"type": "user", "message": {"role": "user", "content": "hi"}},
        ])
        self.assertEqual(data["title"], "sess-uuid")

    def test_malformed_ai_title_ignored(self):
        data = self._parse("sess-bad-ai", [
            {"type": "ai-title", "aiTitle": 123},
            {"type": "ai-title"},
            {"type": "ai-title", "aiTitle": ""},
        ])
        self.assertEqual(data["title"], "sess-bad-ai")


if __name__ == "__main__":
    unittest.main()
