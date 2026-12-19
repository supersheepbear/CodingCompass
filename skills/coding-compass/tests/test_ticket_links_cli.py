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
    from .helpers import spawn_cmd, slow
except ImportError:
    from helpers import spawn_cmd, slow


@slow
class TestTicketLinksCli(unittest.TestCase):
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_ticket_links_cli_"))
        self.runs_dir = self.temp_dir / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.workspace = self.temp_dir / "workspace"
        self.workspace.mkdir(parents=True, exist_ok=True)

        self.fake_agy = self.temp_dir / "fake_agy.py"
        self.fake_agy.write_text(
            '''import sys
import json
import os

args = sys.argv[1:]
conv_id = "conv-fake-ticket-cli-1"
for i, arg in enumerate(args):
    if arg == "--conversation" and i + 1 < len(args):
        conv_id = args[i + 1]

prompt = ""
if "-p" in args:
    p_idx = args.index("-p")
    if p_idx + 1 < len(args):
        prompt = args[p_idx + 1]

print(json.dumps({"event": "init", "conversation_id": conv_id}))
print(json.dumps({
    "event": "result",
    "result": {
        "conversation_id": conv_id,
        "status": "SUCCESS",
        "response": f"Reply to: {prompt[:20]}",
        "duration_seconds": 0.1,
        "num_turns": 1,
        "usage": {"total_tokens": 10}
    }
}))
sys.exit(0)
''',
            encoding="utf-8",
        )

        self.orig_env = os.environ.copy()
        # Chinese run titles require the child writer and pipe reader to agree.
        os.environ["PYTHONIOENCODING"] = "utf-8"
        os.environ["AGY_BIN"] = str(self.fake_agy)
        os.environ.pop("AGY_TASK_RUN_ID", None)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.orig_env)
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_cli_spawn_resume_status_history_e2e(self):
        """End-to-end CLI verification using python agy-task.py subprocess calls."""
        brief_file = self.workspace / "e2e_brief.md"
        brief_file.write_text("E2E ticket task", encoding="utf-8")

        # 1. Spawn with two tickets
        spawn_argv = spawn_cmd(
            id='cli-ticket-e2e',
            brief=brief_file,
            cwd=self.workspace,
            runs_dir=self.runs_dir,
            ticket=['owner/repo#1', 'owner/repo#2'],
            why='e2e spawn tickets',
            no_guard=True,
        )
        res = subprocess.run(spawn_argv, capture_output=True, text=True, encoding="utf-8", env=os.environ)
        self.assertEqual(res.returncode, 0, f"Spawn failed: {res.stderr}")

        run_json_path = self.runs_dir / "cli-ticket-e2e" / "run.json"
        data_spawn = json.loads(run_json_path.read_text(encoding="utf-8"))
        self.assertEqual(
            data_spawn["ticket_links"],
            [
                {"repo": "owner/repo", "number": 1, "source": "explicit"},
                {"repo": "owner/repo", "number": 2, "source": "explicit"},
            ],
        )

        # 2. Status shows both tickets
        status_cmd = [
            sys.executable,
            str(SCRIPTS_DIR / "agy-task.py"),
            "status",
            "--id",
            "cli-ticket-e2e",
            "--runs-dir",
            str(self.runs_dir),
        ]
        res_status = subprocess.run(status_cmd, capture_output=True, text=True, encoding="utf-8", env=os.environ)
        self.assertEqual(res_status.returncode, 0)
        self.assertIn("tickets: owner/repo#1, owner/repo#2", res_status.stdout)

        # 3. Resume once
        resume_cmd = [
            sys.executable,
            str(SCRIPTS_DIR / "agy-task.py"),
            "resume",
            "--id",
            "cli-ticket-e2e",
            "--prompt",
            "Resume follow up",
            "--runs-dir",
            str(self.runs_dir),
            "--why",
            "e2e resume tickets",
            "--no-guard",
            "--foreground",
        ]
        res_resume = subprocess.run(resume_cmd, capture_output=True, text=True, encoding="utf-8", env=os.environ)
        self.assertEqual(res_resume.returncode, 0, f"Resume failed: {res_resume.stderr}")

        data_resume = json.loads(run_json_path.read_text(encoding="utf-8"))
        self.assertEqual(data_resume["turn_count"], 2)
        self.assertEqual(data_resume["ticket_links"], data_spawn["ticket_links"])

        # 4. History CLI shows tickets
        hist_text_cmd = [
            sys.executable,
            str(SCRIPTS_DIR / "agy-task.py"),
            "history",
            "--id",
            "cli-ticket-e2e",
            "--runs-dir",
            str(self.runs_dir),
        ]
        res_hist_text = subprocess.run(hist_text_cmd, capture_output=True, text=True, encoding="utf-8", env=os.environ)
        self.assertEqual(res_hist_text.returncode, 0)
        self.assertIn("Tickets: owner/repo#1, owner/repo#2", res_hist_text.stdout)

        hist_json_cmd = [
            sys.executable,
            str(SCRIPTS_DIR / "agy-task.py"),
            "history",
            "--id",
            "cli-ticket-e2e",
            "--runs-dir",
            str(self.runs_dir),
            "--format",
            "json",
        ]
        res_hist_json = subprocess.run(hist_json_cmd, capture_output=True, text=True, encoding="utf-8", env=os.environ)
        self.assertEqual(res_hist_json.returncode, 0)
        data_hist = json.loads(res_hist_json.stdout)
        self.assertEqual(data_hist["ticket_links"], data_spawn["ticket_links"])


if __name__ == "__main__":
    unittest.main()
