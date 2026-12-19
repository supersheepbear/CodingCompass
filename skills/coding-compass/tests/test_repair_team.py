"""Repair diagnosis with real git snapshots and a fake model dispatch."""

import argparse
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

os.environ["CODING_COMPASS_TEST"] = "1"

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from agy_task import repair_team as team
from agy_task.commands import repair_team_cmd

TEST_SEATS = (
    "codex/gpt-6.1-sol",
    "agy/gemini-4-hydrogen-high",
    "agy/gemini-4-hydrogen-high",
)
TEST_SYNTHESIS = "agy/claude-opus-5-5-high"


@contextlib.contextmanager
def harness(case):
    # Python 3.14's mode=0o700 temp dirs exclude the Windows sandbox token.
    tmp_path = Path(tempfile.gettempdir()).resolve() / f"rt-s3-{uuid.uuid4().hex}"
    assert tmp_path.parent == Path(tempfile.gettempdir()).resolve() and tmp_path.name.startswith("rt-s3-")
    tmp_path.mkdir()
    case.addCleanup(shutil.rmtree, tmp_path, onexc=lambda f, p, e: (Path(p).chmod(0o777), f(p)))
    stack = contextlib.ExitStack()
    case.addCleanup(stack.close)
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=repo).decode().strip()

    git("init", "-q")
    (repo / "source.txt").write_text("original\n", encoding="utf-8")
    git("add", "source.txt")
    # Create a baseline without git commit; this turn must never run that command.
    identity = {"GIT_AUTHOR_NAME": "Repair tests", "GIT_AUTHOR_EMAIL": "tests@example.invalid",
                "GIT_COMMITTER_NAME": "Repair tests", "GIT_COMMITTER_EMAIL": "tests@example.invalid"}
    stack.enter_context(mock.patch.dict(os.environ, identity))
    baseline = git("commit-tree", git("write-tree"), "-m", "test baseline")
    git("update-ref", "HEAD", baseline)
    brief = tmp_path / "brief.md"
    brief.write_text("Investigate the broken public entry.\n", encoding="utf-8")
    args = argparse.Namespace(brief=str(brief), cwd=str(repo), baseline=baseline, id="diagnosis",
                              why="recurring hard bug", seats=None, network=True,
                              runs_dir=str(tmp_path / "runs"), timeout="2s")
    h = SimpleNamespace(args=args, repo=repo, calls=[], mode=None, unresolved=[], errors=[],
                        folder=Path(args.runs_dir) / "_repair" / args.id, checked=[])
    agents = {}
    for agent, model in (target.split("/", 1) for target in (*TEST_SEATS, TEST_SYNTHESIS)):
        agents.setdefault(agent, {"models": {}})["models"][model] = {
            "effort": "high", "task_roles": ["repair_diagnose", "repair_synthesis"],
        }
    stack.enter_context(mock.patch.object(team, "load_agent_config", lambda: {
        "agents": agents,
        "repair_diagnosis": {"seats": list(TEST_SEATS), "synthesis": TEST_SYNTHESIS},
    }))

    def check(path, cwd):
        h.checked.append((path, cwd))
        case.assertEqual(json.loads(path.read_text(encoding="utf-8")), {"schema_version": 1})
        return SimpleNamespace(errors=h.errors, unresolved=h.unresolved, ok=not h.errors,
                               can_leave_diagnosis=not h.errors and not h.unresolved)

    real_check = team._check_contract
    stack.enter_context(mock.patch.object(team, "_check_contract", lambda p, c: real_check(
        p, c) if h.mode in ("real-valid", "real-unresolved", "synthesis-unresolved", "real-malformed")
        else check(p, c)))
    barrier = threading.Barrier(3, timeout=5)

    def dispatch(**kwargs):
        h.calls.append(kwargs)
        run_record = kwargs["runs_dir"] / kwargs["task_id"] / "run.json"
        assert json.loads(run_record.read_text())["group"] == "investigation"
        synthesis = kwargs["task_id"].endswith("-synthesis")
        seat_index = 4 if synthesis else int(kwargs["task_id"].split("-")[2])
        directory = run_record.parent
        run_record.write_text(json.dumps({"group": "investigation", "agent": kwargs["agent"],
                                          "model": kwargs["model"]}))
        turn = directory / "turns" / "001"
        turn.mkdir(parents=True)
        (turn / "result.json").write_text(json.dumps({"status": "SUCCESS"}))
        if not synthesis and h.mode != "existing-runner":
            barrier.wait()  # Sequential dispatch cannot pass this barrier.
        failures = {"interrupt": KeyboardInterrupt(), "system-exit": SystemExit(130),
                    "seat-error": RuntimeError("backend unavailable"),
                    "seat-timeout": TimeoutError("seat timed out")}
        if seat_index == 2 and h.mode in failures:
            raise failures[h.mode]
        if h.mode == "synthesis-error" and synthesis:
            raise RuntimeError("synthesis unavailable")
        if h.mode == "violation" and seat_index == 1:
            (repo / "source.txt").write_text("changed\n", encoding="utf-8")
            (repo / "new name.txt").write_text("created\n", encoding="utf-8")
        if h.mode == "head-change" and seat_index == 1:
            git("update-ref", "HEAD", git("commit-tree", git("write-tree"), "-p", baseline, "-m", "changed HEAD"))
        data = {"contract": {"schema_version": 1}, "unresolved": ""} if synthesis else {
            "root_cause_hypotheses": ["hypothesis"], "evidence": ["source.txt:1"],
            "counter_evidence": [], "open_disagreements": []}
        if h.mode == "missing-contract" and synthesis:
            data.pop("contract")
        if h.mode == "missing-unresolved" and synthesis:
            data.pop("unresolved")
        if h.mode == "bad-shape" and seat_index == 2:
            data.pop("evidence")
        if h.mode == "disagreements" and seat_index == 2:
            data["open_disagreements"] = ["Legal empty input remains disputed."]
        if synthesis and h.mode in ("real-valid", "real-unresolved", "synthesis-unresolved", "real-malformed"):
            contract = {"schema_version": 1, "issue": {"repo": "owner/repo", "number": 118,
                        "source_version": "approved comment"}, "baseline_sha": baseline,
                        "allowed_paths": ["source.txt"], "public_entries": ["load"],
                        "rows": [{"id": "one", "kind": "accept", "entry": "load", "given": "data",
                                  "when": "loaded", "then": "visible", "public_error": None,
                                  "state_change": {}, "oracle": {"type": "hand_calc", "source": "rule"}}],
                        "field_sources": [], "unresolved": []}
            if h.mode == "real-malformed":
                contract.update(issue=None, field_sources="invalid")
                contract.pop("unresolved")
                contract["rows"][0].pop("state_change")
            if h.mode == "real-unresolved":
                contract["unresolved"] = ["independent answer missing"]
            data["contract"] = contract
            data["unresolved"] = "Compatibility needs user decision" if h.mode == "synthesis-unresolved" else ""
        response = json.dumps(data)
        if h.mode == "bad-json" and seat_index == 2:
            response = "not JSON"
        if h.mode == "fenced":
            response = "```json\n" + response + "\n```"
        result, rc = {"status": "SUCCESS", "response": response}, 0
        if h.mode == "seat-status-timeout" and seat_index == 2:
            result["status"], rc = "TIMEOUT", 1
        if h.mode == "reported-cost":
            result.update(cost=0.01, network_effective=kwargs["agent"] == "codex")
        if not (h.mode == "missing-result" and seat_index == 2):
            (directory / "result.json").write_text(json.dumps(result), encoding="utf-8")
        if h.mode in ("retry", "fallback", "same-agent-fallback", "hidden-retries", "missing-ledger") and seat_index == 2:
            run = json.loads(run_record.read_text())
            if h.mode in ("fallback", "same-agent-fallback"):
                target_agent = "codex" if h.mode == "fallback" else kwargs["agent"]
                run.update(agent=target_agent, model="replacement", quota_fallbacks=[{
                    "turn": 1, "from_agent": kwargs["agent"], "from_model": kwargs["model"],
                    "to_agent": target_agent, "to_model": "replacement"}])
            if h.mode == "retry":
                run["account_switches"] = [{"turn": 1, "reason": "quota_exhausted"}]
            if h.mode in ("fallback", "retry"):
                next_turn = directory / "turns" / "002"
                next_turn.mkdir()
                (next_turn / "result.json").write_text(json.dumps({"status": "SUCCESS"}))
            if h.mode == "hidden-retries":
                run["provider"] = "custom"
            if h.mode == "missing-ledger":
                shutil.rmtree(directory / "turns")
            run_record.write_text(json.dumps(run))
        guard_edits = {"guard-exclude": repo / ".git" / "info" / "exclude", "guard-exclude-secret": repo / ".git" / "info" / "exclude", "guard-other": repo / "source.txt"}
        if h.mode in guard_edits and seat_index == 3:
            journal = repo.parent / "guard-record.json"
            if h.mode.startswith("guard-exclude"):
                original, exclude = b"# original\n", guard_edits[h.mode]
                temporary = original + b".commandcode/\n"
                exclude.write_bytes(temporary[:-1] if h.mode == "guard-exclude" else original + b"/secret.txt\n.commandcode/\n")
                journal.write_text(json.dumps({"path": str(exclude), "original": original.hex(), "temporary": temporary.hex(), "remove_directory": False}))
            raise RuntimeError(f"Command Code guard preserved unexpected edit: {guard_edits[h.mode]}; original retained in {journal}")
        return rc

    stack.enter_context(mock.patch.object(team.roundtable, "run_headless_agy", dispatch))
    yield h


