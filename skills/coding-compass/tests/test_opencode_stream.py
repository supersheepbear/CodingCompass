"""Tests for OpenCode stream parsing and observed_network_result on opencode seats."""

import fnmatch
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from agy_task import runner
from agy_task.roundtable import observed_network_result
from run_history import parse_tool_steps_from_stream
from run_history.stream_steps import commands_and_errors, infer_tool_from_stream


class OpenCodeStreamAndNetworkTest(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.temp_dir = Path(self.td.name)

    def tearDown(self):
        self.td.cleanup()

    def _external_rules(self, run, prompt, run_data, allowed_env=""):
        from agy_task.backends import get_backend

        run.mkdir(parents=True, exist_ok=True)
        (run / "run.json").write_text(json.dumps(run_data), encoding="utf-8")
        backend = get_backend("opencode")
        with (
            mock.patch.dict(os.environ, {
                "OPENCODE_BIN": "/bin/true", "ODKEY_BIN": "",
                "AGY_GUARD_ALLOWED_DIRS": allowed_env,
            }),
            mock.patch("agy_task.backends.opencode.platform_ops.temp_dir", return_value=self.temp_dir),
        ):
            backend.build_cmd(prompt, None, None, None, "m", None, self.temp_dir, run, run)
        return json.loads((run / "opencode-config.json").read_text(encoding="utf-8"))[
            "permission"
        ]["external_directory"]

    def test_ticket_card_directory_is_allowed_by_default(self):
        card = self.temp_dir / "compass" / "owner-repo-1"
        run = card / "run1"
        rules = self._external_rules(
            run, "do work", {"ticket_links": [{"repo": "owner/repo", "number": 1}],
                             "temp_dir": str(run)},
        )
        for directory in (run, card):
            for suffix in ("/*", "/**"):
                self.assertEqual(rules[f"{directory.as_posix()}{suffix}"], "allow")

    def test_ticket_card_directory_ignores_custom_temp_dir_location(self):
        custom = self.temp_dir / "custom-temp"
        custom.mkdir()
        run = self.temp_dir / "runs" / "run4"
        rules = self._external_rules(
            run, f"Temp dir: {custom}/\ndo work",
            {"ticket_links": [{"repo": "owner/repo", "number": 4}], "temp_dir": str(custom)},
        )
        for suffix in ("/*", "/**"):
            self.assertEqual(
                rules[f"{(self.temp_dir / 'compass' / 'owner-repo-4').as_posix()}{suffix}"],
                "allow",
            )

    def test_ticketless_run_allows_only_its_own_temp_dir(self):
        shared = self.temp_dir / "compass" / "_unlinked"
        run = shared / "run1"
        rules = self._external_rules(run, "do work", {"ticket_links": [], "temp_dir": str(run)})
        self.assertEqual(rules[f"{run.as_posix()}/*"], "allow")
        self.assertNotIn(f"{shared.as_posix()}/*", rules)
        self.assertNotIn(f"{self.temp_dir.as_posix()}/*", rules)

    def test_allow_dir_entries_reach_opencode_permissions(self):
        approved = self.temp_dir / "approved-card"
        approved.mkdir()
        run = self.temp_dir / "runs" / "run1"
        allowed_env = os.pathsep.join((str(run), str(run.parent), str(approved)))
        rules = self._external_rules(run, "do work", {"ticket_links": [], "temp_dir": ""}, allowed_env)
        self.assertEqual(rules[f"{approved.as_posix()}/*"], "allow")
        self.assertNotIn(f"{run.parent.as_posix()}/*", rules)

    def test_read_only_roles_deny_worktree_edits_but_allow_temp_dir(self):
        from agy_task.backends import get_backend

        workspace = self.temp_dir / "workspace"
        workspace.mkdir()
        temp = self.temp_dir / "pr-temp"
        temp.mkdir()
        wt = workspace.resolve().as_posix()
        temp_posix = temp.resolve().as_posix()
        for role, writable in (("pr_writer", False), ("investigation", False), ("worker", True)):
            with self.subTest(task_role=role):
                run = self.temp_dir / "runs" / f"run-{role}"
                run.mkdir(parents=True, exist_ok=True)
                (run / "run.json").write_text(json.dumps({
                    "task_role": role, "temp_dir": str(temp),
                }), encoding="utf-8")
                backend = get_backend("opencode")
                with mock.patch.dict(os.environ, {
                    "OPENCODE_BIN": "/bin/true", "ODKEY_BIN": "", "AGY_GUARD_ALLOWED_DIRS": "",
                }):
                    backend.build_cmd(
                        f"Temp dir: {temp}/\ndo work", None, None, None, "m", None,
                        workspace, run, run,
                    )
                perm = json.loads((run / "opencode-config.json").read_text(encoding="utf-8"))["permission"]
                if writable:
                    self.assertEqual(perm["edit"][f"{wt}/*"], "allow")
                else:
                    self.assertNotEqual(perm["edit"][f"{wt}/*"], "allow")
                    self.assertNotEqual(perm["edit"][f"{wt}/**"], "allow")
                    self.assertEqual(perm["edit"][f"{temp_posix}/*"], "allow")
                    self.assertEqual(perm["edit"][f"{temp_posix}/**"], "allow")
                self.assertEqual(perm["external_directory"][f"{temp_posix}/*"], "allow")

    def test_infer_and_parse_opencode_stream_steps(self):
        stream = self.temp_dir / "stream.ndjson"
        events = [
            {"type": "step_start", "sessionID": "ses_oc1", "part": {"type": "step-start"}},
            {"type": "tool_use", "sessionID": "ses_oc1", "part": {
                "type": "tool", "tool": "webfetch", "callID": "c1",
                "state": {
                    "status": "completed",
                    "input": {"url": "https://example.com/docs"},
                    "output": "ok",
                    "time": {"start": 1000, "end": 1350},
                },
            }},
            {"type": "tool_use", "sessionID": "ses_oc1", "part": {
                "type": "tool", "tool": "bash", "callID": "c2",
                "state": {
                    "status": "error",
                    "input": {"command": "pytest -q"},
                    "error": "exit 1",
                    "time": {"start": 2000, "end": 2500},
                },
            }},
        ]
        stream.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")

        self.assertEqual(infer_tool_from_stream(stream), "opencode")
        steps = parse_tool_steps_from_stream(stream, tool="opencode")
        self.assertEqual(len(steps), 2)
        self.assertEqual(steps[0], {
            "tool_name": "webfetch",
            "args": "https://example.com/docs",
            "state": "DONE",
            "error": None,
            "duration": 0.35,
        })
        self.assertEqual(steps[1]["tool_name"], "bash")
        self.assertEqual(steps[1]["state"], "FAILED")
        self.assertEqual(steps[1]["error"], "exit 1")
        cmds, errs = commands_and_errors(stream, tool="opencode")
        self.assertEqual(cmds, ["pytest -q || error: exit 1"])
        self.assertEqual(errs, ["exit 1"])

    def test_observed_network_result_for_opencode_failed_and_completed(self):
        seat_fail = self.temp_dir / "seat-fail"
        t1 = seat_fail / "turns" / "001"
        t1.mkdir(parents=True)
        (t1 / "stream.ndjson").write_text(json.dumps({
            "type": "tool_use", "sessionID": "ses_1",
            "part": {
                "type": "tool", "tool": "webfetch", "callID": "c1",
                "state": {
                    "status": "error",
                    "input": {"url": "https://example.com/403"},
                    "error": "permission denied",
                },
            },
        }) + "\n", encoding="utf-8")
        res_fail = observed_network_result(seat_fail, "opencode")
        self.assertEqual(res_fail["outcome"], "failed")
        self.assertIn("webfetch: https://example.com/403", res_fail["evidence"])
        self.assertIn("permission denied", res_fail["evidence"])

        seat_ok = self.temp_dir / "seat-ok"
        t2 = seat_ok / "turns" / "001"
        t2.mkdir(parents=True)
        (t2 / "stream.ndjson").write_text(json.dumps({
            "type": "tool_use", "sessionID": "ses_2",
            "part": {
                "type": "tool", "tool": "webfetch", "callID": "c2",
                "state": {
                    "status": "completed",
                    "input": {"url": "https://example.com/ok"},
                    "output": "page body",
                },
            },
        }) + "\n", encoding="utf-8")
        res_ok = observed_network_result(seat_ok, "opencode")
        self.assertEqual(res_ok, {"outcome": "not_verified", "evidence": None})

    def test_opencode_resume_new_session_survives_same_run_next_turn(self):
        old_dir = self.temp_dir / "oc-old"
        old_dir.mkdir()
        new_dir = self.temp_dir / "oc-new"
        new_dir.mkdir()
        runs = self.temp_dir / "runs"
        runs.mkdir()
        run_dir = runs / "oc-next-session"
        turn_dir = run_dir / "turns" / "001"
        turn_dir.mkdir(parents=True)
        (turn_dir / "result.json").write_text(json.dumps({
            "status": "SUCCESS", "exit_code": 0, "response": "old turn",
        }), encoding="utf-8")
        (run_dir / "run.json").write_text(json.dumps({
            "run_id": "oc-next-session", "latest_status": "SUCCESS", "turn_count": 1,
            "conversation_id": "ses_old", "cwd": str(old_dir),
            "session_cwd": str(old_dir), "project": str(old_dir), "agent": "opencode",
            "model": "relay/deepseek-v4.1-flash-eco", "group": "worker",
            "ticket_links": [], "receipt_required": False,
            "brief_tail_options": {"reply_contract": False},
        }), encoding="utf-8")
        (run_dir / "steer").mkdir()
        (run_dir / "steer" / "one.md").write_text("queued next turn", encoding="utf-8")
        commands = []

        def fake_execute(**kwargs):
            commands.append(kwargs["cmd"])
            kwargs["on_started"]()
            kwargs["processor"].feed_line(json.dumps({
                "type": "text", "sessionID": "ses_new",
                "part": {"type": "text", "text": "## Receipt\nConclusion: completed"},
            }))
            return 0, False, None, ""

        with (
            mock.patch.dict(os.environ, {"OPENCODE_BIN": "/bin/true", "ODKEY_BIN": ""}),
            mock.patch("agy_task.runner._execute_turn_proc", side_effect=fake_execute),
            mock.patch("agy_task.runner.get_git_info", return_value=(None, None, None)),
            mock.patch("agy_task.backends.opencode.auto_commit"),
        ):
            runner.run_headless_agy(
                "oc-next-session", "second turn", new_dir, runs_dir=runs,
                agent="opencode", model="relay/deepseek-v4.1-flash-eco", effort="high",
                resume_cid="ses_old", turn_num=2, guard=True,
                no_account_check=True, group="worker",
            )
        self.assertEqual(len(commands), 2)
        second = commands[1]
        self.assertEqual(second[second.index("-s") + 1], "ses_new")
        self.assertEqual(second[second.index("--dir") + 1], str(new_dir.resolve()))
        saved = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["resume_new_sessions"], [
            {"turn": 2, "from": str(old_dir.resolve()), "to": str(new_dir.resolve())},
        ])

    def test_review_resume_starts_new_session_with_handoff_prompt(self):
        session_dir = self.temp_dir / "oc-review-same"
        session_dir.mkdir()
        first_dir = self.temp_dir / "first-review-dir"
        first_dir.mkdir()
        current_dir = self.temp_dir / "current-review-dir"
        current_dir.mkdir()
        runs = self.temp_dir / "runs-review"
        runs.mkdir()
        run_dir = runs / "oc-review-handoff"
        turn_dir = run_dir / "turns" / "001"
        turn_dir.mkdir(parents=True)
        (turn_dir / "brief.md").write_text(f"Temp dir: {first_dir}/\nfirst review brief", encoding="utf-8")
        (turn_dir / "result.json").write_text(json.dumps({
            "status": "SUCCESS", "exit_code": 0, "response": "上一轮：F1 已修复",
        }), encoding="utf-8")
        (run_dir / "run.json").write_text(json.dumps({
            "run_id": "oc-review-handoff", "latest_status": "SUCCESS", "turn_count": 1,
            "conversation_id": "ses_old", "cwd": str(session_dir),
            "session_cwd": str(session_dir), "project": str(session_dir), "agent": "opencode",
            "model": "relay/deepseek-v4.1-flash-eco", "group": "review",
            "ticket_links": [], "receipt_required": False,
            "brief_tail_options": {"reply_contract": False},
        }), encoding="utf-8")
        commands = []
        configs = []

        def fake_execute(**kwargs):
            commands.append(kwargs["cmd"])
            configs.append(json.loads((run_dir / "opencode-config.json").read_text(encoding="utf-8"))["permission"])
            kwargs["on_started"]()
            kwargs["processor"].feed_line(json.dumps({
                "type": "text", "sessionID": "ses_new",
                "part": {"type": "text", "text": "## Receipt\nConclusion: completed"},
            }))
            return 0, False, None, ""

        with (
            mock.patch.dict(os.environ, {"OPENCODE_BIN": "/bin/true", "ODKEY_BIN": ""}),
            mock.patch("agy_task.runner._execute_turn_proc", side_effect=fake_execute),
            mock.patch("agy_task.runner.get_git_info", return_value=(None, None, None)),
            mock.patch("agy_task.backends.opencode.auto_commit"),
        ):
            runner.run_headless_agy(
                "oc-review-handoff", f"Temp dir: {current_dir}/\nsecond review turn", session_dir,
                runs_dir=runs, agent="opencode", model="relay/deepseek-v4.1-flash-eco",
                effort="high", resume_cid="ses_old", turn_num=2, guard=True,
                no_account_check=True, group="review",
            )
            turn2 = run_dir / "turns" / "002"
            turn2.mkdir(exist_ok=True)
            (turn2 / "result.json").write_text(json.dumps({
                "status": "ERROR", "exit_code": 1, "response": "TURN2-ERROR-PARTIAL",
            }), encoding="utf-8")
            runner.run_headless_agy(
                "oc-review-handoff", f"Temp dir: {current_dir}/\nthird review turn", session_dir,
                runs_dir=runs, agent="opencode", model="relay/deepseek-v4.1-flash-eco",
                effort="high", resume_cid="ses_new", turn_num=3, guard=True,
                no_account_check=True, group="review",
            )
        self.assertEqual(len(commands), 2)
        self.assertNotIn("-s", commands[0])
        material_dir = current_dir.resolve()
        prev1_copy = material_dir / "resume-turn-002-previous-result.json"
        rule1_copy = material_dir / "resume-turn-002-review-verdict.md"
        self.assertIn(
            "## 上一轮回执\n上一轮终态：SUCCESS\n文件：" + prev1_copy.as_posix(),
            commands[0][2],
        )
        self.assertIn(rule1_copy.as_posix(), commands[0][2])
        prev1_text = prev1_copy.read_text(encoding="utf-8")
        self.assertIn("上一轮：F1 已修复", prev1_text)
        self.assertIn((turn_dir / "result.json").as_posix(), prev1_text)
        self.assertTrue(rule1_copy.read_text(encoding="utf-8").strip())
        self.assertIn(f"## 本轮续审说明\nTemp dir: {current_dir}/\nsecond review turn", commands[0][2])
        self.assertIn("【交接续做材料】\n这是同一审查席的续审", commands[0][2])
        self.assertNotIn("first review brief", commands[0][2])
        self.assertNotIn("上一轮：F1 已修复", commands[0][2])
        self.assertNotIn("对抗式回归审查", commands[0][2])
        self.assertNotIn("-s", commands[1])
        prev2_copy = material_dir / "resume-turn-003-previous-result.json"
        rule2_copy = material_dir / "resume-turn-003-review-verdict.md"
        self.assertIn(
            "## 上一轮回执\n上一轮终态：ERROR\n文件：" + prev2_copy.as_posix(),
            commands[1][2],
        )
        self.assertIn(rule2_copy.as_posix(), commands[1][2])
        self.assertIn("TURN2-ERROR-PARTIAL", prev2_copy.read_text(encoding="utf-8"))
        self.assertNotIn("TURN2-ERROR-PARTIAL", commands[1][2])
        self.assertNotIn("上一轮：F1 已修复", commands[1][2])
        allowed = f"{material_dir.as_posix()}/*"
        allowed_deep = f"{material_dir.as_posix()}/**"
        first = f"{first_dir.resolve().as_posix()}/*"
        for config in configs:
            self.assertIn(allowed, config["external_directory"])
            self.assertIn(allowed_deep, config["external_directory"])
            self.assertEqual(config["external_directory"][allowed], "allow")
            self.assertNotIn(first, config["external_directory"])
            readable = [
                pattern for pattern, decision in config["external_directory"].items()
                if decision == "allow"
            ]
            for copy in (prev1_copy, rule1_copy):
                self.assertTrue(
                    any(fnmatch.fnmatch(copy.as_posix(), pattern) for pattern in readable)
                )
        run_data = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
        self.assertIn(2, [turn.get("turn") for turn in run_data.get("review_turns", [])])

    def test_review_handoff_drops_stale_commit_lines_from_first_brief(self):
        session_dir = self.temp_dir / "oc-stale-commit"
        session_dir.mkdir()
        first_dir = self.temp_dir / "first-stale-dir"
        first_dir.mkdir()
        runs = self.temp_dir / "runs-stale-commit"
        runs.mkdir()
        run_dir = runs / "oc-stale-commit"
        turn_dir = run_dir / "turns" / "001"
        turn_dir.mkdir(parents=True)
        (turn_dir / "brief.md").write_text(
            f"Temp dir: {first_dir}/\n## Current state\nBaseline: 1111111\nHEAD: 2222222\nbody\n",
            encoding="utf-8",
        )
        (turn_dir / "result.json").write_text(json.dumps({
            "status": "SUCCESS", "exit_code": 0, "response": "上一轮：PASS",
        }), encoding="utf-8")
        (run_dir / "run.json").write_text(json.dumps({
            "run_id": "oc-stale-commit", "latest_status": "SUCCESS", "turn_count": 1,
            "conversation_id": "ses_old", "cwd": str(session_dir),
            "session_cwd": str(session_dir), "project": str(session_dir), "agent": "opencode",
            "model": "relay/deepseek-v4.1-flash-eco", "group": "review",
            "ticket_links": [], "receipt_required": False,
            "brief_tail_options": {"reply_contract": False},
        }), encoding="utf-8")
        prompts = []

        def fake_execute(**kwargs):
            prompts.append(kwargs["cmd"][2])
            kwargs["on_started"]()
            kwargs["processor"].feed_line(json.dumps({
                "type": "text", "sessionID": "ses_new",
                "part": {"type": "text", "text": "## Receipt\nConclusion: completed"},
            }))
            return 0, False, None, ""

        with (
            mock.patch.dict(os.environ, {"OPENCODE_BIN": "/bin/true", "ODKEY_BIN": ""}),
            mock.patch("agy_task.runner._execute_turn_proc", side_effect=fake_execute),
            mock.patch("agy_task.runner.get_git_info", return_value=(None, None, None)),
            mock.patch("agy_task.backends.opencode.auto_commit"),
        ):
            runner.run_headless_agy(
                "oc-stale-commit", "## Current state\nHEAD: 3333333\nsecond", session_dir,
                runs_dir=runs, agent="opencode", model="relay/deepseek-v4.1-flash-eco",
                effort="high", resume_cid="ses_old", turn_num=2, guard=True,
                no_account_check=True, group="review",
            )
        self.assertEqual(len(prompts), 1)
        self.assertNotIn("Baseline: 1111111", prompts[0])
        self.assertNotIn("HEAD: 2222222", prompts[0])
        self.assertNotIn("（以上第一轮说明里的提交号已过期，以本轮 Current state 为准）", prompts[0])
        self.assertNotIn("first-stale-dir", prompts[0])
        self.assertIn("HEAD: 3333333", prompts[0])
        copy_dir = session_dir.resolve()
        prev_copy = copy_dir / "resume-turn-002-previous-result.json"
        rule_copy = copy_dir / "resume-turn-002-review-verdict.md"
        self.assertIn(prev_copy.as_posix(), prompts[0])
        self.assertIn(rule_copy.as_posix(), prompts[0])
        prev_text = prev_copy.read_text(encoding="utf-8")
        self.assertIn("上一轮：PASS", prev_text)
        self.assertIn((run_dir / "turns" / "001" / "result.json").as_posix(), prev_text)
        self.assertTrue(rule_copy.read_text(encoding="utf-8").strip())

    def test_review_handoff_uses_immediate_previous_error_once(self):
        from test_codex_failover import CodexResumeHandoffTest as fixture
        fixture.setUp(self)
        self.addCleanup(fixture.tearDown, self)
        for name in ("_prepare_run", "_write_result", "_backend"):
            setattr(self, name, getattr(fixture, name).__get__(self))
        fixture._run(self, "handoff-review-error", turn=3, failures=1, group="review",
                     prior_results=[(2, "ERROR", "TURN2-PARTIAL-FINDING")])
        self.assertTrue(self.prompts[1].startswith("【交接续做材料】\n原审查号额度用满，已换号续做"))
        self.assertIn("上一轮终态：ERROR", self.prompts[1])
        self.assertIn("/turns/003/result.json", self.prompts[1])
        self.assertNotIn("TURN2-PARTIAL-FINDING", self.prompts[1])
        self.assertNotIn("同一审查席的续审", self.prompts[1])


if __name__ == "__main__":
    unittest.main()
