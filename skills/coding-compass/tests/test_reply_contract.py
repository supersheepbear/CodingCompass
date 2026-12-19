import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ["CODING_COMPASS_TEST"] = "1"

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import importlib.util
spec = importlib.util.spec_from_file_location("agy_task", SCRIPTS_DIR / "agy-task.py")
agy_task = importlib.util.module_from_spec(spec)
spec.loader.exec_module(agy_task)

AGY_TASK_PY = SCRIPTS_DIR / "agy-task.py"
REPLY_CONTRACT_PATH = Path(__file__).resolve().parent.parent / "references" / "reply-contract.md"
WORKER_HEADER_PATH = Path(__file__).resolve().parent.parent / "references" / "worker-brief-header.md"
REVIEW_VERDICT_PATH = Path(__file__).resolve().parent.parent / "references" / "review-verdict.md"
SUMMARY_VERDICT_CLAUSE = (
    "In review replies that carry a `VERDICT:` line, put this section before that line; "
    "the `VERDICT:` line must be the last line of the whole reply."
)

try:
    from .helpers import spawn_cmd, slow
except ImportError:
    from helpers import spawn_cmd, slow


class TestReviewVerdictRule(unittest.TestCase):
    def test_review_brief_gets_the_rule_exactly_once(self):
        rule = agy_task.get_review_verdict_rule()
        text = agy_task.append_review_verdict("Worker brief", "review")
        self.assertEqual(text.count(rule), 1)
        self.assertTrue(text.strip().endswith(rule))
        self.assertEqual(agy_task.append_review_verdict(text, "review").count(rule), 1)

    def test_non_review_brief_has_no_rule(self):
        for group in (None, "worker", "smoke", "batch"):
            with self.subTest(group=group):
                text = agy_task.append_review_verdict("Worker brief", group)
                self.assertNotIn("VERDICT:", text)

    def test_rule_matches_reference_file(self):
        self.assertTrue(REVIEW_VERDICT_PATH.is_file(), f"Missing {REVIEW_VERDICT_PATH}")
        rule = agy_task.get_review_verdict_rule()
        self.assertEqual(rule, REVIEW_VERDICT_PATH.read_text(encoding="utf-8").strip())
        self.assertNotIn("实验约束", rule)

    def test_verdict_mention_in_body_does_not_skip_appending_rule(self):
        rule = agy_task.get_review_verdict_rule()
        text = "Previous result was VERDICT: PASS.\n\n## Goal\nReview it."
        result = agy_task.append_review_verdict(text, "review")
        self.assertEqual(result.count(rule), 1)
        self.assertTrue(result.rstrip().endswith(rule))

    def test_review_continuation_gets_rule_path_instead_of_full_text(self):
        from agy_task import briefs
        rule = agy_task.get_review_verdict_rule()
        path = briefs.get_review_verdict_path().as_posix()
        text = agy_task.append_review_verdict("Resume brief", "review", continuation=True)
        self.assertIn(path, text)
        self.assertNotIn(rule, text)
        self.assertEqual(agy_task.append_review_verdict(text, "review", continuation=True), text)
        self.assertNotIn(path, agy_task.append_review_verdict(
            "Other brief", "worker", continuation=True))

    def test_missing_reference_raises_instead_of_using_fallback(self):
        from agy_task import briefs
        fake = Path(tempfile.mkdtemp(prefix="test_missing_verdict_")) / "scripts" / "agy_task" / "briefs.py"
        with mock.patch.object(briefs, "__file__", str(fake)):
            with self.assertRaises(FileNotFoundError) as caught:
                briefs.get_review_verdict_rule()
        self.assertIn("review-verdict.md", str(caught.exception))


