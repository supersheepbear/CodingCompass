"""Tests for 'agy-task roundtable' network flags, evidence, and end-to-end flow."""

import json
import os
from pathlib import Path
import sys
import unittest
from unittest import mock

os.environ["CODING_COMPASS_TEST"] = "1"
os.environ.setdefault("AGY_TASK_BRIEF_CHECK", "0")

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from agy_task import cli, main
from test_roundtable import RoundtableSetupMixin, slow
try:
    from .model_config_fixtures import build_model_config
except ImportError:
    from model_config_fixtures import build_model_config


NETWORK_SEATS = "codex/model-a,opencode/model-b,pi/model-smoke,agy/model-a,commandcode/model-c"
STRONG_NETWORK_TARGETS = {("codex", "model-a"), ("codex", "model-b"), ("agy", "model-a")}


class RoundtableNetworkTest(RoundtableSetupMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.network_config_path = self._network_config()

    def _synthetic_env(self) -> dict:
        return {"AGY_TASK_AGENTS_CONFIG": str(self.network_config_path)}

    def _network_config(self) -> Path:
        cfg = build_model_config()
        pi_model = cfg["agents"]["pi"]["models"]["model-smoke"]
        pi_model["task_roles"] = ["smoke", "investigation", "roundtable"]
        agy_model_c = cfg["agents"]["agy"]["models"]["model-c"]
        agy_model_c["task_roles"] = ["worker", "worker_hard", "pr_writer",
                                     "repair_diagnose", "smoke", "investigation", "roundtable"]
        cfg["agents"]["claude"] = {
            "command": "claude", "default_model": "model-x", "max_parallel": 4,
            "models": {
                "model-x": {
                    "channel": "test", "effort": "high", "role": "worker", "bench": "test",
                    "task_roles": ["reviewer", "architecture_reviewer", "roundtable", "investigation"],
                    "review_class": "strong", "review_identity": "claude/x",
                    "executor_note_roles": [], "network": True,
                    "account_tier": None, "anonymous_tokens": [],
                },
            },
        }
        cfg["roles"]["roundtable"] = [
            "codex/model-a", "codex/model-b", "opencode/model-b",
            "opencode/model-b", "agy/model-a",
        ]
        cfg["roles"]["strong_models"] = sorted(
            set(cfg["roles"]["strong_models"]) | {"claude/model-x"})
        chain = ["agy/model-a", "codex/model-b", "claude/model-x"]
        cfg["roles"]["fallback_reviewers"] = list(chain)
        cfg["task_fallbacks"]["reviewer"] = list(chain)
        cfg["task_fallbacks"]["roundtable"] = list(chain)
        path = self.temp_dir / "agents_network.json"
        path.write_text(json.dumps(cfg), encoding="utf-8")
        return path

    def _network_cli(self, rt_id, models, *options):
        args = [
            "roundtable", "--question", str(self.question_file), "--why", "test network",
            "--id", rt_id, "--cwd", str(self.workspace_dir),
            "--runs-dir", str(self.runs_dir), *options,
        ]
        if models is not None:
            args[3:3] = ["--models", models]
        return args

    def test_network_enabled_by_default_for_codex_and_opencode(self):
        import io

        config_path = self._network_config()
        models = NETWORK_SEATS

        for tag, options in (("default", ()), ("flag", ("--network",))):
            for rounds in (1, 2):
                rt_id = f"rt-net-flag-{tag}-{rounds}"
                out = io.StringIO()

                def fake_ok(**kwargs):
                    folder = self.runs_dir / kwargs["task_id"]
                    folder.mkdir(parents=True, exist_ok=True)
                    (folder / "result.json").write_text(json.dumps({"response": "ok", "status": "SUCCESS"}), encoding="utf-8")
                    return 0

                with self.subTest(tag=tag, rounds=rounds), \
                        mock.patch.dict(os.environ, {"AGY_TASK_AGENTS_CONFIG": str(config_path)}), \
                        mock.patch("agy_task.roundtable.run_headless_agy", side_effect=fake_ok) as worker, \
                        mock.patch("sys.stdout", out):
                    main(self._network_cli(rt_id, models, "--rounds", str(rounds), "--allow-no-strong", *options))

                calls = [c.kwargs for c in worker.call_args_list]
                self.assertEqual(len(calls), 5 * rounds)
                for call in calls:
                    self.assertIs(call["network"], True)
                rt_dir = self.runs_dir / "_roundtables" / rt_id
                meta = json.loads((rt_dir / "roundtable.json").read_text(encoding="utf-8"))
                self.assertIs(meta["network"]["requested"], True)
                seats = meta["network"]["seats"]
                self.assertEqual(len(seats), 5 * rounds)
                answers = (rt_dir / "answers.md").read_text(encoding="utf-8")
                for seat in seats:
                    self.assertIs(seat["requested"], seat["agent"] in ("codex", "opencode"))
                    self.assertEqual(seat["outcome"], "not_verified")
                    self.assertIsNone(seat["evidence"])
                    requested = "是" if seat["requested"] else "否"
                    self.assertIn(f"| {seat['role']} | {seat['round']} | {requested} | 未验证 |", answers)
                self.assertNotIn("applies to codex seats only", out.getvalue())

        with mock.patch("sys.stdout", io.StringIO()) as out, self.assertRaises(SystemExit) as cm:
            main(["roundtable", "--help"])
        self.assertEqual(cm.exception.code, 0)
        help_text = " ".join(out.getvalue().split())
        self.assertIn("codex/opencode", help_text)
        self.assertIn("enabled by default", help_text)

    def _network_events(self, agent, tool, failed=False, pending=False):
        args = {"url": "https://example.com", "command": "grep 'urllib.request https://example.com' docs"}
        reason = "403 | forbidden\nretry later"
        if agent == "codex":
            if tool in ("printed-mention", "caught-exception", "command_execution"):
                command = ('python -c "print(\'urllib.request https://example.com\')"' if tool == "printed-mention"
                           else 'python -c "urllib.request.urlopen(\'https://example.com\')"')
                return [{"type": "item.completed", "item": {
                    "id": "c1", "type": "command_execution", "command": command,
                    "exit_code": 7 if failed else 0, "status": "failed" if failed else "completed",
                    "aggregated_output": "URLError: network is unreachable",
                }}]
            kind = "web_search" if tool == "web_search" else "mcp_tool_call"
            return [{"type": "item.started" if pending else "item.completed", "item": {
                "id": "f1", "type": kind, "tool_name": tool, "arguments": args,
                "query": "q", "status": "failed" if failed else "in_progress" if pending else "completed",
                "error": reason if failed else None,
                "result": {"content": "Example page", "url": "https://example.com"},
            }}]
        if agent == "agy":
            return [{"event": "step_update", "step_update": {
                "step_index": 1, "step_type": "tool", "tool_name": tool, "state": "RUNNING",
                "tool_info": {"parameters": args},
            }}] + ([] if pending else [{"event": "step_update", "step_update": {
                "step_index": 1, "step_type": "tool", "state": "ERROR" if failed else "DONE",
                "tool_info": {"error": reason if failed else None, "output": "Example page"},
            }}])
        if agent == "pi":
            return [{"type": "tool_execution_start", "toolCallId": "f1", "toolName": tool, "args": args}] + (
                [] if pending else [{"type": "tool_execution_end", "toolCallId": "f1", "toolName": tool,
                                     "isError": failed, "result": {"error": reason if failed else None,
                                     "content": [{"type": "text", "text": "Example page"}]}}])
        if agent == "opencode":
            return [{"type": "tool_use", "sessionID": "ses_oc", "part": {
                "type": "tool", "tool": tool, "callID": "f1",
                "state": {
                    "status": "error" if failed else ("running" if pending else "completed"),
                    "input": args, "error": reason if failed else None,
                    "output": "Example page", "time": {"start": 1000, "end": 1200},
                },
            }}]
        return [{"type": "event", "event": {
            "type": "tool_running", "toolCallId": "f1", "toolName": tool, "input": args,
        }}] + ([] if pending else [{"type": "event", "event": {
            "type": "tool_errored" if failed else "tool_completed", "toolCallId": "f1",
            "error": {"message": reason} if failed else None, "result": [{"text": "Example page"}],
        }}])

    def test_per_seat_network_outcome_comes_only_from_recorded_fetch(self):
        import io

        config_path = self._network_config()
        models = NETWORK_SEATS
        cases = [
            ("web_fetch", False, False, "not_verified"),
            ("web_search", True, False, "failed"),
            ("mcp__server__web_fetch", True, False, "failed"),
            ("web_fetch", False, True, "not_verified"),
            ("web_fetch_preview", True, False, "not_verified"),
            ("browser_screenshot", True, False, "not_verified"),
            ("powershell", True, False, "not_verified"),
            ("read", False, False, "not_verified"),
            ("printed-mention", False, False, "not_verified"),
            ("caught-exception", False, False, "not_verified"),
            ("command_execution", True, False, "not_verified"),
        ]
        for idx, (tool, failed, pending, expected) in enumerate(cases):
            for legacy in (False, True):
                rt_id = f"rt-evidence-{idx}-{legacy}"

                def worker(**kwargs):
                    folder = self.runs_dir / kwargs["task_id"]
                    stream_dir = folder if legacy else folder / "turns" / "001"
                    stream_dir.mkdir(parents=True, exist_ok=True)
                    events = self._network_events(kwargs["agent"], tool, failed, pending)
                    (stream_dir / "stream.ndjson").write_text(
                        'invalid json\n[]\n{"type":"unknown","error":"403"}\n'
                        + "\n".join(json.dumps(event) for event in events), encoding="utf-8")
                    (folder / "result.json").write_text(json.dumps({
                        "response": "I fetched the page successfully", "status": "SUCCESS"}), encoding="utf-8")
                    return 1 if idx % 2 and kwargs["model"] == "model-b" else 0

                with self.subTest(tool=tool, legacy=legacy), \
                        mock.patch.dict(os.environ, {"AGY_TASK_AGENTS_CONFIG": str(config_path)}), \
                        mock.patch("agy_task.roundtable.run_headless_agy", side_effect=worker), \
                        mock.patch("sys.stdout", io.StringIO()):
                    main(self._network_cli(rt_id, models, "--network", "--anonymous", "--allow-no-strong"))

                rt_dir = self.runs_dir / "_roundtables" / rt_id
                meta = json.loads((rt_dir / "roundtable.json").read_text(encoding="utf-8"))
                answers = (rt_dir / "answers.md").read_text(encoding="utf-8")
                self.assertEqual(len(meta["network"]["seats"]), 10)
                self.assertIn("## 网络能力", answers)
                for seat in meta["network"]["seats"]:
                    self.assertEqual(seat["outcome"], expected)
                    requested = "是" if seat["requested"] else "否"
                    label = "失败" if expected == "failed" else "未验证"
                    self.assertIn(f"| {seat['role']} | {seat['round']} | {requested} | {label} |", answers)
                    if failed and expected == "failed":
                        self.assertIn("403", seat["evidence"])
                        self.assertIn(r"403 \| forbidden retry later", answers)
                    else:
                        self.assertIsNone(seat["evidence"])
                self.assertIn("I fetched the page successfully", answers)

    def test_explicit_registered_seat_can_join_roundtable(self):
        import io

        cfg = build_model_config()
        path = self.temp_dir / "agents_unqualified.json"
        path.write_text(json.dumps(cfg), encoding="utf-8")
        stderr_buf = io.StringIO()

        def fake_worker(**kwargs):
            folder = self.runs_dir / kwargs["task_id"]
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "result.json").write_text(json.dumps({"response": "ok", "status": "SUCCESS"}), encoding="utf-8")
            return 0

        with mock.patch.dict(os.environ, {"AGY_TASK_AGENTS_CONFIG": str(path)}), \
                mock.patch("agy_task.roundtable.run_headless_agy", side_effect=fake_worker) as worker, \
                mock.patch("sys.stdout", io.StringIO()), \
                mock.patch("sys.stderr", stderr_buf):
            main(self._network_cli("rt-unqualified", "codex/model-a,agy/model-c", "--rounds", "1"))
        self.assertNotIn("lacks task_role", stderr_buf.getvalue())
        self.assertEqual(worker.call_count, 2)

    def test_explicit_network_seat_without_declared_capability_refused(self):
        import io

        cfg = build_model_config()
        cfg["agents"]["commandcode"]["models"]["model-c"]["network"] = False
        path = self.temp_dir / "agents_no_network.json"
        path.write_text(json.dumps(cfg), encoding="utf-8")
        stderr_buf = io.StringIO()

        def fake_worker(**kwargs):
            raise AssertionError("worker must not start for an unqualified seat")

        with mock.patch.dict(os.environ, {"AGY_TASK_AGENTS_CONFIG": str(path)}), \
                mock.patch("agy_task.roundtable.run_headless_agy", side_effect=fake_worker) as worker, \
                mock.patch("sys.stdout", io.StringIO()), \
                mock.patch("sys.stderr", stderr_buf), \
                self.assertRaises(SystemExit) as cm:
            main(self._network_cli("rt-net-cap", "codex/model-a,commandcode/model-c", "--rounds", "1"))
        self.assertEqual(cm.exception.code, 2)
        self.assertIn("network capability", stderr_buf.getvalue())
        self.assertEqual(worker.call_count, 0)

    def test_unreadable_seat_evidence_keeps_other_seat_results(self):
        import io

        rt_id = "rt-net-bad-evidence"

        def worker(**kwargs):
            folder = self.runs_dir / kwargs["task_id"] / "turns"
            good = self._network_events(kwargs["agent"], "web_fetch", failed=True)
            bad = [{"type": "item.completed", "item": {
                "id": "c1", "type": "command_execution", "command": "python check.py",
                "exit_code": 0, "status": "completed", "duration_seconds": "not-a-number"}}]
            for turn, events in (("001", good), ("002", bad if kwargs["model"] == "model-b" else [])):
                turn_dir = folder / turn
                turn_dir.mkdir(parents=True)
                (turn_dir / "stream.ndjson").write_text(
                    "\n".join(json.dumps(event) for event in events), encoding="utf-8")
            (self.runs_dir / kwargs["task_id"] / "result.json").write_text(
                json.dumps({"response": "ok", "status": "SUCCESS"}), encoding="utf-8")
            return 0

        with mock.patch.dict(os.environ, {"AGY_TASK_AGENTS_CONFIG": str(self._network_config())}), \
                mock.patch("agy_task.roundtable.run_headless_agy", side_effect=worker), \
                mock.patch("sys.stdout", io.StringIO()):
            main(self._network_cli(rt_id, "codex/model-a,codex/model-b,pi/model-smoke,agy/model-a", "--allow-no-strong"))

        rt_dir = self.runs_dir / "_roundtables" / rt_id
        self.assertTrue((rt_dir / "roundtable.json").exists())
        meta = json.loads((rt_dir / "roundtable.json").read_text(encoding="utf-8"))
        seats = {(seat["role"], seat["round"]): seat for seat in meta["network"]["seats"]}
        self.assertEqual(seats[("怀疑者", 1)]["outcome"], "failed")
        self.assertIn("403", seats[("怀疑者", 1)]["evidence"])
        self.assertEqual(seats[("架构师", 1)]["outcome"], "not_verified")
        self.assertIn("证据无法解析", seats[("架构师", 1)]["evidence"])
        answers = (rt_dir / "answers.md").read_text(encoding="utf-8")
        self.assertIn("证据无法解析", answers)
        self.assertIn("| 怀疑者 | 1 | 是 | 失败 |", answers)

    def test_six_seat_roundtable_opens_all_seats_opencode_network_and_round2_peers(self):
        import io

        recorded_calls = []

        def fake_worker(**kwargs):
            recorded_calls.append(kwargs)
            task_id = kwargs["task_id"]
            folder = self.runs_dir / task_id
            turn_dir = folder / "turns" / "001"
            turn_dir.mkdir(parents=True, exist_ok=True)
            is_r1 = "-r1-" in task_id
            tag = task_id.split("-r1-")[-1] if is_r1 else task_id.split("-r2-")[-1]
            marker = f"R1_ANSWER_UNIQUE_{tag}" if is_r1 else f"R2_REVIEW_{tag}"
            if kwargs["agent"] == "opencode" and is_r1:
                events = self._network_events("opencode", "webfetch", failed=False)
                (turn_dir / "stream.ndjson").write_text(
                    "\n".join(json.dumps(e) for e in events), encoding="utf-8")
            (folder / "result.json").write_text(
                json.dumps({"response": marker, "status": "SUCCESS"}), encoding="utf-8")
            return 0

        with mock.patch.dict(os.environ, self._synthetic_env()), \
                mock.patch("agy_task.roundtable.run_headless_agy", side_effect=fake_worker), \
                mock.patch("sys.stdout", io.StringIO()):
            main(self._network_cli("rt-six-real", None, "--rounds", "2"))

        r1_calls = [c for c in recorded_calls if "-r1-" in c["task_id"]]
        r2_calls = [c for c in recorded_calls if "-r2-" in c["task_id"]]
        self.assertEqual(len(r1_calls), 5)
        self.assertEqual(len(r2_calls), 5)
        self.assertEqual([c["agent"] for c in r1_calls].count("opencode"), 2)
        self.assertEqual([c["agent"] for c in r1_calls].count("codex"), 2)
        for call in recorded_calls:
            self.assertIs(call["network"], True)

        r1_dir = self.runs_dir / "_roundtables" / "rt-six-real" / "r1"
        r1_files = sorted(r1_dir.glob("position-*.md"))
        self.assertEqual(len(r1_files), 5)
        saved_all = "\n".join(p.read_text(encoding="utf-8") for p in r1_files)
        r1_markers = [f"R1_ANSWER_UNIQUE_{c['task_id'].split('-r1-')[-1]}" for c in r1_calls]
        for marker in r1_markers:
            self.assertIn(marker, saved_all)
        for r2_call in r2_calls:
            for marker in r1_markers:
                self.assertNotIn(marker, r2_call["prompt"])
            for r1_file in r1_files:
                self.assertIn(str(r1_file.resolve()), r2_call["prompt"])

        meta = json.loads((self.runs_dir / "_roundtables" / "rt-six-real" / "roundtable.json").read_text(encoding="utf-8"))
        self.assertEqual(meta.get("r1_dir"), str(r1_dir.resolve()))
        self.assertEqual(len(meta["roles"]), 5)
        self.assertEqual(len({r["worker_id_r1"] for r in meta["roles"]}), 5)
        self.assertEqual(len({r["worker_id_r2"] for r in meta["roles"]}), 5)

    def test_roundtable_defaults_to_two_rounds_when_rounds_omitted(self):
        import io

        calls = []

        def fake_worker(**kwargs):
            calls.append(kwargs)
            folder = self.runs_dir / kwargs["task_id"]
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "result.json").write_text(json.dumps({"response": "ok", "status": "SUCCESS"}), encoding="utf-8")
            return 0

        with mock.patch.dict(os.environ, self._synthetic_env()), \
                mock.patch("agy_task.roundtable.run_headless_agy", side_effect=fake_worker), \
                mock.patch("sys.stdout", io.StringIO()):
            main(self._network_cli("rt-default-2r", None))

        meta = json.loads((self.runs_dir / "_roundtables" / "rt-default-2r" / "roundtable.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["rounds"], 2)
        self.assertEqual(len(calls), 10)
        self.assertEqual(len(list((self.runs_dir / "_roundtables" / "rt-default-2r" / "r1").glob("position-*.md"))), 5)

    def test_roundtable_aborts_nonzero_when_all_strong_seats_fail(self):
        import io

        calls = []

        def fake_worker(**kwargs):
            calls.append(kwargs)
            folder = self.runs_dir / kwargs["task_id"]
            folder.mkdir(parents=True, exist_ok=True)
            is_strong = (kwargs["agent"], kwargs["model"]) in STRONG_NETWORK_TARGETS
            status = "ERROR" if is_strong else "SUCCESS"
            (folder / "result.json").write_text(
                json.dumps({"response": "" if is_strong else "ds ok", "status": status, "error": "quota" if is_strong else ""}),
                encoding="utf-8",
            )
            return 1 if is_strong else 0

        stderr_buf = io.StringIO()
        with mock.patch.dict(os.environ, self._synthetic_env()), \
                mock.patch("agy_task.roundtable.run_headless_agy", side_effect=fake_worker), \
                mock.patch("sys.stdout", io.StringIO()), \
                mock.patch("sys.stderr", stderr_buf), \
                self.assertRaises(SystemExit) as cm:
            main(self._network_cli("rt-strong-fail", None))

        self.assertNotEqual(cm.exception.code, 0)
        self.assertIn("strong", stderr_buf.getvalue().lower())
        # Exhaust each failed required strong seat's backups before refusing round 2.
        self.assertEqual(len(calls), 8)
        self.assertFalse(any("-r2-" in c["task_id"] for c in calls))
        meta = json.loads((self.runs_dir / "_roundtables" / "rt-strong-fail" / "roundtable.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["status"], "FAILED")

    def test_roundtable_allows_pure_deepseek_without_allow_no_strong(self):
        import io

        ds_only = "opencode/model-b,opencode/model-b"
        calls = []

        def fake_worker(**kwargs):
            calls.append(kwargs)
            folder = self.runs_dir / kwargs["task_id"]
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "result.json").write_text(json.dumps({"response": "ds ok", "status": "SUCCESS"}), encoding="utf-8")
            return 0

        for rt_id, extra in (("rt-no-strong-default", ()), ("rt-no-strong-allowed", ("--allow-no-strong",))):
            calls.clear()
            with mock.patch.dict(os.environ, self._synthetic_env()), \
                    mock.patch("agy_task.roundtable.run_headless_agy", side_effect=fake_worker), \
                    mock.patch("sys.stdout", io.StringIO()):
                main(self._network_cli(rt_id, ds_only, *extra))
            self.assertEqual(len(calls), 4)
            meta = json.loads((self.runs_dir / "_roundtables" / rt_id / "roundtable.json").read_text(encoding="utf-8"))
            self.assertEqual(meta["status"], "SUCCESS")

    def test_roundtable_requires_at_least_one_required_seat_success(self):
        import io

        ds_only = "opencode/model-b,opencode/model-b"
        calls = []

        def fake_fail(**kwargs):
            calls.append(kwargs)
            folder = self.runs_dir / kwargs["task_id"]
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "result.json").write_text(json.dumps({"response": "", "status": "ERROR", "error": "quota"}), encoding="utf-8")
            return 1

        stderr_buf = io.StringIO()
        with mock.patch.dict(os.environ, self._synthetic_env()), \
                mock.patch("agy_task.roundtable.run_headless_agy", side_effect=fake_fail), \
                mock.patch("sys.stdout", io.StringIO()), \
                mock.patch("sys.stderr", stderr_buf), \
                self.assertRaises(SystemExit) as cm:
            main(self._network_cli("rt-all-required-fail", ds_only))
        self.assertNotEqual(cm.exception.code, 0)
        self.assertIn("required roundtable seats", stderr_buf.getvalue())
        self.assertEqual(len(calls), 2)
        meta = json.loads((self.runs_dir / "_roundtables" / "rt-all-required-fail" / "roundtable.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["status"], "FAILED")

        def fake_partial(**kwargs):
            folder = self.runs_dir / kwargs["task_id"]
            folder.mkdir(parents=True, exist_ok=True)
            ok = "-r1-1-" in kwargs["task_id"]
            payload = {"response": "ok" if ok else "", "status": "SUCCESS" if ok else "ERROR"}
            if not ok:
                payload["error"] = "quota"
            (folder / "result.json").write_text(json.dumps(payload), encoding="utf-8")
            return 0 if ok else 1

        with mock.patch.dict(os.environ, self._synthetic_env()), \
                mock.patch("agy_task.roundtable.run_headless_agy", side_effect=fake_partial), \
                mock.patch("sys.stdout", io.StringIO()):
            main(self._network_cli("rt-one-required-ok", ds_only, "--rounds", "1"))
        meta = json.loads((self.runs_dir / "_roundtables" / "rt-one-required-ok" / "roundtable.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["status"], "SUCCESS")

    def test_strong_seat_guard_uses_explicit_strong_models_and_rejects_empty_answer(self):
        import io

        def fake_ok(**kwargs):
            folder = self.runs_dir / kwargs["task_id"]
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "result.json").write_text(json.dumps({"response": "ok", "status": "SUCCESS"}), encoding="utf-8")
            return 0

        # Non-strong roundtable-qualified models run without --allow-no-strong.
        for label, seats in (
            ("executor_only", "opencode/model-b,opencode/model-b"),
            ("none_class_only", "pi/model-smoke,agy/model-c"),
        ):
            with self.subTest(case=label), \
                    mock.patch.dict(os.environ, self._synthetic_env()), \
                    mock.patch("agy_task.roundtable.run_headless_agy", side_effect=fake_ok) as worker, \
                    mock.patch("sys.stdout", io.StringIO()):
                main(self._network_cli(f"rt-guard-{label}", seats, "--rounds", "1"))
            self.assertEqual(worker.call_count, 2)

        # An explicit strong roundtable target allows the run without --allow-no-strong.
        with mock.patch.dict(os.environ, self._synthetic_env()), \
                mock.patch("agy_task.roundtable.run_headless_agy", side_effect=fake_ok), \
                mock.patch("sys.stdout", io.StringIO()):
            main(self._network_cli("rt-guard-strong", "codex/model-a,opencode/model-b", "--rounds", "1"))

        # Strong seat returning exit 0 + SUCCESS with empty response must NOT satisfy strong-seat requirement.
        empty_calls = []

        def fake_empty_strong(**kwargs):
            empty_calls.append(kwargs)
            folder = self.runs_dir / kwargs["task_id"]
            folder.mkdir(parents=True, exist_ok=True)
            if (kwargs["agent"], kwargs["model"]) == ("codex", "model-a"):
                (folder / "result.json").write_text(json.dumps({"response": "   ", "status": "SUCCESS"}), encoding="utf-8")
                return 0
            if (kwargs["agent"], kwargs["model"]) in (("agy", "model-a"), ("codex", "model-b")):
                (folder / "result.json").write_text(json.dumps({"response": "", "status": "ERROR", "error": "quota"}), encoding="utf-8")
                return 1
            (folder / "result.json").write_text(json.dumps({"response": "ds ok", "status": "SUCCESS"}), encoding="utf-8")
            return 0

        stderr_buf = io.StringIO()
        with mock.patch.dict(os.environ, self._synthetic_env()), \
                mock.patch("agy_task.roundtable.run_headless_agy", side_effect=fake_empty_strong), \
                mock.patch("sys.stdout", io.StringIO()), \
                mock.patch("sys.stderr", stderr_buf), \
                self.assertRaises(SystemExit) as cm:
            main(self._network_cli("rt-empty-strong", "codex/model-a,agy/model-a,opencode/model-b", "--rounds", "2"))
        self.assertNotEqual(cm.exception.code, 0)
        self.assertFalse(any("-r2-" in c["task_id"] for c in empty_calls))
        meta = json.loads((self.runs_dir / "_roundtables" / "rt-empty-strong" / "roundtable.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["status"], "FAILED")

    def test_roundtable_fallback_applies_network_setting(self):
        import io
        from agy_task.runner import ModelAccountUnavailable
        from agy_task.codex_failover import TurnOutcome
        from agy_task.roundtable import cmd_roundtable

        parser = cli.build_parser()
        for net_enabled in (True, False):
            rt_id = f"rt-fb-net-{int(net_enabled)}"
            captured_codex_cmds = []

            def fake_agy_build_cmd(self_backend, *args, **kwargs):
                raise ModelAccountUnavailable("agy quota exhausted")

            def fake_execute_turn(*, active, agent, cmd, processor, **kwargs):
                if agent == "codex":
                    captured_codex_cmds.append(list(cmd))
                processor.conversation_id = f"cid-{agent}-{len(captured_codex_cmds)}"
                processor.last_response_text = "fallback answer"
                return TurnOutcome(exit_code=0, timed_out=False, error=None, stderr="")

            args = parser.parse_args([
                "roundtable", "--question", str(self.question_file), "--why", "test fallback network",
                "--models", "agy/model-a", "--rounds", "1",
                "--id", rt_id, "--cwd", str(self.workspace_dir), "--runs-dir", str(self.runs_dir),
            ])
            args.network = net_enabled
            with self.subTest(network=net_enabled), \
                    mock.patch.dict(os.environ, self._synthetic_env()), \
                    mock.patch("agy_task.backends.agy.AgyBackend.build_cmd", new=fake_agy_build_cmd), \
                    mock.patch("agy_task.runner.codex_failover.execute_turn", side_effect=fake_execute_turn), \
                    mock.patch("agy_task.runner.get_git_info", return_value=("", "main", "")), \
                    mock.patch("agy_task.runner.save_turn_baseline", return_value=None), \
                    mock.patch("agy_task.runner.capture_turn_baseline_state", return_value=("", [])), \
                    mock.patch("agy_task.runner.capture_start_dirty_snapshot", return_value={}), \
                    mock.patch("sys.stdout", io.StringIO()), \
                    mock.patch("sys.stderr", io.StringIO()):
                rc = cmd_roundtable(args)
                self.assertEqual(rc, 0)
                self.assertEqual(len(captured_codex_cmds), 1)
                has_net = "sandbox_workspace_write.network_access=true" in captured_codex_cmds[0]
                self.assertIs(has_net, net_enabled, f"codex cmd={captured_codex_cmds[0]}")
                meta = json.loads((self.runs_dir / "_roundtables" / rt_id / "roundtable.json").read_text(encoding="utf-8"))
                self.assertEqual(meta["network"]["seats"][0]["agent"], "codex")
                self.assertIs(meta["network"]["seats"][0]["requested"], net_enabled)
                run_jsons = sorted(self.runs_dir.glob(f"{rt_id}-*/run.json"))
                self.assertTrue(run_jsons)
                self.assertTrue(all(
                    json.loads(path.read_text(encoding="utf-8"))["budget_sec"] == 3600.0
                    for path in run_jsons), run_jsons)

    def test_strong_seat_service_errors_fall_back_through_configured_chain(self):
        import io
        from agy_task.codex_failover import TurnOutcome
        from agy_task.roundtable import cmd_roundtable

        tried = []

        def fake_execute_turn(*, active, agent, cmd, processor, **kwargs):
            tried.append(agent)
            if agent == "claude":
                processor.last_response_text = "strong fallback answer"
                return TurnOutcome(exit_code=0, timed_out=False, error=None, stderr="")
            return TurnOutcome(exit_code=1, timed_out=False, error=None, stderr="API Error: 503 Service Unavailable")

        args = cli.build_parser().parse_args([
            "roundtable", "--question", str(self.question_file), "--why", "test 503 fallback",
            "--models", "agy/model-a", "--rounds", "1",
            "--id", "rt-503", "--cwd", str(self.workspace_dir), "--runs-dir", str(self.runs_dir),
        ])
        with mock.patch.dict(os.environ, self._synthetic_env()), \
                mock.patch("agy_task.backends.agy.AgyBackend.build_cmd", return_value=["agy"]), \
                mock.patch("agy_task.backends.claude.ClaudeBackend.build_cmd", return_value=["claude"]), \
                mock.patch("agy_task.runner.codex_failover.execute_turn", side_effect=fake_execute_turn), \
                mock.patch("agy_task.runner.get_git_info", return_value=("", "main", "")), \
                mock.patch("agy_task.runner.save_turn_baseline", return_value=None), \
                mock.patch("agy_task.runner.capture_turn_baseline_state", return_value=("", [])), \
                mock.patch("agy_task.runner.capture_start_dirty_snapshot", return_value={}), \
                mock.patch("sys.stdout", io.StringIO()), mock.patch("sys.stderr", io.StringIO()):
            self.assertEqual(cmd_roundtable(args), 0)
        self.assertEqual(tried, ["agy", "codex", "claude"])
        seat = json.loads((self.runs_dir / "_roundtables" / "rt-503" / "roundtable.json").read_text(encoding="utf-8"))
        self.assertEqual(seat["network"]["seats"][0]["agent"], "claude")
        self.assertIs(seat["network"]["seats"][0]["requested"], True)

        # A local launch error on an executor seat keeps the old rule: no Command Code, the seat just fails.
        def launch_fails(*, active, agent, cmd, processor, **kwargs):
            tried.append(agent)
            if agent == "opencode":
                raise OSError(7, "Argument list too long")
            processor.last_response_text = "executor answer"
            return TurnOutcome(exit_code=0, timed_out=False, error=None, stderr="")

        tried.clear()
        args = cli.build_parser().parse_args([
            "roundtable", "--question", str(self.question_file), "--why", "test launch error",
            "--models", "agy/model-a,opencode/model-b", "--rounds", "1",
            "--id", "rt-e2big", "--cwd", str(self.workspace_dir), "--runs-dir", str(self.runs_dir),
        ])
        with mock.patch.dict(os.environ, self._synthetic_env()), \
                mock.patch("agy_task.backends.agy.AgyBackend.build_cmd", return_value=["agy"]), \
                mock.patch("agy_task.backends.opencode.OpenCodeBackend.build_cmd", return_value=["opencode"]), \
                mock.patch("agy_task.runner.codex_failover.execute_turn", side_effect=launch_fails), \
                mock.patch("agy_task.runner.get_git_info", return_value=("", "main", "")), \
                mock.patch("agy_task.runner.save_turn_baseline", return_value=None), \
                mock.patch("agy_task.runner.capture_turn_baseline_state", return_value=("", [])), \
                mock.patch("agy_task.runner.capture_start_dirty_snapshot", return_value={}), \
                mock.patch("sys.stdout", io.StringIO()), mock.patch("sys.stderr", io.StringIO()):
            cmd_roundtable(args)
        self.assertEqual(sorted(tried), ["agy", "opencode"])
        hops = [h for p in self.runs_dir.glob("rt-e2big*/run.json")
                for h in json.loads(p.read_text(encoding="utf-8")).get("quota_fallbacks", [])]
        self.assertEqual(hops, [])

    def test_nested_runner_fallbacks_do_not_repeat_tried_targets(self):
        import io
        from agy_task.codex_failover import TurnOutcome
        from agy_task.roundtable import cmd_roundtable

        original, backup_a, backup_b = "codex/model-a", "codex/model-b", "agy/model-a"
        internal_backup = "claude/model-x"
        cfg = json.loads(self.network_config_path.read_text(encoding="utf-8"))
        for error in ("API Error: 503 Service Unavailable", "429 quota exhausted"):
            for inner_complete, backup_succeeds, healthy_seat in (
                (False, True, True), (False, False, True),
                (True, False, True), (True, False, False),
            ):
                with self.subTest(error=error, inner_complete=inner_complete,
                                  backup_succeeds=backup_succeeds, healthy_seat=healthy_seat):
                    cfg["task_fallbacks"]["roundtable"] = [original, backup_a, internal_backup] + ([backup_b] if inner_complete else [])
                    self.network_config_path.write_text(json.dumps(cfg), encoding="utf-8")
                    calls = []

                    def execute(*, task_id, agent, cmd, processor, **kwargs):
                        target = f"{agent}/{cmd[cmd.index('-m') + 1]}" if agent == "codex" else (
                            backup_b if agent == "agy" else internal_backup)
                        calls.append((task_id, target))
                        if (healthy_seat and "-2-" in task_id) or (backup_succeeds and target == backup_b):
                            processor.last_response_text = "支持：后备补齐"
                            return TurnOutcome(exit_code=0)
                        return TurnOutcome(exit_code=1, stderr=error)

                    rt_id = f"rt-nested-{len(list(self.runs_dir.iterdir()))}"
                    args = cli.build_parser().parse_args(self._network_cli(
                        rt_id, f"{original},{original}", "--rounds", "1"))
                    with mock.patch.dict(os.environ, self._synthetic_env()), \
                            mock.patch("agy_task.backends.agy.AgyBackend.build_cmd", return_value=["agy"]), \
                            mock.patch("agy_task.backends.claude.ClaudeBackend.build_cmd", return_value=["claude"]), \
                            mock.patch("agy_task.runner.codex_failover.execute_turn", side_effect=execute), \
                            mock.patch("agy_task.runner.get_git_info", return_value=("", "main", "")), \
                            mock.patch("agy_task.runner.save_turn_baseline", return_value=None), \
                            mock.patch("agy_task.runner.capture_turn_baseline_state", return_value=("", [])), \
                            mock.patch("agy_task.runner.capture_start_dirty_snapshot", return_value={}), \
                            mock.patch("sys.stdout", io.StringIO()), mock.patch("sys.stderr", io.StringIO()):
                        rc = cmd_roundtable(args)
                    self.assertEqual([target for run_id, target in calls if "-1-" in run_id],
                                     [original, backup_a, internal_backup, backup_b])
                    self.assertEqual([target for run_id, target in calls if "-2-" in run_id],
                                     [original] if healthy_seat else [original, backup_a, internal_backup, backup_b])
                    self.assertEqual(rc, 0 if healthy_seat or backup_succeeds else 1)
                    meta = json.loads((self.runs_dir / "_roundtables" / rt_id / "roundtable.json").read_text())
                    if not inner_complete:
                        self.assertIn("fallback", meta["roles"][0]["worker_id_r1"])
                        self.assertEqual([target for run_id, target in calls if "-1-" in run_id and "fallback" in run_id],
                                         [backup_b])

    @slow
    def test_roundtable_e2e_two_rounds_anonymous(self):
        import re
        from agy_task.roundtable import cmd_roundtable

        cfg = build_model_config()
        for name in ("model-alpha", "model-beta", "model-gamma"):
            cfg["agents"]["pi"]["models"][name] = {
                "channel": "test", "effort": "high", "role": "worker", "bench": "test",
                "task_roles": ["roundtable", "investigation"],
                "review_class": "executor", "review_identity": None,
                "executor_note_roles": [], "network": True,
                "account_tier": None, "anonymous_tokens": [],
            }
        cfg_path = self.temp_dir / "agents_e2e.json"
        cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
        env = {
            "PI_BIN": f"{sys.executable} {self.fake_pi.resolve()}",
            "AGY_TASK_AGENTS_CONFIG": str(cfg_path),
        }
        parser = cli.build_parser()
        args = parser.parse_args([
            "roundtable",
            "--question", str(self.question_file),
            "--models", "model-alpha,model-beta,model-gamma",
            "--why", "test 3-seat 2-round roundtable",
            "--rounds", "2",
            "--anonymous",
            "--allow-no-strong",
            "--group", "arch-choice",
            "--runs-dir", str(self.runs_dir),
            "--id", "rt-e2e-1",
            "--cwd", str(self.workspace_dir),
        ])

        with mock.patch.dict(os.environ, env):
            rc = cmd_roundtable(args)
            self.assertEqual(rc, 0)

        rt_dir = self.runs_dir / "_roundtables" / "rt-e2e-1"
        answers_file = rt_dir / "answers.md"
        self.assertTrue(answers_file.exists(), f"answers.md not found at {answers_file}")

        content = answers_file.read_text(encoding="utf-8")
        headings = re.findall(r"^##\s+([^\n]+)", content, re.M)
        expected_five = ["结论", "共识", "未被驳倒的反对意见", "投票表", "什么会改变结论"]
        filtered = [h for h in headings if any(exp in h for exp in expected_five)]
        self.assertEqual(filtered, expected_five)

        meta_file = rt_dir / "roundtable.json"
        self.assertTrue(meta_file.exists())
        meta = json.loads(meta_file.read_text(encoding="utf-8"))
        self.assertEqual(meta["rounds"], 2)
        self.assertTrue(meta["anonymous"])
        self.assertEqual(len(meta["roles"]), 3)
        self.assertFalse(any(r["reused_default"] for r in meta["roles"]))


if __name__ == "__main__":
    unittest.main()
