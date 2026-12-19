"""DeepSeek briefs carry the intern note on spawn and resume; other models do not."""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ["CODING_COMPASS_TEST"] = "1"

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

try:
    from .helpers import slow
except ImportError:
    from helpers import slow

from agy_task import build_parser, cmd_resume, cmd_spawn
from agy_task.briefs import (
    get_deepseek_intern_note,
    get_review_verdict_path,
    get_review_verdict_rule,
    is_deepseek_worker,
)
from agy_task.spawn_checks import prepare_spawn

OPENCODE_DEEPSEEK = ("opencode", "relay/deepseek-v4.1-flash-eco")
DEEPSEEK = ("commandcode", "deepseek/deepseek-v4.1-flash")
HYDROGEN = ("agy", "gemini-4-hydrogen-high")
SOL = ("codex", "gpt-6.1-sol")
BRIEF = (
    "## Goal\nFix dispatch\n## Why\nAvoid wasted runs\n"
    "## Current state\nBaseline: 1e0e60d\n## Completion criteria\n- Done\n"
    "## Validation\nbreadth: smallest\n"
)


class TestInternNotePredicate(unittest.TestCase):
    def test_only_opencode_and_commandcode_deepseek_count(self):
        self.assertTrue(is_deepseek_worker("opencode", "relay/deepseek-v4.1-flash-eco"))
        self.assertTrue(is_deepseek_worker(*DEEPSEEK))
        self.assertTrue(is_deepseek_worker("commandcode", "deepseek/other"))
        for agent, model in (HYDROGEN, SOL, ("agy", "deepseek-like"), ("pi", "deepseek-relay/deepseek-v4.1-flash"), ("", "")):
            with self.subTest(agent=agent, model=model):
                self.assertFalse(is_deepseek_worker(agent, model))

    def test_note_matches_reference_file(self):
        path = Path(__file__).resolve().parents[1] / "references" / "deepseek-intern.md"
        self.assertTrue(path.is_file(), f"Missing {path}")
        self.assertEqual(get_deepseek_intern_note(), path.read_text(encoding="utf-8").strip())

    def test_group_labels_follow_ruling_30(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            brief = root / "brief.md"
            brief.write_text(BRIEF, encoding="utf-8")

            def prepared(*extra):
                return prepare_spawn(build_parser().parse_args([
                    "spawn", "--id", "group-case", "--brief", str(brief),
                    "--cwd", str(root), "--why", "group label test", *extra,
                ]))

            self.assertEqual(prepared("--agent", "agy", "--group", "core-features").task_role, "pr_writer")
            self.assertEqual(prepared("--agent", "agy", "--group", "smoke").task_role, "smoke")
            self.assertEqual(prepared("--agent", "agy", "--group", "smoke",
                                      "--task-role", "worker").task_role, "worker")
            self.assertEqual(
                prepared("--agent", "opencode", "--model", "relay/deepseek-v4.1-flash-1214",
                         "--group", "core-features").task_role,
                "worker",
            )
            self.assertEqual(
                prepared("--agent", "opencode", "--model", "relay/deepseek-v4.1-flash-1214",
                         "--group", "review").task_role,
                "pre_reviewer",
            )

    def test_unknown_group_with_ambiguous_target_still_refuses(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            brief = root / "brief.md"
            brief.write_text(BRIEF, encoding="utf-8")
            prepared = prepare_spawn(build_parser().parse_args([
                "spawn", "--id", "ambiguous-case", "--brief", str(brief),
                "--cwd", str(root), "--why", "ambiguous group test",
                "--agent", "agy", "--model", "gemini-3.8-flash-high",
                "--group", "core-features",
            ]))
            self.assertTrue(any("ambiguous task_role" in error for error in prepared.errors))

    def test_deepseek_review_spawn_attaches_critical_thinking_prompt_and_intern_note(self):
        rule = get_review_verdict_rule()
        note = get_deepseek_intern_note()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            brief = root / "brief.md"
            brief.write_text(BRIEF + "## Approved decisions\nnone\n", encoding="utf-8")
            for agent, model in (OPENCODE_DEEPSEEK, DEEPSEEK):
                with self.subTest(agent=agent, model=model):
                    args = build_parser().parse_args([
                        "spawn", "--id", f"rv-{agent}", "--brief", str(brief),
                        "--cwd", str(root), "--why", "deepseek review prompt test",
                        "--group", "review", "--task-role", "pre_reviewer",
                        "--ticket", "owner/repo#373", "--agent", agent, "--model", model,
                    ])
                    prepared = prepare_spawn(args)
                    self.assertEqual(prepared.errors, [])
                    self.assertEqual(prepared.prompt.count(rule), 1)
                    self.assertEqual(prepared.prompt.count(note), 1)
                    self.assertLess(prepared.prompt.index(rule), prepared.prompt.index(note))

            args_no_note = build_parser().parse_args([
                "spawn", "--id", "rv-no-note", "--brief", str(brief),
                "--cwd", str(root), "--why", "keep review prompt when intern note skipped",
                "--group", "review", "--task-role", "pre_reviewer",
                "--ticket", "owner/repo#373", "--agent", OPENCODE_DEEPSEEK[0],
                "--model", OPENCODE_DEEPSEEK[1], "--no-deepseek-note",
            ])
            prepared_no_note = prepare_spawn(args_no_note)
            self.assertEqual(prepared_no_note.errors, [])
            self.assertEqual(prepared_no_note.prompt.count(rule), 1)
            self.assertNotIn(note, prepared_no_note.prompt)

            args_smoke = build_parser().parse_args([
                "spawn", "--id", "smoke-ds", "--brief", str(brief),
                "--cwd", str(root), "--why", "non-review omits review prompt",
                "--group", "investigation", "--agent", OPENCODE_DEEPSEEK[0], "--model", OPENCODE_DEEPSEEK[1],
            ])
            prepared_smoke = prepare_spawn(args_smoke)
            self.assertEqual(prepared_smoke.errors, [])
            self.assertNotIn(rule, prepared_smoke.prompt)
            self.assertEqual(prepared_smoke.prompt.count(note), 1)


@slow
class TestDeepSeekNoteDelivery(unittest.TestCase):
    def setUp(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.root = Path(holder.name)
        self.runs = self.root / "runs"
        self.note = get_deepseek_intern_note()

    def _spawn(self, agent, model, extra=()):
        brief = self.root / "brief.md"
        brief.write_text(BRIEF, encoding="utf-8")
        args = build_parser().parse_args([
            "spawn", "--id", f"note-{agent}-{model.replace('/', '_')}",
            "--brief", str(brief), "--cwd", str(self.root),
            "--runs-dir", str(self.runs), "--why", "note delivery test",
            "--group", "investigation", "--agent", agent, "--model", model,
            "--no-brief-check", "--no-account-check", *extra, "--foreground",
        ])
        with (
            patch("agy_task.spawn.run_headless_agy", return_value=0) as worker,
            patch("agy_task.concurrency.check_spawn_concurrency", return_value=(True, "")),
            self.assertRaises(SystemExit) as result,
        ):
            cmd_spawn(args)
        self.assertEqual(result.exception.code, 0)
        return worker.call_args.kwargs["prompt"]

    def _resume(self, agent, model, extra=()):
        run = self.runs / "resumed"
        run.mkdir(parents=True, exist_ok=True)
        (run / "run.json").write_text(json.dumps({
            "conversation_id": "conv-note", "cwd": str(self.root),
            "agent": agent, "model": model, "group": "investigation",
        }), encoding="utf-8")
        args = build_parser().parse_args([
            "resume", "--id", "resumed", "--runs-dir", str(self.runs),
            "--brief", "Turn 2 continue", "--why", "note delivery resume",
            "--no-account-check", "--foreground", *extra,
        ])
        with (
            patch("agy_task.spawn.run_headless_agy", return_value=0) as worker,
            self.assertRaises(SystemExit) as result,
        ):
            cmd_resume(args)
        self.assertEqual(result.exception.code, 0)
        return worker.call_args.kwargs["prompt"]

    def test_spawn_appends_note_for_deepseek_after_reply_contract(self):
        prompt = self._spawn(*DEEPSEEK)
        self.assertIn(self.note, prompt)
        self.assertLess(prompt.index("Reply contract:"), prompt.index(self.note))

    def test_spawn_omits_note_for_other_models(self):
        for agent, model in (HYDROGEN, SOL):
            with self.subTest(agent=agent):
                self.assertNotIn(self.note, self._spawn(agent, model))

    def test_spawn_no_deepseek_note_switch_wins(self):
        self.assertNotIn(self.note, self._spawn(*DEEPSEEK, extra=["--no-deepseek-note"]))

    def test_resume_appends_note_for_deepseek_after_reply_contract(self):
        prompt = self._resume(*DEEPSEEK)
        self.assertIn(self.note, prompt)
        self.assertLess(prompt.index("Reply contract:"), prompt.index(self.note))

    def test_resume_omits_note_for_other_models(self):
        for agent, model in (HYDROGEN, SOL):
            with self.subTest(agent=agent):
                self.assertNotIn(self.note, self._resume(agent, model))

    def test_resume_no_deepseek_note_switch_wins(self):
        self.assertNotIn(self.note, self._resume(*DEEPSEEK, extra=["--no-deepseek-note"]))

    def test_spawn_and_resume_review_deliver_critical_thinking_prompt_to_deepseek(self):
        rule = get_review_verdict_rule()
        brief = self.root / "review_brief.md"
        brief.write_text(BRIEF + "## Approved decisions\nnone\n", encoding="utf-8")
        args = build_parser().parse_args([
            "spawn", "--id", "rv-ds-e2e", "--brief", str(brief),
            "--cwd", str(self.root), "--runs-dir", str(self.runs),
            "--why", "review prompt delivery", "--group", "review",
            "--task-role", "pre_reviewer", "--ticket", "owner/repo#373",
            "--agent", OPENCODE_DEEPSEEK[0], "--model", OPENCODE_DEEPSEEK[1],
            "--no-brief-check", "--no-account-check", "--foreground",
        ])
        with (
            patch("agy_task.spawn.run_headless_agy", return_value=0) as worker,
            patch("agy_task.concurrency.check_spawn_concurrency", return_value=(True, "")),
            patch("agy_task.ticket_rule.fetch_issue_title", return_value="test"),
            self.assertRaises(SystemExit) as result,
        ):
            cmd_spawn(args)
        self.assertEqual(result.exception.code, 0)
        spawned_prompt = worker.call_args.kwargs["prompt"]
        self.assertEqual(spawned_prompt.count(rule), 1)
        self.assertEqual(spawned_prompt.count(self.note), 1)

        run = self.runs / "resumed-review"
        run.mkdir(parents=True, exist_ok=True)
        (run / "run.json").write_text(json.dumps({
            "conversation_id": "conv-rv-ds", "cwd": str(self.root),
            "agent": OPENCODE_DEEPSEEK[0], "model": OPENCODE_DEEPSEEK[1], "group": "review",
        }), encoding="utf-8")
        r_args = build_parser().parse_args([
            "resume", "--id", "resumed-review", "--runs-dir", str(self.runs),
            "--brief", "续审：上一轮的结论不算数。Turn 2 review",
            "--why", "resume review prompt delivery",
            "--no-account-check", "--foreground",
        ])
        with (
            patch("agy_task.spawn.run_headless_agy", return_value=0) as worker,
            self.assertRaises(SystemExit) as result,
        ):
            cmd_resume(r_args)
        self.assertEqual(result.exception.code, 0)
        resumed_prompt = worker.call_args.kwargs["prompt"]
        self.assertEqual(resumed_prompt.count(rule), 0)
        rule_line = (
            f"审查标准文件：{get_review_verdict_path().as_posix()}"
            "（续审只附规则文件路径，不重复全文）"
        )
        self.assertEqual(resumed_prompt.count(rule_line), 1)
        self.assertEqual(resumed_prompt.count(self.note), 1)


if __name__ == "__main__":
    unittest.main()