class TestHumanSpeakNote(unittest.TestCase):
    def _pr_writer_target(self):
        from agy_task.agent_config import load_agent_config

        return load_agent_config()["roles"]["pr_writer"].split("/", 1)

    def test_pr_writer_gets_the_body_exactly_once(self):
        agent, model = self._pr_writer_target()
        note = agy_task.get_human_speak_note()
        self.assertTrue(agy_task.is_pr_writer(agent, model))
        text = agy_task.append_human_speak_note("Brief", agent, model)
        self.assertEqual(text.count(note), 1)
        self.assertTrue(text.strip().endswith(note))
        self.assertEqual(
            agy_task.append_human_speak_note(text, agent, model).count(note), 1
        )

    def test_deepseek_and_sol_get_no_body(self):
        note = agy_task.get_human_speak_note()
        for agent, model in (
            ("opencode", "relay/deepseek-v4.1-flash-eco"),
            ("codex", "gpt-6.1-sol"),
        ):
            with self.subTest(agent=agent, model=model):
                text = agy_task.append_human_speak_note("Brief", agent, model)
                self.assertNotIn(note, text)
                self.assertFalse(agy_task.is_pr_writer(agent, model))

    def test_switch_off_skips_the_body(self):
        from agy_task.briefs import append_brief_tail

        agent, model = self._pr_writer_target()
        note = agy_task.get_human_speak_note()
        self.assertNotIn(note, agy_task.append_human_speak_note("Brief", agent, model, skip=True))
        self.assertNotIn(note, append_brief_tail(
            "Brief", agent=agent, model=model, group=None, human_speak_note=False
        ))

    def test_missing_reference_raises_instead_of_using_fallback(self):
        from agy_task import briefs

        fake = Path(tempfile.mkdtemp(prefix="test_missing_human_speak_")) / "scripts" / "agy_task" / "briefs.py"
        with mock.patch.object(briefs, "__file__", str(fake)):
            with self.assertRaises(FileNotFoundError) as caught:
                briefs.get_human_speak_note()
        self.assertIn("human-speak", str(caught.exception))