class RepairTeamTest(unittest.TestCase):
    def test_diagnose_runs_all_seats_alongside_an_active_writer(self):
        from agy_task import runner
        from agy_task.codex_failover import TurnOutcome

        def reply(*, processor, on_started, **kwargs):
            on_started()
            if processor.task_id.endswith("-synthesis"):
                response = {"contract": {"schema_version": 1}, "unresolved": ""}
            else:
                response = {"root_cause_hypotheses": ["hypothesis"], "evidence": ["source.txt:1"],
                            "counter_evidence": [], "open_disagreements": []}
            processor.result_data = {"status": "SUCCESS", "response": json.dumps(response)}
            return TurnOutcome(exit_code=0)

        with harness(self) as h:
            writer = Path(h.args.runs_dir) / "writer" / "run.json"
            writer.parent.mkdir(parents=True)
            writer.write_text(json.dumps({"cwd": str(h.repo), "latest_status": "RUNNING",
                                          "task_role": "worker"}), encoding="utf-8")
            with (
                mock.patch.object(team.roundtable, "run_headless_agy", runner.run_headless_agy),
                mock.patch.object(runner, "is_aswap_enabled", return_value=False),
                mock.patch("agy_task.backends.agy.AgyBackend.setup_guard"),
                mock.patch("agy_task.backends.agy.AgyBackend.build_cmd", return_value=["fake-agy"]),
                mock.patch("agy_task.backends.codex.CodexBackend.setup_guard"),
                mock.patch("agy_task.backends.codex.CodexBackend.build_cmd", return_value=["fake-codex"]),
                mock.patch.object(runner.codex_failover, "execute_turn", side_effect=reply) as execute,
                mock.patch("agy_task.backends.commit._git") as commit_git,
                contextlib.redirect_stdout(io.StringIO()),
            ):
                self.assertEqual(team.cmd_diagnose(h.args), 0)
            self.assertEqual(execute.call_count, 4)
            commit_git.assert_not_called()
            self.assertEqual(len(list((h.folder / "seats").glob("*/diagnosis.json"))), 3)
            self.assertEqual(json.loads((h.folder / "state.json").read_text())["state"], "diagnosed")

    def test_contract_outcomes_and_budget(self):
        for outcome in ("diagnosed", "unresolved", "rejected", "disagreements", "guard-exclude", "guard-exclude-secret"):
            with self.subTest(outcome=outcome), harness(self) as h:
                expected = outcome
                if outcome == "unresolved":
                    h.unresolved = ["independent answer needed"]
                if outcome == "rejected":
                    h.errors = ["wrong schema", "missing oracle"]
                if outcome == "disagreements":
                    h.mode, expected = "disagreements", "unresolved"
                if outcome.startswith("guard-exclude"):
                    h.mode, expected = outcome, "diagnosed" if outcome == "guard-exclude" else "partial"
                with contextlib.redirect_stdout(io.StringIO()) as out:
                    self.assertEqual(team.cmd_diagnose(h.args), (2 if expected == "rejected" else 1 if expected == "partial" else 0))
                state = json.loads((h.folder / "state.json").read_text())
                self.assertEqual((state["state"], state["implementation_started"], json.loads(out.getvalue())["state"]), (expected, False, expected))
                budget = json.loads((h.folder / "budget.json").read_text())
                self.assertEqual((len(h.checked), budget["model_calls_used"], len(h.calls)), (1, 4, 4))
                self.assertTrue(budget["cost"] == "unknown" and budget["wall_seconds"] >= 0 and
                                all(call["status"] == "success" for call in budget["calls"]) == (expected != "partial"))
                self.assertEqual(len(list((h.folder / "seats").glob("*/diagnosis.json"))), 2 if expected == "partial" else 3)
                for path in (h.folder / "seats").glob("*/diagnosis.json"):
                    self.assertEqual(json.loads(path.read_text())["baseline"], h.args.baseline)
                self.assertTrue((h.folder / "contract.json").is_file() and (h.folder / "unresolved.md").is_file())
                if h.mode == "disagreements":
                    self.assertIn("Legal empty input remains disputed.", (h.folder / "unresolved.md").read_text())
                self.assertTrue(all(c["guard"] and not c["no_account_check"] and c["timeout_sec"] == 2 and "READ-ONLY" in c["prompt"] for c in h.calls))
                self.assertTrue("hypothesis" not in h.calls[1]["prompt"] and "hypothesis" in h.calls[3]["prompt"])
                self.assertIn("repository-relative", h.calls[3]["prompt"])
                if h.mode == "guard-exclude":
                    self.assertTrue(state["seats"][2]["guard_note"])
                elif h.mode == "guard-exclude-secret":
                    self.assertEqual(state["seats"][2]["status"], "failed")
                    self.assertTrue(any("unexpected edit" in error for error in state["errors"]))
                self.assertEqual(sorted(c["agent"] + "/" + c["model"] for c in h.calls[:3]), sorted(TEST_SEATS))
                self.assertEqual([c["task_role"] for c in h.calls], ["repair_diagnose"] * 3 + ["repair_synthesis"])
                self.assertEqual((h.calls[3]["agent"], h.calls[3]["model"]), tuple(TEST_SYNTHESIS.split("/", 1)))

    def test_partial_outputs_survive(self):
        modes = ("seat-error", "seat-timeout", "seat-status-timeout", "bad-json", "bad-shape",
                 "missing-result", "synthesis-error", "missing-contract", "missing-unresolved", "existing-runner", "guard-other")
        for mode in modes:
            with self.subTest(mode=mode), harness(self) as h:
                h.mode = mode
                if mode == "existing-runner":
                    slug = TEST_SEATS[1].split("/", 1)[1]
                    (Path(h.args.runs_dir) / f"repair-diagnosis-2-{slug}").mkdir(parents=True)
                self.assertEqual(team.cmd_diagnose(h.args), 1)
                state = json.loads((h.folder / "state.json").read_text())
                self.assertEqual((state["state"], bool(state["errors"]), state["implementation_started"]), ("partial", True, False))
                self.assertEqual(len(h.calls), (3 if mode == "existing-runner" else 4))
                if mode == "existing-runner":
                    self.assertEqual((state["seats"][1]["attempt_count"], state["seats"][1]["attempts"]), (0, []))
                self.assertGreaterEqual(len(list((h.folder / "seats").glob("*/diagnosis.json"))), 2)

    def test_read_only_violation(self):
        for mode, dirty_before in (("violation", False), ("violation", True), ("head-change", False)):
            with self.subTest(mode=mode, dirty_before=dirty_before), harness(self) as h:
                h.mode = mode
                (h.repo / "untouched-dirty.txt").write_text("preexisting\n", encoding="utf-8")
                if dirty_before:
                    (h.repo / "source.txt").write_text("already dirty\n", encoding="utf-8")
                self.assertEqual(team.cmd_diagnose(h.args), 1)
                state = json.loads((h.folder / "state.json").read_text())
                if mode == "violation":
                    self.assertEqual(set(state["changed_paths"]), {"source.txt", "new name.txt"})
                    self.assertEqual((state["before"]["head"], state["after"]["head"]), (h.args.baseline, h.args.baseline))
                else:
                    self.assertEqual(state["changed_paths"], ["HEAD/index"])
                    self.assertNotEqual(state["before"]["head"], state["after"]["head"])
                self.assertTrue(state["state"] == "partial" and any("read-only violation" in error for error in state["errors"]))

    def test_preflight_lists_all_errors_and_existing_run_is_preserved(self):
        for synthesis in ("unknown/synthesis", ""):
            with self.subTest(synthesis=synthesis), harness(self) as h:
                h.args.seats = "unknown/one,codex/missing,other/two"
                h.args.synthesis = synthesis
                h.args.baseline, h.args.why, h.args.timeout = "missing", " ", "-2s"
                h.args.brief = str(h.repo / "missing.md")
                self.assertEqual(team.cmd_diagnose(h.args), 2)
                state = json.loads((h.folder / "state.json").read_text())
                self.assertEqual((state["state"], len(state["errors"])), ("rejected", 8))
                self.assertTrue(all(any(token in e for e in state["errors"]) for token in ("unknown/one", "codex/missing", "other/two", "--baseline", "--why", "--brief", "--timeout")))
                self.assertEqual((h.calls, json.loads((h.folder / "budget.json").read_text())["model_calls_used"]), ([], 0))
                original = (h.folder / "state.json").read_bytes()
                self.assertEqual(team.cmd_diagnose(h.args), 2)
                self.assertEqual((h.folder / "state.json").read_bytes(), original)

    def test_interrupt_leaves_last_state(self):
        for mode in ("interrupt", "system-exit", "coordinator-interrupt"):
            with self.subTest(mode=mode), harness(self) as h:
                h.mode = mode
                patched = contextlib.nullcontext()
                if mode == "coordinator-interrupt":
                    completed = team.as_completed

                    def interrupt(futures, completed=completed):
                        yield next(completed(futures))
                        snapshot = json.loads((h.folder / "state.json").read_text())
                        self.assertEqual(sum(c["status"] == "success" for c in snapshot["seats"]), 1)
                        raise KeyboardInterrupt

                    patched = mock.patch.object(team, "as_completed", interrupt)
                with patched:
                    self.assertEqual(team.cmd_diagnose(h.args), 1)
                state = json.loads((h.folder / "state.json").read_text())
                budget = json.loads((h.folder / "budget.json").read_text())
                self.assertEqual((state["state"], state["interrupted"]), ("partial", True))
                self.assertEqual(budget["model_calls_used"], 3)
                self.assertTrue(mode == "coordinator-interrupt" or any(c["status"] == "interrupted" for c in budget["calls"]))
                expected = 3 if mode == "coordinator-interrupt" else 2
                self.assertEqual((len(list((h.folder / "seats").glob("*/diagnosis.json"))), len(h.calls)),
                                 (expected, 3))
                self.assertEqual(state["before"], state["after"])

    def test_cli_override_and_network_accounting(self):
        for network, mode in ((True, "fenced"), (False, None), (True, "reported-cost")):
            with self.subTest(network=network, mode=mode), harness(self) as h:
                parser = argparse.ArgumentParser()
                repair_team_cmd.register(parser.add_subparsers(dest="command"))
                argv = ["repair-team", "diagnose", "--seats", ",".join(reversed(TEST_SEATS)),
                        "--synthesis", TEST_SEATS[1]]
                for key in ("brief", "cwd", "baseline", "id", "why", "runs_dir", "timeout"):
                    argv += ["--" + key.replace("_", "-"), str(getattr(h.args, key))]
                if network:
                    argv.append("--network")
                h.mode = mode
                with self.assertRaises(SystemExit) as exit_info:
                    repair_team_cmd.run(parser.parse_args(argv))
                self.assertEqual(exit_info.exception.code, 0)
                state = json.loads((h.folder / "state.json").read_text())
                self.assertEqual((h.calls[-1]["agent"], h.calls[-1]["model"]),
                                 tuple(TEST_SEATS[1].split("/", 1)))
                for call in h.calls:
                    if call["agent"] == "codex":
                        self.assertEqual(call["network"], network)
                    else:
                        self.assertNotIn("network", call)
                self.assertEqual(sorted(c["agent"] for c in h.calls[:3]), sorted(t.split("/", 1)[0] for t in TEST_SEATS))
                for seat in state["seats"]:
                    expected = (seat["agent"] == "codex") if mode == "reported-cost" else "unknown"
                    self.assertEqual((seat["network_requested"], seat["network_effective"],
                                      bool(seat["network_reason"])), (network, expected, True))
                if mode == "reported-cost":
                    self.assertEqual(json.loads((h.folder / "budget.json").read_text())["cost"], [0.01] * 4)

    def test_real_contract_boundary(self):
        for mode, expected in (("real-valid", "diagnosed"), ("real-unresolved", "unresolved"),
                               ("synthesis-unresolved", "unresolved"), ("real-malformed", "rejected")):
            with self.subTest(mode=mode), harness(self) as h:
                h.mode = mode
                with contextlib.redirect_stdout(io.StringIO()) as out:
                    self.assertEqual(team.cmd_diagnose(h.args), (2 if expected == "rejected" else 0))
                state = json.loads(out.getvalue())
                self.assertEqual((state["state"], state["artifact_dir"]), (expected, str(h.folder)))
                if expected == "rejected":
                    self.assertTrue(all(any(field in error for error in state["errors"])
                                        for field in ("issue", "field_sources", "unresolved", "state_change")))

    def test_runner_attempt_evidence(self):
        for mode, count in (("retry", 5), ("fallback", 5), ("same-agent-fallback", 5),
                            ("hidden-retries", "unknown"), ("missing-ledger", "unknown")):
            with self.subTest(mode=mode), harness(self) as h:
                h.mode = mode
                self.assertEqual(team.cmd_diagnose(h.args), (0 if mode == "retry" else 1))
                budget = json.loads((h.folder / "budget.json").read_text())
                self.assertEqual((budget["model_calls_used"], budget["runner_dispatches"]), (count, 4))
                seat = next(c for c in budget["calls"] if c["name"].startswith("2-"))
                if "fallback" in mode:
                    self.assertEqual((seat["model_changed"], seat["actual_model"]), (True, "replacement"))
                    self.assertEqual([a["model"] for a in seat["attempts"]],
                                     [TEST_SEATS[1].split("/", 1)[1], "replacement"])
                    self.assertEqual(json.loads(next((h.folder / "seats").glob("2-*/diagnosis.json")).read_text())["model"], "replacement")
                if count == "unknown":
                    self.assertTrue(seat["accounting_gaps"])


if __name__ == "__main__":
    unittest.main()
