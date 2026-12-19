"""Review verdict parsing and real CLI argv construction."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from batch_test_helpers import _manifest, _options

from agy_task import cli, review_snapshot
from agy_task.batch import DEFAULT_MAX_PARALLEL, LocalOperations, Ticket, load_manifest, review_verdict
from agy_task.agent_config import load_agent_config
from agy_task.commands import batch_cmd
from model_config_fixtures import build_model_config

os.environ.setdefault("CODING_COMPASS_TEST", "1")
os.environ.setdefault("AGY_TASK_BRIEF_CHECK", "0")
for _v in ("AGY_TASK_RUN_ID", "AGY_TASK_RUNS_DIR", "AGY_TASK_AGENTS_CONFIG"):
    os.environ.pop(_v, None)


class TestReviewAndCommands(unittest.TestCase):
    def test_batch_defaults_reach_worker_spawn_and_manifest_reviewers(self):
        with tempfile.TemporaryDirectory(prefix="test_batch_defaults_") as temp:
            root = Path(temp)
            manifest = _manifest(root, [{"id": "A"}, {"id": "B", "reviewers": 2}])
            entries = json.loads(manifest.read_text(encoding="utf-8"))
            del entries[0]["reviewers"]
            manifest.write_text(json.dumps(entries), encoding="utf-8")
            tickets = load_manifest(manifest)
            self.assertEqual([ticket.reviewers for ticket in tickets], [1, 2])
            repo = root / "integration"
            repo.mkdir()
            args = cli.build_parser().parse_args([
                "batch", "run", str(manifest), "--worktree", str(repo),
                "--into", "integration", "--spec", "fake/repo#1"])
            with mock.patch.object(batch_cmd, "run_batch", return_value=(0, "Result: PASS")) as run_batch:
                with self.assertRaises(SystemExit) as stopped:
                    batch_cmd.run(args)
            self.assertEqual(stopped.exception.code, 0)
            options = run_batch.call_args.args[0]
            self.assertEqual(DEFAULT_MAX_PARALLEL, 10)
            self.assertEqual(options.max_parallel, 10)
            config = load_agent_config()
            # Choose a worker distinct from the former explicit codex default.
            config["roles"]["worker"] = "commandcode/deepseek/deepseek-v4.1-flash"
            ops = LocalOperations(options, tickets, "bid", root / "state/state.json",
                                  root / "worktrees", root / "runs")
            with mock.patch.object(ops, "_git", side_effect=["integration", ""]), \
                 mock.patch("agy_task.agent_config.load_agent_config", return_value=config), \
                 mock.patch("agy_task.batch_lib.local.load_agent_config", return_value=config):
                ops.preflight()
            with mock.patch.object(ops, "_run", return_value=subprocess.CompletedProcess([], 0, "", "")) as run:
                ops.spawn_worker(tickets[0], root / "worktrees/A", "task/A", "abc123")
            argv = run.call_args.args[0]
            self.assertEqual(argv[argv.index("--agent") + 1], "commandcode")
            self.assertEqual(argv[argv.index("--model") + 1], "deepseek/deepseek-v4.1-flash")

    def test_review_verdict_is_conservative(self):
        self.assertEqual(review_verdict("ok\nVERDICT: PASS"), "PASS")
        self.assertEqual(review_verdict("VERDICT: BLOCK"), "BLOCK")
        self.assertEqual(review_verdict("looks fine"), "BLOCK")
        self.assertEqual(review_verdict("## Receipt\n- Conclusion: completed"), "BLOCK")
        self.assertEqual(review_verdict("VERDICT: BLOCKED"), "BLOCK")
        self.assertEqual(review_verdict("text\nVERDICT: PASS\nmore text"), "BLOCK")

    def test_review_verdict_uses_last_full_verdict_line_and_maps_fail_to_block(self):
        body = "Previous result was VERDICT: PASS.\n\nSome notes.\n\nVERDICT: FAIL"
        self.assertEqual(review_verdict(body), "BLOCK")
        self.assertEqual(review_verdict("VERDICT: PASS\n\nVERDICT: FAIL"), "BLOCK")
        self.assertEqual(review_verdict("VERDICT: FAIL\n\nVERDICT: PASS"), "PASS")

    def test_local_command_builders_are_real_cli_calls(self):
        with tempfile.TemporaryDirectory(prefix="test_batch_cmd_") as temp:
            root = Path(temp)
            options = _options(root, root / "manifest.json")
            ticket = Ticket("A", "Ticket A", root / "A.md", (), 1, ())
            ops = LocalOperations(options, [ticket], "bid", root / "state.json", root / "worktrees", root / "runs")
            ops.worker_agent, ops.worker_model = "codex", "gpt-6.1-sol"
            ops.review_agent, ops.review_model = "codex", "gpt-6.1-sol"

            with mock.patch.object(ops, "_run", return_value=subprocess.CompletedProcess([], 0, "", "")) as run:
                run_id = ops.spawn_worker(ticket, root / "worktrees" / "A", "task/batch-bid-A", "abc123")
                argv = run.call_args.args[0]
            self.assertEqual(run_id, "batch-bid-A")
            self.assertIn("--detach", argv)
            self.assertNotIn("--title", argv)
            self.assertEqual(argv[argv.index("--group") + 1], "batch")
            self.assertEqual(argv[argv.index("--task-role") + 1], "worker")
            self.assertNotIn("--new-ticket", argv)
            self.assertNotIn("--spec", argv)
            self.assertEqual(argv[argv.index("--ticket") + 1], "fake/repo#1")
            self.assertEqual(argv[argv.index("--agent") + 1], "codex")
            self.assertEqual(argv[argv.index("--model") + 1], "gpt-6.1-sol")

            worker_run = root / "runs" / "worker-A"
            worker_run.mkdir(parents=True, exist_ok=True)
            (worker_run / "run.json").write_text(
                json.dumps({"ticket_links": [{"repo": "fake/repo", "number": 10}]}), encoding="utf-8"
            )
            ops._progress = {"A": {"worker_run": "worker-A"}}
            with mock.patch.object(ops, "_run", return_value=subprocess.CompletedProcess([], 0, "", "")) as run:
                review_id = ops.spawn_review(ticket, 1, 1, "base", "tip", "int")
                argv = run.call_args.args[0]
            self.assertIn("--group", argv)
            self.assertEqual(argv[argv.index("--group") + 1], "review")
            self.assertEqual(argv[argv.index("--task-role") + 1], "reviewer")
            self.assertEqual(argv[argv.index("--review-risk") + 1], "medium")
            self.assertIn("--review-activity", argv)
            self.assertEqual(argv[argv.index("--review-activity") + 1], "batch-bid-A-medium")
            self.assertEqual(argv[argv.index("--ticket") + 1], "fake/repo#10")
            self.assertEqual(argv[argv.index("--review") + 1], "1/1")
            self.assertEqual(review_id, "batch-bid-A-review1-1")

            ops._progress = {"A": {"branch": "task/batch-bid-A"}}
            commands = []

            def fake_run(argv, timeout=120.0, cwd=None):
                commands.append(argv)
                if "merge-base" in argv:
                    return subprocess.CompletedProcess(argv, 1, "", "")
                return subprocess.CompletedProcess(argv, 0, "", "")

            with mock.patch.object(ops, "_run", side_effect=fake_run), \
                 mock.patch.object(ops, "integration_head", return_value="head"):
                rc, head, base = ops.integrate(ticket)
            self.assertEqual((rc, head), (0, "head"))
            integrate_argv = commands[-1]
            self.assertIn("integrate", integrate_argv)
            self.assertIn("--keep", integrate_argv)
            self.assertEqual(integrate_argv[integrate_argv.index("--into") + 1], "compass/v6-b5")
            self.assertNotIn("--push", integrate_argv)
            self.assertIn("-c", integrate_argv[integrate_argv.index("--test-cmd") + 1])

            wait_calls = []

            def wait_run(argv, timeout=120.0, cwd=None):
                wait_calls.append(argv)
                return subprocess.CompletedProcess(argv, 0, "[A-worker-1] SUCCESS result.json\n", "")

            with mock.patch.object(ops, "_run", side_effect=wait_run):
                self.assertEqual(ops.wait_any(["A-worker-1"]), ("A-worker-1", "SUCCESS"))
            self.assertIn("--any", wait_calls[-1])

    def test_batch_review_uses_roles_lineup_and_resumes_with_fixed_goal(self):
        from argparse import Namespace
        from agy_task.resume_brief import refuse_changed_goal

        with tempfile.TemporaryDirectory(prefix="test_batch_roles_") as temp:
            root = Path(temp)
            manifest = _manifest(root, [{"id": "H1"}, {"id": "M1"}, {"id": "S1"}])
            raw_entries = json.loads(manifest.read_text(encoding="utf-8"))
            raw_entries[0]["risk"] = "high"
            raw_entries[1]["risk"] = "medium"
            raw_entries[2]["risk"] = "structural"
            manifest.write_text(json.dumps(raw_entries), encoding="utf-8")
            tickets = load_manifest(manifest)
            self.assertEqual([t.risk for t in tickets], ["high", "medium", "structural"])
            repo = root / "integration"
            repo.mkdir()
            options = _options(root, manifest)
            options.agent = "agy"
            options.model = "gemini-4-hydrogen-high"
            ops = LocalOperations(options, tickets, "bid", root / "state/state.json", root / "worktrees", root / "runs")
            with mock.patch.object(ops, "_git", side_effect=["compass/v6-b5", ""]):
                ops.preflight()

            # Explicit Hydrogen worker must NOT bleed into formal review seats.
            self.assertEqual((ops.worker_agent, ops.worker_model), ("agy", "gemini-4-hydrogen-high"))
            high_seats = ops.review_seats(tickets[0])
            med_seats = ops.review_seats(tickets[1])
            str_seats = ops.review_seats(tickets[2])
            expected = [
                ("opencode", "relay/deepseek-v4.1-flash-1214"),
                ("opencode", "relay/deepseek-v4.1-flash-1214"),
                ("codex", "gpt-6.2-sol"),
            ]
            self.assertEqual(high_seats, expected)
            self.assertEqual(med_seats, expected)
            self.assertEqual(str_seats, expected)
            self.assertNotIn(("agy", "gemini-4-hydrogen-high"), high_seats + med_seats + str_seats)

            # Round 1 & Round 2 briefs share identical Goal (no round number) and pass refuse_changed_goal.
            b1 = ops._review_brief(tickets[0], 1, 1, "base111", "tip111", "int111")
            b2 = ops._review_brief(tickets[0], 1, 2, "base111", "tip222", "int222")
            r1_dir = root / "runs" / "batch-bid-H1-review1-1"
            (r1_dir / "turns" / "001").mkdir(parents=True, exist_ok=True)
            (r1_dir / "turns" / "001" / "brief.md").write_text(b1, encoding="utf-8")
            run_data = {"agent": "opencode", "model": "relay/deepseek-v4.1-flash-1214", "group": "review", "latest_status": "SUCCESS", "turn_count": 1, "conversation_id": "cid-1"}
            (r1_dir / "run.json").write_text(json.dumps(run_data), encoding="utf-8")
            refuse_changed_goal(r1_dir, b2, Namespace(id="batch-bid-H1-review1-1", why="r2"), run_data, repo)

            # Round 2 reuses seat 1's run ID via resume_review when round 1 succeeded.
            with mock.patch.object(ops, "resume_review") as resume_rv:
                resumed_id = ops.spawn_review(tickets[0], 1, 2, "base111", "tip222", "int222")
            self.assertEqual(resumed_id, "batch-bid-H1-review1-1")
            resume_rv.assert_called_once()

    def test_batch_high_risk_three_seats_real_review_flag_and_resume_guards(self):
        from agy_task.tickets import parse_review_sequence, validate_run_title_inputs

        # Rule 7: --review k/m supports m=3 (and higher) for high-risk 3-seat lineup.
        for seq, expected in (("1/3", (1, 3)), ("2/3", (2, 3)), ("3/3", (3, 3))):
            self.assertEqual(parse_review_sequence(seq), expected)
            self.assertEqual(validate_run_title_inputs("review", None, None, seq), ("review", expected))

        with tempfile.TemporaryDirectory(prefix="test_batch_r7_") as temp:
            root = Path(temp)
            manifest = _manifest(root, [{"id": "H1"}])
            raw_entries = json.loads(manifest.read_text(encoding="utf-8"))
            raw_entries[0]["risk"] = "high"
            manifest.write_text(json.dumps(raw_entries), encoding="utf-8")
            tickets = load_manifest(manifest)
            repo = root / "integration"
            repo.mkdir()
            options = _options(root, manifest)
            ops = LocalOperations(options, tickets, "bid", root / "state/state.json", root / "worktrees", root / "runs")
            with mock.patch.object(ops, "_git", side_effect=["compass/v6-b5", ""]):
                ops.preflight()

            worker_run = root / "runs" / "worker-H1"
            worker_run.mkdir(parents=True, exist_ok=True)
            (worker_run / "run.json").write_text(
                json.dumps({"ticket_links": [{"repo": "fake/repo", "number": 344}]}), encoding="utf-8"
            )
            ops._progress = {"H1": {"worker_run": "worker-H1"}}

            # Real argv built for all 3 high-risk seats validates cleanly through CLI title validation.
            for idx in (1, 2, 3):
                with mock.patch.object(ops, "_run", return_value=subprocess.CompletedProcess([], 0, "", "")) as run:
                    ops.spawn_review(tickets[0], idx, 1, "base111", "tip111", "int111")
                argv = run.call_args.args[0]
                review_arg = argv[argv.index("--review") + 1]
                self.assertEqual(review_arg, f"{idx}/3")
                self.assertEqual(validate_run_title_inputs("review", None, None, review_arg), ("review", (idx, 3)))

            # Missing conversation_id must NOT be resumed (would exit 1); spawns fresh instead.
            r1_dir = root / "runs" / "batch-bid-H1-review1-1"
            (r1_dir / "turns" / "001").mkdir(parents=True, exist_ok=True)
            (r1_dir / "turns" / "001" / "brief.md").write_text(
                ops._review_brief(tickets[0], 1, 1, "base111", "tip111", "int111"), encoding="utf-8"
            )
            (r1_dir / "run.json").write_text(json.dumps({
                "agent": "opencode", "model": "relay/deepseek-v4.1-flash-1214", "group": "review",
                "latest_status": "SUCCESS", "turn_count": 1,
            }), encoding="utf-8")
            with mock.patch.object(ops, "resume_review") as resume_rv, \
                    mock.patch.object(ops, "_run", return_value=subprocess.CompletedProcess([], 0, "", "")):
                r2_id = ops.spawn_review(tickets[0], 1, 2, "base111", "tip222", "int222")
            self.assertEqual(r2_id, "batch-bid-H1-review2-1")
            resume_rv.assert_not_called()

            # Legacy Goal with round number must NOT be resumed (would exit 2); spawns fresh instead.
            (r1_dir / "turns" / "001" / "brief.md").write_text(
                "## Goal\nReview ticket H1 round 1.\n", encoding="utf-8"
            )
            (r1_dir / "run.json").write_text(json.dumps({
                "agent": "opencode", "model": "relay/deepseek-v4.1-flash-1214", "group": "review",
                "latest_status": "SUCCESS", "turn_count": 1, "conversation_id": "cid-old",
            }), encoding="utf-8")
            with mock.patch.object(ops, "resume_review") as resume_rv, \
                    mock.patch.object(ops, "_run", return_value=subprocess.CompletedProcess([], 0, "", "")):
                r2_id = ops.spawn_review(tickets[0], 1, 2, "base111", "tip222", "int222")
            self.assertEqual(r2_id, "batch-bid-H1-review2-1")
            resume_rv.assert_not_called()

            # Round 3 resumes a valid round-2 replacement run instead of spawning round 3 fresh.
            r2_dir = root / "runs" / "batch-bid-H1-review2-1"
            (r2_dir / "turns" / "001").mkdir(parents=True, exist_ok=True)
            (r2_dir / "turns" / "001" / "brief.md").write_text(
                ops._review_brief(tickets[0], 1, 2, "base111", "tip222", "int222"), encoding="utf-8"
            )
            (r2_dir / "run.json").write_text(json.dumps({
                "agent": "opencode", "model": "relay/deepseek-v4.1-flash-1214", "group": "review",
                "latest_status": "SUCCESS", "turn_count": 1, "conversation_id": "cid-r2",
            }), encoding="utf-8")
            with mock.patch.object(ops, "resume_review") as resume_rv:
                r3_id = ops.spawn_review(tickets[0], 1, 3, "base111", "tip333", "int333")
            self.assertEqual(r3_id, "batch-bid-H1-review2-1")
            resume_rv.assert_called_once()

    def test_review_brief_writes_head_line_and_resume_gate_uses_it(self):
        import contextlib
        import io
        from agy_task.resume_brief import warn_or_refuse_resume_commit

        with tempfile.TemporaryDirectory(prefix="test_batch_head_") as temp:
            root = Path(temp)
            options = _options(root, root / "manifest.json")
            ticket = Ticket("A", "Ticket A", root / "A.md", (), 1, ())
            ops = LocalOperations(options, [ticket], "bid", root / "state.json",
                                  root / "worktrees", root / "runs")
            brief = ops._review_brief(ticket, 1, 2, "old111", "tip222", "new333")
            self.assertIn("HEAD: new333", brief)

            repo = root / "repo"
            repo.mkdir()

            def git(*args: str) -> str:
                return subprocess.run(
                    ["git", "-C", str(repo), *args], check=True,
                    capture_output=True, text=True, encoding="utf-8",
                ).stdout.strip()

            git("init", "-b", "main")
            git("config", "user.name", "Test User")
            git("config", "user.email", "test@localhost")
            (repo / "file.txt").write_text("old\n", encoding="utf-8")
            git("add", "file.txt")
            git("commit", "-m", "old")
            old_sha = git("rev-parse", "HEAD")
            (repo / "file.txt").write_text("new\n", encoding="utf-8")
            git("add", "file.txt")
            git("commit", "-m", "new")
            new_sha = git("rev-parse", "HEAD")
            git("checkout", old_sha)
            brief = ops._review_brief(ticket, 1, 2, old_sha, old_sha, new_sha)

            error = io.StringIO()
            with contextlib.redirect_stderr(error), self.assertRaises(SystemExit) as result:
                warn_or_refuse_resume_commit(brief, repo, "review")
            self.assertEqual(result.exception.code, 2)
            self.assertIn("pending review commit", error.getvalue())

            git("checkout", new_sha)
            allowed = io.StringIO()
            with contextlib.redirect_stderr(allowed):
                warn_or_refuse_resume_commit(brief, repo, "review")
            self.assertEqual(allowed.getvalue(), "")

    def test_batch_round2_brief_passes_review_continuation_check(self):
        from agy_task.resume_brief import refuse_missing_review_continuation

        with tempfile.TemporaryDirectory(prefix="test_batch_continuation_") as temp:
            root = Path(temp)
            options = _options(root, root / "manifest.json")
            ticket = Ticket("A", "Ticket A", root / "A.md", (), 1, ())
            ops = LocalOperations(options, [ticket], "bid", root / "state.json",
                                  root / "worktrees", root / "runs")
            brief = ops._review_brief(ticket, 1, 2, "base", "tip", "int")
            refuse_missing_review_continuation("reviewer", brief)
            self.assertIn("上一轮的结论不算数", brief)

    def test_batch_next_round_resumes_effective_handoff_target(self):
        with tempfile.TemporaryDirectory(prefix="test_batch_handoff_") as temp:
            root = Path(temp)
            options = _options(root, root / "manifest.json")
            ticket = Ticket("H1", "H1", root / "H1.md", (), 1, (), risk="medium")
            ops = LocalOperations(options, [ticket], "bid", root / "state/state.json",
                                  root / "worktrees", root / "runs")
            ops.review_agent, ops.review_model = "codex", "gpt-6.1-sol"
            brief_text = ops._review_brief(ticket, 1, 2, "base", "tip", "int")
            logical_id = "batch-bid-H1-review1-1"
            effective_id = "batch-bid-H1-review1-1-F"
            runs = root / "runs"
            for run_id, handoff, session in (
                (logical_id, {"activity_id": "act", "k": 1,
                              "new_run_id": effective_id, "state": "bound"}, "cid-S"),
                (effective_id, None, "cid-F"),
            ):
                run = runs / run_id
                (run / "turns" / "001").mkdir(parents=True, exist_ok=True)
                (run / "turns" / "001" / "brief.md").write_text(brief_text, encoding="utf-8")
                meta = {
                    "run_id": run_id, "agent": "codex", "model": "gpt-6.1-sol",
                    "group": "review", "latest_status": "SUCCESS", "turn_count": 1,
                    "conversation_id": session, "review_activity_id": "act",
                    "review_sequence": {"k": 1, "m": 2},
                }
                if handoff is not None:
                    meta["review_handoff"] = handoff
                (run / "run.json").write_text(json.dumps(meta), encoding="utf-8")
            with mock.patch.object(ops, "resume_review") as resume:
                resumed = ops.spawn_review(ticket, 1, 2, "base", "tip2", "int2")
            self.assertEqual(resumed, effective_id)
            self.assertEqual(resume.call_args.args[1], effective_id)

    def test_batch_review_seats_use_opened_activity_snapshot(self):
        with tempfile.TemporaryDirectory(prefix="test_batch_snapshot_") as temp:
            root = Path(temp)
            options = _options(root, root / "manifest.json")
            ticket = Ticket("H1", "H1", root / "H1.md", (), 1, (), risk="high")
            ops = LocalOperations(options, [ticket], "bid", root / "state/state.json",
                                  root / "worktrees", root / "runs")
            cfg = build_model_config()
            snapshot = review_snapshot.build_review_snapshot(
                cfg, "high", ops._review_activity_id(ticket),
            )
            activity_dir = ops.runs_dir / "_review_activities"
            activity_dir.mkdir(parents=True)
            (activity_dir / f"{snapshot['activity_id']}.json").write_text(json.dumps({
                "schema_version": 2, "activity_id": snapshot["activity_id"],
                "ticket": {"repo": "fake/repo", "number": 1},
                "review_sequence": {"k": 1, "m": 2}, "risk": "high",
                "snapshot": snapshot, "slot_runs": {}, "attempts": [],
            }), encoding="utf-8")
            self.assertEqual(
                ops.review_seats(ticket),
                [("codex", "model-a"), ("opencode", "model-b")],
            )
            ops._review_lineups["high"] = [("codex", "gpt-6.1-sol")]
            self.assertEqual(
                ops.review_seats(ticket),
                [("codex", "model-a"), ("opencode", "model-b")],
            )

    def test_batch_review_brief_assigns_cycling_deepseek_angles(self):
        with tempfile.TemporaryDirectory(prefix="test_batch_angles_") as temp:
            root = Path(temp)
            manifest = _manifest(root, [{"id": "H1"}])
            entries = json.loads(manifest.read_text(encoding="utf-8"))
            entries[0]["risk"] = "high"
            manifest.write_text(json.dumps(entries), encoding="utf-8")
            tickets = load_manifest(manifest)
            repo = root / "integration"
            repo.mkdir()
            options = _options(root, manifest)
            ops = LocalOperations(options, tickets, "bid", root / "state/state.json", root / "worktrees", root / "runs")
            with mock.patch.object(ops, "_git", side_effect=["compass/v6-b5", ""]):
                ops.preflight()
            briefs = {i: ops._review_brief(tickets[0], i, 1, "base", "tip", "int") for i in range(1, 4)}
            self.assertIn("关键结果、数据一致性与状态", briefs[1])
            self.assertIn("中断、重启与恢复", briefs[2])
            self.assertNotIn("审查角度", briefs[3])
            ops._review_lineups["high"] = [("opencode", "relay/deepseek-v4.1-flash-eco")] * 4
            wrapped = ops._review_brief(tickets[0], 4, 1, "base", "tip", "int")
            self.assertIn("关键结果、数据一致性与状态", wrapped)

    def test_wait_any_ignores_stall_hint_on_stderr(self):
        with tempfile.TemporaryDirectory(prefix="test_batch_stall_") as temp:
            root = Path(temp)
            options = _options(root, root / "manifest.json")
            ticket = Ticket("A", "Ticket A", root / "A.md", (), 1, ())
            ops = LocalOperations(options, [ticket], "bid", root / "state.json", root / "worktrees", root / "runs")

            def wait_run(argv, timeout=120.0, cwd=None):
                return subprocess.CompletedProcess(
                    argv, 0, "[A-worker-1] SUCCESS result.json\n",
                    "[A-worker-1] 疑似卡死：6 分钟无输出\n",
                )

            with mock.patch.object(ops, "_run", side_effect=wait_run):
                self.assertEqual(ops.wait_any(["A-worker-1"]), ("A-worker-1", "SUCCESS"))


if __name__ == "__main__":
    unittest.main()
