"""ship: required reviewers come from agents.json roles."""
import copy
import io
import json
from pathlib import Path
from subprocess import CompletedProcess
import sys
import tempfile
import unittest
from contextlib import ExitStack, redirect_stderr
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from agy_task.agent_config import load_agent_config  # noqa: E402
from agy_task.ship import ship_commit  # noqa: E402
from agy_task.ship_checks import check_reviews  # noqa: E402
from test_ship import write_review_lineup, write_review_pass


ROLES = load_agent_config()["roles"]
LEGACY_TIERS = load_agent_config()["legacy_review_policy"]["risk_tiers"]
REVIEWER = ROLES["reviewer"]
LINEUP = list(LEGACY_TIERS["high"])
REQUIRED_COUNT = len(LINEUP)
FALLBACK_REVIEWERS = ["opencode/relay/deepseek-v4.1-flash", "commandcode/deepseek/deepseek-v4-flash-fast"]


def config_with_reviewer_fallback():
    cfg = load_agent_config()
    cfg["repair_policy"]["formal_reviewer_fixed"] = False
    cfg["roles"]["round1_reviewers"] = [REVIEWER]
    cfg["roles"]["fallback_reviewers"] = list(FALLBACK_REVIEWERS)
    legacy = cfg["legacy_review_policy"]
    legacy["formal_reviewer_fixed"] = False
    legacy["risk_tiers"] = {"high": [REVIEWER], "medium": [REVIEWER], "low": [REVIEWER], "structural": [REVIEWER]}
    legacy["fallback_reviewers"] = list(FALLBACK_REVIEWERS)
    legacy["seat_fallbacks"] = {}
    return cfg


def split_target(target):
    return target.split("/", 1)


def fallback_hop(source, destination):
    from_agent, from_model = split_target(source)
    to_agent, to_model = split_target(destination)
    return {"from_agent": from_agent, "from_model": from_model, "to_agent": to_agent, "to_model": to_model}


