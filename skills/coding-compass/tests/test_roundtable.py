"""Tests for 'agy-task roundtable' subcommand."""

import copy
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import threading
import unittest
from unittest import mock

os.environ["CODING_COMPASS_TEST"] = "1"
os.environ.setdefault("AGY_TASK_BRIEF_CHECK", "0")
for _v in ("AGY_TASK_RUN_ID", "AGY_TASK_RUNS_DIR"):
    os.environ.pop(_v, None)

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
try:
    from .helpers import slow
    from .model_config_fixtures import build_model_config
except ImportError:
    from helpers import slow
    from model_config_fixtures import build_model_config
from agy_task import cli  # noqa: E402


REQUIRED_STRONG = "codex/model-a"
EXECUTOR_SEAT = "opencode/model-b"
OPTIONAL_STRONG = "agy/model-a"
OPTIONAL_ANSWER = "反对：可选席的第一轮意见"


def roundtable_test_config() -> dict:
    """Schema-2 synthetic lineup: two required strong, two executors, one optional strong."""
    cfg = build_model_config()
    cfg["roles"]["roundtable"] = [REQUIRED_STRONG, REQUIRED_STRONG, EXECUTOR_SEAT, EXECUTOR_SEAT]
    cfg["roles"]["roundtable_optional"] = [OPTIONAL_STRONG]
    return cfg


def create_fake_roundtable_pi_script(dest_path: Path) -> Path:
    dest = Path(dest_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    code = """#!/usr/bin/env python3
import json
import sys

args = sys.argv[1:]
model = "unknown"
if "--model" in args:
    idx = args.index("--model")
    if idx + 1 < len(args):
        model = args[idx + 1]

print(json.dumps({"type": "session", "version": 3, "id": f"sess-{model}"}))
reply_text = f\"\"\"Executing: pi | In scope: all | Out of scope: none | Validation: smallest | Authority: worker

Answer from model {model}: I suggest approach X.

## Receipt
Conclusion: completed
Criteria:
- [x] answered
full-suite runs: 0

## Summary for humans
Asked: answer question
Why: test
Did: answered
Result: success
Left: none\"\"\"

print(json.dumps({
    "type": "message_end",
    "message": {
        "role": "assistant",
        "content": [{"type": "text", "text": reply_text}],
        "usage": {"input": 10, "output": 20},
        "stopReason": "stop"
    }
}))
print(json.dumps({"type": "turn_end", "message": {"role": "assistant"}}))
print(json.dumps({"type": "agent_settled", "aborted": False}))
sys.exit(0)
"""
    dest.write_text(code, encoding="utf-8")
    return dest


class RoundtableSetupMixin:
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_roundtable_")).resolve()
        self.runs_dir = self.temp_dir / "runs"
        self.runs_dir.mkdir(parents=True)
        self.workspace_dir = self.temp_dir / "workspace"
        self.workspace_dir.mkdir(parents=True)

        self.question_file = self.temp_dir / "question.md"
        self.question_file.write_text("Should we use Postgres or SQLite for local caching?", encoding="utf-8")

        self.fake_pi = create_fake_roundtable_pi_script(self.temp_dir / "bin" / "fake_pi.py")

        self.custom_config = roundtable_test_config()
        self.config_path = self.temp_dir / "agents_rt.json"
        self.config_path.write_text(json.dumps(self.custom_config), encoding="utf-8")

    def _run_roundtable(self, rt_id: str, *, models: str | None = None, rounds: int = 2,
                        fail_fn=None):
        import io
        from agy_task import main

        calls = []

        def fake_worker(**kwargs):
            calls.append(kwargs)
            folder = self.runs_dir / kwargs["task_id"]
            folder.mkdir(parents=True, exist_ok=True)
            spec = fail_fn(kwargs) if fail_fn else None
            if spec:
                payload = {"response": spec.get("response", ""), "status": spec.get("status", "ERROR"),
                           "error": spec.get("error", "")}
                if spec.get("error_details"):
                    payload["error_details"] = spec["error_details"]
                rc = spec.get("rc", 1)
            else:
                text = OPTIONAL_ANSWER if kwargs["model"] == "model-a" and kwargs["agent"] == "agy" else f"支持 {kwargs['model']}"
                payload = {"response": text, "status": "SUCCESS"}
                rc = 0
            (folder / "result.json").write_text(json.dumps(payload), encoding="utf-8")
            return rc

        argv = ["roundtable", "--question", str(self.question_file), "--why", "optional seat test",
                "--rounds", str(rounds), "--id", rt_id, "--cwd", str(self.workspace_dir), "--runs-dir", str(self.runs_dir)]
        if models is not None:
            argv.extend(["--models", models])

        with mock.patch.dict(os.environ, {"AGY_TASK_AGENTS_CONFIG": str(self.config_path)}), \
                mock.patch("agy_task.roundtable.run_headless_agy", side_effect=fake_worker), \
                mock.patch("sys.stdout", io.StringIO()), mock.patch("sys.stderr", io.StringIO()):
            main(argv)
        rt_dir = self.runs_dir / "_roundtables" / rt_id
        return calls, json.loads((rt_dir / "roundtable.json").read_text(encoding="utf-8")), (rt_dir / "answers.md").read_text(encoding="utf-8")

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)


