"""Dependency, review, repair, resume, concurrency, and summary tests."""

import json
from pathlib import Path
import tempfile
import unittest

from batch_test_helpers import _manifest, _options, FakeOps

from agy_task.batch import BatchError, BatchState, format_summary, run_batch


class TestScheduling(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="test_batch_sched_")
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_dependency_waits_for_reviews_while_independent_ticket_runs(self):
        manifest = _manifest(
            self.root,
            [
                {"id": "A", "files": ["a.py"]},
                {"id": "B", "deps": ["A"], "files": ["b.py"]},
                {"id": "C", "files": ["c.py"]},
            ],
        )
        ops = FakeOps(self.root)
        code, summary = run_batch(_options(self.root, manifest, max_parallel=3), ops)
        self.assertEqual(code, 0, summary)
        spawns = [call[1] for call in ops.calls if call[0] == "spawn_worker"]
        self.assertEqual(spawns, ["A", "C", "B"])
        index_b = ops.calls.index(("spawn_worker", "B"))
        review_waits = [i for i, call in enumerate(ops.calls) if call[0] == "wait" and call[1].startswith("A-review")]
        self.assertTrue(review_waits)
        self.assertGreater(index_b, max(review_waits))
        self.assertEqual(ops.releases, 1)

    def test_double_review_uses_distinct_profiles_and_gates_dependent_ticket(self):
        manifest = _manifest(self.root, [{"id": "A", "reviewers": 2}, {"id": "B", "deps": ["A"]}])
        ops = FakeOps(self.root)
        code, summary = run_batch(_options(self.root, manifest, max_parallel=3), ops)
        self.assertEqual(code, 0, summary)
        reviews = [call for call in ops.calls if call[0] == "spawn_review" and call[1] == "A"]
        self.assertEqual(len(reviews), 2)
        review_ids = [key for key, value in ops.profiles.items() if key.startswith("A-review")]
        self.assertEqual(len(set(ops.profiles[run_id] for run_id in review_ids)), 2)
        index_b = ops.calls.index(("spawn_worker", "B"))
        review_waits = [i for i, call in enumerate(ops.calls) if call[0] == "wait" and call[1].startswith("A-review")]
        self.assertEqual(len(review_waits), 2)
        self.assertGreater(index_b, max(review_waits))
        state = json.loads((self.root / "state.json").read_text(encoding="utf-8"))
        self.assertFalse(state["tickets"]["A"]["review_profile_collision"])

    def test_review_without_explicit_verdict_never_releases_ticket(self):
        manifest = _manifest(self.root, [{"id": "A"}])
        ops = FakeOps(self.root)
        ops.review_response = "## Receipt\n- Conclusion: completed"
        code, summary = run_batch(_options(self.root, manifest), ops)
        self.assertEqual(code, 2, summary)
        self.assertEqual(ops.releases, 0)
        self.assertEqual(ops.resumes, 1)
        state = json.loads((self.root / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["tickets"]["A"]["status"], "blocked")
        self.assertIn("review blocked", state["decision"])

    def test_batch_review_requires_strict_final_verdict_and_matching_head_sha(self):
        from agy_task.batch import LocalOperations, Ticket

        cases = [
            ("trailing_text", "VERDICT: PASS\ntrailing commentary", "SAME"),
            ("missing_sha", "VERDICT: PASS", None),
            ("stale_sha", "VERDICT: PASS", "deadbeef0000"),
        ]
        for label, response, sha_mode in cases:
            case_root = self.root / label
            case_root.mkdir()
            manifest = _manifest(case_root, [{"id": "A"}, {"id": "B", "deps": ["A"]}])

            class CustomReviewOps(FakeOps):
                def spawn_review(self, ticket, index, round_no, base_sha, ticket_sha, integration_sha):
                    rid = super().spawn_review(ticket, index, round_no, base_sha, ticket_sha, integration_sha)
                    self.results[rid]["response"] = response
                    if sha_mode == "SAME":
                        self.results[rid]["head_sha"] = integration_sha
                    elif sha_mode is None:
                        self.results[rid].pop("head_sha", None)
                    else:
                        self.results[rid]["head_sha"] = sha_mode
                    return rid

            ops = CustomReviewOps(case_root)
            with self.subTest(case=label):
                code, summary = run_batch(_options(case_root, manifest), ops)
                self.assertEqual(code, 2, summary)
                self.assertEqual(ops.releases, 0)
                state = json.loads((case_root / "state.json").read_text(encoding="utf-8"))
                self.assertNotEqual(state["tickets"]["A"]["status"], "done")
                self.assertEqual(state["tickets"]["B"]["status"], "pending")

        # Stale result.json status=SUCCESS must not mask run.json latest_status=ERROR.
        val_root = self.root / "stale_status"
        runs_dir = val_root / "runs"
        rdir = runs_dir / "r-err"
        (rdir / "turns" / "001").mkdir(parents=True)
        (rdir / "run.json").write_text(json.dumps({"latest_status": "ERROR", "turn_count": 1}), encoding="utf-8")
        (rdir / "turns" / "001" / "result.json").write_text(
            json.dumps({"status": "SUCCESS", "response": "VERDICT: PASS", "head_sha": "abc1234"}), encoding="utf-8"
        )
        ops = LocalOperations(
            _options(val_root, val_root / "m.json"),
            [Ticket("A", "A", val_root / "A.md", (), 1, ())],
            "bid", val_root / "state.json", val_root / "wt", runs_dir,
        )
        self.assertEqual(ops.run_result("r-err")["status"], "ERROR")

    def test_one_repair_then_success(self):
        manifest = _manifest(self.root, [{"id": "A"}])
        ops = FakeOps(self.root)
        ops.validation_failures["A"] = 1
        code, summary = run_batch(_options(self.root, manifest), ops)
        self.assertEqual(code, 0, summary)
        self.assertEqual(ops.resumes, 1)
        self.assertEqual(ops.integrations, 2)
        state = json.loads((self.root / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["tickets"]["A"]["repairs"], 1)
        briefs = list((self.root / "briefs").glob("A-repair*.md"))
        self.assertEqual(len(briefs), 1)
        lines = [line for line in briefs[0].read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertTrue(3 <= len(lines) <= 5)
        self.assertIn("Report:", "\n".join(lines))

    def test_second_failure_stops_without_new_worker(self):
        manifest = _manifest(self.root, [{"id": "A"}])
        ops = FakeOps(self.root)
        ops.validation_failures["A"] = 2
        code, summary = run_batch(_options(self.root, manifest), ops)
        self.assertEqual(code, 2)
        self.assertEqual(ops.resumes, 1)
        spawns = [call for call in ops.calls if call[0] == "spawn_worker"]
        self.assertEqual(len(spawns), 1)
        state = json.loads((self.root / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["result"], "BLOCKED")
        self.assertEqual(state["tickets"]["A"]["status"], "blocked")
        self.assertIn("repair already attempted", state["decision"])
        self.assertIn("Result: BLOCKED", summary)

    def test_resume_does_not_redispatch_or_reintegrate(self):
        manifest = _manifest(self.root, [{"id": "A"}])
        crashing = FakeOps(self.root)
        crashing.raise_on_wait = "simulated crash"
        with self.assertRaises(RuntimeError):
            run_batch(_options(self.root, manifest), crashing)
        state = json.loads((self.root / "state.json").read_text(encoding="utf-8"))
        self.assertTrue(state["active"])

        resumed = FakeOps(self.root)
        code, summary = run_batch(_options(self.root, manifest), resumed)
        self.assertEqual(code, 0, summary)
        self.assertFalse([call for call in resumed.calls if call[0] == "spawn_worker"])
        self.assertEqual(len([call for call in resumed.calls if call[0] == "integrate"]), 1)

        done = FakeOps(self.root)
        code, summary = run_batch(_options(self.root, manifest), done)
        self.assertEqual(code, 0, summary)
        self.assertEqual(done.calls, [])

    def test_concurrency_cap_counts_workers_reviews_and_validation(self):
        manifest = _manifest(
            self.root,
            [{"id": "A", "files": ["a.py"]}, {"id": "B", "files": ["b.py"]}, {"id": "C", "files": ["c.py"]}],
        )
        ops = FakeOps(self.root, max_agent=2)
        code, summary = run_batch(_options(self.root, manifest, max_parallel=2), ops)
        self.assertEqual(code, 0, summary)
        self.assertLessEqual(ops.max_active, 2)
        self.assertLessEqual(max(ops.validate_active), 1)
        self.assertEqual(len([call for call in ops.calls if call[0] == "spawn_worker"]), 3)

    def test_review_group_capacity_checked_before_state_or_dispatch(self):
        manifest = _manifest(self.root, [{"id": "A"}])
        ops = FakeOps(self.root)
        ops.review_seats = lambda ticket: [("codex", "gpt-6.2-sol")] * 4
        state_file = self.root / "state.json"
        with self.assertRaises(BatchError) as stopped:
            run_batch(_options(self.root, manifest, max_parallel=3), ops)
        self.assertIn("at least 4", str(stopped.exception))
        self.assertFalse(state_file.exists())
        self.assertEqual(ops.calls, [])
        code, summary = run_batch(_options(self.root, manifest, max_parallel=4), FakeOps(self.root))
        self.assertEqual(code, 0, summary)
        self.assertTrue(state_file.exists())

    def test_summary_stays_within_fifteen_lines_and_keeps_required_fields(self):
        tickets = {
            f"T{i:02d}": {
                "status": "blocked" if i == 0 else "pending",
                "reason": "decision needed" if i == 0 else "",
            }
            for i in range(20)
        }
        state = BatchState(
            self.root / "summary-state.json",
            {
                "tickets": tickets,
                "result": "BLOCKED",
                "final_sha": "deadbeef",
                "decision": "needs a supervisor decision",
                "release": {"record": "report.json"},
            },
        )
        text = format_summary(state)
        self.assertLessEqual(len(text.splitlines()), 15)
        for field in ("Result:", "SHA:", "Status:", "Logs:", "Decision:", "Report:"):
            self.assertIn(field, text)


if __name__ == "__main__":
    unittest.main()