class TestShipReviewers(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.runs_dir = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def review(self, run_id, agent=None, model=None, verdict="PASS",
               started_at=None, ended_at="2026-10-20T12:01:00+00:00",
               head_sha="1111111aaaaaaa", **extra):
        agent = agent or split_target(REVIEWER)[0]
        model = model or split_target(REVIEWER)[1]
        run = self.runs_dir / run_id
        run.mkdir(exist_ok=True)
        (run / "run.json").write_text(json.dumps({"agent": agent, "model": model,
            "group": "review", "latest_status": "SUCCESS", **extra}), encoding="utf-8")
        result = {"response": f"VERDICT: {verdict}", "ended_at": ended_at}
        if head_sha is not None:
            result["head_sha"] = head_sha
        if started_at is not None:
            result["started_at"] = started_at
        (run / "result.json").write_text(json.dumps(result), encoding="utf-8")

    def review_round(self, prefix, verdicts=None,
                     started_at=None, start_min=1, targets=None, **extra):
        ids = []
        seats = list(targets) if targets is not None else LINEUP
        if verdicts is None:
            verdicts = ("PASS",) * len(seats)
        for idx, (target, verdict) in enumerate(zip(seats, verdicts)):
            rid = f"{prefix}_{idx + 1}"
            agent, model = split_target(target)
            self.review(rid, agent=agent, model=model, verdict=verdict, started_at=started_at,
                        ended_at=f"2026-10-20T12:{start_min + idx:02d}:00+00:00", **extra)
            ids.append(rid)
        return ids

    def test_other_reviewers_need_no_pass_or_lineup_and_requires_configured_lineup(self):
        self.assertEqual(REQUIRED_COUNT, 4)
        self.review("other", "agy", "gemini-3.8-flash-high", verdict="FAIL")
        self.review("sol", "codex", "gpt-6.1-sol", verdict="PASS")
        self.assertFalse(check_reviews(self.runs_dir, ["other", "sol"])[0])
        partial = self.review_round("p", verdicts=("PASS",) * (REQUIRED_COUNT - 1))
        self.assertFalse(check_reviews(self.runs_dir, ["other", "sol", *partial])[0])
        wrong_all_h = self.review_round("all_h", targets=["agy/gemini-4-hydrogen-high"] * REQUIRED_COUNT)
        self.assertFalse(check_reviews(self.runs_dir, ["other", "sol", *wrong_all_h])[0])
        wrong_mix = self.review_round(
            "mix", targets=[*LINEUP[:-1], "agy/gemini-4-hydrogen-high"]
        )
        self.assertFalse(check_reviews(self.runs_dir, ["other", "sol", *wrong_mix])[0])
        full = self.review_round("p", verdicts=("PASS",) * REQUIRED_COUNT)
        self.assertTrue(check_reviews(self.runs_dir, ["other", "sol", *full])[0])

    def test_risk_tiers_match_medium_low_and_structural_lineups(self):
        medium = self.review_round("med", targets=LEGACY_TIERS["medium"])
        self.assertFalse(check_reviews(self.runs_dir, medium, risk="high")[0])
        self.assertFalse(check_reviews(self.runs_dir, medium, risk="structural")[0])
        self.assertTrue(check_reviews(self.runs_dir, medium, risk="medium")[0])
        low = self.review_round("low", targets=LEGACY_TIERS["low"])
        self.assertFalse(check_reviews(self.runs_dir, low, risk="high")[0])
        self.assertTrue(check_reviews(self.runs_dir, low, risk="low")[0])
        high = self.review_round("hi", targets=LEGACY_TIERS["high"])
        self.assertTrue(check_reviews(self.runs_dir, high, risk="high")[0])
        self.assertFalse(check_reviews(self.runs_dir, high, risk="structural")[0])
        structural = self.review_round("str", targets=LEGACY_TIERS["structural"])
        self.assertTrue(check_reviews(self.runs_dir, structural, risk="structural")[0])
        deepseek_only = self.review_round("ds", targets=["opencode/relay/deepseek-v4.1-flash"] * 3)
        for tier in ("high", "medium", "low", "structural"):
            self.assertFalse(check_reviews(self.runs_dir, deepseek_only, risk=tier)[0])
        with self.assertRaises(ValueError):
            check_reviews(self.runs_dir, low, risk="unknown")

    def test_pre_review_records_never_count_as_formal_seats(self):
        low = list(LEGACY_TIERS["low"])
        pre = self.review_round("pre", targets=low, task_role="pre_reviewer")
        ok, message = check_reviews(self.runs_dir, pre, risk="low")
        self.assertFalse(ok)
        self.assertIn("预审记录", message)
        legacy = self.review_round("legacypre", targets=low)
        self.assertEqual(check_reviews(self.runs_dir, legacy, risk="low"), (True, ""))

    def test_deepseek_formal_seat_accepts_old_and_eco_but_not_commandcode(self):
        eco = "opencode/relay/deepseek-v4.1-flash-eco"
        old = "opencode/relay/deepseek-v4.1-flash"
        sol = "codex/gpt-6.1-sol"
        head = "1111111aaaaaaa"
        sol_id = self._write_seat("dsform_sol", sol, [self._turn(head, "PASS", 0)])
        eco_ids = [self._write_seat(f"dsform_eco{i}", eco, [self._turn(head, "PASS", 1)]) for i in range(3)]
        self.assertTrue(check_reviews(self.runs_dir, [sol_id, *eco_ids], risk="high")[0])
        old_ids = [self._write_seat(f"dsform_old{i}", old, [self._turn(head, "PASS", 2)]) for i in range(3)]
        self.assertTrue(check_reviews(self.runs_dir, [sol_id, *old_ids], risk="high")[0])
        mixed = [self._write_seat(f"dsform_mix{i}", target, [self._turn(head, "PASS", 3)])
                 for i, target in enumerate((eco, old, eco))]
        self.assertTrue(check_reviews(self.runs_dir, [sol_id, *mixed], risk="high")[0])
        cc = "commandcode/deepseek/deepseek-v4.1-flash"
        cc_ids = [self._write_seat(f"dsform_cc{i}", cc, [self._turn(head, "PASS", 4)]) for i in range(3)]
        self.assertFalse(check_reviews(self.runs_dir, [sol_id, *cc_ids], risk="high")[0])

    def test_strong_seat_swap_accepts_neon_for_sol_and_rejects_weak_models(self):
        sol = "codex/gpt-6.1-sol"
        neon = "agy/gemini-4-neon-high"
        ds = "opencode/relay/deepseek-v4.1-flash"
        # Neon replacing Sol in high/medium/low requires recorded swap basis (replaces_seat or quota_fallbacks).
        neon_low_no_basis = self.review_round("neon_low_nb", targets=[neon, ds, ds])
        self.assertFalse(check_reviews(self.runs_dir, neon_low_no_basis, risk="low")[0])
        self.assertFalse(check_reviews(self.runs_dir, neon_low_no_basis, risk="medium")[0])
        self.review("neon_low_1", "agy", "gemini-4-neon-high", replaces_seat=sol)
        self.review("neon_low_2", "opencode", "relay/deepseek-v4.1-flash", conversation_id="cid-d1")
        self.review("neon_low_3", "opencode", "relay/deepseek-v4.1-flash", conversation_id="cid-d2")
        self.review("neon_low_4", "opencode", "relay/deepseek-v4.1-flash", conversation_id="cid-d3")
        self.assertTrue(check_reviews(self.runs_dir, ["neon_low_1", "neon_low_2", "neon_low_3"], risk="low")[0])
        self.assertTrue(check_reviews(self.runs_dir, ["neon_low_1", "neon_low_2", "neon_low_3"], risk="medium")[0])
        self.assertFalse(check_reviews(self.runs_dir, ["neon_low_1", "neon_low_2", "neon_low_3"], risk="high")[0])
        self.assertTrue(check_reviews(self.runs_dir, ["neon_low_1", "neon_low_2", "neon_low_3", "neon_low_4"], risk="high")[0])
        # Auto-fallback provenance (quota_fallbacks) also lets Neon fill Sol.
        self.review("neon_fb", "agy", "gemini-4-neon-high", quota_fallbacks=[fallback_hop(sol, neon)])
        self.assertTrue(check_reviews(self.runs_dir, ["neon_fb", "neon_low_2", "neon_low_3"], risk="low")[0])
        # Two independent Sol runs fill both structural Sol seats without swap basis.
        two_sol_no_basis = self.review_round("sol2_nb", targets=[sol, sol, ds, ds, ds])
        self.assertTrue(check_reviews(self.runs_dir, two_sol_no_basis, risk="structural")[0])
        self.review("sol2_1", "codex", "gpt-6.1-sol", conversation_id="cid-s1")
        self.review("sol2_2", "codex", "gpt-6.1-sol", conversation_id="cid-s2")
        self.assertTrue(check_reviews(self.runs_dir, ["sol2_1", "sol2_2", "neon_low_2", "neon_low_3", "neon_low_4"], risk="structural")[0])
        # Weak models and DeepSeek cannot replace Sol; strong models cannot replace DeepSeek.
        self.review("h_rep", "agy", "gemini-4-hydrogen-high", replaces_seat=sol)
        self.assertFalse(check_reviews(self.runs_dir, ["h_rep", "neon_low_2", "neon_low_3"], risk="low")[0])
        self.review("ds_rep", "opencode", "relay/deepseek-v4.1-flash", conversation_id="cid-ds-rep", replaces_seat=sol)
        self.assertFalse(check_reviews(self.runs_dir, ["ds_rep", "neon_low_2", "neon_low_3"], risk="low")[0])
        self.review("neon_for_ds", "agy", "gemini-4-neon-high", replaces_seat=ds)
        self.assertFalse(check_reviews(self.runs_dir, ["sol2_1", "neon_low_2", "neon_for_ds"], risk="medium")[0])

    def _write_turn(self, run_id, turn_no, verdict, *, head_sha, started_at, ended_at, status="SUCCESS"):
        run = self.runs_dir / run_id
        tdir = run / "turns" / f"{turn_no:03d}"
        tdir.mkdir(parents=True, exist_ok=True)
        payload = {
            "status": status,
            "response": f"VERDICT: {verdict}",
            "head_sha": head_sha,
            "started_at": started_at,
            "ended_at": ended_at,
        }
        (tdir / "result.json").write_text(json.dumps(payload), encoding="utf-8")
        (run / "result.json").write_text(json.dumps(payload), encoding="utf-8")

    def test_small_change_rereview_and_resumed_turns_preserve_prior_fail(self):
        repo, sha1 = self._init_git_repo()
        sha2 = self._git_commit(repo, "small_fix", sha1, {"pkg/a/mod.py": "line = 2\n"})
        sha3 = self._git_commit(repo, "next_fix", sha2, {"pkg/a/mod.py": "line = 3\n"})
        # Case 1: separate run IDs for small-change re-review (only FAILed Sol + 1 DeepSeek re-run on sha2)
        self.review("r1_sol", "codex", "gpt-6.1-sol", verdict="FAIL", started_at="2026-10-20T12:00:00+00:00", ended_at="2026-10-20T12:01:00+00:00", head_sha=sha1)
        self._write_turn("r1_sol", 1, "FAIL", head_sha=sha1, started_at="2026-10-20T12:00:00+00:00", ended_at="2026-10-20T12:01:00+00:00")
        self.review("r1_neon", "agy", "gemini-4-neon-high", verdict="PASS", replaces_seat="codex/gpt-6.1-sol",
                    started_at="2026-10-20T12:00:00+00:00", ended_at="2026-10-20T12:02:00+00:00", head_sha=sha1)
        self._write_turn("r1_neon", 1, "PASS", head_sha=sha1, started_at="2026-10-20T12:00:00+00:00", ended_at="2026-10-20T12:02:00+00:00")
        for idx in (1, 2, 3):
            rid = f"r1_ds{idx}"
            self.review(rid, "opencode", "relay/deepseek-v4.1-flash", verdict="PASS", conversation_id=f"cid-{rid}",
                        started_at="2026-10-20T12:00:00+00:00", ended_at=f"2026-10-20T12:0{idx + 2}:00+00:00", head_sha=sha1)
            self._write_turn(rid, 1, "PASS", head_sha=sha1, started_at="2026-10-20T12:00:00+00:00", ended_at=f"2026-10-20T12:0{idx + 2}:00+00:00")

        self.review("r2_sol", "codex", "gpt-6.1-sol", verdict="PASS", started_at="2026-10-20T12:10:00+00:00", ended_at="2026-10-20T12:11:00+00:00", head_sha=sha2)
        self._write_turn("r2_sol", 1, "PASS", head_sha=sha2, started_at="2026-10-20T12:10:00+00:00", ended_at="2026-10-20T12:11:00+00:00")
        base_r1 = ["r1_sol", "r1_neon", "r1_ds1", "r1_ds2", "r1_ds3"]
        self.assertFalse(check_reviews(self.runs_dir, [*base_r1, "r2_sol"], risk="structural", commit_sha=sha2, repo_path=repo)[0])

        self.review("r2_ds", "opencode", "relay/deepseek-v4.1-flash", verdict="PASS", conversation_id="cid-r2-ds",
                    started_at="2026-10-20T12:10:00+00:00", ended_at="2026-10-20T12:12:00+00:00", head_sha=sha2)
        self._write_turn("r2_ds", 1, "PASS", head_sha=sha2, started_at="2026-10-20T12:10:00+00:00", ended_at="2026-10-20T12:12:00+00:00")
        self.assertTrue(check_reviews(self.runs_dir, [*base_r1, "r2_sol", "r2_ds"], risk="structural", commit_sha=sha2, repo_path=repo)[0])
        self.assertFalse(check_reviews(self.runs_dir, [*base_r1, "r2_sol", "r2_ds"], risk="structural", commit_sha=sha3, repo_path=repo)[0])

        # Case 2: resumed session overwrites top-level result.json with PASS; turns/001 FAIL is still enforced
        self.review("res_sol", "codex", "gpt-6.1-sol", verdict="PASS", turn_count=2, head_sha=sha2)
        self._write_turn("res_sol", 1, "FAIL", head_sha=sha1, started_at="2026-10-20T13:00:00+00:00", ended_at="2026-10-20T13:01:00+00:00")
        self._write_turn("res_sol", 2, "PASS", head_sha=sha2, started_at="2026-10-20T13:10:00+00:00", ended_at="2026-10-20T13:11:00+00:00")
        self.review("res_neon", "agy", "gemini-4-neon-high", verdict="PASS", replaces_seat="codex/gpt-6.1-sol", head_sha=sha1)
        self._write_turn("res_neon", 1, "PASS", head_sha=sha1, started_at="2026-10-20T13:00:00+00:00", ended_at="2026-10-20T13:02:00+00:00")
        for idx in (1, 2, 3):
            rid = f"res_ds{idx}"
            self.review(rid, "opencode", "relay/deepseek-v4.1-flash", verdict="PASS", conversation_id=f"cid-{rid}", head_sha=sha1)
            self._write_turn(rid, 1, "PASS", head_sha=sha1, started_at="2026-10-20T13:00:00+00:00", ended_at=f"2026-10-20T13:0{idx + 2}:00+00:00")
        res_panel = ["res_sol", "res_neon", "res_ds1", "res_ds2", "res_ds3"]
        # DeepSeek not resumed on sha2 -> must refuse even though all top-level result.json say PASS
        self.assertFalse(check_reviews(self.runs_dir, res_panel, risk="structural", commit_sha=sha2, repo_path=repo)[0])
        self.review("res_ds1", "opencode", "relay/deepseek-v4.1-flash", verdict="PASS", conversation_id="cid-res_ds1", turn_count=2, head_sha=sha2)
        self._write_turn("res_ds1", 2, "PASS", head_sha=sha2, started_at="2026-10-20T13:10:00+00:00", ended_at="2026-10-20T13:12:00+00:00")
        self.assertTrue(check_reviews(self.runs_dir, res_panel, risk="structural", commit_sha=sha2, repo_path=repo)[0])

    def test_small_change_reuses_unfailed_deepseek_sessions_only(self):
        repo, old_sha = self._init_git_repo()
        new_sha = self._git_commit(repo, "small", old_sha, {"pkg/a/mod.py": "line = 2\n"})
        sol, ds = "codex/gpt-6.1-sol", "opencode/relay/deepseek-v4.1-flash"
        panel = [
            self._write_seat("sf_sol", sol, [self._turn(old_sha, "PASS", 0)]),
            self._write_seat("sf_ds1", ds, [self._turn(old_sha, "FAIL", 1)]),
            self._write_seat("sf_ds2", ds, [self._turn(old_sha, "PASS", 0)]),
            self._write_seat("sf_ds3", ds, [self._turn(old_sha, "PASS", 0)]),
            self._write_seat("sf_sol_new", sol, [self._turn(new_sha, "PASS", 5)]),
            self._write_seat("sf_ds1_new", ds, [self._turn(new_sha, "PASS", 5)]),
        ]
        self.assertTrue(check_reviews(self.runs_dir, panel, risk="high", commit_sha=new_sha, repo_path=repo)[0])
        self.assertFalse(check_reviews(self.runs_dir, panel[:-1], risk="high", commit_sha=new_sha, repo_path=repo)[0])

    def test_process_success_requires_pass_and_review_group(self):
        base = self.review_round("ok", verdicts=("PASS",) * (REQUIRED_COUNT - 1))
        last_agent, last_model = split_target(LINEUP[-1])
        for extra in ({"verdict": "FAIL"}, {"verdict": "BLOCK"}, {"verdict": ""},
                      {"group": "worker"}, {"latest_status": "ERROR"},
                      {"agent": "codex", "model": "gpt-6-luna"},
                      {"agent": "codex", "model": "gpt-6.1-sol"},
                      {"agent": "agy", "model": "gemini-4-hydrogen-high"}):
            with self.subTest(extra=extra):
                params = {"agent": last_agent, "model": last_model, **extra}
                self.review("last", **params)
                self.assertFalse(check_reviews(self.runs_dir, [*base, "last", "last"])[0])

    def test_latest_finished_primary_verdict_wins_regardless_of_input_order(self):
        r1 = self.review_round("r1", verdicts=("FAIL", *("PASS",) * (REQUIRED_COUNT - 1)),
                               started_at="2026-10-20T12:00:00+00:00", start_min=1)
        self.assertFalse(check_reviews(self.runs_dir, r1)[0])
        # Round 1 executor PASS on the same HEAD stays valid when only the failed seat re-passes.
        self.review("r2_1", *split_target(LINEUP[0]), started_at="2026-10-20T12:10:00+00:00",
                    ended_at="2026-10-20T12:11:00+00:00")
        self.assertTrue(check_reviews(self.runs_dir, [*r1, "r2_1"])[0])
        r2 = self.review_round("r2", verdicts=("PASS",) * REQUIRED_COUNT,
                               started_at="2026-10-20T12:10:00+00:00", start_min=11)
        for ids in ([*r1, *r2], [*reversed(r2), *reversed(r1), r2[0]]):
            self.assertTrue(check_reviews(self.runs_dir, ids)[0])
        last_agent, last_model = split_target(LINEUP[-1])
        for status, verdict in (("SUCCESS", "FAIL"), ("SUCCESS", "BLOCK"), ("ERROR", "PASS")):
            with self.subTest(status=status, verdict=verdict):
                self.review(r2[-1], agent=last_agent, model=last_model, verdict=verdict,
                            latest_status=status, started_at="2026-10-20T12:10:00+00:00",
                            ended_at="2026-10-20T12:15:00+00:00")
                self.assertFalse(check_reviews(self.runs_dir, [*reversed(r2), *r1])[0])

    def test_interrupted_run_without_result_does_not_block_later_pass(self):
        for target in ("codex/gpt-6-luna", "agy/gemini-3.8-flash-high"):
            with self.subTest(target=target):
                self.review("stopped", *split_target(target), latest_status="INTERRUPTED",
                            updated_at="2026-10-20T12:01:00+00:00")
                (self.runs_dir / "stopped/result.json").unlink()
                primaries = self.review_round("primary", start_min=3)
                self.assertTrue(check_reviews(self.runs_dir, [*primaries, "stopped"])[0])

    def test_unfinished_reviews_are_rejected_for_any_review_target(self):
        primaries = self.review_round("primary")
        for target in (FALLBACK_REVIEWERS[-1], f"{split_target(REVIEWER)[0]}/unknown-model"):
            for status in ("RUNNING", "WAITING_QUOTA", "NEEDS_APPROVAL", ""):
                with self.subTest(target=target, status=status):
                    self.review("pending", *split_target(target), latest_status=status)
                    ok, msg = check_reviews(self.runs_dir, [*primaries, "pending"])
                    self.assertFalse(ok)
                    self.assertIn("has not completed", msg)
        self.review("pending", *split_target(FALLBACK_REVIEWERS[-1]),
                    group="worker", latest_status="RUNNING")
        self.assertIn("has not completed", check_reviews(self.runs_dir, [*primaries, "pending"])[1])

    def test_fixed_reviewer_rejects_fallback_even_with_provenance(self):
        first = FALLBACK_REVIEWERS[0]
        self.review("primary_1", *split_target(LINEUP[0]), latest_status="ERROR")
        ids = ["primary_1"]
        for i, target in enumerate(LINEUP[1:], 2):
            rid = f"primary_{i}"
            self.review(rid, *split_target(target))
            ids.append(rid)
        self.review("fallback", *split_target(first), quota_fallbacks=[fallback_hop(LINEUP[0], first)])
        self.assertFalse(check_reviews(self.runs_dir, [*ids, "fallback"])[0])
        self.review("primary_1", *split_target(LINEUP[0]), ended_at="2026-10-20T12:03:00+00:00")
        self.assertTrue(check_reviews(self.runs_dir, [*ids, "fallback"])[0])

    @mock.patch("agy_task.agent_config.load_agent_config", new=config_with_reviewer_fallback)
    def test_fallback_requires_provenance_and_latest_pass(self):
        first, second = FALLBACK_REVIEWERS[0], FALLBACK_REVIEWERS[1]
        hop = fallback_hop(REVIEWER, first)
        self.review("fallback1", *split_target(first))
        self.assertFalse(check_reviews(self.runs_dir, ["fallback1"])[0])
        self.review("fallback1", *split_target(first), quota_fallbacks=[hop])
        self.assertTrue(check_reviews(self.runs_dir, ["fallback1"])[0])
        second_hop = fallback_hop(first, second)
        self.review("fallback2", *split_target(second), quota_fallbacks=[hop, second_hop])
        self.assertTrue(check_reviews(self.runs_dir, ["fallback2"])[0])
        self.review("fallback2", *split_target(second), quota_fallbacks=[second_hop])
        self.assertFalse(check_reviews(self.runs_dir, ["fallback2"])[0])
        self.review("primary", verdict="FAIL")
        self.review("fallback1", *split_target(first), quota_fallbacks=[hop],
                    ended_at="2026-10-20T12:03:00+00:00")
        self.assertTrue(check_reviews(self.runs_dir, ["fallback1", "primary"])[0])
        self.review("fallback1", *split_target(first), verdict="FAIL", quota_fallbacks=[hop],
                    ended_at="2026-10-20T12:03:00+00:00")
        self.assertFalse(check_reviews(self.runs_dir, ["primary", "fallback1"])[0])

    @mock.patch("agy_task.agent_config.load_agent_config", new=config_with_reviewer_fallback)
    def test_error_fallback_uses_first_available_configured_reviewer(self):
        first, second = FALLBACK_REVIEWERS[0], FALLBACK_REVIEWERS[1]
        self.review("primary", latest_status="ERROR")
        self.review("fallback1", *split_target(first))
        self.assertTrue(check_reviews(self.runs_dir, ["fallback1", "primary"])[0])
        self.review("fallback2", *split_target(second))
        self.assertFalse(check_reviews(self.runs_dir, ["fallback2", "primary"])[0])
        self.review("fallback1", *split_target(first), latest_status="ERROR")
        self.assertTrue(check_reviews(self.runs_dir, ["fallback2", "primary", "fallback1"])[0])

    def test_missing_or_malformed_evidence_refuses(self):
        self.assertFalse(check_reviews(self.runs_dir, ["missing"])[0])
        ids = self.review_round("primary")
        result = self.runs_dir / f"{ids[-1]}/result.json"
        for value in ("[]", "{}", "invalid"):
            result.write_text(value, encoding="utf-8")
            self.assertFalse(check_reviews(self.runs_dir, ids)[0])

    def test_large_flag_passes_review_gate_to_ship(self):
        from unittest import mock
        from agy_task import cli
        from agy_task.commands import ship_cmd
        args = cli.build_parser().parse_args(["ship", "--large", "--risk", "structural", "--review", "codex",
                                              "--review", "pi", "--runs-dir", str(self.runs_dir)])
        with mock.patch.object(ship_cmd, "ship_commit", return_value=(1, "gate test")) as ship:
            with self.assertRaises(SystemExit):
                ship_cmd.run(args)
        self.assertTrue(ship.call_args.kwargs["is_large"])
        self.assertEqual(ship.call_args.kwargs["risk"], "structural")
        self.assertEqual(ship.call_args.kwargs["reviews"], ["codex", "pi"])

    def test_spec_may_be_refs_for_mid_spec_batch(self):
        from agy_task.ship_checks import check_pr_body
        body = ("## 大白话\n- 做什么：a。\n- 为什么：b。\n- 怎么算完：c。\n\n## 概要\nx\n"
                "## 证据（修改前→修改后）\nbefore → after\n## 合并风险（单向或双向门、影响范围）\n"
                "- 双向门\n- 影响范围：小\n\nRefs #62\nCloses #70\n")
        ok, msg = check_pr_body(body, "62", ["70"])
        self.assertTrue(ok, msg)
        self.assertFalse(check_pr_body(body.replace("Refs #62", ""), "62", ["70"])[0])
        self.assertFalse(check_pr_body(body, "62", ["70", "71"])[0])

    def _init_git_repo(self) -> tuple[Path, str]:
        import subprocess
        repo = self.runs_dir / "_git_repo"
        repo.mkdir(exist_ok=True)
        def git(*args):
            res = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True)
            return res.stdout.strip()
        git("init")
        git("config", "user.email", "test@example.com")
        git("config", "user.name", "Test")
        for sub in ("a", "b", "c", "d"):
            p = repo / "pkg" / sub / "mod.py"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("line = 1\n", encoding="utf-8")
        git("add", ".")
        git("commit", "-m", "base")
        return repo, git("rev-parse", "HEAD")

    def _git_commit(self, repo: Path, branch: str, base_sha: str, files: dict[str, str]) -> str:
        import subprocess
        def git(*args):
            res = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True)
            return res.stdout.strip()
        git("checkout", "-B", branch, base_sha)
        for rel, content in files.items():
            p = repo / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content, encoding="utf-8")
        git("add", ".")
        git("commit", "-m", branch)
        return git("rev-parse", "HEAD")

    def _write_seat(self, run_id: str, target: str, turns: list[dict], *,
                    latest_status: str = "SUCCESS", session: str | None = None,
                    pending_turn: bool = False, layout: str = "turns", **extra) -> str:
        agent, model = split_target(target)
        run = self.runs_dir / run_id
        run.mkdir(parents=True, exist_ok=True)
        info = {
            "agent": agent, "model": model, "group": "review",
            "latest_status": latest_status,
            "turn_count": len(turns) + int(pending_turn),
            "updated_at": "2026-11-30T12:30:00+00:00",
            "conversation_id": session or f"cid-{run_id}",
            **extra,
        }
        for idx, entry in enumerate(turns, 1):
            if layout == "turns":
                tdir = run / "turns" / f"{idx:03d}"
                tdir.mkdir(parents=True, exist_ok=True)
                (tdir / "result.json").write_text(json.dumps(entry), encoding="utf-8")
            elif layout == "ledger":
                info.setdefault("review_turns", []).append({**entry, "turn": idx})
        if pending_turn:
            (run / "turns" / f"{len(turns) + 1:03d}").mkdir(parents=True, exist_ok=True)
        (run / "run.json").write_text(json.dumps(info), encoding="utf-8")
        if turns:
            (run / "result.json").write_text(json.dumps(turns[-1]), encoding="utf-8")
        return run_id

    @staticmethod
    def _turn(sha: str | None, verdict: str, minute: int, status: str = "SUCCESS") -> dict:
        rec = {
            "status": status,
            "response": f"VERDICT: {verdict}",
            "started_at": f"2026-11-30T12:{minute:02d}:00+00:00",
            "ended_at": f"2026-11-30T12:{minute + 1:02d}:00+00:00",
        }
        if sha:
            rec["head_sha"] = sha
        return rec

    def test_refusal_lists_pass_counts_and_run_facts_across_seats(self):
        old, head = "a9f88451abcdef0", "34367838abcdef0"
        sol, ds = "codex/gpt-6.1-sol", "opencode/relay/deepseek-v4.1-flash-eco"
        panel = [
            self._write_seat("rv-685-sol2", sol, [self._turn(old, "PASS", 0)]),
            self._write_seat("stale-exec", ds, [self._turn(old, "PASS", 0)]),
            self._write_seat("exec-2", ds, [self._turn(head, "PASS", 1)]),
            self._write_seat("exec-3", ds, [self._turn(head, "PASS", 1)]),
        ]
        ok, message = check_reviews(self.runs_dir, panel, commit_sha=head)
        self.assertFalse(ok)
        self.assertIn(f"{sol}: needs 1 PASS on current HEAD (or reusable earlier PASS), has 0", message)
        self.assertIn(f"{ds}: needs 3 PASS on current HEAD (or reusable earlier PASS), has 2", message)
        self.assertIn(
            "run: rv-685-sol2 | latest: PASS | started at: 2026-11-30T12:00:00+00:00 | "
            "ended at: 2026-11-30T12:01:00+00:00 | last PASS: a9f88451", message,
        )
        for run_id in panel:
            self.assertIn(f"run: {run_id} |", message)

    def test_refusal_reports_last_pass_for_seat_that_failed_again(self):
        old, head = "a9f88451abcdef0", "34367838abcdef0"
        sol, ds = "codex/gpt-6.1-sol", "opencode/relay/deepseek-v4.1-flash-eco"
        panel = [
            self._write_seat("failed-sol", sol, [self._turn(old, "PASS", 0), self._turn(head, "FAIL", 5)]),
            *(self._write_seat(f"exec-{i}", ds, [self._turn(head, "PASS", 10)]) for i in range(3)),
        ]
        ok, message = check_reviews(self.runs_dir, panel, commit_sha=head)
        self.assertFalse(ok)
        self.assertIn(
            f"{sol}: needs 1 PASS on current HEAD (or reusable earlier PASS), has 0 | "
            "needs 1 PASS on current HEAD started after 2026-11-30T12:06:00+00:00, has 0", message,
        )
        self.assertIn(
            "run: failed-sol | latest: FAIL | started at: 2026-11-30T12:05:00+00:00 | "
            "ended at: 2026-11-30T12:06:00+00:00 | last PASS: a9f88451", message,
        )

    def test_refusal_reports_total_shortfall_when_added_file_prevents_pass_reuse(self):
        repo, old = self._init_git_repo()
        head = self._git_commit(repo, "fix", old, {"pkg/a/added.py": "line = 2\n"})
        sol, ds = "codex/gpt-6.1-sol", "opencode/relay/deepseek-v4.1-flash-eco"
        panel = [
            self._write_seat("strong", sol, [self._turn(head, "PASS", 10)]),
            self._write_seat("executor-repassed", ds, [self._turn(old, "FAIL", 5), self._turn(head, "PASS", 10)]),
            self._write_seat("executor-head", ds, [self._turn(head, "PASS", 0)]),
            self._write_seat("executor-old", ds, [self._turn(old, "PASS", 0)]),
        ]
        ok, message = check_reviews(self.runs_dir, panel, risk="high", commit_sha=head, repo_path=repo)
        self.assertFalse(ok)
        self.assertEqual(
            message.splitlines()[1],
            f"  {ds}: needs 3 PASS on current HEAD (or reusable earlier PASS), has 2 | "
            "needs 1 PASS on current HEAD started after 2026-11-30T12:06:00+00:00, has 1",
        )
        self._write_seat("executor-old", ds, [self._turn(head, "PASS", 0)])
        self.assertEqual(check_reviews(self.runs_dir, panel, risk="high", commit_sha=head, repo_path=repo), (True, ""))

    def test_executor_head_pass_before_other_seat_fail_is_accepted(self):
        head = "34367838abcdef0"
        sol, ds = LINEUP[0], LINEUP[-1]
        panel = [
            self._write_seat("failed-sol", sol, [{**self._turn(head, "FAIL", 5), "base_sha": "base-ok"}], session="sol-session"),
            self._write_seat("repassed-sol", sol, [self._turn(head, "PASS", 10)], session="sol-session"),
            *(self._write_seat(
                f"early-exec-{i}", ds,
                [{**self._turn(head, "PASS", 5), "ended_at": "2026-11-30T12:08:00+00:00", "base_sha": "base-ok"}],
            ) for i in range(3)),
            self._write_seat("old-exec", ds, [self._turn("9999999bbbbbbb", "PASS", 0)]),
        ]
        self.assertEqual(check_reviews(self.runs_dir, panel, commit_sha=head), (True, ""))

    def test_rule1_and_rule2_require_commit_sha_and_head_match(self):
        repo, old_sha = self._init_git_repo()
        head_sha = self._git_commit(repo, "small", old_sha, {"pkg/a/mod.py": "line = 2\n"})
        sol, ds = LINEUP[0], LINEUP[-1]

        # Rule 1: legacy records without head_sha must never pass.
        no_sha = [
            self._write_seat("no_sha_1", sol, [self._turn(None, "PASS", 0)], layout="legacy"),
            *(self._write_seat(f"no_sha_ds{i}", ds, [self._turn(None, "PASS", 0)], layout="legacy") for i in range(3)),
        ]
        self.assertFalse(check_reviews(self.runs_dir, no_sha, risk="high", commit_sha=head_sha, repo_path=repo)[0])

        # Rule 2: complete stale panel on old_sha must be rejected on head_sha.
        stale = [
            self._write_seat("stale_1", sol, [self._turn(old_sha, "PASS", 0)]),
            *(self._write_seat(f"stale_ds{i}", ds, [self._turn(old_sha, "PASS", 0)]) for i in range(3)),
        ]
        self.assertFalse(check_reviews(self.runs_dir, stale, risk="high", commit_sha=head_sha, repo_path=repo)[0])

        # Rule 2: first round (no FAIL) with one seat on old_sha must be rejected even if diff is small.
        first_mismatch = [
            self._write_seat("fm_1", sol, [self._turn(head_sha, "PASS", 5)]),
            self._write_seat("fm_ds0", ds, [self._turn(old_sha, "PASS", 0)]),
            self._write_seat("fm_ds1", ds, [self._turn(head_sha, "PASS", 5)]),
            self._write_seat("fm_ds2", ds, [self._turn(head_sha, "PASS", 5)]),
        ]
        self.assertFalse(check_reviews(self.runs_dir, first_mismatch, risk="high", commit_sha=head_sha, repo_path=repo)[0])

    def test_rule3_small_change_reuse_git_boundaries_and_strong_plus_ds_requirement(self):
        repo, old_sha = self._init_git_repo()
        small_sha = self._git_commit(repo, "small", old_sha, {"pkg/a/mod.py": "line = 2\n"})
        added_sha = self._git_commit(repo, "added", old_sha, {"pkg/a/new_mod.py": "x = 1\n"})
        over_300_sha = self._git_commit(repo, "big", old_sha, {"pkg/a/mod.py": "".join(f"x{i} = {i}\n" for i in range(305))})
        four_dir_shas = [self._git_commit(repo, f"{root}_four", old_sha, {
            f"{root}/{part}/mod.py": "line = 2\n" for part in ("a", "b", "c", "d")
        }) for root in ("pkg", "src")]
        sol, neon, ds = "codex/gpt-6.1-sol", "agy/gemini-4-neon-high", "opencode/relay/deepseek-v4.1-flash"

        # Valid small-change reuse on structural: Sol FAIL@old -> PASS@small, Neon & DS2/3 PASS@old, DS1 PASS@small.
        small_panel = [
            self._write_seat("sm_sol", sol, [self._turn(old_sha, "FAIL", 1), self._turn(small_sha, "PASS", 5)]),
            self._write_seat("sm_neon", neon, [self._turn(old_sha, "PASS", 0)], replaces_seat=sol),
            self._write_seat("sm_ds1", ds, [self._turn(old_sha, "PASS", 0), self._turn(small_sha, "PASS", 5)]),
            self._write_seat("sm_ds2", ds, [self._turn(old_sha, "PASS", 0)]),
            self._write_seat("sm_ds3", ds, [self._turn(old_sha, "PASS", 0)]),
        ]
        self.assertTrue(check_reviews(self.runs_dir, small_panel, risk="structural", commit_sha=small_sha, repo_path=repo)[0])
        # Without repo_path git check cannot verify small change -> fail closed.
        self.assertFalse(check_reviews(self.runs_dir, small_panel, risk="structural", commit_sha=small_sha)[0])

        # Same reuse panel on large changes (added file, >300 lines, >3 production directories) must be rejected.
        for label, bad_sha in (("added_file", added_sha), ("over_300", over_300_sha),
                               ("pkg_four", four_dir_shas[0]), ("src_four", four_dir_shas[1])):
            with self.subTest(case=label):
                panel = [
                    self._write_seat(f"{label}_sol", sol, [self._turn(old_sha, "FAIL", 1), self._turn(bad_sha, "PASS", 5)]),
                    self._write_seat(f"{label}_neon", neon, [self._turn(old_sha, "PASS", 0)], replaces_seat=sol),
                    self._write_seat(f"{label}_ds1", ds, [self._turn(old_sha, "PASS", 0), self._turn(bad_sha, "PASS", 5)]),
                    self._write_seat(f"{label}_ds2", ds, [self._turn(old_sha, "PASS", 0)]),
                    self._write_seat(f"{label}_ds3", ds, [self._turn(old_sha, "PASS", 0)]),
                ]
                self.assertFalse(check_reviews(self.runs_dir, panel, risk="structural", commit_sha=bad_sha, repo_path=repo)[0])

        # DS-only FAIL with only DS re-passing on HEAD (no strong PASS on HEAD) must be rejected.
        ds_only_fresh = [
            self._write_seat("dso_sol", sol, [self._turn(old_sha, "PASS", 0)]),
            self._write_seat("dso_neon", neon, [self._turn(old_sha, "PASS", 0)], replaces_seat=sol),
            self._write_seat("dso_ds1", ds, [self._turn(old_sha, "FAIL", 1), self._turn(small_sha, "PASS", 5)]),
            self._write_seat("dso_ds2", ds, [self._turn(old_sha, "PASS", 0), self._turn(small_sha, "PASS", 5)]),
            self._write_seat("dso_ds3", ds, [self._turn(old_sha, "PASS", 0), self._turn(small_sha, "PASS", 5)]),
        ]
        self.assertFalse(check_reviews(self.runs_dir, ds_only_fresh, risk="structural", commit_sha=small_sha, repo_path=repo)[0])

        # DS-only FAIL with 1 strong (Sol) + DS fresh PASS on small_sha -> Neon PASS@old can be reused.
        ds_plus_strong = [
            self._write_seat("dss_sol", sol, [self._turn(old_sha, "PASS", 0), self._turn(small_sha, "PASS", 5)]),
            self._write_seat("dss_neon", neon, [self._turn(old_sha, "PASS", 0)], replaces_seat=sol),
            self._write_seat("dss_ds1", ds, [self._turn(old_sha, "FAIL", 1), self._turn(small_sha, "PASS", 5)]),
            self._write_seat("dss_ds2", ds, [self._turn(old_sha, "PASS", 0), self._turn(small_sha, "PASS", 5)]),
            self._write_seat("dss_ds3", ds, [self._turn(old_sha, "PASS", 0), self._turn(small_sha, "PASS", 5)]),
        ]
        self.assertTrue(check_reviews(self.runs_dir, ds_plus_strong, risk="structural", commit_sha=small_sha, repo_path=repo)[0])

    def test_rule4_resumed_interrupted_or_error_turn_cannot_reuse_prior_pass(self):
        repo, old_sha = self._init_git_repo()
        head_sha = self._git_commit(repo, "small", old_sha, {"pkg/a/mod.py": "line = 2\n"})
        sol, ds = LINEUP[0], LINEUP[-1]

        # Turn 1 PASS, turn 2 directory has no result.json and latest_status=INTERRUPTED -> must fail.
        interrupted = [
            self._write_seat("int_sol", sol, [self._turn(head_sha, "PASS", 0)], latest_status="INTERRUPTED", pending_turn=True),
            self._write_seat("int_ds1", ds, [self._turn(head_sha, "PASS", 5)]),
            self._write_seat("int_ds2", ds, [self._turn(head_sha, "PASS", 5)]),
        ]
        self.assertFalse(check_reviews(self.runs_dir, interrupted, risk="low", commit_sha=head_sha, repo_path=repo)[0])

        # Result persisted SUCCESS PASS, then run.json latest_status=ERROR -> must fail.
        errored = [
            self._write_seat("err_sol", sol, [self._turn(head_sha, "PASS", 5, status="SUCCESS")], latest_status="ERROR"),
            self._write_seat("err_ds1", ds, [self._turn(head_sha, "PASS", 5)]),
            self._write_seat("err_ds2", ds, [self._turn(head_sha, "PASS", 5)]),
        ]
        self.assertFalse(check_reviews(self.runs_dir, errored, risk="low", commit_sha=head_sha, repo_path=repo)[0])

        # Legacy ledger turn FAIL (without SHA) superseded by PASS on HEAD -> must pass.
        ledger_ok = [
            self._write_seat("led_sol", sol, [self._turn(None, "FAIL", 1), self._turn(head_sha, "PASS", 5)], layout="ledger"),
            self._write_seat("led_ds1", ds, [self._turn(head_sha, "PASS", 5)]),
            self._write_seat("led_ds2", ds, [self._turn(head_sha, "PASS", 5)]),
        ]
        self.assertTrue(check_reviews(self.runs_dir, ledger_ok, risk="low", commit_sha=head_sha, repo_path=repo)[0])

    def test_rule5_session_dedup_and_strong_swap_provenance(self):
        repo, head_sha = self._init_git_repo()
        sol, neon, ds = "codex/gpt-6.1-sol", "agy/gemini-4-neon-high", "opencode/relay/deepseek-v4.1-flash"
        ds3 = [self._write_seat(f"r5_ds{i}", ds, [self._turn(head_sha, "PASS", 5)], session=f"cid-r5-ds{i}") for i in range(3)]

        # Same DeepSeek conversation via two run IDs counts as only 1 seat (fails 3-DS high).
        dup_ds = [
            self._write_seat("dup_ds_sol", sol, [self._turn(head_sha, "PASS", 5)]),
            self._write_seat("dup_ds_1", ds, [self._turn(head_sha, "PASS", 5)], session="shared-ds"),
            self._write_seat("dup_ds_2", ds, [self._turn(head_sha, "PASS", 5)], session="shared-ds"),
        ]
        self.assertFalse(check_reviews(self.runs_dir, dup_ds, risk="high", commit_sha=head_sha, repo_path=repo)[0])
        self.assertFalse(check_reviews(self.runs_dir, [*dup_ds, ds3[0]], risk="high", commit_sha=head_sha, repo_path=repo)[0])

        # Same Sol conversation via two run IDs (even with replaces_seat) counts as only 1 seat in structural.
        dup_session = [
            self._write_seat("dup_1", sol, [self._turn(head_sha, "PASS", 5)], session="shared-sol"),
            self._write_seat("dup_2", sol, [self._turn(head_sha, "PASS", 5)], session="shared-sol"),
            *ds3,
        ]
        self.assertFalse(check_reviews(self.runs_dir, dup_session, risk="structural", commit_sha=head_sha, repo_path=repo)[0])

        # Two independent Sol conversations fill the two structural Sol seats.
        two_sol_sessions = [
            self._write_seat("sol_a", sol, [self._turn(head_sha, "PASS", 5)], session="cid-sol-a"),
            self._write_seat("sol_b", sol, [self._turn(head_sha, "PASS", 5)], session="cid-sol-b"),
            *ds3,
        ]
        self.assertTrue(check_reviews(self.runs_dir, two_sol_sessions, risk="structural", commit_sha=head_sha, repo_path=repo)[0])

        # Neon replacing Sol requires swap provenance (replaces_seat or quota_fallbacks) in high/medium/low and structural.
        neon_no_basis = [self._write_seat("neon_no", neon, [self._turn(head_sha, "PASS", 5)]), *ds3[:2]]
        self.assertFalse(check_reviews(self.runs_dir, neon_no_basis, risk="low", commit_sha=head_sha, repo_path=repo)[0])
        neon_with_basis = [self._write_seat("neon_ok", neon, [self._turn(head_sha, "PASS", 5)], replaces_seat=sol), *ds3]
        self.assertTrue(check_reviews(self.runs_dir, neon_with_basis[:3], risk="low", commit_sha=head_sha, repo_path=repo)[0])
        self.assertTrue(check_reviews(self.runs_dir, neon_with_basis, risk="high", commit_sha=head_sha, repo_path=repo)[0])
        two_neon_ok = [
            self._write_seat("neon_s1", neon, [self._turn(head_sha, "PASS", 5)], session="cid-n1", replaces_seat=sol),
            self._write_seat("neon_s2", neon, [self._turn(head_sha, "PASS", 5)], session="cid-n2", replaces_seat=sol),
            *ds3,
        ]
        self.assertTrue(check_reviews(self.runs_dir, two_neon_ok, risk="structural", commit_sha=head_sha, repo_path=repo)[0])

        # Hydrogen cannot replace Sol even with replaces_seat.
        h_swap = [
            self._write_seat("h_rep", "agy/gemini-4-hydrogen-high", [self._turn(head_sha, "PASS", 5)], replaces_seat=sol),
            *ds3[:2],
        ]
        self.assertFalse(check_reviews(self.runs_dir, h_swap, risk="low", commit_sha=head_sha, repo_path=repo)[0])

    def test_sol_61_pass_satisfies_sol_seat_without_replacing_other_seats(self):
        repo, old_sha = self._init_git_repo()
        head_sha = self._git_commit(repo, "small", old_sha, {"pkg/a/mod.py": "line = 2\n"})
        sol62, neon, ds = "codex/gpt-6.2-sol", "agy/gemini-4-neon-high", "opencode/relay/deepseek-v4.1-flash"
        sol61 = "codex/gpt-6.1-sol"
        ds3 = [self._write_seat(f"s61_ds{i}", ds, [self._turn(head_sha, "PASS", 5)]) for i in range(3)]
        neon_id = self._write_seat("s61_neon", neon, [self._turn(head_sha, "PASS", 5)], replaces_seat=sol61)
        s61_id = self._write_seat("s61_sol", sol61, [self._turn(head_sha, "PASS", 5)])

        # Sol 6.1 PASS satisfies the configured Sol seat directly across all tiers.
        self.assertTrue(check_reviews(self.runs_dir, [s61_id, *ds3], risk="high", commit_sha=head_sha, repo_path=repo)[0])
        self.assertTrue(check_reviews(self.runs_dir, [s61_id, *ds3[:2]], risk="medium", commit_sha=head_sha, repo_path=repo)[0])
        self.assertTrue(check_reviews(self.runs_dir, [s61_id, *ds3[:2]], risk="low", commit_sha=head_sha, repo_path=repo)[0])
        self.assertTrue(check_reviews(self.runs_dir, [s61_id, neon_id, *ds3], risk="structural", commit_sha=head_sha, repo_path=repo)[0])

        # Sol 6.1 FAIL still blocks the Sol seat.
        fail_id = self._write_seat("s61_fail", sol61, [self._turn(head_sha, "FAIL", 5)])
        self.assertFalse(check_reviews(self.runs_dir, [fail_id, *ds3], risk="high", commit_sha=head_sha, repo_path=repo)[0])

        # Structural: two independent Sol 6.1 conversations fill both Sol seats.
        two_s61 = [
            self._write_seat("s61_a", sol61, [self._turn(head_sha, "PASS", 5)], session="cid-s61-a"),
            self._write_seat("s61_b", sol61, [self._turn(head_sha, "PASS", 5)], session="cid-s61-b"),
            *ds3,
        ]
        self.assertTrue(check_reviews(self.runs_dir, two_s61, risk="structural", commit_sha=head_sha, repo_path=repo)[0])

        # Small-change re-review: Sol 6.2 FAIL@old_sha recovered by Sol 6.1 PASS@head_sha.
        recover = [
            self._write_seat("rec_s62", sol62, [self._turn(old_sha, "FAIL", 1)]),
            self._write_seat("rec_s61", sol61, [self._turn(head_sha, "PASS", 6)]),
            self._write_seat("rec_neon", neon, [self._turn(old_sha, "PASS", 0)], replaces_seat=sol61),
            self._write_seat("rec_ds1", ds, [self._turn(old_sha, "PASS", 0), self._turn(head_sha, "PASS", 6)]),
            self._write_seat("rec_ds2", ds, [self._turn(old_sha, "PASS", 0)]),
            self._write_seat("rec_ds3", ds, [self._turn(old_sha, "PASS", 0)]),
        ]
        self.assertTrue(check_reviews(self.runs_dir, recover, risk="structural", commit_sha=head_sha, repo_path=repo)[0])

    def test_sol_62_pass_directly_satisfies_sol_61_seat(self):
        repo, old_sha = self._init_git_repo()
        head_sha = self._git_commit(repo, "small", old_sha, {"pkg/a/mod.py": "line = 2\n"})
        sol61, sol62 = "codex/gpt-6.1-sol", "codex/gpt-6.2-sol"
        neon, ds = "agy/gemini-4-neon-high", "opencode/relay/deepseek-v4.1-flash"
        ds3 = [self._write_seat(f"s62_ds{i}", ds, [self._turn(head_sha, "PASS", 5)]) for i in range(3)]
        s62_pass = self._write_seat("s62_pass", sol62, [self._turn(head_sha, "PASS", 5)])
        neon_id = self._write_seat("s62_neon", neon, [self._turn(head_sha, "PASS", 5)], replaces_seat=sol61)

        # The first seat_fallbacks entry fills the Sol 6.1 seat without --replaces-seat.
        self.assertTrue(check_reviews(self.runs_dir, [s62_pass, *ds3], risk="high", commit_sha=head_sha, repo_path=repo)[0])
        self.assertTrue(check_reviews(self.runs_dir, [s62_pass, *ds3[:2]], risk="medium", commit_sha=head_sha, repo_path=repo)[0])
        self.assertTrue(check_reviews(self.runs_dir, [s62_pass, *ds3[:2]], risk="low", commit_sha=head_sha, repo_path=repo)[0])
        self.assertTrue(check_reviews(self.runs_dir, [s62_pass, neon_id, *ds3], risk="structural", commit_sha=head_sha, repo_path=repo)[0])

        # A failing 6.2 record still blocks the Sol 6.1 seat.
        s62_fail = self._write_seat("s62_fail", sol62, [self._turn(head_sha, "FAIL", 5)])
        self.assertFalse(check_reviews(self.runs_dir, [s62_fail, *ds3], risk="high", commit_sha=head_sha, repo_path=repo)[0])

    def test_neon_and_opus_replace_sol_61_with_replaces_seat(self):
        repo, old_sha = self._init_git_repo()
        head_sha = self._git_commit(repo, "small", old_sha, {"pkg/a/mod.py": "line = 2\n"})
        sol61, neon, opus = "codex/gpt-6.1-sol", "agy/gemini-4-neon-high", "claude/claude-opus-5-5"
        ds = "opencode/relay/deepseek-v4.1-flash"
        ds3 = [self._write_seat(f"r61_ds{i}", ds, [self._turn(head_sha, "PASS", 5)]) for i in range(3)]

        neon_rep = self._write_seat("r61_neon", neon, [self._turn(head_sha, "PASS", 5)], replaces_seat=sol61)
        opus_rep = self._write_seat("r61_opus", opus, [self._turn(head_sha, "PASS", 5)], replaces_seat=sol61)
        self.assertTrue(check_reviews(self.runs_dir, [neon_rep, *ds3], risk="high", commit_sha=head_sha, repo_path=repo)[0])
        self.assertTrue(check_reviews(self.runs_dir, [opus_rep, *ds3], risk="high", commit_sha=head_sha, repo_path=repo)[0])

    def test_legacy_replaces_seat_sol_62_still_satisfies_sol_61_seat(self):
        repo, old_sha = self._init_git_repo()
        head_sha = self._git_commit(repo, "small", old_sha, {"pkg/a/mod.py": "line = 2\n"})
        sol62, neon, opus = "codex/gpt-6.2-sol", "agy/gemini-4-neon-high", "claude/claude-opus-5-5"
        ds = "opencode/relay/deepseek-v4.1-flash"
        ds3 = [self._write_seat(f"leg_ds{i}", ds, [self._turn(head_sha, "PASS", 5)]) for i in range(3)]

        neon_old = self._write_seat("leg_neon", neon, [self._turn(head_sha, "PASS", 5)], replaces_seat=sol62)
        opus_old = self._write_seat("leg_opus", opus, [self._turn(head_sha, "PASS", 5)], replaces_seat=sol62)
        neon_fb = self._write_seat("leg_neon_fb", neon, [self._turn(head_sha, "PASS", 5)],
                                   quota_fallbacks=[fallback_hop(sol62, neon)])
        # In-flight records that still name the old 6.2 Sol seat remain valid.
        self.assertTrue(check_reviews(self.runs_dir, [neon_old, *ds3], risk="high", commit_sha=head_sha, repo_path=repo)[0])
        self.assertTrue(check_reviews(self.runs_dir, [opus_old, *ds3], risk="high", commit_sha=head_sha, repo_path=repo)[0])
        self.assertTrue(check_reviews(self.runs_dir, [neon_fb, *ds3], risk="high", commit_sha=head_sha, repo_path=repo)[0])

    def test_claude_opus_pass_satisfies_provenance_backed_sol_and_sonnet_is_strong_but_unseated(self):
        repo, old_sha = self._init_git_repo()
        head = self._git_commit(repo, "small", old_sha, {"pkg/a/mod.py": "line = 3\n"})
        sol, neon, ds = "codex/gpt-6.1-sol", "agy/gemini-4-neon-high", "opencode/relay/deepseek-v4.1-flash"
        opus, sonnet = "claude/claude-opus-5-5", "claude/claude-sonnet-5-5"
        ds3 = [self._write_seat(f"op_ds{i}", ds, [self._turn(head, "PASS", 5)]) for i in range(3)]
        sol_id = self._write_seat("op_sol", sol, [self._turn(head, "PASS", 5)])
        neon_id = self._write_seat("op_neon", neon, [self._turn(head, "PASS", 5)], replaces_seat=sol)

        # Structural: no default Neon seat remains, so Opus without provenance cannot fill one; FAIL or unseated Sonnet fails.
        op_plain = self._write_seat("op_plain", opus, [self._turn(head, "PASS", 5)])
        op_fail = self._write_seat("op_fail", opus, [self._turn(head, "FAIL", 5)])
        son_plain = self._write_seat("son_plain", sonnet, [self._turn(head, "PASS", 5)])
        self.assertFalse(check_reviews(self.runs_dir, [sol_id, op_plain, *ds3], risk="structural", commit_sha=head, repo_path=repo)[0])
        self.assertFalse(check_reviews(self.runs_dir, [sol_id, op_fail, *ds3], risk="structural", commit_sha=head, repo_path=repo)[0])
        self.assertFalse(check_reviews(self.runs_dir, [sol_id, son_plain, *ds3], risk="structural", commit_sha=head, repo_path=repo)[0])

        # Opus replacing Sol REQUIRES swap provenance (replaces_seat or quota_fallbacks).
        self.assertFalse(check_reviews(self.runs_dir, [op_plain, *ds3], risk="high", commit_sha=head, repo_path=repo)[0])
        self.assertFalse(check_reviews(self.runs_dir, [op_plain, *ds3[:2]], risk="medium", commit_sha=head, repo_path=repo)[0])
        self.assertFalse(check_reviews(self.runs_dir, [op_plain, neon_id, *ds3], risk="structural", commit_sha=head, repo_path=repo)[0])
        op_sol = self._write_seat("op_rep_sol", opus, [self._turn(head, "PASS", 5)], replaces_seat=sol)
        self.assertTrue(check_reviews(self.runs_dir, [op_sol, *ds3], risk="high", commit_sha=head, repo_path=repo)[0])
        self.assertTrue(check_reviews(self.runs_dir, [op_sol, *ds3[:2]], risk="medium", commit_sha=head, repo_path=repo)[0])
        self.assertTrue(check_reviews(self.runs_dir, [op_sol, *ds3[:2]], risk="low", commit_sha=head, repo_path=repo)[0])
        self.assertTrue(check_reviews(self.runs_dir, [sol_id, op_sol, *ds3], risk="structural", commit_sha=head, repo_path=repo)[0])
        op_sol_fb = self._write_seat("op_fb_sol", opus, [self._turn(head, "PASS", 5)], quota_fallbacks=[fallback_hop(sol, opus)])
        self.assertTrue(check_reviews(self.runs_dir, [op_sol_fb, *ds3], risk="high", commit_sha=head, repo_path=repo)[0])

        # Opus never fills the DeepSeek seat; Sonnet is now strong but unseated in the legacy risk chain.
        op_ds = self._write_seat("op_rep_ds", opus, [self._turn(head, "PASS", 5)], replaces_seat=ds)
        self.assertFalse(check_reviews(self.runs_dir, [sol_id, op_ds, *ds3[:2]], risk="high", commit_sha=head, repo_path=repo)[0])
        self.assertFalse(check_reviews(self.runs_dir, [sol_id, neon_id, op_ds, *ds3[:2]], risk="structural", commit_sha=head, repo_path=repo)[0])
        son_sol = self._write_seat("son_rep_sol", sonnet, [self._turn(head, "PASS", 5)], replaces_seat=sol)
        self.assertFalse(check_reviews(self.runs_dir, [son_sol, *ds3], risk="high", commit_sha=head, repo_path=repo)[0])