class RoundtableTest(RoundtableSetupMixin, unittest.TestCase):
    def test_bare_agents_resolve_role_defaults(self):
        from agy_task.roundtable_roles import assign_roundtable_roles

        assignments, _ = assign_roundtable_roles(
            models_arg="codex,opencode,agy,pi,commandcode", config_path=self.config_path)
        self.assertEqual([(a["agent"], a["model"]) for a in assignments], [
            ("codex", "model-a"),
            ("opencode", "model-b"),
            ("agy", "model-c"),
            ("pi", "model-smoke"),
            ("commandcode", "model-c"),
        ])

    def test_assign_roles_and_models(self):
        from agy_task.roundtable_roles import assign_roundtable_roles, ROLE_NAMES

        self.assertEqual(ROLE_NAMES, ["怀疑者", "架构师", "用户代言人", "务实派"])

        assignments, notices = assign_roundtable_roles(models_arg=None, config_path=self.config_path)
        self.assertEqual(len(assignments), 5)
        self.assertEqual([a["role"] for a in assignments], [
            "怀疑者", "架构师", "用户代言人", "务实派", "怀疑者-2",
        ])
        self.assertEqual([(a["agent"], a["model"]) for a in assignments], [
            ("codex", "model-a"), ("codex", "model-a"),
            ("opencode", "model-b"), ("opencode", "model-b"),
            ("agy", "model-a"),
        ])
        self.assertEqual([a["optional"] for a in assignments], [False, False, False, False, True])
        self.assertEqual(notices, [])
        self.assertFalse(any(a["reused_default"] for a in assignments))

        # Check required verbatim sentence in each role prompt
        required_line = "Your job is to make the strongest case from this perspective, even if your all-things-considered judgement would land elsewhere."
        for a in assignments:
            self.assertIn(required_line, a["prompt"])

    def test_real_config_roundtable_defaults(self):
        from agy_task.agent_config import load_agent_config
        from agy_task.roundtable_roles import assign_roundtable_roles

        cfg = load_agent_config()
        configured = list(cfg["roles"].get("roundtable") or [])
        configured += list(cfg["roles"].get("roundtable_optional") or [])
        expected = [tuple(target.split("/", 1)) for target in configured]
        assignments, notices = assign_roundtable_roles(models_arg=None)
        self.assertEqual([(a["agent"], a["model"]) for a in assignments], expected)
        self.assertEqual(notices, [])

    def test_roundtable_role_defaults_and_models_override(self):
        from agy_task.roundtable_roles import assign_roundtable_roles

        config = copy.deepcopy(self.custom_config)
        config["roles"]["roundtable"] = [
            "codex/model-b", "codex/model-a", "opencode/model-b",
            "codex/model-b", "codex/model-a", "codex/model-a"]
        config["roles"].pop("roundtable_optional", None)
        path = self.temp_dir / "agents_rt_pinned.json"
        path.write_text(json.dumps(config), encoding="utf-8")

        assignments, notices = assign_roundtable_roles(models_arg=None, config_path=path)
        self.assertEqual([(a["agent"], a["model"]) for a in assignments], [
            ("codex", "model-b"), ("codex", "model-a"),
            ("opencode", "model-b"), ("codex", "model-b"),
            ("codex", "model-a"), ("codex", "model-a")])
        self.assertEqual([a["role"] for a in assignments], [
            "怀疑者", "架构师", "用户代言人", "务实派", "怀疑者-2", "架构师-2"])
        self.assertEqual(notices, [])
        self.assertTrue(all(not a["reused_default"] for a in assignments))

        assignments, _ = assign_roundtable_roles(
            models_arg="codex/model-b,opencode/model-b", config_path=path)
        self.assertEqual([a["model"] for a in assignments], ["model-b", "model-b"])
        self.assertEqual([(a["agent"], a["model"]) for a in assignments],
                         [("codex", "model-b"), ("opencode", "model-b")])
        self.assertEqual([a["role"] for a in assignments], ["怀疑者", "架构师"])

        three, _ = assign_roundtable_roles(
            models_arg="opencode/model-b,opencode/model-b,opencode/model-b", config_path=path)
        self.assertEqual(len(three), 3)
        self.assertEqual([(a["agent"], a["model"]) for a in three], [
            ("opencode", "model-b")] * 3)
        self.assertEqual([a["role"] for a in three], ["怀疑者", "架构师", "用户代言人"])

    def test_default_lineup_without_required_strong_allowed(self):
        from agy_task.roundtable_roles import assign_roundtable_roles

        cfg = copy.deepcopy(self.custom_config)
        cfg["roles"]["roundtable"] = [EXECUTOR_SEAT, EXECUTOR_SEAT]
        cfg["roles"]["roundtable_optional"] = [OPTIONAL_STRONG]
        path = self.temp_dir / "agents_rt_weak.json"
        path.write_text(json.dumps(cfg), encoding="utf-8")
        assignments, notices = assign_roundtable_roles(models_arg=None, config_path=path)
        self.assertEqual([(a["agent"], a["model"]) for a in assignments], [
            ("opencode", "model-b"), ("opencode", "model-b"), ("agy", "model-a")])
        self.assertEqual(notices, [])

    def test_new_model_enters_when_only_config_changes(self):
        from agy_task.roundtable_roles import assign_roundtable_roles

        cfg = copy.deepcopy(self.custom_config)
        cfg["agents"]["commandcode"]["models"]["model-new"] = {
            "channel": "test", "effort": "high", "role": "worker", "bench": "test",
            "task_roles": ["roundtable", "investigation"],
            "review_class": "executor", "review_identity": None,
            "executor_note_roles": [], "network": True,
            "account_tier": None, "anonymous_tokens": ["new-only-token"],
        }
        cfg["roles"]["roundtable"] = [
            "codex/model-a", "codex/model-a", "opencode/model-b",
            "opencode/model-b", "commandcode/model-new"]
        cfg["roles"].pop("roundtable_optional", None)
        path = self.temp_dir / "agents_rt_new_model.json"
        path.write_text(json.dumps(cfg), encoding="utf-8")

        assignments, notices = assign_roundtable_roles(models_arg=None, config_path=path)
        self.assertEqual(notices, [])
        self.assertEqual([(a["agent"], a["model"]) for a in assignments][-1],
                         ("commandcode", "model-new"))
        self.assertEqual(assignments[-1]["role"], "怀疑者-2")
        self.assertEqual(assignments[-1]["model_info"]["anonymous_tokens"], ["new-only-token"])

    def test_empty_roundtable_and_ambiguous_bare_model_refused(self):
        from agy_task.roundtable_roles import assign_roundtable_roles, resolve_roundtable_model

        empty = copy.deepcopy(self.custom_config)
        empty["roles"]["roundtable"] = []
        path = self.temp_dir / "agents_rt_empty.json"
        path.write_text(json.dumps(empty), encoding="utf-8")
        with self.assertRaises(ValueError):
            assign_roundtable_roles(models_arg=None, config_path=path)

        missing = copy.deepcopy(self.custom_config)
        missing["roles"].pop("roundtable")
        path2 = self.temp_dir / "agents_rt_missing.json"
        path2.write_text(json.dumps(missing), encoding="utf-8")
        with self.assertRaises(ValueError) as raised:
            assign_roundtable_roles(models_arg=None, config_path=path2)
        self.assertIn("roundtable", str(raised.exception).lower())

        with self.assertRaises(ValueError) as ambiguous:
            resolve_roundtable_model("model-c", config_path=self.config_path)
        self.assertIn("agent/model", str(ambiguous.exception).lower())

    def test_round1_brief_format(self):
        from agy_task.roundtable import build_round1_brief

        brief = build_round1_brief(
            role="怀疑者",
            why="test motion",
            question_text="Should we use SQLite?",
            cwd=Path.cwd(),
        )

        # Check required sections
        self.assertIn("## Goal", brief)
        self.assertIn("## Why", brief)
        self.assertIn("## Current state", brief)
        self.assertIn("## Completion criteria", brief)
        self.assertIn("## Validation", brief)

        # Check baseline sha in Current state
        current_state_chunk = brief.split("## Current state")[1].split("## Completion criteria")[0]
        self.assertRegex(current_state_chunk, r"[0-9a-fA-F]{7,40}|HEAD")

        # Check breadth: smallest
        self.assertIn("breadth: smallest", brief)

        # Check role prompt and required verbatim line
        self.assertIn("怀疑者", brief)
        self.assertIn("Your job is to make the strongest case from this perspective, even if your all-things-considered judgement would land elsewhere.", brief)

        # Check question
        self.assertIn("Should we use SQLite?", brief)

    def test_third_round_refused(self):
        from agy_task.roundtable import cmd_roundtable
        from types import SimpleNamespace
        import io

        args = SimpleNamespace(
            question=str(self.question_file),
            why="test rounds cap",
            rounds=3,
            models=None,
            anonymous=False,
            group=None,
            id="rt-cap-test",
            cwd=str(self.workspace_dir),
            runs_dir=str(self.runs_dir),
            timeout=None,
        )
        stderr_buf = io.StringIO()
        with mock.patch("sys.stderr", stderr_buf):
            with self.assertRaises(SystemExit) as cm:
                cmd_roundtable(args)
            self.assertEqual(cm.exception.code, 2)
        self.assertIn("at most two rounds", stderr_buf.getvalue().lower())

    def test_anonymous_cross_review_hides_identities(self):
        from agy_task.roundtable import build_round2_brief

        round1_results = [
            {"role": "怀疑者", "agent": "agy", "model": "model-one", "answer": "Position from 怀疑者 on model-one: High risk of failure."},
            {"role": "架构师", "agent": "codex", "model": "model-two", "answer": "Position from 架构师 on model-two: Architecture needs clean abstraction."},
            {"role": "用户代言人", "agent": "opencode", "model": "model-three", "answer": "Position from 用户代言人 on model-three: Users need simplicity."},
            {"role": "务实派", "agent": "agy", "model": "model-one", "answer": "Position from 务实派 on model-one: Ship minimal version first."},
        ]

        brief = build_round2_brief(
            role="架构师",
            why="test cross-review",
            question_text="Should we use SQLite?",
            round1_results=round1_results,
            anonymous=True,
            cwd=Path.cwd(),
        )

        # Check required brief headings
        self.assertIn("## Goal", brief)
        self.assertIn("## Why", brief)
        self.assertIn("## Current state", brief)
        self.assertIn("## Completion criteria", brief)
        self.assertIn("## Validation", brief)
        self.assertIn("breadth: smallest", brief)

        # Check positions labeled Position A, B, C, D
        self.assertIn("Position A", brief)
        self.assertIn("Position B", brief)
        self.assertIn("Position C", brief)
        self.assertIn("Position D", brief)

        # Anonymous: positions section should not reveal other seats' role or model names
        positions_chunk = brief.split("## Positions")[1] if "## Positions" in brief else brief
        for other_role in ["怀疑者", "用户代言人", "务实派"]:
            self.assertNotIn(other_role, positions_chunk)
        for model_name in ["model-one", "model-two", "model-three"]:
            self.assertNotIn(model_name, positions_chunk)

        # Check cross-review instruction
        self.assertIn("Rebut the position you most disagree with", brief)