class TestPrBodyNote(unittest.TestCase):
    def _pr_writer_target(self):
        from agy_task.agent_config import load_agent_config

        return load_agent_config()["roles"]["pr_writer"].split("/", 1)

    def test_switch_off_and_non_pr_writer_get_no_template(self):
        from agy_task.briefs import (
            append_brief_tail,
            append_human_speak_note,
            get_pr_body_note,
        )

        agent, model = self._pr_writer_target()
        note = get_pr_body_note()
        self.assertNotIn(note, append_human_speak_note("Brief", agent, model, skip=True))
        self.assertNotIn(note, append_brief_tail(
            "Brief", agent=agent, model=model, group=None, human_speak_note=False
        ))
        for other_agent, other_model in (
            ("opencode", "relay/deepseek-v4.1-flash-eco"),
            ("codex", "gpt-6.1-sol"),
        ):
            with self.subTest(agent=other_agent, model=other_model):
                text = append_human_speak_note("Brief", other_agent, other_model)
                self.assertNotIn(note, text)
                self.assertNotIn("## 大白话", text)

    def test_strip_removes_template_and_rebuild_adds_it_back_once(self):
        from agy_task.briefs import (
            append_brief_tail,
            get_pr_body_note,
            strip_brief_tail_notes,
        )

        agent, model = self._pr_writer_target()
        note = get_pr_body_note()
        brief = append_brief_tail("Brief", agent=agent, model=model, group=None)
        stripped = strip_brief_tail_notes(brief)
        self.assertNotIn(note, stripped)
        self.assertNotIn(agy_task.get_human_speak_note(), stripped)
        rebuilt = append_brief_tail(
            stripped, agent="opencode", model="relay/deepseek-v4.1-flash-eco", group=None
        )
        self.assertNotIn(note, rebuilt)
        again = append_brief_tail(stripped, agent=agent, model=model, group=None)
        self.assertEqual(again.count(note), 1)
        self.assertEqual(again.count(agy_task.get_human_speak_note()), 1)

    def test_note_claims_match_what_the_publish_check_rejects(self):
        from agy_task.briefs import get_pr_body_note
        from agy_task.ship_checks import check_pr_body

        note = get_pr_body_note()
        self.assertNotIn("空小节", note)
        for section in ("大白话", "证据", "合并风险"):
            self.assertIn(f"`{section}`", note)
        body = (
            "## 大白话\n有内容\n## 概要\n## 证据\n有内容\n"
            "## 合并风险\n单向门；影响范围：无\n## 给 AI 的细节\n\nCloses #70\nRefs #62\n"
        )
        ok, message = check_pr_body(body, "62", ["70"])
        self.assertTrue(ok, message)
        broken = body.replace("## 大白话\n有内容", "## 大白话\n")
        ok, message = check_pr_body(broken, "62", ["70"])
        self.assertFalse(ok)
        self.assertIn("大白话", message)

    def test_no_human_speak_help_mentions_the_template(self):
        env = os.environ.copy()
        for subcommand in ("spawn", "resume"):
            with self.subTest(subcommand=subcommand):
                result = subprocess.run(
                    [sys.executable, str(AGY_TASK_PY), subcommand, "--help"],
                    capture_output=True,
                    text=True,
                    env=env,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                help_text = " ".join(result.stdout.split())
                self.assertIn("human-speak body and PR body template", help_text)

class TestReplyContract(unittest.TestCase):
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_reply_contract_"))
        self.runs_dir = self.temp_dir / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.workspace = self.temp_dir / "workspace"
        self.workspace.mkdir(parents=True, exist_ok=True)

        self.fake_agy = self.temp_dir / "fake_agy.py"
        self.fake_agy.write_text(
            '''import sys, json
args = sys.argv[1:]
conv_id = "conv-fake-reply-contract"
for i, arg in enumerate(args):
    if arg == "--conversation" and i + 1 < len(args):
        conv_id = args[i + 1]

print(json.dumps({"event": "init", "conversation_id": conv_id}))
print(json.dumps({
    "event": "result",
    "result": {
        "conversation_id": conv_id,
        "status": "SUCCESS",
        "response": "Done",
        "duration_seconds": 0.1,
        "num_turns": 1,
        "usage": {"total_tokens": 5}
    }
}))
sys.exit(0)
''',
            encoding="utf-8",
        )
        from model_config_fixtures import build_model_config

        self.orig_env = os.environ.copy()
        config = build_model_config()
        config["roles"]["reviewer"] = "agy/model-a"
        config["roles"]["round1_reviewers"] = ["agy/model-a"]
        self.config_path = self.temp_dir / "agents.json"
        self.config_path.write_text(json.dumps(config, ensure_ascii=False), encoding="utf-8")
        os.environ["AGY_TASK_AGENTS_CONFIG"] = str(self.config_path)
        os.environ["AGY_BIN"] = str(self.fake_agy)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.orig_env)
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_reply_contract_file_exists_and_content(self):
        """references/reply-contract.md must exist and contain the reply contract headings."""
        self.assertTrue(REPLY_CONTRACT_PATH.is_file(), f"Missing {REPLY_CONTRACT_PATH}")
        content = REPLY_CONTRACT_PATH.read_text(encoding="utf-8")
        self.assertIn("Reply contract:", content)
        self.assertIn("First reply line MUST be a scope lock:", content)
        self.assertIn("## Receipt", content)
        self.assertIn("## Summary for humans", content)
        self.assertIn(SUMMARY_VERDICT_CLAUSE, content)
        self.assertLess(content.index("## Summary for humans"), content.index("## Receipt"))
        self.assertIn("fixed 10-line block", content)

    def test_get_reply_contract_helper(self):
        """get_reply_contract() in briefs returns the reply contract text."""
        contract = agy_task.get_reply_contract()
        self.assertIn("Reply contract:", contract)
        self.assertIn("## Receipt", contract)
        self.assertIn("## Summary for humans", contract)
        self.assertIn(SUMMARY_VERDICT_CLAUSE, contract)

    def test_resume_brief_contains_reply_contract(self):
        """resume appends the reply contract to brief.md by default."""
        brief_file = self.workspace / "brief.md"
        brief_file.write_text(
            "Initial brief\n\n## Goal\nInit\n## Current state\nReady\n## Completion criteria\n- Done\n## Validation\nbreadth: smallest\n",
            encoding="utf-8",
        )
        # Spawn turn 1
        res_spawn = subprocess.run(
            spawn_cmd(
                id='worker-rc-1',
                brief=brief_file,
                cwd=self.workspace,
                runs_dir=self.runs_dir,
                why='testing spawn',
                group='smoke',
            ),
            capture_output=True, text=True,
        )
        self.assertEqual(res_spawn.returncode, 0, f"spawn failed: {res_spawn.stderr}")

        # Resume turn 2 without header or options
        res_resume = subprocess.run(
            [sys.executable, str(AGY_TASK_PY), "resume", "--id", "worker-rc-1", "--brief", "Fix the bug",
             "--runs-dir", str(self.runs_dir), "--why", "testing resume", "--foreground"],
            capture_output=True, text=True,
        )
        self.assertEqual(res_resume.returncode, 0, f"resume failed: {res_resume.stderr}")
        t2_brief = (self.runs_dir / "worker-rc-1" / "turns" / "002" / "brief.md").read_text(encoding="utf-8")
        self.assertIn("Fix the bug", t2_brief)
        self.assertIn("Reply contract:", t2_brief)
        self.assertIn("## Receipt", t2_brief)
        self.assertIn("## Summary for humans", t2_brief)

    def test_resume_no_reply_contract_omits_it(self):
        """resume with --no-reply-contract omits the reply contract."""
        brief_file = self.workspace / "brief.md"
        brief_file.write_text(
            "Initial brief\n\n## Goal\nInit\n## Current state\nReady\n## Completion criteria\n- Done\n## Validation\nbreadth: smallest\n",
            encoding="utf-8",
        )
        subprocess.run(
            spawn_cmd(
                id='worker-rc-2',
                brief=brief_file,
                cwd=self.workspace,
                runs_dir=self.runs_dir,
                why='testing spawn',
                group='smoke',
            ),
            check=True,
        )

        res_resume = subprocess.run(
            [sys.executable, str(AGY_TASK_PY), "resume", "--id", "worker-rc-2", "--brief", "Fix the bug",
             "--runs-dir", str(self.runs_dir), "--no-reply-contract", "--why", "testing resume",
             "--foreground"],
            capture_output=True, text=True,
        )
        self.assertEqual(res_resume.returncode, 0, f"resume failed: {res_resume.stderr}")
        t2_brief = (self.runs_dir / "worker-rc-2" / "turns" / "002" / "brief.md").read_text(encoding="utf-8")
        self.assertIn("Fix the bug", t2_brief)
        self.assertNotIn("Reply contract:", t2_brief)

    def test_spawn_without_header_appends_reply_contract(self):
        """spawn without --brief-header appends reply contract to brief.md."""
        brief_file = self.workspace / "brief.md"
        brief_file.write_text(
            "Hand-written brief\n\n## Goal\nTest\n## Current state\nClean\n## Completion criteria\n- Done\n## Validation\nbreadth: smallest\n",
            encoding="utf-8",
        )
        res_spawn = subprocess.run(
            spawn_cmd(
                id='worker-rc-3',
                brief=brief_file,
                cwd=self.workspace,
                runs_dir=self.runs_dir,
                why='testing spawn',
                group='smoke',
            ),
            capture_output=True, text=True,
        )
        self.assertEqual(res_spawn.returncode, 0, f"spawn failed: {res_spawn.stderr}")
        t1_brief = (self.runs_dir / "worker-rc-3" / "turns" / "001" / "brief.md").read_text(encoding="utf-8")
        self.assertIn("Hand-written brief", t1_brief)
        self.assertIn("Reply contract:", t1_brief)
        self.assertIn("## Receipt", t1_brief)
        self.assertIn("## Summary for humans", t1_brief)

    def test_spawn_with_header_does_not_duplicate_reply_contract(self):
        """spawn with --brief-header does not duplicate reply contract in brief.md."""
        header_file = self.workspace / "custom_header.md"
        header_file.write_text(
            "HEADER prefix\n\nReply contract:\n1. First reply line MUST be a scope lock:\n## Receipt\n## Summary for humans\n",
            encoding="utf-8",
        )
        brief_file = self.workspace / "brief.md"
        brief_file.write_text(
            "Body\n\n## Goal\nTest\n## Current state\nClean\n## Completion criteria\n- Done\n## Validation\nbreadth: smallest\n",
            encoding="utf-8",
        )
        res_spawn = subprocess.run(
            spawn_cmd(
                id='worker-rc-4',
                brief=brief_file,
                cwd=self.workspace,
                runs_dir=self.runs_dir,
                brief_header=header_file,
                why='testing spawn',
                group='smoke',
            ),
            capture_output=True, text=True,
        )
        self.assertEqual(res_spawn.returncode, 0, f"spawn failed: {res_spawn.stderr}")
        t1_brief = (self.runs_dir / "worker-rc-4" / "turns" / "001" / "brief.md").read_text(encoding="utf-8")
        # Ensure 'Reply contract:' appears exactly once!
        self.assertEqual(t1_brief.count("Reply contract:"), 1)

    def _spawn_with_group(self, run_id, group, **extra):
        brief_file = self.workspace / "brief.md"
        brief_file.write_text(
            "Task body\n\n## Goal\nTask\n## Current state\nReady\n## Completion criteria\n- Done\n## Validation\nbreadth: smallest\n",
            encoding="utf-8",
        )
        res = subprocess.run(
            spawn_cmd(id=run_id, brief=brief_file, cwd=self.workspace, runs_dir=self.runs_dir,
                      why="group brief rule", group=group, **extra),
            capture_output=True, text=True,
        )
        self.assertEqual(res.returncode, 0, f"spawn failed: {res.stderr}")
        return (self.runs_dir / run_id / "turns" / "001" / "brief.md").read_text(encoding="utf-8")

    def test_spawn_review_brief_contains_verdict_rule_once(self):
        content = self._spawn_with_group(
            "worker-verdict-review", "review", ticket="owner/repo#10", review="1/1",
            model="model-a")
        self.assertEqual(content.count(agy_task.get_review_verdict_rule()), 1)

    def test_review_brief_summary_guidance_precedes_final_verdict(self):
        content = self._spawn_with_group(
            "worker-summary-order", "review", ticket="owner/repo#10", review="1/1",
            model="model-a")
        self.assertIn(SUMMARY_VERDICT_CLAUSE, content)
        summary_at = content.index("## Summary for humans")
        verdict_rule_at = content.index(
            "End every review reply with exactly one final line"
        )
        self.assertLess(summary_at, verdict_rule_at)

    def test_spawn_non_review_brief_omits_verdict_rule(self):
        content = self._spawn_with_group("worker-verdict-smoke", "smoke")
        self.assertNotIn(agy_task.get_review_verdict_rule(), content)
        self.assertNotIn("VERDICT:", content.replace(SUMMARY_VERDICT_CLAUSE, ""))

    def test_spawn_pr_writer_attaches_human_speak_once(self):
        content = self._spawn_with_group(
            "worker-human-speak-on", "docs", ticket="owner/repo#10", title="docs note")
        self.assertEqual(content.count(agy_task.get_human_speak_note()), 1)

    def test_spawn_no_human_speak_note_switch_wins(self):
        content = self._spawn_with_group(
            "worker-human-speak-off", "docs", ticket="owner/repo#10", title="docs off",
            no_human_speak_note=True,
        )
        self.assertNotIn(agy_task.get_human_speak_note(), content)


if __name__ == "__main__":
    unittest.main()
