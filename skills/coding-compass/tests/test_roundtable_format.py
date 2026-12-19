"""Tests for roundtable formatting, position parsing, and anonymity redaction."""

import os
from pathlib import Path
import re
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

os.environ["CODING_COMPASS_TEST"] = "1"
os.environ.setdefault("AGY_TASK_BRIEF_CHECK", "0")
for _v in ("AGY_TASK_RUN_ID", "AGY_TASK_RUNS_DIR"):
    os.environ.pop(_v, None)


class TestRoundtableFormat(unittest.TestCase):
    def test_parse_position_support_with_conditions_and_chinese(self):
        from agy_task.roundtable_format import parse_vote_position

        # Finding 1 Scenario A: support-with-conditions must not be mapped to unconditional "支持"
        ans_cond = "State your position: support-with-conditions. I see risks."
        self.assertEqual(parse_vote_position(ans_cond), "有条件支持")

        # Finding 1 Scenario B: Chinese opposition must not be mapped to "审慎支持"
        ans_oppose_cn = "立场：强烈反对该提案，架构耦合严重"
        self.assertEqual(parse_vote_position(ans_oppose_cn), "反对")

        ans_supp_cn = "立场：支持该方案"
        self.assertEqual(parse_vote_position(ans_supp_cn), "支持")

    def test_anonymous_redaction_strips_agent_names_and_prefixes(self):
        from agy_task.roundtable_format import build_round2_brief

        # Finding 2: agent names (agy, codex, pi) and model tokens must not leak in round 2
        round1_results = [
            {"role": "怀疑者", "agent": "agy", "model": "gemini-3.8-flash-high", "answer": "Executing: agy | In scope: test\nRan with agy backend: Risk X."},
            {"role": "架构师", "agent": "codex", "model": "gpt-6.1-sol", "answer": "Executing: codex | In scope: test\nRan with codex backend: Clean structure."},
            {"role": "用户代言人", "agent": "pi", "model": "glm/glm-5.3-flash", "answer": "Executing: pi | In scope: test\nRan with pi agent: User needs Y."},
            {"role": "务实派", "agent": "agy", "model": "gemini-3.8-flash-high", "answer": "Executing: agy | In scope: test\nRan with agy agent: Ship MVP."},
        ]

        with tempfile.TemporaryDirectory() as tmp:
            r1_dir = Path(tmp) / "r1"
            brief = build_round2_brief(
                role="务实派",
                why="test anonymity leakage",
                question_text="Should we use cache?",
                round1_results=round1_results,
                anonymous=True,
                cwd=Path.cwd(),
                r1_dir=r1_dir,
            )

            positions_chunk = brief.split("## Positions")[1].split("## Output Contract")[0]
            all_text = positions_chunk + "\n" + "\n".join(
                p.read_text(encoding="utf-8") for p in sorted(r1_dir.glob("*.md"))
            )
            all_text = all_text.replace(str(r1_dir), "<r1>")
            # Check backend names and execution prefix stripped from manifest and written r1 files
            self.assertNotIn("Executing:", all_text)
            self.assertNotIn("codex", all_text.lower())
            self.assertNotIn("agy", all_text.lower())
            self.assertNotIn("pi", all_text.lower())
            self.assertNotIn("gemini", all_text.lower())
            self.assertNotIn("gpt", all_text.lower())

    def test_extract_substantive_statement_strips_receipt_and_scopelock(self):
        from agy_task.roundtable_format import extract_substantive_statement

        # Finding 3: worker scope lock prefix and receipt/summary tail must be stripped
        raw = """Executing: agy | In scope: all | Out of scope: none | Validation: smallest | Authority: worker

I strongly oppose this design because module depth is violated. Hidden coupling is severe.

## Receipt
Conclusion: completed
Criteria:
- [x] answered
Commit: 1234567
full-suite runs: 0

## Summary for humans
Asked: test
Why: test
Did: test
Result: test
Left: none"""

        extracted = extract_substantive_statement(raw)
        self.assertNotIn("Executing:", extracted)
        self.assertNotIn("## Receipt", extracted)
        self.assertNotIn("## Summary for humans", extracted)
        self.assertIn("I strongly oppose this design because module depth is violated.", extracted)

    def test_extract_substantive_statement_new_summary_first_order(self):
        from agy_task.roundtable_format import extract_substantive_statement

        bodies = (
            "I strongly oppose this design because module depth is violated. "
            "Hidden coupling is severe.",
            "### Findings\nI strongly oppose this design because module depth is violated.",
        )
        for body in bodies:
            with self.subTest(body=body[:12]):
                body_before_receipt = not body.startswith("###")
                receipt = "## Receipt\nConclusion: completed\nCriteria:\n- [x] answered\nCommit: 1234567\n"
                if body_before_receipt:
                    raw = (
                        "Executing: agy | In scope: all | Out of scope: none | "
                        "Validation: smallest | Authority: worker\n\n"
                        "## Summary for humans\nAsked: test\nWhy: test\nDid: test\n"
                        "Result: test\nLeft: none\n\n"
                        f"{body}\n\n{receipt}\nVERDICT: PASS"
                    )
                else:
                    raw = (
                        "Executing: agy | In scope: all | Out of scope: none | "
                        "Validation: smallest | Authority: worker\n\n"
                        "## Summary for humans\nAsked: test\nWhy: test\nDid: test\n"
                        "Result: test\nLeft: none\n\n"
                        f"{receipt}\n{body}\n\nVERDICT: PASS"
                    )
                extracted = extract_substantive_statement(raw)
                self.assertNotIn("Executing:", extracted)
                self.assertNotIn("## Receipt", extracted)
                self.assertNotIn("## Summary for humans", extracted)
                self.assertNotIn("VERDICT:", extracted)
                self.assertIn("I strongly oppose this design", extracted)

    def test_anonymous_round2_shuffles_order(self):
        from agy_task.roundtable_format import build_round2_brief

        round1_results = [
            {"role": "怀疑者", "agent": "agy", "model": "m1", "answer": "Statement 1 from 怀疑者"},
            {"role": "架构师", "agent": "codex", "model": "m2", "answer": "Statement 2 from 架构师"},
            {"role": "用户代言人", "agent": "pi", "model": "model-c", "answer": "Statement 3 from 用户代言人"},
            {"role": "务实派", "agent": "agy", "model": "m1", "answer": "Statement 4 from 务实派"},
        ]

        brief = build_round2_brief(
            role="怀疑者",
            why="test shuffle",
            question_text="Test question",
            round1_results=round1_results,
            anonymous=True,
            cwd=Path.cwd(),
        )

        self.assertIn("Your position in round 1 was Position", brief)

    def test_result_format_five_sections(self):
        from agy_task.roundtable import format_roundtable_result

        r1_results = [
            {"role": "怀疑者", "agent": "agy", "model": "gemini-flash", "status": "SUCCESS", "answer": "I oppose because of edge cases."},
            {"role": "架构师", "agent": "codex", "model": "gpt-sol", "status": "SUCCESS", "answer": "I support with clean abstraction."},
            {"role": "用户代言人", "agent": "pi", "model": "glm-flash", "status": "SUCCESS", "answer": "I support for user simplicity."},
            {"role": "务实派", "agent": "agy", "model": "gemini-flash", "status": "SUCCESS", "answer": "I support-with-conditions for rapid shipping."},
        ]
        r2_results = [
            {"role": "怀疑者", "agent": "agy", "model": "gemini-flash", "status": "SUCCESS", "answer": "Rebut Position B; Rank C > B > D > A."},
        ]

        result_md = format_roundtable_result(
            roundtable_id="rt-format-1",
            question_text="Should we adopt SQLite?",
            why="test verdict format",
            group="test-grp",
            rounds=2,
            anonymous=True,
            round1_results=r1_results,
            round2_results=r2_results,
        )

        headings = re.findall(r"^##\s+([^\n]+)", result_md, re.M)
        expected_five = ["结论", "共识", "未被驳倒的反对意见", "投票表", "什么会改变结论"]
        
        filtered = [h for h in headings if any(exp in h for exp in expected_five)]
        self.assertEqual(filtered, expected_five)

        # Nit 5: ensure sections are marked for supervisor adjudication instead of fake conclusions
        self.assertIn("[待 Supervisor", result_md)
        # Legacy callers omit network fields; every seat stays explicitly unknown.
        self.assertEqual(result_md.count("| 否 | 未验证 | 无可核对证据 |"), 5)
        self.assertIn("当前解析器不提供可核对的抓取正文", result_md)

    def test_briefs_require_deep_investigation_without_word_cap(self):
        from agy_task.roundtable_format import build_round1_brief, build_round2_brief

        r1 = build_round1_brief("怀疑者", "why", "Should we cache?", cwd=Path.cwd())
        r2 = build_round2_brief(
            "怀疑者",
            "why",
            "Should we cache?",
            [{"role": "怀疑者", "agent": "agy", "model": "m1", "answer": "My position."}],
            anonymous=False,
            cwd=Path.cwd(),
        )
        for text in (r1, r2):
            self.assertNotIn("300 words", text.lower())
            self.assertIn("No word limit", text)
            self.assertIn("source URL", text)
            self.assertIn("could not verify", text)
            self.assertIn("Verify facts online", text)
            self.assertIn("hands-on", text)
            self.assertIn("只看主链路和相关日志，不泛读无关目录", text)

    def test_round2_includes_full_round1_answers_in_files_without_inlining(self):
        from agy_task.roundtable_format import build_round2_brief

        long_body = " ".join(f"evidence_{i}" for i in range(450))
        r1 = [
            {"role": "怀疑者", "agent": "agy", "model": "m1", "answer": "Short seat 1."},
            {"role": "架构师", "agent": "codex", "model": "m2", "answer": long_body},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            r1_dir = Path(tmp) / "r1"
            brief = build_round2_brief(
                "怀疑者", "why", "Question?", r1, anonymous=False, cwd=Path.cwd(), r1_dir=r1_dir,
            )
            self.assertNotIn("evidence_0", brief)
            self.assertNotIn("evidence_449", brief)
            pos_b = r1_dir / "position-B.md"
            self.assertTrue(pos_b.is_file())
            self.assertIn(str(pos_b.resolve()), brief)
            saved = pos_b.read_text(encoding="utf-8")
            self.assertIn("evidence_0", saved)
            self.assertIn("evidence_449", saved)

    def test_configured_anonymous_tokens_hide_opus_claude_and_gpt(self):
        from agy_task.roundtable_format import _redact_anonymous
        from agy_task.roundtable_roles import assign_roundtable_roles

        config_path = Path(__file__).resolve().parents[1] / "agents" / "agents.json"
        assignments, _ = assign_roundtable_roles(
            "codex/gpt-6.2-sol,agy/claude-opus-5-5-high", config_path=config_path,
        )
        items = [
            {**a, "redaction_tokens": list((a.get("model_info") or {}).get("anonymous_tokens") or [])}
            for a in assignments
        ]
        redacted = _redact_anonymous(
            "Opus here, using Claude and gpt-6.1-sol, also flash and gpt.", items,
        )
        for hidden in ("opus", "claude", "gpt", "flash"):
            self.assertNotIn(hidden, redacted.lower())
        self.assertIn("here", redacted)

    def test_anonymous_tokens_redact_only_declared_identity_words(self):
        from agy_task.roundtable_format import build_round2_brief

        round1 = [
            {
                "role": "怀疑者", "agent": "opencode", "model": "vendor/ds-unique",
                "redaction_tokens": ["wibble-unique", "dsnick"],
                "answer": "The codename wibble-unique and dsnick appeared. The ordinary word solution stays; "
                          "an undeclared gemini mention is plain prose.",
            },
            {
                "role": "架构师", "agent": "codex", "model": "vendor/other",
                "redaction_tokens": ["othernick"],
                "answer": "I read wibble-unique and keep the regular word architecture.",
            },
        ]
        with tempfile.TemporaryDirectory() as tmp:
            r1_dir = Path(tmp) / "r1"
            brief = build_round2_brief(
                "怀疑者", "why", "Question?", round1, anonymous=True,
                cwd=Path.cwd(), r1_dir=r1_dir,
            )
            saved = "\n".join(p.read_text(encoding="utf-8") for p in r1_dir.glob("*.md"))
            manifest = brief.split("## Positions")[1]
            for checked in (manifest, saved):
                for declared in ("wibble-unique", "dsnick", "vendor/ds-unique", "vendor/other", "opencode", "codex"):
                    self.assertNotIn(declared, checked)
            self.assertIn("solution stays", saved)
            self.assertIn("regular word architecture", saved)
            # An undeclared brand word is not guessed away by a built-in table.
            self.assertIn("gemini", saved.lower())

    def test_six_seats_cycled_roles_and_round2_labels_and_redaction(self):
        from agy_task.roundtable_format import build_round1_brief, build_round2_brief, write_round1_answers

        r1_brief = build_round1_brief("怀疑者-2", "why", "Should we cache?", cwd=Path.cwd())
        self.assertIn("假设方案会失败并论证原因", r1_brief)

        roles = ["怀疑者", "架构师", "用户代言人", "务实派", "怀疑者-2", "架构师-2"]
        r1 = [
            {
                "seat_index": idx + 1,
                "role": role,
                "agent": "opencode" if idx >= 3 else "agy",
                "model": "relay/deepseek-v4.1-flash" if idx >= 3 else "gemini-4-neon-high",
                "answer": f"Answer_{idx+1} from {role} using opencode relay/deepseek-v4.1-flash",
            }
            for idx, role in enumerate(roles)
        ]
        with tempfile.TemporaryDirectory() as tmp:
            r1_dir = Path(tmp) / "r1"
            entries = write_round1_answers(r1_dir, r1, anonymous=True, seed=7)
            brief = build_round2_brief(
                "怀疑者-2", "why", "Question?", entries, anonymous=True, cwd=Path.cwd(), r1_dir=r1_dir,
            )
            self.assertIn("positions A–F", brief)
            self.assertIn("A–F", brief)
            for letter in ("A", "B", "C", "D", "E", "F"):
                self.assertIn(f"**Position {letter}**", brief)
                self.assertTrue((r1_dir / f"position-{letter}.md").is_file())
            saved_all = "\n".join((r1_dir / f"position-{letter}.md").read_text(encoding="utf-8") for letter in "ABCDEF")
            for idx in range(6):
                self.assertNotIn(f"Answer_{idx+1}", brief)
                self.assertIn(f"Answer_{idx+1}", saved_all)
            positions_chunk = brief.split("## Positions")[1].split("## Output Contract")[0]
            for checked in (positions_chunk, saved_all):
                self.assertNotIn("怀疑者-2", checked)
                self.assertNotIn("opencode", checked.lower())
                self.assertNotIn("deepseek", checked.lower())


if __name__ == "__main__":
    unittest.main()