class TestModernReviewEvidence(unittest.TestCase):
    """New-format records are judged by the snapshot captured when the activity opened."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.runs_dir = Path(self._tmp.name) / "runs"

    def tearDown(self):
        self._tmp.cleanup()

    @staticmethod
    def _config():
        from model_config_fixtures import build_model_config

        return build_model_config()

    @staticmethod
    def _turn(verdict, minute, status="SUCCESS", sha="abc1234"):
        return {
            "status": status,
            "response": f"VERDICT: {verdict}",
            "head_sha": sha,
            "started_at": f"2026-12-01T12:{minute:02d}:00+00:00",
            "ended_at": f"2026-12-01T12:{minute + 1:02d}:00+00:00",
        }

    def _register(self, cfg, target, run_id, *, k, m, risk, ticket=90,
                  turns=None, session=None, status="SUCCESS", activity_id=None,
                  basis=None):
        turns = turns or [self._turn("PASS", 0)]
        from agy_task import review_snapshot

        def writer(snapshot, decision):
            run = self.runs_dir / run_id
            run.mkdir(parents=True, exist_ok=True)
            agent, model = target.split("/", 1)
            data = {
                "run_id": run_id, "agent": agent, "backend": agent, "model": model,
                "group": "review", "latest_status": status, "task_role": "reviewer",
                "review_activity_id": snapshot["activity_id"],
                "review_config_fingerprint": snapshot["config_fingerprint"],
                "review_sequence": {"k": k, "m": m},
                "model_config_version": 2, "review_snapshot": snapshot,
            }
            if session is not None:
                data["conversation_id"] = session
            (run / "run.json").write_text(json.dumps(data), encoding="utf-8")
            for index, turn in enumerate(turns, 1):
                turn_dir = run / "turns" / f"{index:03d}"
                turn_dir.mkdir(parents=True, exist_ok=True)
                (turn_dir / "result.json").write_text(json.dumps(turn), encoding="utf-8")
            (run / "result.json").write_text(json.dumps(turns[-1]), encoding="utf-8")

        return review_snapshot.open_review_activity(
            self.runs_dir, config=cfg, target=target,
            ticket={"repo": "synthetic/repo", "number": ticket},
            review_sequence=(k, m), run_id=run_id, risk=risk,
            activity_id=activity_id, replaces_seat=basis, write_run=writer,
        )

    def _three_seat_low_config(self):
        cfg = self._config()
        cfg["roles"]["round1_reviewers_low"] = [
            "codex/model-a", "opencode/model-b", "opencode/model-b",
        ]
        return cfg

    def test_activity_snapshot_freezes_lineup_after_config_gain(self):
        cfg = self._three_seat_low_config()
        for k, target in enumerate(cfg["roles"]["round1_reviewers_low"], 1):
            self._register(
                cfg, target, f"old3_{k}", k=k, m=3, risk="low",
                ticket=91, session=f"cid-old3-{k}",
            )
        self.assertTrue(check_reviews(
            self.runs_dir, ["old3_1", "old3_2", "old3_3"], risk="low",
        )[0])
        grown = copy.deepcopy(cfg)
        grown["roles"]["round1_reviewers_low"].append("codex/model-b")
        for k, target in enumerate(grown["roles"]["round1_reviewers_low"][:3], 1):
            self._register(
                grown, target, f"new4_{k}", k=k, m=4, risk="low",
                ticket=92, session=f"cid-new4-{k}",
            )
        self.assertFalse(check_reviews(
            self.runs_dir, ["new4_1", "new4_2", "new4_3"], risk="low",
        )[0])
        self.assertTrue(check_reviews(
            self.runs_dir, ["old3_1", "old3_2", "old3_3"], risk="low",
        )[0])

    def test_high_risk_executor_failure_reports_failed_seat_and_recovers(self):
        cfg = self._config()
        executor = "opencode/model-b"
        lineup = ["codex/model-a", executor, executor, executor]
        cfg["roles"]["round1_reviewers"] = lineup
        head = "abc1234"
        run_ids = ["strong-pass", "executor-fail", "executor-pass-1", "executor-pass-2"]
        for k, (target, run_id) in enumerate(zip(lineup, run_ids), 1):
            turn = self._turn("FAIL", 5, sha=head) if run_id == "executor-fail" else self._turn("PASS", 0, sha=head)
            self._register(cfg, target, run_id, k=k, m=4, risk="high", turns=[turn])

        ok, message = check_reviews(self.runs_dir, run_ids, risk="high", commit_sha=head)
        self.assertFalse(ok)
        _, summary, *details = message.splitlines()
        self.assertEqual(
            summary,
            f"  {executor}: needs 1 PASS on current HEAD (or reusable earlier PASS), has 0 | "
            "needs 1 PASS on current HEAD started after 2026-12-01T12:06:00+00:00, has 0",
        )
        self.assertEqual([line.split(" | ")[1] for line in details], ["run: executor-fail"])

        run = self.runs_dir / "executor-fail"
        run_file = run / "run.json"
        data = json.loads(run_file.read_text(encoding="utf-8"))
        run_file.write_text(json.dumps({**data, "turn_count": 2}), encoding="utf-8")
        next_turn = run / "turns" / "002"
        next_turn.mkdir()
        (next_turn / "result.json").write_text(json.dumps(self._turn("PASS", 10, sha=head)), encoding="utf-8")
        self.assertEqual(check_reviews(self.runs_dir, run_ids, risk="high", commit_sha=head), (True, ""))

    def test_overlapping_executor_failures_count_each_seat_by_its_own_fail(self):
        cfg = self._config()
        executor = "opencode/model-b"
        cfg["roles"]["round1_reviewers"] = ["codex/model-a", executor, executor, executor]
        head = "abc1234"
        self._register(cfg, "codex/model-a", "strong", k=1, m=4, risk="high")
        self._register(cfg, executor, "early", k=2, m=4, risk="high",
                       turns=[self._turn("FAIL", 8), self._turn("PASS", 10)])
        self._register(cfg, executor, "late", k=3, m=4, risk="high",
                       turns=[self._turn("FAIL", 8), self._turn("PASS", 13)])
        self._register(cfg, executor, "initial", k=4, m=4, risk="high")
        run_ids = ["strong", "early", "late", "initial"]
        self.assertEqual(
            check_reviews(self.runs_dir, run_ids, risk="high", commit_sha=head), (True, ""),
        )

    def test_executor_seats_keep_their_own_head_verdict(self):
        cfg = self._config()
        executor = "opencode/model-b"
        cfg["roles"]["round1_reviewers_medium"] = ["codex/model-a", executor, executor]
        head = "abc1234"
        run_ids = [f"exec_seat_{k}" for k in range(1, 4)]
        for k, target in enumerate(cfg["roles"]["round1_reviewers_medium"], 1):
            turns = (
                [self._turn("PASS", 0, sha=head)] if k == 1 else
                [self._turn("FAIL", 5 if k == 2 else 10, sha=head)] if k == 3 else
                [self._turn("FAIL", 5, sha=head), self._turn("PASS", 10, sha=head)]
            )
            self._register(cfg, target, run_ids[k - 1], k=k, m=3, risk="medium", turns=turns)
        self.assertFalse(check_reviews(self.runs_dir, run_ids, risk="medium", commit_sha=head)[0])
        run = self.runs_dir / "exec_seat_3"
        data = json.loads((run / "run.json").read_text(encoding="utf-8"))
        (run / "run.json").write_text(json.dumps({**data, "turn_count": 2}), encoding="utf-8")
        next_turn = run / "turns" / "002"
        next_turn.mkdir()
        (next_turn / "result.json").write_text(
            json.dumps(self._turn("PASS", 15, sha=head)), encoding="utf-8",
        )
        self.assertEqual(
            check_reviews(self.runs_dir, run_ids, risk="medium", commit_sha=head), (True, ""),
        )

    def test_same_session_counts_one_structural_seat(self):
        cfg = self._config()
        cfg["roles"]["round1_reviewers_structural"] = [
            "codex/model-a", "codex/model-a", "opencode/model-b",
        ]
        for k, target in enumerate(cfg["roles"]["round1_reviewers_structural"], 1):
            session = "shared-sol" if k <= 2 else "exec-session"
            self._register(
                cfg, target, f"dup_{k}", k=k, m=3, risk="structural",
                ticket=93, session=session,
            )
        self.assertFalse(check_reviews(
            self.runs_dir, ["dup_1", "dup_2", "dup_3"], risk="structural",
        )[0])
        data = json.loads((self.runs_dir / "dup_2" / "run.json").read_text(encoding="utf-8"))
        data["conversation_id"] = "independent-sol"
        (self.runs_dir / "dup_2" / "run.json").write_text(json.dumps(data), encoding="utf-8")
        self.assertTrue(check_reviews(
            self.runs_dir, ["dup_1", "dup_2", "dup_3"], risk="structural",
        )[0])

    def test_old_fail_survives_config_reduction_and_needs_old_requirement_pass(self):
        cfg = self._config()
        cfg["roles"]["round1_reviewers_low"] = ["codex/model-a", "opencode/model-b"]
        self._register(cfg, "codex/model-a", "b12_sol", k=1, m=2, risk="low",
                       ticket=94, session="cid-b12-sol")
        self._register(
            cfg, "opencode/model-b", "b12_exec", k=2, m=2, risk="low",
            ticket=94, session="cid-b12-exec",
            turns=[self._turn("FAIL", 0), self._turn("FAIL", 5)],
        )
        self.assertFalse(check_reviews(
            self.runs_dir, ["b12_sol", "b12_exec"], risk="low",
        )[0])
        reduced = copy.deepcopy(cfg)
        reduced["roles"]["round1_reviewers_low"] = ["codex/model-a"]
        self.assertFalse(check_reviews(
            self.runs_dir, ["b12_sol", "b12_exec"], risk="low",
        )[0])
        run = self.runs_dir / "b12_exec"
        data = json.loads((run / "run.json").read_text(encoding="utf-8"))
        data["turn_count"] = 3
        (run / "run.json").write_text(json.dumps(data), encoding="utf-8")
        turn_dir = run / "turns" / "003"
        turn_dir.mkdir()
        (turn_dir / "result.json").write_text(
            json.dumps(self._turn("PASS", 20)), encoding="utf-8"
        )
        self.assertTrue(check_reviews(
            self.runs_dir, ["b12_sol", "b12_exec"], risk="low",
        )[0])

    def test_mixed_activity_missing_snapshot_and_legacy_record_refused(self):
        cfg = self._config()
        ticket = 95
        for ticket_no, prefix in ((95, "mix_a"), (96, "mix_b")):
            for k, target in enumerate(cfg["roles"]["round1_reviewers"], 1):
                self._register(cfg, target, f"{prefix}_{k}", k=k, m=2, risk="high",
                               ticket=ticket_no, session=f"cid-{prefix}-{k}")
        self.assertIn("different review activities", check_reviews(
            self.runs_dir, ["mix_a_1", "mix_b_1"], risk="high",
        )[1])
        self.assertIn("different review activities", check_reviews(
            self.runs_dir, ["mix_a_1", "mix_b_2"], risk="high",
        )[1])
        legacy = self.runs_dir / "legacy_mix"
        legacy.mkdir()
        (legacy / "run.json").write_text(json.dumps({
            "agent": "codex", "model": "gpt-6.1-sol", "group": "review",
            "latest_status": "SUCCESS",
        }), encoding="utf-8")
        (legacy / "result.json").write_text(json.dumps({
            "response": "VERDICT: PASS", "head_sha": "abc1234",
        }), encoding="utf-8")
        self.assertIn("mixes", check_reviews(
            self.runs_dir, ["mix_a_1", "legacy_mix"], risk="high",
        )[1])
        self.assertIn("risk does not match", check_reviews(
            self.runs_dir, ["mix_a_1", "mix_a_2"], risk="medium",
        )[1])
        data = json.loads((self.runs_dir / "mix_a_1" / "run.json").read_text(encoding="utf-8"))
        activity = self.runs_dir / "_review_activities" / f"{data['review_activity_id']}.json"
        activity.write_text("{broken", encoding="utf-8")
        self.assertIn("invalid", check_reviews(
            self.runs_dir, ["mix_a_1"], risk="high",
        )[1])
        activity.unlink()
        self.assertIn("missing", check_reviews(
            self.runs_dir, ["mix_a_1"], risk="high",
        )[1])
        self.assertEqual(data["model_config_version"], 2)

    def test_snapshot_keeps_removed_identity_alias_for_old_run(self):
        from agy_task.model_policy import match_review_seat

        cfg = self._config()
        cfg["roles"]["round1_reviewers"] = [
            "codex/model-old", "codex/model-b", "opencode/model-b",
        ]
        self._register(cfg, "codex/model-old", "alias_old", k=1, m=3, risk="high",
                       ticket=97, session="cid-alias-old")
        self._register(cfg, "codex/model-b", "alias_strong", k=2, m=3, risk="high",
                       ticket=97, session="cid-alias-strong")
        self._register(cfg, "opencode/model-b", "alias_exec", k=3, m=3, risk="high",
                       ticket=97, session="cid-alias-exec")
        earlier = json.loads(
            (self.runs_dir / "_review_activities" / f"{json.loads((self.runs_dir / 'alias_old' / 'run.json').read_text())['review_activity_id']}.json")
            .read_text(encoding="utf-8")
        )
        snapshot = earlier["snapshot"]
        self.assertIn("codex/model-old", snapshot["model_traits"])
        self.assertEqual(snapshot["evidence_identities"]["codex/model-old"], "codex/strong")
        self.assertIsNone(match_review_seat(
            snapshot, {"agent": "commandcode", "model": "model-c"},
        ))
        changed = copy.deepcopy(cfg)
        changed["roles"]["round1_reviewers"] = [
            "codex/model-new", "codex/model-b", "opencode/model-b",
        ]
        del changed["agents"]["codex"]["models"]["model-old"]
        self.assertTrue(check_reviews(
            self.runs_dir, ["alias_old", "alias_strong", "alias_exec"], risk="high",
        )[0])

    def test_snapshot_collects_old_identity_even_outside_lineup(self):
        from agy_task import review_snapshot
        from agy_task.model_policy import match_review_seat

        cfg = self._config()
        cfg["roles"]["round1_reviewers"] = ["codex/model-new", "opencode/model-b"]
        snapshot = review_snapshot.build_review_snapshot(cfg, "high", "identity-act")
        self.assertIn("codex/model-old", snapshot["model_traits"])
        self.assertEqual(
            snapshot["evidence_identities"]["codex/model-old"],
            snapshot["evidence_identities"]["codex/model-new"],
        )
        self.assertEqual(
            match_review_seat(snapshot, {"agent": "codex", "model": "model-old"}),
            "codex/model-new",
        )
        self.assertIsNone(match_review_seat(
            snapshot, {"agent": "commandcode", "model": "model-c"},
        ))

    def test_activity_snapshot_without_strong_seat_is_refused(self):
        cfg = self._config()
        cfg["roles"]["round1_reviewers"] = ["opencode/model-b"]
        self._register(cfg, "opencode/model-b", "no_strong", k=1, m=1, risk="high",
                       ticket=101, session="cid-no-strong")
        self.assertIn("no strong reviewer seat", check_reviews(self.runs_dir, ["no_strong"], risk="high")[1])
        cfg["roles"]["round1_reviewers_low"] = ["opencode/model-b"] * 2
        for k, target in enumerate(cfg["roles"]["round1_reviewers_low"], 1):
            self._register(cfg, target, f"low_ds_{k}", k=k, m=2, risk="low", ticket=102, session=f"cid-low-{k}")
        self.assertEqual(check_reviews(self.runs_dir, ["low_ds_1", "low_ds_2"], risk="low"), (True, ""))

    def test_replacement_registration_rejects_weak_and_requires_basis(self):
        from agy_task.model_policy import match_review_seat

        cfg = self._config()
        with self.assertRaisesRegex(ValueError, "TARGET_UNQUALIFIED|REPLACEMENT_DENIED"):
            self._register(cfg, "agy/model-c", "weak", k=1, m=1, risk="high",
                           ticket=98, turns=[self._turn("PASS", 0)])
        with self.assertRaisesRegex(ValueError, "BASIS_REQUIRED"):
            self._register(cfg, "agy/model-a", "needs_basis", k=1, m=1, risk="high",
                           ticket=99)
        replacement = self._register(
            cfg, "agy/model-a", "with_basis", k=1, m=1, risk="high",
            ticket=99, basis="codex/model-a",
        )
        self.assertEqual(
            (replacement.decision.action, replacement.decision.original_seat,
             replacement.decision.is_swap),
            ("OPEN", "codex/model-a", True),
        )
        direct_registration = self._register(
            cfg, "codex/model-b", "direct_ok", k=1, m=2, risk="high",
            ticket=100, session="cid-direct",
        )
        self.assertEqual(
            (direct_registration.decision.action, direct_registration.decision.original_seat),
            ("OPEN", "codex/model-a"),
        )
        direct = json.loads(
            (self.runs_dir / "direct_ok" / "run.json").read_text(encoding="utf-8")
        )
        self.assertEqual(direct["review_sequence"]["k"], 1)
        self.assertIsNone(match_review_seat(
            json.loads((self.runs_dir / "_review_activities" / f"{direct['review_activity_id']}.json").read_text())["snapshot"],
            {"agent": "agy", "model": "model-c", "replaces_seat": "codex/model-a"},
        ))
        self.assertIsNone(match_review_seat(
            json.loads((self.runs_dir / "_review_activities" / f"{direct['review_activity_id']}.json").read_text())["snapshot"],
            {"agent": "codex", "model": "model-b", "replaces_seat": "opencode/model-b"},
        ))

class TestShipPublication(unittest.TestCase):
    def setUp(self):
        from agy_task import ship
        self.ship = ship
        stack = self.enterContext(ExitStack())
        self.temp = stack.enter_context(tempfile.TemporaryDirectory())
        self.kwargs = dict(repo_path=Path(self.temp), body="body", runs_dir=Path(self.temp), tickets=["70"])
        write_review_pass(Path(self.temp), "a" * 40)
        self.reviews = write_review_lineup(Path(self.temp), "a" * 40)
        values = {"get_git_current_branch": "feature", "get_git_branch_sha": "a" * 40,
                  "check_full_suite_record": (True, ""), "check_pr_body": (True, ""),
                  "is_change_large": (False, ""), "get_commit_subject": "Feature",
                  "check_test_growth": (True, ""),
                  "get_git_cmd": ["git"], "get_gh_cmd": ["gh"], "check_branch_freshness": None}
        self.patches = {key: stack.enter_context(mock.patch.object(ship, key, return_value=value))
                        for key, value in values.items()}
        stack.enter_context(mock.patch("git_remotes.resolve_git_github_repo", return_value="org/repo"))
        self.ensure_delete_branch = stack.enter_context(
            mock.patch.object(ship, "ensure_delete_branch_on_merge", return_value=None)
        )
        self.sync = stack.enter_context(mock.patch("agy_task.run_summary.sync_repo_warning"))
        self.existing = False
        self.failed_action = None
        self.url = "https://github.com/org/repo/pull/12"
        self.run = stack.enter_context(mock.patch.object(ship.subprocess, "run", side_effect=self.command))

    def command(self, args, **kwargs):
        from subprocess import CompletedProcess
        action = args[2] if args[0] == "gh" else "push"
        if action == "view" and not self.existing:
            return CompletedProcess(args, 1, stdout="", stderr='no pull requests found for branch "feature"\n')
        rc = 1 if action == self.failed_action else 0
        output = json.dumps({"number": 12, "url": self.url, "state": "OPEN", "baseRefName": "main"}) if action == "view" else self.url
        return CompletedProcess(args, rc, stdout=output, stderr="fake failure" if rc else "")

    def test_default_create_and_edit_return_url_without_merge_or_sync(self):
        for existing in (False, True):
            with self.subTest(existing=existing):
                self.existing = existing
                self.run.reset_mock()
                rc, msg = self.ship.ship_commit(**self.kwargs)
                self.assertEqual(rc, 0, msg)
                self.assertIn(self.url, msg)
                self.assertIn("按合并许可规则处理（见 gates.md）", msg)
                actions = [c.args[0][1:3] for c in self.run.call_args_list]
                self.assertIn(["pr", "edit" if existing else "create"], actions)
                self.run.assert_any_call(
                    ["gh", "pr", "view", "feature", "--json", "number,url,state,baseRefName"],
                    cwd=str(Path(self.temp).resolve()), capture_output=True, text=True,
                )
                publish = next(c.args[0] for c in self.run.call_args_list
                               if c.args[0][1:3] == ["pr", "edit" if existing else "create"])
                self.assertIn("--body-file", publish)
                self.assertNotIn("--body", publish)
                self.assertNotIn(["pr", "merge"], actions)
                self.sync.assert_not_called()
    def test_explicit_merge_preserves_strategy_and_sha_for_create_and_edit(self):
        for existing in (False, True):
            for strategy in ("merge", "squash", "rebase"):
                with self.subTest(existing=existing, strategy=strategy):
                    self.existing = existing
                    rc, msg = self.ship.ship_commit(**self.kwargs, reviews=self.reviews, merge=True, merge_strategy=strategy)
                    self.assertEqual(rc, 0, msg)
                    merge_calls = [c.args[0] for c in self.run.call_args_list
                                   if c.args[0][1:3] == ["pr", "merge"]]
                    self.assertEqual(merge_calls[-1], ["gh", "pr", "merge", "12",
                                     f"--{strategy}", "--match-head-commit", "a" * 40])
        self.assertEqual(self.sync.call_count, 6)
    def test_moved_branch_refuses_explicit_merge(self):
        self.patches["get_git_branch_sha"].side_effect = ["a" * 40, "b" * 40]
        rc, msg = self.ship.ship_commit(**self.kwargs, reviews=self.reviews, merge=True)
        self.assertEqual(rc, 1)
        self.assertIn("moved before merge", msg)
        self.assertFalse(any(c.args[0][1:3] == ["pr", "merge"] for c in self.run.call_args_list))

    def test_publication_and_merge_failures_return_nonzero(self):
        for action in ("push", "create", "edit", "merge"):
            for branch_warn in (None, "Warning: branch delete check failed"):
                with self.subTest(action=action, branch_warn=branch_warn):
                    self.failed_action = action
                    self.existing = action == "edit"
                    self.ensure_delete_branch.return_value = branch_warn
                    stderr = io.StringIO()
                    with redirect_stderr(stderr):
                        rc, msg = self.ship.ship_commit(**self.kwargs, reviews=self.reviews, merge=True)
                    self.assertEqual(rc, 1)
                    self.assertIn(f"{action} failed", msg)
                    if branch_warn and action != "push":
                        self.assertIn(branch_warn, stderr.getvalue())
                    else:
                        self.assertNotIn("Warning:", stderr.getvalue())

    def test_review_gate_blocks_default_and_explicit_merge_before_push(self):
        self.patches["is_change_large"].return_value = (True, "")
        for merge in (False, True):
            with self.subTest(merge=merge):
                rc, msg = self.ship.ship_commit(**self.kwargs, merge=merge)
                self.assertEqual(rc, 1)
                self.assertIn("Review requires", msg)
                self.run.assert_not_called()

    def test_small_change_with_explicit_review_flag_still_runs_review_gate(self):
        self.patches["is_change_large"].return_value = (False, "")
        bad_dir = Path(self.temp) / "bad_rev"
        bad_dir.mkdir(parents=True, exist_ok=True)
        (bad_dir / "run.json").write_text(
            json.dumps({"agent": "agy", "model": "gemini-4-neon-high", "group": "review", "latest_status": "SUCCESS"}),
            encoding="utf-8",
        )
        (bad_dir / "result.json").write_text(
            json.dumps({"status": "SUCCESS", "response": "VERDICT: FAIL", "head_sha": "a" * 40}),
            encoding="utf-8",
        )
        rc, msg = self.ship.ship_commit(**self.kwargs, reviews=["bad_rev"])
        self.assertEqual(rc, 1)
        self.assertIn("Review requires", msg)
        self.run.assert_not_called()

    def test_dry_run_reports_cross_repo_refs_without_side_effects(self):
        rc, msg = self.ship.ship_commit(
            **{**self.kwargs, "tickets": ["other/repo#70"]}, spec="62", dry_run=True
        )
        self.assertEqual(rc, 1, msg)
        self.assertIn("[cross-repo refs]", msg)
        self.assertIn("other/repo#70", msg)
        self.run.assert_not_called()

class TestShipPRState(unittest.TestCase):
    def test_closed_or_merged_pr_with_same_branch_is_not_reused(self):
        for state in ("CLOSED", "MERGED"):
            with self.subTest(state=state), ExitStack() as stack:
                runs_dir = Path(stack.enter_context(tempfile.TemporaryDirectory()))
                reviews = write_review_lineup(runs_dir, "abc123")
                for check in ("check_full_suite_record", "check_expiring_verify_tools",
                              "check_python_package", "check_pr_body", "check_test_growth"):
                    stack.enter_context(mock.patch(f"agy_task.ship.{check}", return_value=(True, "")))
                stack.enter_context(mock.patch("agy_task.ship.is_change_large", return_value=(False, "")))
                stack.enter_context(mock.patch("agy_task.ship.get_git_branch_sha", return_value="abc123"))
                stack.enter_context(mock.patch("agy_task.ship.check_branch_freshness", return_value=None))
                stack.enter_context(mock.patch("agy_task.ship.get_git_cmd", return_value=["git"]))
                stack.enter_context(mock.patch("agy_task.ship.get_gh_cmd", return_value=["gh"]))
                stack.enter_context(mock.patch("git_remotes.resolve_git_github_repo", return_value="org/repo"))
                stack.enter_context(mock.patch("agy_task.ship.ensure_delete_branch_on_merge", return_value=None))
                stack.enter_context(mock.patch("agy_task.run_summary.sync_repo_warning"))
                pr_state = json.dumps({
                    "number": 28, "url": "https://github.com/org/repo/pull/28", "state": state,
                })
                run = stack.enter_context(mock.patch("agy_task.ship.subprocess.run", side_effect=[
                    CompletedProcess([], 0, "", ""),
                    CompletedProcess([], 0, "", ""),
                    CompletedProcess([], 0, pr_state, ""),
                    CompletedProcess([], 0, "", ""),
                    CompletedProcess([], 0, pr_state, ""),
                    CompletedProcess([], 0, "https://github.com/org/repo/pull/29\n", ""),
                    CompletedProcess([], 0, "", ""),
                ]))
                rc, msg = ship_commit(
                    Path(__file__).resolve().parents[1], "body", head_branch="step4", title="New task",
                    runs_dir=runs_dir, tickets=["70"], reviews=reviews, merge=True, no_cleanup=True,
                )
                self.assertEqual(rc, 0, msg)
                commands = [call.args[0] for call in run.call_args_list]
                view = ["gh", "pr", "view", "step4", "--json", "number,url,state,baseRefName"]
                self.assertEqual(commands[2], view)
                self.assertEqual(commands[4], view)
                self.assertEqual(commands[5][:10], [
                    "gh", "pr", "create", "--head", "step4", "--base", "main",
                    "--title", "New task", "--body-file",
                ])
                self.assertNotIn("--body", commands[5])
                self.assertEqual(commands[6], [
                    "gh", "pr", "merge", "29", "--merge", "--match-head-commit", "abc123",
                ])


if __name__ == "__main__":
    unittest.main()
