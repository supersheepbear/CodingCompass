"""Post-turn publication races and reuse of failed batch worktrees."""

from helpers import slow

import json
from pathlib import Path
import shutil
import subprocess
import time
from unittest import mock

from batch_test_helpers import _manifest, _options
from batch_validation_test_helpers import GitFakeOps, RepoCase, _git
from agy_task.batch import BatchError, LocalOperations, Ticket, run_batch


class TestBatchRecovery(RepoCase):
    def ops(self, worktree_root=None):
        options = _options(self.root, self.root / "manifest.json", worktree=self.repo, into="main")
        ticket = Ticket("B", "Ticket B", self.root / "B.md", ("A",), 1, ("B.txt",))
        ops = LocalOperations(options, [ticket], "bid", self.root / "state.json",
                              worktree_root or self.root / "worktrees", self.root / "runs")
        return ops, ticket

    def write_json(self, path, data):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data), encoding="utf-8")

    def test_result_waits_for_post_turn_commit_publication(self):
        ops, _ = self.ops()
        run = ops.runs_dir / "B-worker"
        turn = run / "turns" / "001" / "result.json"
        self.write_json(run / "run.json", {"turn_count": 1, "latest_status": "RUNNING"})
        self.write_json(turn, {"status": "SUCCESS"})

        def finish(_):
            self.write_json(turn, {"status": "SUCCESS", "auto_commit": "tip-B"})
            self.write_json(run / "result.json", {"status": "SUCCESS", "auto_commit": "tip-B"})
            self.write_json(run / "run.json", {"turn_count": 1, "latest_status": "SUCCESS"})

        with mock.patch("time.sleep", side_effect=finish) as sleep:
            result = ops.run_result("B-worker")
        self.assertTrue(sleep.called, "must wait beyond the preliminary result")
        self.assertEqual(result.get("auto_commit"), "tip-B")

    def test_latest_turn_wins_over_stale_top_level_result(self):
        ops, _ = self.ops()
        run = ops.runs_dir / "B-worker"
        self.write_json(run / "run.json", {"turn_count": 2, "latest_status": "SUCCESS"})
        self.write_json(run / "result.json", {"status": "ERROR", "auto_commit": "old"})
        self.write_json(run / "turns" / "002" / "result.json",
                        {"status": "SUCCESS", "auto_commit": "new"})
        result = ops.run_result("B-worker")
        self.assertEqual(result["auto_commit"], "new")
        self.assertEqual(Path(result["report"]).parent.name, "002")

    def test_unfinished_publication_times_out_without_reporting_no_commit(self):
        ops, _ = self.ops()
        run = ops.runs_dir / "B-worker"
        self.write_json(run / "run.json", {"turn_count": 1, "latest_status": "RUNNING"})
        self.write_json(run / "turns" / "001" / "result.json", {"status": "SUCCESS"})
        with mock.patch("time.monotonic", side_effect=[0, 121]):
            with self.assertRaisesRegex(BatchError, "publication timed out"):
                ops.run_result("B-worker")

    def test_missing_latest_turn_never_falls_back_to_previous_success(self):
        ops, _ = self.ops()
        run = ops.runs_dir / "B-worker"
        self.write_json(run / "run.json", {"turn_count": 2, "latest_status": "ERROR"})
        self.write_json(run / "result.json", {"status": "SUCCESS", "auto_commit": "old"})
        self.write_json(run / "turns" / "001" / "result.json", {"status": "SUCCESS"})
        self.assertEqual(ops.run_result("B-worker")["status"], "MISSING")

    def test_noop_repair_recovers_only_a_verified_prior_worker_commit(self):
        ops, ticket = self.ops()
        sha = self.commit("worker change\n")
        _, branch = ops.ensure_worktree(ticket, sha)
        run_id = "batch-bid-B"
        run = ops.runs_dir / run_id
        self.write_json(run / "turns" / "001" / "result.json",
                        {"status": "SUCCESS", "auto_commit": sha})
        for status, group, candidate, expected in (
            ("SUCCESS", "batch", sha, sha),
            ("ERROR", "batch", sha, None),
            ("SUCCESS", "review", sha, None),
            ("SUCCESS", "batch", "0" * 40, None),
        ):
            with self.subTest(status=status, group=group, candidate=candidate):
                self.write_json(run / "run.json", {"turn_count": 2, "latest_status": status,
                                                   "group": group, "branch": branch})
                self.write_json(run / "turns" / "001" / "result.json",
                                {"status": "SUCCESS", "auto_commit": candidate})
                self.write_json(run / "turns" / "002" / "result.json", {"status": status})
                result = ops.run_result(run_id)
                self.assertEqual(result.get("auto_commit"), expected)
                self.assertEqual(result["status"], status)

    def _review_run(self, ops, run_id, status, *, handoff=None, turns=None, activity_id="act-1"):
        run = ops.runs_dir / run_id
        meta = {
            "run_id": run_id, "group": "review", "latest_status": status,
            "review_activity_id": activity_id, "review_sequence": {"k": 1, "m": 2},
            "model_config_version": 2,
        }
        if handoff is not None:
            meta["review_handoff"] = handoff
        self.write_json(run / "run.json", meta)
        entries = turns or [{"status": status, "response": "VERDICT: PASS" if status == "SUCCESS" else ""}]
        for index, entry in enumerate(entries, 1):
            self.write_json(run / "turns" / f"{index:03d}" / "result.json", entry)
        self.write_json(run / "result.json", entries[-1])
        return run

    def _bind_activity(self, ops, run_id, activity_id="act-1", k=1):
        self.write_json(ops.runs_dir / "_review_activities" / f"{activity_id}.json", {
            "schema_version": 2, "activity_id": activity_id,
            "slot_runs": {str(k): {"run_id": run_id, "target": "codex/model-a",
                                     "status": "bound", "original_seat": "codex/model-a"}},
            "attempts": [],
        })

    def test_review_binding_follows_bound_handoff_and_run_result_reports_effective(self):
        ops, _ = self.ops()
        self._review_run(ops, "S", "ERROR", handoff={
            "activity_id": "act-1", "k": 1, "new_run_id": "F", "state": "bound",
        })
        self._review_run(ops, "F", "SUCCESS", turns=[
            {"status": "SUCCESS", "response": "VERDICT: PASS", "report": "F-report"},
        ])
        binding = ops.review_binding("S")
        self.assertEqual((binding["run_id"], binding["activity_id"], binding["k"], binding["state"]),
                         ("F", "act-1", 1, "bound"))
        result = ops.run_result("S")
        self.assertEqual(result["effective_run_id"], "F")
        self.assertEqual(result["status"], "SUCCESS")

    def test_review_binding_observes_activity_binding_before_handoff_confirmation(self):
        ops, _ = self.ops()
        self._review_run(ops, "S", "ERROR", handoff={
            "activity_id": "act-1", "k": 1, "new_run_id": "F", "state": "pending",
        })
        self._review_run(ops, "F", "SUCCESS")
        self._bind_activity(ops, "F")
        binding = ops.review_binding("S")
        self.assertEqual((binding["run_id"], binding["state"]), ("F", "bound"))

    def test_review_binding_failed_and_cyclic_handoff_are_controlled(self):
        ops, _ = self.ops()
        self._review_run(ops, "S", "ERROR", handoff={
            "activity_id": "act-1", "k": 1, "new_run_id": "F", "state": "failed",
        })
        binding = ops.review_binding("S")
        self.assertEqual((binding["run_id"], binding["state"]), ("S", "failed"))
        self.assertEqual(ops.run_result("S")["status"], "ERROR")
        self._review_run(ops, "C1", "ERROR", handoff={
            "activity_id": "act-1", "k": 1, "new_run_id": "C2", "state": "bound",
        })
        self._review_run(ops, "C2", "ERROR", handoff={
            "activity_id": "act-1", "k": 1, "new_run_id": "C1", "state": "bound",
        })
        with self.assertRaisesRegex(BatchError, "cycle"):
            ops.review_binding("C1")

    def test_wait_any_returns_logical_id_after_pending_handoff_becomes_bound(self):
        ops, _ = self.ops()
        ops.options.wait_timeout = 1.0
        self._review_run(ops, "S", "ERROR", handoff={
            "activity_id": "act-1", "k": 1, "new_run_id": "F", "state": "pending",
        })
        self._review_run(ops, "F", "SUCCESS")
        sleeps = []

        def publish_binding(seconds):
            sleeps.append(seconds)
            if len(sleeps) == 1:
                self._bind_activity(ops, "F")

        def fake_run(argv, timeout=120.0, cwd=None):
            run_id = argv[argv.index("--id") + 1]
            status = "ERROR" if run_id == "S" else "SUCCESS"
            return subprocess.CompletedProcess(argv, 0, f"[{run_id}] {status}\n", "")

        with mock.patch("time.sleep", side_effect=publish_binding), \
             mock.patch.object(ops, "_run", side_effect=fake_run):
            self.assertEqual(ops.wait_any(["S"]), ("S", "SUCCESS"))

    def test_run_result_pending_handoff_times_out_without_claiming_success(self):
        ops, _ = self.ops()
        ops.options.wait_timeout = 0.0
        self._review_run(ops, "S", "ERROR", handoff={
            "activity_id": "act-1", "k": 1, "new_run_id": "F", "state": "pending",
        })
        self._review_run(ops, "F", "SUCCESS")
        with self.assertRaisesRegex(BatchError, "recovery is not complete"):
            ops.run_result("S")

    @slow
    def test_rerun_reuses_branch_worktree_under_previous_state_directory(self):
        ops, ticket = self.ops()
        base = ops.integration_head()
        previous, branch = ops.ensure_worktree(ticket, base)
        (previous / "unfinished.txt").write_text("preserve me", encoding="utf-8")
        rerun, _ = self.ops(self.root / "rerun" / "worktrees")
        reused, reused_branch = rerun.ensure_worktree(ticket, base)
        self.assertEqual(reused.resolve(), previous.resolve())
        self.assertEqual(reused_branch, branch)
        self.assertEqual((reused / "unfinished.txt").read_text(encoding="utf-8"), "preserve me")

    @slow
    def test_existing_directory_on_wrong_branch_is_refused(self):
        ops, ticket = self.ops()
        path = ops.worktree_root / ticket.id
        _git(self.repo, "worktree", "add", "-b", "unrelated", str(path), "HEAD")
        with self.assertRaises(BatchError):
            ops.ensure_worktree(ticket, ops.integration_head())

    @slow
    def test_missing_registered_directory_is_recreated_without_deleting_branch(self):
        ops, ticket = self.ops()
        base = ops.integration_head()
        previous, branch = ops.ensure_worktree(ticket, base)
        shutil.rmtree(previous)
        rerun, _ = self.ops(self.root / "rerun" / "worktrees")
        recreated, actual_branch = rerun.ensure_worktree(ticket, base)
        self.assertEqual(recreated, rerun.worktree_root / ticket.id)
        self.assertEqual(actual_branch, branch)
        self.assertEqual(_git(recreated, "rev-parse", "HEAD").stdout.strip(), base)

    @slow
    def test_failed_batch_rerun_with_new_state_reuses_task_branch_and_run(self):
        manifest = _manifest(self.root, [{"id": "A"}])
        options = _options(self.root, manifest, worktree=self.repo, into="main")
        case = self

        class RerunOps(GitFakeOps):
            _run = LocalOperations._run
            _git = LocalOperations._git
            _tail = LocalOperations._tail
            _effective_binding_run = LocalOperations._effective_binding_run
            run_result = LocalOperations.run_result

            def __init__(self, options):
                super().__init__(case.repo, case.root)
                self.options = options
                self.worktree_root = options.worktree_root
                self.runs_dir = options.runs_dir
                self.batch_id = "bid"

            def ensure_worktree(self, ticket, sha):
                path, branch = LocalOperations.ensure_worktree(self, ticket, sha)
                self.branches[ticket.id] = branch
                return path, branch

            def spawn_worker(self, ticket, worktree, branch, sha):
                run_id = f"batch-bid-{ticket.id}"
                run = self.runs_dir / run_id
                if (run / "run.json").exists():
                    return LocalOperations.spawn_worker(self, ticket, worktree, branch, sha)
                fake_id = super().spawn_worker(ticket, worktree, branch, sha)
                result = dict(self.results[fake_id], status="ERROR")
                case.write_json(run / "run.json", {"turn_count": 1, "latest_status": "ERROR"})
                case.write_json(run / "turns" / "001" / "result.json", result)
                return run_id

            def resume_worker(self, *args):
                raise BatchError("simulated failed repair")

            def spawn_review(self, *args):
                run_id = super().spawn_review(*args)
                case.write_json(self.runs_dir / run_id / "result.json", self.results[run_id])
                return run_id

        failed = RerunOps(options)
        code, summary = run_batch(options, failed)
        self.assertEqual(code, 2, summary)
        run = options.runs_dir / "batch-bid-A"
        case.write_json(run / "run.json", {"turn_count": 1, "latest_status": "SUCCESS"})
        case.write_json(run / "turns" / "001" / "result.json", failed.results["A-worker"])
        rerun_options = _options(self.root, manifest, worktree=self.repo, into="main",
                                 state_file=self.root / "rerun" / "state.json",
                                 worktree_root=self.root / "rerun" / "worktrees")
        rerun = RerunOps(rerun_options)
        code, summary = run_batch(rerun_options, rerun)
        self.assertEqual(code, 0, summary)
        self.assertNotIn(("spawn_worker", "A"), rerun.calls)
        self.assertEqual(len(_git(self.repo, "worktree", "list").stdout.splitlines()), 2)

    @slow
    def test_two_dependent_tickets_survive_preliminary_success_result(self):
        manifest = _manifest(self.root, [{"id": "A"}, {"id": "B", "deps": ["A"]}])
        options = _options(self.root, manifest, worktree=self.repo, into="main")
        case = self

        orig_sleep = time.sleep

        class PublishedOps(GitFakeOps):
            _effective_binding_run = LocalOperations._effective_binding_run
            run_result = LocalOperations.run_result

            def __init__(self):
                super().__init__(case.repo, case.root)
                self.runs_dir = options.runs_dir
                self.options = options
                self.pending = None

            def spawn_worker(self, ticket, worktree, branch, sha):
                run_id = super().spawn_worker(ticket, worktree, branch, sha)
                run = self.runs_dir / run_id
                result = self.results[run_id]
                case.write_json(run / "run.json", {"turn_count": 1, "latest_status": "SUCCESS"})
                case.write_json(run / "result.json", result)
                case.write_json(run / "turns" / "001" / "result.json", result)
                if ticket.deps:
                    case.write_json(run / "run.json", {"turn_count": 1, "latest_status": "RUNNING"})
                    case.write_json(run / "result.json", {"status": "SUCCESS"})
                    case.write_json(run / "turns" / "001" / "result.json", {"status": "SUCCESS"})
                    self.pending = (run, result)
                return run_id

            def spawn_review(self, *args):
                run_id = super().spawn_review(*args)
                case.write_json(self.runs_dir / run_id / "result.json", self.results[run_id])
                return run_id

            def publish(self, seconds):
                if self.pending is None:
                    # subprocess.run() uses time.sleep() internally when polling under load.
                    orig_sleep(seconds)
                    return
                run, result = self.pending
                case.write_json(run / "turns" / "001" / "result.json", result)
                case.write_json(run / "result.json", result)
                case.write_json(run / "run.json", {"turn_count": 1, "latest_status": "SUCCESS"})
                self.pending = None

        ops = PublishedOps()
        with mock.patch("time.sleep", side_effect=ops.publish):
            code, summary = run_batch(options, ops)
        self.assertEqual(code, 0, summary)
        state = json.loads(options.state_file.read_text(encoding="utf-8"))
        self.assertEqual(state["result"], "SUCCESS")
        self.assertEqual(state["tickets"]["B"]["repairs"], 0)
        self.assertTrue((self.repo / "B.txt").is_file())