class RoundtableOptionalSeatTest(RoundtableSetupMixin, unittest.TestCase):
    def test_optional_strong_seat_counted_when_successful(self):
        calls, meta, answers = self._run_roundtable("rt-opt-ok", rounds=2)
        self.assertEqual(len(calls), 10)
        self.assertTrue(all(c.get("task_role") == "roundtable" for c in calls))
        self.assertCountEqual([(c["agent"], c["model"]) for c in calls[:5]], [
            ("codex", "model-a"), ("codex", "model-a"),
            ("opencode", "model-b"), ("opencode", "model-b"),
            ("agy", "model-a"),
        ])
        self.assertEqual((meta["status"], len(meta["roles"]), meta["roles"][4]["optional"]), ("SUCCESS", 5, True))
        self.assertNotIn("optional_seats_skipped", meta)
        self.assertIn(OPTIONAL_ANSWER, answers)
        self.assertNotIn("未计入", answers)

        exp_calls, exp_meta, exp_answers = self._run_roundtable(
            "rt-opt-explicit", models="codex/model-a,opencode/model-b", rounds=1)
        self.assertEqual(len(exp_calls), 2)
        self.assertNotIn("optional_seats_skipped", exp_meta)
        self.assertNotIn("未计入", exp_answers)

    def test_optional_seat_r1_failure_skips_r2_and_records_reason(self):
        calls, meta, answers = self._run_roundtable(
            "rt-opt-quota-fail", rounds=2,
            fail_fn=lambda kw: {"error": "quota exhausted"} if (kw["agent"], kw["model"]) == ("agy", "model-a") else None)
        self.assertEqual(len(calls), 9)  # 5 in R1 + 4 in R2 (failed optional seat not re-dispatched)
        self.assertEqual(meta["status"], "SUCCESS")
        self.assertIsNotNone(meta["roles"][4]["worker_id_r1"])
        self.assertIsNone(meta["roles"][4]["worker_id_r2"])
        skipped = meta.get("optional_seats_skipped") or []
        self.assertEqual(len(skipped), 1)
        self.assertEqual((skipped[0]["target"], skipped[0]["round"]), ("agy/model-a", 1))
        self.assertIn("怀疑者-2/agy/model-a 未计入：quota exhausted", skipped[0]["reason"])
        self.assertIn("怀疑者-2/agy/model-a 未计入：quota exhausted", answers)
        self.assertIn("| 怀疑者-2 | model-a | 未计入 | 未计入 |", answers)

    def test_optional_seat_timeout_partial_mixed_and_launch_detail_reports(self):
        # 1) R1 timeout with partial text: excluded from votes/dissent/records, R2 skipped
        calls, meta, answers = self._run_roundtable(
            "rt-opt-partial", rounds=2,
            fail_fn=lambda kw: {"status": "TIMEOUT", "error": "Task timed out after 1.0s",
                                "response": "反对：未完成的可选席意见"} if (kw["agent"], kw["model"]) == ("agy", "model-a") else None)
        self.assertEqual(len(calls), 9)
        self.assertNotIn("未完成的可选席意见", answers)
        self.assertIn("| 怀疑者-2 | model-a | 未计入 | 未计入 |", answers)
        self.assertIn("怀疑者-2/agy/model-a 未计入：Task timed out after 1.0s", meta["optional_seats_skipped"][0]["reason"])

        # 2) R1 success + R2 failure: R1 answer kept, R2 marked not counted
        calls_m, meta_m, answers_m = self._run_roundtable(
            "rt-opt-mixed", rounds=2,
            fail_fn=lambda kw: {"error": "quota"} if (kw["agent"], kw["model"]) == ("agy", "model-a") and "-r2-" in kw["task_id"] else None)
        self.assertEqual(len(calls_m), 10)
        self.assertIn(OPTIONAL_ANSWER, answers_m)
        self.assertIn("| 怀疑者-2 | model-a | 反对 | 未计入 |", answers_m)
        self.assertEqual(meta_m["optional_seats_skipped"][0]["round"], 2)
        self.assertIn("第 2 轮", meta_m["optional_seats_skipped"][0]["reason"])
        self.assertIn("怀疑者-2/agy/model-a 未计入：第 2 轮（quota）", answers_m)

        # 3) launch_failed reads specific error_details.message instead of generic 'launch_failed'
        calls_l, meta_l, answers_l = self._run_roundtable(
            "rt-opt-launch", rounds=2,
            fail_fn=lambda kw: {
                "error": "launch_failed",
                "error_details": {"stage": "launch", "message": "pick-best: no usable premium account for optional seat"},
            } if (kw["agent"], kw["model"]) == ("agy", "model-a") else None)
        self.assertEqual(len(calls_l), 9)
        self.assertIn("no usable premium account", meta_l["optional_seats_skipped"][0]["reason"])
        self.assertNotIn("未计入：launch_failed", answers_l)

    def test_only_optional_strong_succeeds_while_required_strong_fail_still_fails_roundtable(self):
        with self.assertRaises(SystemExit) as cm:
            self._run_roundtable(
                "rt-opt-only-strong-fail", rounds=2,
                fail_fn=lambda kw: {"error": f"{kw['model']} down"} if "-1-" in kw["task_id"] or "-2-" in kw["task_id"] else None)
        self.assertNotEqual(cm.exception.code, 0)
        rt_dir = self.runs_dir / "_roundtables" / "rt-opt-only-strong-fail"
        meta = json.loads((rt_dir / "roundtable.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["status"], "FAILED")
        self.assertNotIn("optional_seats_skipped", meta)
        self.assertIn(OPTIONAL_ANSWER, (rt_dir / "answers.md").read_text(encoding="utf-8"))

    def test_single_failed_strong_seat_tries_backups_without_repeating_successful_seat(self):
        for failed_round in (1, 2):
            for status in ("ERROR", "TIMEOUT", "EXCEPTION"):
                with self.subTest(round=failed_round, status=status):
                    marker = f"-r{failed_round}-1-"
                    backup_started = threading.Event()

                    def fail_seat(kw):
                        if f"-r{failed_round}-2-" in kw["task_id"]:
                            self.assertTrue(backup_started.wait(2), "backup waited for the healthy seat")
                        if marker in kw["task_id"]:
                            if kw["agent"] == "agy":
                                backup_started.set()
                            elif status == "EXCEPTION":
                                raise RuntimeError("relay_capacity_full")
                            else:
                                return {"status": status, "error": "relay_capacity_full"}

                    calls, meta, answers = self._run_roundtable(
                        f"rt-single-{failed_round}-{status.lower()}", rounds=2,
                        models=f"{REQUIRED_STRONG},{REQUIRED_STRONG}",
                        fail_fn=fail_seat)
                    self.assertEqual(meta["status"], "SUCCESS")
                    failed_calls = [c for c in calls if marker in c["task_id"]]
                    self.assertEqual(
                        [(c["agent"], c["model"]) for c in failed_calls],
                        [("codex", "model-a"), ("codex", "model-b"), ("agy", "model-a")])
                    self.assertEqual(len(calls), 6)
                    for round_num in (1, 2):
                        self.assertEqual(sum(f"-r{round_num}-2-" in c["task_id"] for c in calls), 1)
                    role = meta["roles"][0]
                    self.assertEqual(role[f"worker_id_r{failed_round}"], failed_calls[-1]["task_id"])
                    self.assertEqual(len(role["fallback_attempts"][str(failed_round)]), 2)
                    self.assertEqual(len({c["task_id"] for c in calls}), len(calls))
                    self.assertIn(OPTIONAL_ANSWER, answers)

    def test_required_seat_timeout_keeps_partial_answer_in_summary_unlike_optional(self):
        # A required strong seat times out after outputting text while another strong seat succeeds.
        for tag, target_round in (("round1", "-r1-"), ("round2", "-r2-")):
            _, meta, answers = self._run_roundtable(
                f"rt-req-timeout-{tag}", models="codex/model-b,codex/model-a", rounds=2,
                fail_fn=lambda kw, tr=target_round: {
                    "status": "TIMEOUT", "error": "Task timed out", "response": "反对：超时前输出"
                } if kw["model"] == "model-b" and tr in kw["task_id"] else None)
            self.assertEqual(meta["status"], "SUCCESS")
            self.assertNotIn("optional_seats_skipped", meta)
            if tag == "round1":
                self.assertIn("| 怀疑者 | model-b | 反对 | 支持 model-b |", answers)
                self.assertIn("## 未被驳倒的反对意见\n反对：超时前输出", answers)
            else:
                self.assertIn("| 怀疑者 | model-b | 支持 | 反对：超时前输出 |", answers)


class RoundtableRequiredSeatFallbackTest(RoundtableSetupMixin, unittest.TestCase):
    def _write_fallback_config(self, seat: str, fallbacks: list[str],
                               offline: tuple[str, ...] = ()) -> None:
        cfg = roundtable_test_config()
        cfg["roles"]["seat_fallbacks"][seat] = list(fallbacks)
        cfg["replacement_rules"][seat] = {
            target: {"allowed": False, "require_basis": True} for target in fallbacks
        }
        for target in offline:
            agent, model = target.split("/", 1)
            cfg["agents"][agent]["models"][model]["network"] = False
        self.config_path.write_text(json.dumps(cfg), encoding="utf-8")

    def test_deepseek_required_seat_error_falls_back_to_commandcode(self):
        self._write_fallback_config(EXECUTOR_SEAT, ["commandcode/model-c"])

        def fail_seat(kw):
            if (kw["agent"], kw["model"]) == ("opencode", "model-b"):
                return {"status": "ERROR", "error": "content rejected"}

        calls, meta, answers = self._run_roundtable(
            "rt-ds-fallback", models=f"{EXECUTOR_SEAT},{REQUIRED_STRONG}",
            rounds=1, fail_fn=fail_seat)
        seat_calls = [c for c in calls if "-r1-1-" in c["task_id"]]
        self.assertEqual(
            [(c["agent"], c["model"]) for c in seat_calls],
            [("opencode", "model-b"), ("commandcode", "model-c")])
        self.assertEqual(meta["status"], "SUCCESS")
        role = meta["roles"][0]
        self.assertEqual(role["worker_id_r1"], seat_calls[-1]["task_id"])
        attempts = role["fallback_attempts"]["1"]
        self.assertEqual(len(attempts), 1)
        self.assertEqual(
            (attempts[0]["agent"], attempts[0]["model"], attempts[0]["status"]),
            ("opencode", "model-b", "ERROR"))
        self.assertIn("支持 model-c", answers)

    def test_required_seat_success_does_not_trigger_fallback(self):
        self._write_fallback_config(EXECUTOR_SEAT, ["commandcode/model-c"])
        calls, meta, _ = self._run_roundtable(
            "rt-ds-no-fallback", models=EXECUTOR_SEAT, rounds=1)
        self.assertEqual([(c["agent"], c["model"]) for c in calls], [("opencode", "model-b")])
        role = meta["roles"][0]
        self.assertEqual(role["worker_id_r1"], calls[0]["task_id"])
        self.assertEqual(role["fallback_attempts"], {})

    def test_optional_seat_failure_does_not_trigger_fallback(self):
        calls, meta, _ = self._run_roundtable(
            "rt-opt-no-fallback", rounds=1,
            fail_fn=lambda kw: {"error": "quota"} if (kw["agent"], kw["model"]) == ("agy", "model-a") else None)
        self.assertEqual(len(calls), 5)
        self.assertFalse(any((c["agent"], c["model"]) == ("codex", "model-b") for c in calls))
        self.assertTrue(meta["roles"][4]["optional"])
        self.assertEqual(meta["roles"][4]["fallback_attempts"], {})

    def test_network_mode_skips_backup_without_network_capability(self):
        cfg = roundtable_test_config()
        offline = copy.deepcopy(cfg["agents"]["commandcode"]["models"]["model-c"])
        offline["network"] = False
        cfg["agents"]["commandcode"]["models"]["model-offline"] = offline
        fallbacks = ["commandcode/model-offline", "commandcode/model-c"]
        cfg["roles"]["seat_fallbacks"][EXECUTOR_SEAT] = fallbacks
        cfg["replacement_rules"][EXECUTOR_SEAT] = {
            target: {"allowed": False, "require_basis": True} for target in fallbacks
        }
        self.config_path.write_text(json.dumps(cfg), encoding="utf-8")

        def fail_seat(kw):
            if (kw["agent"], kw["model"]) == ("opencode", "model-b"):
                return {"status": "TIMEOUT", "error": "content rejected"}

        calls, meta, _ = self._run_roundtable(
            "rt-ds-offline-skip", models=f"{EXECUTOR_SEAT},{REQUIRED_STRONG}",
            rounds=1, fail_fn=fail_seat)
        seat_calls = [c for c in calls if "-r1-1-" in c["task_id"]]
        self.assertEqual(
            [(c["agent"], c["model"]) for c in seat_calls],
            [("opencode", "model-b"), ("commandcode", "model-c")])
        self.assertIs(meta["network"]["requested"], True)
        self.assertEqual(len(meta["roles"][0]["fallback_attempts"]["1"]), 1)

    def test_sol_seat_fallback_keeps_configured_sol_only_chain(self):
        cfg = roundtable_test_config()
        codex_models = cfg["agents"]["codex"]["models"]
        sol62 = copy.deepcopy(codex_models["model-a"])
        sol61 = copy.deepcopy(codex_models["model-b"])
        sol62.update(review_identity="codex/sol62")
        sol61.update(review_identity="codex/sol61")
        codex_models["gpt-6.2-sol"] = sol62
        codex_models["gpt-6.1-sol"] = sol61
        cfg["roles"]["strong_models"] = sorted(
            set(cfg["roles"]["strong_models"]) | {"codex/gpt-6.2-sol", "codex/gpt-6.1-sol"})
        cfg["roles"]["seat_fallbacks"]["codex/gpt-6.2-sol"] = ["codex/gpt-6.1-sol"]
        cfg["replacement_rules"]["codex/gpt-6.2-sol"] = {
            "codex/gpt-6.1-sol": {"allowed": False, "require_basis": True}
        }
        self.config_path.write_text(json.dumps(cfg), encoding="utf-8")

        def fail_sol62(kw):
            if (kw["agent"], kw["model"]) == ("codex", "gpt-6.2-sol"):
                return {"status": "ERROR", "error": "quota"}

        calls, meta, _ = self._run_roundtable(
            "rt-sol-fallback", models="codex/gpt-6.2-sol", rounds=1, fail_fn=fail_sol62)
        self.assertEqual(
            [(c["agent"], c["model"]) for c in calls],
            [("codex", "gpt-6.2-sol"), ("codex", "gpt-6.1-sol")])
        self.assertEqual(meta["status"], "SUCCESS")
        self.assertEqual(meta["roles"][0]["worker_id_r1"], calls[-1]["task_id"])
        self.assertEqual(len(meta["roles"][0]["fallback_attempts"]["1"]), 1)


if __name__ == "__main__":
    unittest.main()
