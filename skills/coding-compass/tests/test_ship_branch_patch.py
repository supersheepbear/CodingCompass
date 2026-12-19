"""Real git scenarios for reusing an old PASS after merging main into a branch."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from agy_task.agent_config import load_agent_config
from agy_task.review_snapshot import open_review_activity
from agy_task.ship_checks import check_reviews

LINEUP = list(load_agent_config()["legacy_review_policy"]["risk_tiers"]["medium"])


class TestShipBranchPatchReuse(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.runs_dir = Path(self._tmp.name) / "runs"
        self.runs_dir.mkdir()
        self.repo = Path(self._tmp.name) / "repo"
        self.repo.mkdir()
        self._git("init", "-b", "main")
        self._git("config", "user.email", "test")
        self._git("config", "user.name", "Test")
        self._commit({"pkg/base.py": "base = 1\n"}, "base")
        self._git("checkout", "-b", "feature")
        self.old_sha = self._commit({"pkg/feature.py": "value = 1\n"}, "feature work")
        self._git("checkout", "main")
        self._commit({"pkg/main_only/changed.py": "from_main = 1\n"}, "main work")
        self._git("update-ref", "refs/remotes/origin/main", "main")
        self._git("checkout", "feature")
        self._git("merge", "--no-ff", "main", "-m", "merge main")
        self.head_sha = self._rev("HEAD")

    def tearDown(self):
        self._tmp.cleanup()

    def _git(self, *args):
        res = subprocess.run(
            ["git", "-C", str(self.repo), *args],
            capture_output=True, text=True, check=True,
        )
        return res.stdout.strip()

    def _rev(self, ref):
        return self._git("rev-parse", ref)

    def _commit(self, files: dict[str, str], message: str) -> str:
        for rel, content in files.items():
            path = self.repo / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        self._git("add", ".")
        self._git("commit", "-m", message)
        return self._rev("HEAD")

    def _seat(self, run_id: str, target: str, sha: str, verdict: str = "PASS") -> str:
        agent, model = target.split("/", 1)
        run = self.runs_dir / run_id
        run.mkdir()
        result = {"status": "SUCCESS", "response": f"VERDICT: {verdict}", "head_sha": sha}
        (run / "result.json").write_text(json.dumps(result), encoding="utf-8")
        info = {
            "agent": agent, "model": model, "group": "review", "latest_status": "SUCCESS",
            "turn_count": 1, "conversation_id": f"cid-{run_id}",
        }
        (run / "run.json").write_text(json.dumps(info), encoding="utf-8")
        return run_id

    @staticmethod
    def _turn(sha: str, verdict: str, minute: int) -> dict:
        return {
            "status": "SUCCESS", "response": f"VERDICT: {verdict}", "head_sha": sha,
            "started_at": f"2026-12-01T12:{minute:02d}:00+00:00",
            "ended_at": f"2026-12-01T12:{minute + 1:02d}:00+00:00",
        }

    def _seat_turns(self, run_id: str, target: str, turns: list[dict], *, baseline: str | None = None) -> str:
        agent, model = target.split("/", 1)
        run = self.runs_dir / run_id
        run.mkdir()
        for index, turn in enumerate(turns, 1):
            turn_dir = run / "turns" / f"{index:03d}"
            turn_dir.mkdir(parents=True)
            (turn_dir / "result.json").write_text(json.dumps(turn), encoding="utf-8")
            if baseline is not None:
                (turn_dir / "brief.md").write_text(f"Baseline: {baseline}\n", encoding="utf-8")
        (run / "result.json").write_text(json.dumps(turns[-1]), encoding="utf-8")
        info = {
            "agent": agent, "model": model, "group": "review", "latest_status": "SUCCESS",
            "turn_count": len(turns), "conversation_id": f"cid-{run_id}",
        }
        (run / "run.json").write_text(json.dumps(info), encoding="utf-8")
        return run_id

    def _modern_seat(self, cfg, run_id, target, turns, k, m):
        def writer(snapshot, decision):
            run = self.runs_dir / run_id
            run.mkdir()
            agent, model = target.split("/", 1)
            (run / "run.json").write_text(json.dumps({
                "run_id": run_id, "agent": agent, "backend": agent, "model": model,
                "group": "review", "task_role": "reviewer",
                "latest_status": turns[-1]["status"],
                "review_activity_id": snapshot["activity_id"],
                "review_snapshot": snapshot,
                "review_config_fingerprint": snapshot["config_fingerprint"],
                "review_sequence": {"k": k, "m": m}, "model_config_version": 2,
                "conversation_id": f"conversation-{run_id}", "turn_count": len(turns),
                "ticket_links": [{"repo": "org/repo", "number": 70}],
            }), encoding="utf-8")
            for index, reviewed in enumerate(turns, 1):
                turn = run / "turns" / f"{index:03d}"
                turn.mkdir(parents=True)
                (turn / "result.json").write_text(json.dumps(reviewed), encoding="utf-8")
            (run / "result.json").write_text(json.dumps(turns[-1]), encoding="utf-8")

        open_review_activity(
            self.runs_dir, config=cfg, target=target,
            ticket={"repo": "org/repo", "number": 70}, review_sequence=(k, m),
            risk="medium", run_id=run_id, write_run=writer,
        )

    def _old_pass_panel(self) -> list[str]:
        return [
            self._seat(f"pass_{index}", target, self.old_sha)
            for index, target in enumerate(LINEUP, 1)
        ]

    def test_merge_main_only_reuses_old_pass(self):
        panel = self._old_pass_panel()
        self.assertFalse(check_reviews(
            self.runs_dir, panel, risk="medium", commit_sha=self.head_sha, repo_path=self.repo,
        )[0])
        ok, message = check_reviews(
            self.runs_dir, panel, risk="medium", commit_sha=self.head_sha,
            repo_path=self.repo, base_branch="main",
        )
        self.assertTrue(ok, message)

    def test_changed_branch_file_still_requires_review(self):
        changed_sha = self._commit({"pkg/feature.py": "value = 2\n"}, "change own file")
        panel = self._old_pass_panel()
        ok, message = check_reviews(
            self.runs_dir, panel, risk="medium", commit_sha=changed_sha,
            repo_path=self.repo, base_branch="main",
        )
        self.assertFalse(ok, message)

    def test_explicit_fail_on_head_blocks_merge_only_reuse(self):
        panel = self._old_pass_panel()
        panel.append(self._seat("head_fail", LINEUP[0], self.head_sha, verdict="FAIL"))
        ok, message = check_reviews(
            self.runs_dir, panel, risk="medium", commit_sha=self.head_sha,
            repo_path=self.repo, base_branch="main",
        )
        self.assertFalse(ok, message)

    def test_failed_seat_repaired_then_main_merge_reuses_old_pass(self):
        repair_sha = self._commit({"pkg/feature.py": "value = 2\n"}, "repair after fail")
        self._git("checkout", "main")
        self._commit({"pkg/main_second.py": "second = 1\n"}, "main moves again")
        self._git("update-ref", "refs/remotes/origin/main", "main")
        self._git("checkout", "feature")
        self._git("merge", "--no-ff", "main", "-m", "merge main again")
        head_sha = self._rev("HEAD")
        panel = []
        for index, target in enumerate(LINEUP):
            if index == 0:
                panel.append(self._seat_turns("repair_fail", target, [
                    self._turn(self.old_sha, "FAIL", 0),
                    self._turn(repair_sha, "PASS", 10),
                ]))
            else:
                panel.append(self._seat_turns(
                    f"repair_{index}", target, [self._turn(repair_sha, "PASS", 10)]))
        ok, message = check_reviews(
            self.runs_dir, panel, risk="medium", commit_sha=head_sha,
            repo_path=self.repo, base_branch="main",
        )
        self.assertTrue(ok, message)

    def test_merge_time_whitespace_change_requires_review(self):
        pass_sha = self._commit({"pkg/feature.py": 'label = "a b"\n'}, "string pass")
        panel = [
            self._seat(f"space_{index}", target, pass_sha)
            for index, target in enumerate(LINEUP, 1)
        ]
        self._git("checkout", "main")
        self._commit({"pkg/main_second.py": "second = 1\n"}, "main moves")
        self._git("checkout", "feature")
        self._git("merge", "--no-ff", "--no-commit", "main")
        (self.repo / "pkg/feature.py").write_text('label = "ab"\n', encoding="utf-8")
        self._git("add", ".")
        self._git("commit", "-m", "merge main with whitespace change")
        head_sha = self._rev("HEAD")
        ok, message = check_reviews(
            self.runs_dir, panel, risk="medium", commit_sha=head_sha,
            repo_path=self.repo, base_branch="main",
        )
        self.assertFalse(ok, message)

    def test_executor_head_pass_before_other_seat_fail_is_accepted(self):
        small_sha = self._commit({"pkg/feature.py": "value = 2\n"}, "small fix")
        panel = [
            self._seat_turns("overlap_sol", LINEUP[0], [
                self._turn(self.head_sha, "FAIL", 20),
                self._turn(small_sha, "PASS", 30),
            ]),
            self._seat_turns("overlap_ds1", LINEUP[1], [
                self._turn(self.old_sha, "FAIL", 0),
                self._turn(small_sha, "PASS", 10),
            ]),
            self._seat_turns("overlap_ds2", LINEUP[2], [
                self._turn(small_sha, "PASS", 10),
            ]),
        ]
        ok, message = check_reviews(
            self.runs_dir, panel, risk="medium", commit_sha=small_sha, repo_path=self.repo,
        )
        self.assertTrue(ok, message)

    def test_executor_pass_on_older_commit_is_still_rejected(self):
        small_sha = self._commit({"pkg/feature.py": "value = 2\n"}, "small fix")
        panel = [
            self._seat_turns("older_sol", LINEUP[0], [
                self._turn(self.head_sha, "FAIL", 20),
                self._turn(small_sha, "PASS", 30),
            ]),
            self._seat_turns("older_ds1", LINEUP[1], [self._turn(self.head_sha, "PASS", 10)]),
            self._seat_turns("older_ds2", LINEUP[2], [self._turn(self.head_sha, "PASS", 10)]),
        ]
        ok, message = check_reviews(
            self.runs_dir, panel, risk="medium", commit_sha=small_sha, repo_path=self.repo,
        )
        self.assertFalse(ok, message)

    def test_branch_reused_executor_pass_before_latest_fail_is_rejected(self):
        base = self._git("rev-parse", f"{self.old_sha}^")
        panel = [
            self._seat_turns("branch_sol", LINEUP[0], [
                self._turn(base, "FAIL", 6),
                self._turn(self.head_sha, "PASS", 30),
            ]),
            self._seat_turns("branch_ds1", LINEUP[1], [self._turn(self.old_sha, "PASS", 5)]),
            self._seat_turns("branch_ds2", LINEUP[2], [self._turn(self.old_sha, "PASS", 5)]),
        ]
        ok, message = check_reviews(
            self.runs_dir, panel, risk="medium", commit_sha=self.head_sha,
            repo_path=self.repo, base_branch="main",
        )
        self.assertFalse(ok, message)

    def test_mixed_executor_commits_fall_back_to_after_fail_rule(self):
        base = self._git("rev-parse", f"{self.old_sha}^")
        panel = [
            self._seat_turns("mixed_sol", LINEUP[0], [
                self._turn(base, "FAIL", 6),
                self._turn(self.head_sha, "PASS", 30),
            ]),
            self._seat_turns("mixed_ds1", LINEUP[1], [self._turn(self.head_sha, "PASS", 5)]),
            self._seat_turns("mixed_ds2", LINEUP[2], [self._turn(self.old_sha, "PASS", 5)]),
        ]
        ok, message = check_reviews(
            self.runs_dir, panel, risk="medium", commit_sha=self.head_sha,
            repo_path=self.repo, base_branch="main",
        )
        self.assertFalse(ok, message)

    def test_branch_reused_strong_pass_before_latest_fail_is_rejected(self):
        base = self._git("rev-parse", f"{self.old_sha}^")
        panel = [
            self._seat_turns("strong_sol", LINEUP[0], [
                self._turn(base, "FAIL", 6),
                self._turn(self.old_sha, "PASS", 10),
            ]),
            self._seat_turns("strong_ds1", LINEUP[1], [self._turn(self.head_sha, "PASS", 5)]),
            self._seat_turns("strong_ds2", LINEUP[2], [self._turn(self.head_sha, "PASS", 5)]),
        ]
        ok, message = check_reviews(
            self.runs_dir, panel, risk="medium", commit_sha=self.head_sha,
            repo_path=self.repo, base_branch="main",
        )
        self.assertFalse(ok, message)

    def _modern_overlap_panel(self, executor2_sha):
        cfg = load_agent_config()
        lineup = cfg["roles"]["round1_reviewers_medium"]
        prior = self._git("rev-parse", f"{self.old_sha}^")
        late_fail = {**self._turn(prior, "FAIL", 0), "ended_at": "2026-12-01T12:06:00+00:00"}
        early_fail = {**self._turn(prior, "FAIL", 0), "ended_at": "2026-12-01T12:02:00+00:00"}
        panels = [
            [self._turn(self.old_sha, "PASS", 3)],
            [late_fail, self._turn(self.head_sha, "PASS", 9)],
            [early_fail, self._turn(executor2_sha, "PASS", 5)],
        ]
        run_ids = [f"modern_overlap_{k}" for k in range(1, len(panels) + 1)]
        for k, (target, turns) in enumerate(zip(lineup, panels), 1):
            self._modern_seat(cfg, run_ids[k - 1], target, turns, k, len(panels))
        return check_reviews(
            self.runs_dir, run_ids, risk="medium", commit_sha=self.head_sha,
            repo_path=self.repo, base_branch="main",
        )

    def test_overlapping_all_head_seats_with_old_strong_pass_is_rejected(self):
        ok, message = self._modern_overlap_panel(self.head_sha)
        self.assertFalse(ok, message)

    def test_overlapping_seats_with_old_strong_and_old_executor_pass_is_rejected(self):
        ok, message = self._modern_overlap_panel(self.old_sha)
        self.assertFalse(ok, message)

    def test_merge_time_crlf_change_requires_review(self):
        pass_sha = self._commit({"pkg/run.sh": "#!/bin/sh\necho ok\n"}, "shell script")
        panel = [
            self._seat(f"crlf_{index}", target, pass_sha)
            for index, target in enumerate(LINEUP, 1)
        ]
        self._git("checkout", "main")
        self._commit({"pkg/main_second.py": "second = 1\n"}, "main moves")
        self._git("checkout", "feature")
        self._git("merge", "--no-ff", "--no-commit", "main")
        (self.repo / "pkg/run.sh").write_bytes(b"#!/bin/sh\r\necho ok\r\n")
        self._git("add", ".")
        self._git("commit", "-m", "merge main with CRLF change")
        head_sha = self._rev("HEAD")
        ok, message = check_reviews(
            self.runs_dir, panel, risk="medium", commit_sha=head_sha,
            repo_path=self.repo, base_branch="main",
        )
        self.assertFalse(ok, message)

    def test_same_commit_executor_pass_before_fail_is_accepted(self):
        panel = [
            self._seat_turns("same_sol", LINEUP[0], [
                self._turn(self.head_sha, "FAIL", 5),
                self._turn(self.head_sha, "PASS", 10),
            ], baseline="aaaa1111"),
            self._seat_turns("same_ds1", LINEUP[1], [self._turn(self.head_sha, "PASS", 2)], baseline="aaaa1111"),
            self._seat_turns("same_ds2", LINEUP[2], [self._turn(self.head_sha, "PASS", 3)], baseline="aaaa1111"),
            self._seat_turns("same_ds_old", LINEUP[1], [self._turn(self.old_sha, "PASS", 0)], baseline="aaaa1111"),
        ]
        ok, message = check_reviews(
            self.runs_dir, panel, risk="medium", commit_sha=self.head_sha,
        )
        self.assertTrue(ok, message)

    def test_same_commit_executor_pass_rejected_when_baseline_missing(self):
        panel = [
            self._seat_turns("missing_sol", LINEUP[0], [
                self._turn(self.head_sha, "FAIL", 5),
                self._turn(self.head_sha, "PASS", 10),
            ]),
            self._seat_turns("missing_ds1", LINEUP[1], [self._turn(self.head_sha, "PASS", 2)]),
            self._seat_turns("missing_ds2", LINEUP[2], [self._turn(self.head_sha, "PASS", 3)]),
            self._seat_turns("missing_ds_old", LINEUP[1], [self._turn(self.old_sha, "PASS", 0)]),
        ]
        ok, message = check_reviews(
            self.runs_dir, panel, risk="medium", commit_sha=self.head_sha,
        )
        self.assertFalse(ok, message)
        self.assertIn("executor PASS", message)

    def test_same_commit_executor_pass_rejected_when_baseline_changed(self):
        panel = [
            self._seat_turns("base_sol", LINEUP[0], [
                {**self._turn(self.head_sha, "FAIL", 5), "base_sha": "aaaa1111"},
                {**self._turn(self.head_sha, "PASS", 10), "base_sha": "aaaa1111"},
            ]),
            self._seat_turns("base_ds1", LINEUP[1], [
                {**self._turn(self.head_sha, "PASS", 2), "base_sha": "bbbb2222"},
            ]),
            self._seat_turns("base_ds2", LINEUP[2], [
                {**self._turn(self.head_sha, "PASS", 3), "base_sha": "bbbb2222"},
            ]),
            self._seat_turns("base_ds_old", LINEUP[1], [self._turn(self.old_sha, "PASS", 0)]),
        ]
        ok, message = check_reviews(
            self.runs_dir, panel, risk="medium", commit_sha=self.head_sha,
        )
        self.assertFalse(ok, message)
        self.assertIn("executor PASS", message)

    def test_rebase_with_identical_patch_reuses_old_pass(self):
        base_sha = self._git("merge-base", "main", self.old_sha)
        self._git("checkout", "-B", "rebase_feature", base_sha)
        old_pass = self._commit({"pkg/rebase.py": "value = 1\n"}, "rebase work")
        self._git("checkout", "rebase_feature")
        self._git("rebase", "main")
        head_sha = self._rev("HEAD")
        panel = [
            self._seat(f"rebase_{index}", target, old_pass)
            for index, target in enumerate(LINEUP, 1)
        ]
        ok, message = check_reviews(
            self.runs_dir, panel, risk="medium", commit_sha=head_sha,
            repo_path=self.repo, base_branch="main",
        )
        self.assertTrue(ok, message)

    def test_rebase_with_earlier_fail_before_pass_reuses_old_pass(self):
        base_sha = self._git("rev-parse", f"{self.old_sha}^")
        self._git("checkout", "-B", "reuse_after_fail", base_sha)
        fail_sha = self._commit({"pkg/feature.py": "value = 0\n"}, "bad attempt")
        self._git("reset", "--hard", base_sha)
        pass_sha = self._commit({"pkg/feature.py": "value = 1\n"}, "good attempt")
        self._git("rebase", "main")
        head_sha = self._rev("HEAD")
        panel = [
            self._seat_turns("reuse_fail", LINEUP[0], [
                self._turn(fail_sha, "FAIL", 0),
                self._turn(pass_sha, "PASS", 10),
            ]),
            self._seat_turns("reuse_ds1", LINEUP[1], [self._turn(pass_sha, "PASS", 10)]),
            self._seat_turns("reuse_ds2", LINEUP[2], [self._turn(pass_sha, "PASS", 10)]),
        ]
        ok, message = check_reviews(
            self.runs_dir, panel, risk="medium", commit_sha=head_sha,
            repo_path=self.repo, base_branch="main",
        )
        self.assertTrue(ok, message)

    def test_rebase_onto_unpushed_local_main_is_not_reused(self):
        stale_main = self._git("rev-parse", f"{self.old_sha}^")
        self._git("update-ref", "refs/remotes/origin/main", stale_main)
        self._git("checkout", "-B", "stale_feature", stale_main)
        old_pass = self._commit({"pkg/stale.py": "value = 1\n"}, "stale work")
        self._git("rebase", "main")
        head_sha = self._rev("HEAD")
        panel = [
            self._seat(f"stale_{index}", target, old_pass)
            for index, target in enumerate(LINEUP, 1)
        ]
        ok, message = check_reviews(
            self.runs_dir, panel, risk="medium", commit_sha=head_sha,
            repo_path=self.repo, base_branch="main",
        )
        self.assertFalse(ok, message)

    def test_rebase_with_resolved_conflict_requires_new_review(self):
        base_sha = self._git("rev-parse", f"{self.old_sha}^")
        self._git("checkout", "-B", "conflict_feature", base_sha)
        old_pass = self._commit({"pkg/feature.py": "value = 1\n"}, "conflict work")
        self._git("checkout", "main")
        self._commit({"pkg/feature.py": "value = 9\n"}, "main conflict")
        self._git("checkout", "conflict_feature")
        res = subprocess.run(
            ["git", "-C", str(self.repo), "rebase", "main"],
            capture_output=True, text=True,
        )
        self.assertNotEqual(res.returncode, 0)
        (self.repo / "pkg/feature.py").write_text("value = 2\n", encoding="utf-8")
        self._git("add", "pkg/feature.py")
        self._git("-c", "core.editor=true", "rebase", "--continue")
        head_sha = self._rev("HEAD")
        panel = [
            self._seat(f"conflict_{index}", target, old_pass)
            for index, target in enumerate(LINEUP, 1)
        ]
        ok, message = check_reviews(
            self.runs_dir, panel, risk="medium", commit_sha=head_sha,
            repo_path=self.repo, base_branch="main",
        )
        self.assertFalse(ok, message)


    def test_reused_seat_fail_before_old_pass_does_not_skip_head_review(self):
        base_sha = self._git("rev-parse", f"{self.old_sha}^")
        self._git("checkout", "-B", "parent_fail_reuse", base_sha)
        old_pass = self._commit({"pkg/feature.py": "value = 1\n"}, "old pass")
        head_sha = self._commit({"pkg/feature.py": "value = 2\n"}, "head small follow-up")
        panel = [
            self._seat("parent_fail_sol", LINEUP[0], old_pass),
            self._seat_turns("parent_fail_ds1", LINEUP[1], [
                self._turn(base_sha, "FAIL", 0),
                self._turn(old_pass, "PASS", 10),
            ]),
            self._seat("parent_fail_ds2", LINEUP[2], old_pass),
            self._seat("parent_fail_sol_head", LINEUP[0], head_sha),
            self._seat("parent_fail_ds2_head", LINEUP[2], head_sha),
        ]
        ok, message = check_reviews(
            self.runs_dir, panel, risk="medium", commit_sha=head_sha, repo_path=self.repo,
        )
        self.assertFalse(ok, message)


    def test_old_pass_without_ended_at_with_fail_is_not_reused(self):
        base_sha = self._git("rev-parse", f"{self.old_sha}^")
        panel = [
            self._seat_turns("no_end_sol", LINEUP[0], [
                self._turn(base_sha, "FAIL", 0),
                self._turn(self.old_sha, "PASS", 10),
            ]),
            self._seat("no_end_ds1", LINEUP[1], self.old_sha),
            self._seat("no_end_ds2", LINEUP[2], self.old_sha),
        ]
        ok, message = check_reviews(
            self.runs_dir, panel, risk="medium", commit_sha=self.head_sha,
            repo_path=self.repo, base_branch="main",
        )
        self.assertFalse(ok, message)


if __name__ == "__main__":
    unittest.main()
