"""Tests for role-based agent configuration."""
import copy
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
try:
    from .model_config_fixtures import build_model_config
except ImportError:
    from model_config_fixtures import build_model_config
from agy_task import agent_config, model_policy, review_snapshot

COMPASS_DIR = Path(__file__).resolve().parent.parent


def write_review_run(runs, run_id, target, snapshot, decision, *, status="RUNNING",
                     active=None, verdict=None, resume_allowed=None, m=1,
                     task_role="reviewer", extra=None):
    run_dir = Path(runs) / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    agent, model = target.split("/", 1)
    data = {
        "run_id": run_id,
        "agent": agent,
        "backend": agent,
        "model": model,
        "latest_status": status,
        "task_role": task_role,
        "review_activity_id": snapshot["activity_id"],
        "review_config_fingerprint": snapshot["config_fingerprint"],
        "review_sequence": {"k": decision.slot_key[1], "m": m},
        "model_config_version": 2,
        "active": active,
    }
    if verdict is not None:
        data["verdict"] = verdict
    if resume_allowed is not None:
        data["resume_allowed"] = resume_allowed
    if extra:
        data.update(extra)
    (run_dir / "run.json").write_text(json.dumps(data), encoding="utf-8")


def reviewer_writer(runs, m=1, **kwargs):
    def write(snapshot, decision):
        write_review_run(runs, decision.run_id, decision.target, snapshot, decision, m=m, **kwargs)
    return write


class AgentConfigTest(unittest.TestCase):
    def setUp(self):
        self.cfg = agent_config.load_agent_config()

    def test_load_config_and_limits(self):
        from agy_task import repair_team
        roles = self.cfg["roles"]
        # 2026-11-24 起分工集中到 roles；2026-11-30 审查必有强模型、缩减席位、Sol 与 Neon 互为强模型替补
        self.assertEqual(roles["worker"], "opencode/relay/deepseek-v4.1-flash-1214")
        self.assertEqual(roles["worker_hard"], "opencode/relay/deepseek-v4.1-flash-1214")
        self.assertEqual(roles["card_writer"], "opencode/relay/deepseek-v4.1-flash-1214")
        self.assertEqual(roles["card_writer_fallbacks"], [
            "commandcode/deepseek/deepseek-v4.1-flash",
            "commandcode/deepseek/deepseek-v4-flash-fast",
        ])
        self.assertEqual(self.cfg["task_fallbacks"]["card_writer"], roles["card_writer_fallbacks"])
        self.assertEqual(roles["pre_reviewers"], ["opencode/relay/deepseek-v4.1-flash-1214"] * 5)
        self.assertEqual(roles["reviewer"], "codex/gpt-6.2-sol")
        self.assertEqual(agent_config.validate_agent_config(self.cfg), [])
        self.assertEqual(self.cfg["agents"]["agy"]["max_parallel"], 16)
        self.assertEqual(self.cfg["agents"]["agy"]["pinned_max_per_account"], 10)
        ds = "opencode/relay/deepseek-v4.1-flash-1214"
        sol = "codex/gpt-6.2-sol"
        self.assertEqual(roles["round1_reviewers"], [ds, ds, sol])
        self.assertEqual(roles["round1_reviewers_medium"], [ds, ds, sol])
        self.assertEqual(roles["round1_reviewers_low"], [ds, ds])
        self.assertEqual(roles["round1_reviewers_structural"], [ds, ds, sol])
        self.assertEqual(roles["pr_writer"], ds)
        self.assertEqual(roles["architecture_reviewer"], sol)
        self.assertEqual(roles["fallback_architecture_reviewers"], ["codex/gpt-6.1-sol"])
        self.assertEqual(roles["fallback_workers"], [
            "commandcode/deepseek/deepseek-v4.1-flash",
            "commandcode/deepseek/deepseek-v4-flash-fast",
        ])
        self.assertNotIn("codex/gpt-6.2-sol", roles["fallback_workers"])
        self.assertIn("commandcode/deepseek/deepseek-v4.1-flash", roles["fallback_workers"])
        self.assertNotIn("agy/gemini-4-neon-high", roles["fallback_workers"])
        self.assertEqual(roles["fallback_reviewers"], ["codex/gpt-6.2-sol", "codex/gpt-6.1-sol"])
        self.assertEqual(roles["seat_fallbacks"], {
            "codex/gpt-6.2-sol": ["codex/gpt-6.1-sol"],
            "agy/gemini-4-neon-high": [],
        })
        self.assertEqual(roles["strong_models"], [
            "codex/gpt-6.2-sol",
            "codex/gpt-6.1-sol",
            "agy/gemini-4-neon-high",
            "claude/claude-opus-5-5", "claude/claude-sonnet-5-5",
        ])
        self.assertEqual(roles["roundtable"], ["opencode/relay/deepseek-v4.1-flash-1214"] * 5)
        self.assertEqual(roles["roundtable_optional"], [])
        self.assertIn("references/backends.md", self.cfg["roles_note"])
        self.assertEqual(tuple(self.cfg["repair_diagnosis"]["seats"]), (
            "codex/gpt-6.2-sol", "agy/gemini-4-hydrogen-high", "agy/gemini-4-hydrogen-high"))
        limits = agent_config.get_agent_limits("codex")
        self.assertEqual(limits["profiles"], [])
        self.assertEqual(limits["max_per_profile"], 2)
        self.assertIsNone(limits["max_turns"])

    def test_default_fallbacks_exclude_claude_models(self):
        roles = self.cfg["roles"]
        chains = [
            roles["card_writer_fallbacks"],
            roles["fallback_architecture_reviewers"],
            roles["fallback_workers"],
            roles["fallback_reviewers"],
            roles["roundtable_optional"],
            *roles["seat_fallbacks"].values(),
            *self.cfg["task_fallbacks"].values(),
        ]
        targets = [target for chain in chains for target in chain]
        for target in targets:
            with self.subTest(target=target):
                self.assertNotIn("claude", target.lower())
        self.assertIn("claude-opus-5-5", self.cfg["agents"]["claude"]["models"])
        self.assertIn("claude-sonnet-5-5", self.cfg["agents"]["claude"]["models"])
        self.assertEqual(self.cfg["call_aliases"]["opus"], "claude/claude-opus-5-5")

    def test_repair_authorization_and_pool_resolve(self):
        policy = self.cfg["repair_policy"]
        self.assertEqual(policy["mode"], "convergence")
        self.assertEqual((policy["hard_cap_rounds"], policy["hard_cap_hours"],
                          policy["extended_cap_rounds"], policy["extended_cap_hours"]), (8, 3, 16, 6))
        self.assertTrue(policy["formal_reviewer_fixed"])
        for removed in ("writer_pool", "switch_writer_after_stalled_rounds", "writer_switch_requires_user"):
            self.assertNotIn(removed, policy)
        equal_caps = copy.deepcopy(self.cfg)
        equal_caps["repair_policy"]["extended_cap_rounds"] = policy["hard_cap_rounds"]
        equal_caps["repair_policy"]["extended_cap_hours"] = policy["hard_cap_hours"]
        self.assertEqual(agent_config.validate_agent_config(equal_caps), [])

    def test_invalid_repair_policy_rejected_on_load(self):
        invalid = {"mode": (None, "fixed"),
                   "hard_cap_rounds": (0, -1, True, "8", 1.5),
                   "hard_cap_hours": (0, False, "3"),
                   "extended_cap_rounds": (0, -1, True, "16", 1.5),
                   "extended_cap_hours": (0, False, "6"),
                   "formal_reviewer_fixed": (None, 1, "true"),
                   "writer_pool": (["agy/gemini-4-neon-high"],),
                   "switch_writer_after_stalled_rounds": (2,),
                   "writer_switch_requires_user": (False,)}
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "agents.json"
            for field, values in invalid.items():
                for value in values:
                    with self.subTest(field=field, value=value):
                        cfg = copy.deepcopy(self.cfg)
                        cfg["repair_policy"][field] = value
                        path.write_text(json.dumps(cfg), encoding="utf-8")
                        with self.assertRaisesRegex(ValueError, "repair_policy"):
                            agent_config.load_agent_config(path)
            for value in (None, [], "convergence", {}, {**self.cfg["repair_policy"], "typo": 1}):
                cfg = copy.deepcopy(self.cfg)
                cfg["repair_policy"] = value
                self.assertTrue(agent_config.validate_agent_config(cfg))
            for field, base in (("extended_cap_rounds", "hard_cap_rounds"),
                                ("extended_cap_hours", "hard_cap_hours")):
                cfg = copy.deepcopy(self.cfg)
                cfg["repair_policy"][field] = cfg["repair_policy"][base] - 1
                path.write_text(json.dumps(cfg), encoding="utf-8")
                with self.subTest(field=field, value="below normal"):
                    with self.assertRaisesRegex(ValueError, field):
                        agent_config.load_agent_config(path)
            for field in ("extended_cap_rounds", "extended_cap_hours"):
                cfg = copy.deepcopy(self.cfg)
                del cfg["repair_policy"][field]
                path.write_text(json.dumps(cfg), encoding="utf-8")
                with self.subTest(field=field, value="missing"):
                    with self.assertRaisesRegex(ValueError, field):
                        agent_config.load_agent_config(path)

    def test_legacy_config_without_policy_still_loads(self):
        del self.cfg["repair_policy"]
        self.assertEqual(agent_config.validate_agent_config(self.cfg), [])

    def test_rejects_obsolete_keys_when_loading(self):
        # Assemble historical names so source scans only find active readers.
        locations = [((), ["default" + "_agent", "review" + "_agents", "paid" + "_uses_per_batch"]),
                     (("agents", "codex"), ["use"]),
                     (("agents", "codex", "models", "gpt-6.1-sol"),
                      ["stren" + "gth", "good" + "_at", "paid"])]
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "agents.json"
            for keys, obsolete in locations:
                for key in obsolete:
                    with self.subTest(key=key):
                        cfg = copy.deepcopy(self.cfg)
                        target = cfg
                        for part in keys:
                            target = target[part]
                        target[key] = "legacy"
                        path.write_text(json.dumps(cfg), encoding="utf-8")
                        with self.assertRaises(ValueError) as ctx:
                            agent_config.load_agent_config(path)
                        self.assertIn(f"Unknown key '{key}'", str(ctx.exception))

    def test_rejects_invalid_roles(self):
        for target in (None, "codex", "missing/model", "codex/missing", "pi/missing/with/slashes"):
            with self.subTest(target=target):
                cfg = copy.deepcopy(self.cfg)
                cfg["roles"]["worker"] = target
                self.assertTrue(any("worker" in e for e in agent_config.validate_agent_config(cfg)))
        for value in (None, {}, []):
            cfg = copy.deepcopy(self.cfg)
            cfg["roles"] = value
            self.assertTrue(agent_config.validate_agent_config(cfg))

    def test_ordered_targets_and_removed_roles(self):
        for key in ("second_reviewer_for_large", "fallback_worker"):
            cfg = copy.deepcopy(self.cfg)
            cfg["roles"][key] = "codex/gpt-6.1-sol"
            self.assertTrue(any(key in e for e in agent_config.validate_agent_config(cfg)))
        for value in ("codex/gpt-6.1-sol", ["missing/model"], [None]):
            cfg = copy.deepcopy(self.cfg)
            cfg["roles"]["fallback_workers"] = value
            errors = agent_config.validate_agent_config(cfg)
            self.assertTrue(any("fallback_workers" in e for e in errors))
            if value == ["missing/model"]:
                self.assertIn("missing/model", " ".join(errors))
        for value in ([], "codex/gpt-6.1-sol", [None], [{}],
                      ["missing/model"], ["agy/gemini-3.8-flash-high"]):
            cfg = copy.deepcopy(self.cfg)
            cfg["roles"]["round1_reviewers"] = value
            self.assertTrue(any("round1_reviewers" in e for e in agent_config.validate_agent_config(cfg)))
        cfg = copy.deepcopy(self.cfg)
        cfg["roles"]["round1_reviewers"] = ["codex/gpt-6.2-sol"] * 3
        self.assertEqual(agent_config.validate_agent_config(cfg), [])
        cfg = copy.deepcopy(self.cfg)
        cfg["reviews_for_large"] = 2
        self.assertTrue(any("Unknown key" in e for e in agent_config.validate_agent_config(cfg)))

    def test_roundtable_role_is_optional_and_validated(self):
        cfg = copy.deepcopy(self.cfg)
        for opt in ("roundtable", "worker_hard", "card_writer", "card_writer_fallbacks", "pr_writer", "pre_reviewers",
                    "round1_reviewers_medium", "round1_reviewers_low", "round1_reviewers_structural",
                    "architecture_reviewer", "fallback_architecture_reviewers", "seat_fallbacks"):
            del cfg["roles"][opt]
        del cfg["roles_note"]
        self.assertEqual(agent_config.validate_agent_config(cfg), [])
        for bad_sf in (
            ["codex/gpt-6.1-sol"],
            {"missing/model": ["codex/gpt-6.1-sol"]},
            {"codex/gpt-6.2-sol": []},
            {"codex/gpt-6.2-sol": ["codex/gpt-6.2-sol"]},
            {"codex/gpt-6.2-sol": ["codex/gpt-6.1-sol", "codex/gpt-6.1-sol"]},
            {"codex/gpt-6.2-sol": ["missing/model"]},
        ):
            cfg = copy.deepcopy(self.cfg)
            cfg["roles"]["seat_fallbacks"] = bad_sf
            self.assertTrue(any("seat_fallbacks" in e for e in agent_config.validate_agent_config(cfg)))
        for value in ([], "codex/gpt-6.1-sol", [None], [{}], ["missing/model"]):
            for list_role in ("roundtable", "pre_reviewers", "round1_reviewers_medium", "round1_reviewers_low", "round1_reviewers_structural"):
                cfg = copy.deepcopy(self.cfg)
                cfg["roles"][list_role] = value
                self.assertTrue(any(list_role in e for e in agent_config.validate_agent_config(cfg)))
        for value in ("codex/gpt-6.1-sol", [None], [{}], ["missing/model"], ["codex/gpt-6.1-sol"] * 2):
            cfg = copy.deepcopy(self.cfg)
            cfg["roles"]["card_writer_fallbacks"] = value
            self.assertTrue(any("card_writer_fallbacks" in e for e in agent_config.validate_agent_config(cfg)))
        for value in (None, "codex", ["codex/gpt-6.2-sol"], "missing/model"):
            cfg = copy.deepcopy(self.cfg)
            cfg["roles"]["architecture_reviewer"] = value
            self.assertTrue(any("architecture_reviewer" in e for e in agent_config.validate_agent_config(cfg)))
        for value in ("agy/gemini-4-neon-high", ["missing/model"], ["agy/gemini-4-neon-high"] * 2):
            cfg = copy.deepcopy(self.cfg)
            cfg["roles"]["fallback_architecture_reviewers"] = value
            self.assertTrue(any("fallback_architecture_reviewers" in e for e in agent_config.validate_agent_config(cfg)))
        cfg = copy.deepcopy(self.cfg)
        cfg["roles"]["roundtable"] = ["codex/gpt-6.1-sol"] * 2
        self.assertEqual(agent_config.validate_agent_config(cfg), [])

    def test_spawn_fallback_hint_uses_role_and_skips_refused_agent(self):
        self.assertEqual(agent_config.spawn_fallback_hint("agy", "review"), "")
        self.assertEqual(
            agent_config.spawn_fallback_hint("agy", model_name="gemini-4-hydrogen-high"), "")
        self.assertEqual(
            agent_config.spawn_fallback_hint("opencode", model_name="relay/deepseek-v4.1-flash-1214").strip(),
            "Try --agent commandcode --model deepseek/deepseek-v4.1-flash --task-role worker.")
        self.assertEqual(
            agent_config.spawn_fallback_hint("codex", model_name="gpt-6.1-sol"), "")
        self.assertEqual(
            agent_config.spawn_fallback_hint(
                "agy", model_name="gemini-4-neon-high", group="review"), "")

    def test_required_fields(self):
        for keys, field in [((), "roles"), (("roles",), "round1_reviewers"), (("roles",), "reviewer"),
                            (("agents", "codex"), "max_parallel"),
                            (("agents", "agy"), "max_per_account"),
                            *(( ("agents", "codex", "models", "gpt-6.1-sol"), key)
                              for key in ("channel", "role", "bench"))]:
            cfg = copy.deepcopy(self.cfg)
            target = cfg
            for key in keys:
                target = target[key]
            del target[field]
            self.assertTrue(any(field in e for e in agent_config.validate_agent_config(cfg)))

    def test_invalid_limits_and_profiles(self):
        for key in ("max_parallel", "max_per_account", "max_turns", "max_per_profile"):
            for value in (0, -1, "four", False):
                cfg = copy.deepcopy(self.cfg)
                cfg["agents"]["codex"][key] = value
                self.assertTrue(any(key in e for e in agent_config.validate_agent_config(cfg)))
        for value in ("profile", ["a", "a"], [None], [{}]):
            cfg = copy.deepcopy(self.cfg)
            cfg["agents"]["codex"]["profiles"] = value
            self.assertTrue(any("profiles" in e for e in agent_config.validate_agent_config(cfg)))

    def test_resolve_agent_model(self):
        agent, model, info = agent_config.resolve_agent_model()
        self.assertEqual((agent, model, info["effort"]),
                         ("opencode", "relay/deepseek-v4.1-flash-1214", "high"))
        self.assertEqual(agent_config.resolve_agent_model("agy", "claude-sonnet-5-5-high")[:2],
                         ("agy", "claude-sonnet-5-5-high"))
        self.assertEqual(agent_config.resolve_agent_model("agy", "claude-sonnet-5-5-high")[2]["effort"], "high")
        self.assertEqual(agent_config.resolve_agent_model("pi")[:2], ("pi", "grok-relay/grok-4.7"))
        for agent, model in (("nonexistent", None), ("codex", "bad-model")):
            with self.assertRaises(ValueError):
                agent_config.resolve_agent_model(agent, model)

    def test_default_model_matches_baseline_for_six_tools(self):
        defaults = json.loads(
            (Path(__file__).resolve().parent / "fixtures" / "model_baseline" / "defaults.json")
            .read_text(encoding="utf-8")
        )["tools"]
        for tool, expected in defaults.items():
            agent, model, info = agent_config.resolve_agent_model(tool)
            self.assertEqual((agent, model), tuple(expected["target"].split("/", 1)))
            self.assertEqual(info.get("effort", ""), expected["effort"])

    def test_paid_model_defaults(self):
        models = self.cfg["agents"]["agy"]["models"]
        self.assertEqual(models["gemini-4-carbon-medium"]["effort"], "medium")
        self.assertNotIn("account", models["gemini-4-carbon-medium"])
        self.assertEqual(models["gemini-4-carbon-high"]["effort"], "high")
        self.assertNotIn("account", models["gemini-4-carbon-high"])
        for model in ("claude-opus-5-5-high", "claude-sonnet-5-5-high"):
            with self.subTest(model=model):
                self.assertEqual(models[model]["effort"], "high")
        self.assertNotIn("claude-sonnet-5-5-medium", models)
        active = [self.cfg["roles"]["worker"], self.cfg["roles"]["worker_hard"],
                  self.cfg["roles"]["card_writer"], self.cfg["roles"]["reviewer"],
                  self.cfg["roles"]["pr_writer"],
                  self.cfg["roles"]["architecture_reviewer"],
                  *self.cfg["roles"]["fallback_architecture_reviewers"],
                  *self.cfg["roles"]["pre_reviewers"], *self.cfg["roles"]["round1_reviewers"],
                  *self.cfg["roles"]["round1_reviewers_medium"], *self.cfg["roles"]["round1_reviewers_low"],
                  *self.cfg["roles"]["round1_reviewers_structural"],
                  *self.cfg["roles"]["fallback_workers"], *self.cfg["roles"]["fallback_reviewers"],
                  *self.cfg["roles"]["roundtable"]]
        self.assertNotIn("agy/gemini-4-carbon-high", active)
        self.assertIn("commandcode/deepseek/deepseek-v4.1-flash", active)
        for old_entry in ("gemini-4-argon-medium", "gemini-4-argon-high"):
            self.assertNotIn(f"agy/{old_entry}", active)
            self.assertEqual(agent_config.resolve_agent_model("agy", old_entry)[:2], ("agy", old_entry))
        for sol_role in ("round1_reviewers", "round1_reviewers_medium", "round1_reviewers_structural"):
            self.assertIn("codex/gpt-6.2-sol", self.cfg["roles"][sol_role])
        for ds_role in ("round1_reviewers_low", "roundtable"):
            self.assertNotIn("codex/gpt-6.2-sol", self.cfg["roles"][ds_role])
        self.assertNotIn("codex/gpt-6.2-sol", self.cfg["roles"]["fallback_workers"])
        self.assertEqual(self.cfg["roles"]["architecture_reviewer"], "codex/gpt-6.2-sol")
        for review_role in ("round1_reviewers", "round1_reviewers_medium", "round1_reviewers_low",
                            "round1_reviewers_structural", "roundtable"):
            self.assertNotIn("agy/gemini-4-hydrogen-high", self.cfg["roles"][review_role])
        primary_seats = [
            self.cfg["roles"]["worker"], self.cfg["roles"]["worker_hard"],
            self.cfg["roles"]["reviewer"], self.cfg["roles"]["pr_writer"],
            self.cfg["roles"]["architecture_reviewer"],
            *self.cfg["roles"]["pre_reviewers"], *self.cfg["roles"]["round1_reviewers"],
            *self.cfg["roles"]["round1_reviewers_medium"], *self.cfg["roles"]["round1_reviewers_low"],
            *self.cfg["roles"]["round1_reviewers_structural"],
            *self.cfg["roles"]["fallback_workers"], *self.cfg["roles"]["roundtable"],
        ]
        self.assertIn("codex/gpt-6.2-sol", primary_seats)
        self.assertNotIn("codex/gpt-6.1-sol", primary_seats)
        self.assertIn("codex/gpt-6.1-sol", self.cfg["roles"]["fallback_reviewers"])
        self.assertEqual(self.cfg["roles"]["seat_fallbacks"]["codex/gpt-6.2-sol"], ["codex/gpt-6.1-sol"])
        self.assertEqual(agent_config.resolve_agent_model("codex", "gpt-6.2-sol")[:2],
                         ("codex", "gpt-6.2-sol"))
        self.assertNotIn("agy/gemini-4-hydrogen-high", active)
        self.assertEqual(agent_config.resolve_agent_model("agy", "gemini-4-hydrogen-high")[:2],
                         ("agy", "gemini-4-hydrogen-high"))
        self.assertEqual(self.cfg["agents"]["opencode"]["max_parallel"], 20)

    def test_omitted_effort_is_valid_and_preserved(self):
        info = self.cfg["agents"]["codex"]["models"]["gpt-6.1-sol"]
        del info["effort"]
        with tempfile.TemporaryDirectory() as td:
            config = Path(td) / "agents.json"
            config.write_text(json.dumps(self.cfg), encoding="utf-8")
            resolved = agent_config.resolve_agent_model("codex", "gpt-6.1-sol", config_path=config)
        self.assertEqual(resolved[2], info)
        self.assertNotIn("effort", resolved[2])

    def test_empty_effort_is_valid_and_preserved(self):
        for model in ("claude-relay/claude-sonnet-5-5", "claude-relay/claude-opus-5-5"):
            self.assertEqual(agent_config.resolve_agent_model("pi", model)[2]["effort"], "")
        self.assertEqual(agent_config.validate_agent_config(self.cfg), [])
        for value in (None, 1, False, [], {}):
            with self.subTest(value=value):
                self.cfg["agents"]["codex"]["models"]["gpt-6.1-sol"]["effort"] = value
                self.assertTrue(any("effort" in e for e in agent_config.validate_agent_config(self.cfg)))

    def test_use_aswap_default_false_and_validation(self):
        self.assertIs(self.cfg["agents"]["agy"]["use_aswap"], False)
        self.assertFalse(agent_config.is_aswap_enabled())
        for bad in ("true", 1, None, []):
            cfg = copy.deepcopy(self.cfg)
            cfg["agents"]["agy"]["use_aswap"] = bad
            self.assertTrue(any("use_aswap" in e for e in agent_config.validate_agent_config(cfg)))
        cfg = copy.deepcopy(self.cfg)
        cfg["agents"]["codex"]["use_aswap"] = True
        self.assertTrue(any("use_aswap" in e for e in agent_config.validate_agent_config(cfg)))
        cfg = copy.deepcopy(self.cfg)
        cfg["agents"]["agy"]["use_aswap"] = True
        self.assertEqual(agent_config.validate_agent_config(cfg), [])
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "agents.json"
            p.write_text(json.dumps(cfg), encoding="utf-8")
            self.assertTrue(agent_config.is_aswap_enabled(p))

    def test_codex_profiles_override_from_failover_toml_and_env(self):
        import os
        from unittest import mock

        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            (home / "failover.toml").write_text(
                'enabled = true\nfallback_profiles = ["custom-a", "custom-b", "custom-a"]\n',
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {"CODEX_HOME": str(home)}, clear=False):
                os.environ.pop("CODEX_FAILOVER_FALLBACK_PROFILES", None)
                self.assertEqual(agent_config.get_agent_limits("codex")["profiles"], ["custom-a", "custom-b"])

                explicit = home / "agents.json"
                cfg = copy.deepcopy(self.cfg)
                cfg["agents"]["codex"]["profiles"] = ["explicit-only"]
                explicit.write_text(json.dumps(cfg), encoding="utf-8")
                self.assertEqual(
                    agent_config.get_agent_limits("codex", config_path=explicit)["profiles"],
                    ["explicit-only"],
                )

            with mock.patch.dict(
                os.environ,
                {"CODEX_FAILOVER_FALLBACK_PROFILES": "env-1, env-2, env-1"},
                clear=False,
            ):
                self.assertEqual(agent_config.get_agent_limits("codex")["profiles"], ["env-1", "env-2"])


class SyntheticPolicyTest(unittest.TestCase):
    def setUp(self):
        self.cfg = build_model_config()

    def test_synthetic_config_is_valid_and_resolves_default_model(self):
        self.assertEqual(agent_config.validate_agent_config(self.cfg), [])
        self.assertNotIn("task_roles", model_policy.model_traits(self.cfg, "codex/model-a"))
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "agents.json"
            path.write_text(json.dumps(self.cfg), encoding="utf-8")
            self.assertEqual(agent_config.resolve_agent_model("codex", config_path=path)[:2],
                             ("codex", "model-a"))
            self.assertEqual(agent_config.resolve_agent_model("sol", config_path=path)[:2],
                             ("codex", "model-a"))
        self.assertEqual(model_policy.resolve_task_role(self.cfg, "opencode/model-b", group="docs"), "pr_writer")
        self.assertEqual(model_policy.resolve_task_role(self.cfg, "codex/model-a", entry_role="worker"), "worker")
        self.assertEqual(model_policy.resolve_task_role(self.cfg, "codex/model-a"), "worker")
        self.assertEqual(model_policy.resolve_task_role(self.cfg, "agy/model-c"), "pr_writer")
        for agent, info in self.cfg["agents"].items():
            for model in info["models"]:
                target = f"{agent}/{model}"
                self.assertEqual(model_policy.resolve_task_role(self.cfg, target, group="smoke"), "smoke")
                self.assertEqual(model_policy.resolve_task_role(
                    self.cfg, target, group="smoke", explicit="worker"), "worker")
        with self.assertRaisesRegex(ValueError, "--task-role"):
            model_policy.resolve_task_role(self.cfg, "opencode/model-b")

    def test_b01_unknown_tool_and_alias_are_handled_at_config_entry(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "agents.json"
            cfg = copy.deepcopy(self.cfg)
            cfg["agents"]["unknown-tool"] = copy.deepcopy(cfg["agents"]["codex"])
            path.write_text(json.dumps(cfg), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "Unknown agent tool 'unknown-tool'"):
                agent_config.load_agent_config(path)
            cfg = copy.deepcopy(self.cfg)
            cfg["call_aliases"]["broken"] = "broken"
            self.assertTrue(any("call_aliases.broken" in error
                                for error in agent_config.validate_agent_config(cfg)))

    def test_b03_strong_seat_floor_for_four_tiers_and_roundtable(self):
        for role in agent_config.FORMAL_REVIEW_ROLES:
            with self.subTest(role=role):
                cfg = copy.deepcopy(self.cfg)
                cfg["roles"][role] = ["opencode/model-b"]
                errors = agent_config.validate_agent_config(cfg)
                required = role != "round1_reviewers_low"
                self.assertEqual(any(role in error and "strong" in error for error in errors), required)
        cfg = copy.deepcopy(self.cfg)
        cfg["roles"]["roundtable"] = ["opencode/model-b"]
        self.assertEqual(agent_config.validate_agent_config(cfg), [])
        cfg["roles"]["roundtable_optional"] = ["agy/model-a"]
        for role in agent_config.FORMAL_REVIEW_ROLES:
            cfg["roles"][role] = ["opencode/model-b"]
        errors = agent_config.validate_agent_config(cfg)
        self.assertTrue(any("strong" in error for error in errors))
        self.assertFalse(any("round1_reviewers_low" in error for error in errors))

    def test_b08_b09_replacement_rules_require_qualification_and_basis(self):
        cfg = copy.deepcopy(self.cfg)
        cfg["roles"]["seat_fallbacks"]["codex/model-a"].append("opencode/model-b")
        cfg["replacement_rules"]["codex/model-a"]["opencode/model-b"] = {
            "allowed": True, "require_basis": False,
        }
        self.assertTrue(any("strong" in error for error in agent_config.validate_agent_config(cfg)))

        snapshot = review_snapshot.build_review_snapshot(self.cfg, "high", "a-b08")
        self.assertEqual(model_policy.match_review_seat(
            snapshot, {"agent": "codex", "model": "model-b"}), "codex/model-a")
        cfg = copy.deepcopy(self.cfg)
        cfg["roles"]["seat_fallbacks"]["codex/model-a"] = ["agy/model-a", "codex/model-b"]
        snapshot = review_snapshot.build_review_snapshot(cfg, "high", "a-b09")
        self.assertEqual(model_policy.match_review_seat(
            snapshot, {"agent": "codex", "model": "model-b"}), "codex/model-a")
        self.assertIsNone(model_policy.match_review_seat(
            snapshot, {"agent": "agy", "model": "model-a"}))
        self.assertEqual(model_policy.match_review_seat(
            snapshot, {"agent": "agy", "model": "model-a", "replaces_seat": "codex/model-a"}),
            "codex/model-a")

    def test_b04_empty_fallbacks_and_invalid_chains(self):
        cfg = copy.deepcopy(self.cfg)
        for role in ("worker", "worker_hard", "reviewer", "card_writer",
                     "architecture_reviewer", "pr_writer", "roundtable"):
            cfg["task_fallbacks"][role] = []
        cfg["roles"]["fallback_workers"] = []
        cfg["roles"]["fallback_reviewers"] = []
        cfg["roles"]["card_writer_fallbacks"] = []
        cfg["roles"]["fallback_architecture_reviewers"] = []
        self.assertEqual(agent_config.validate_agent_config(cfg), [])
        self.assertEqual(model_policy.fallback_targets(cfg, "worker", "codex/model-a"), [])
        self.assertEqual(model_policy.fallback_targets(cfg, "reviewer", "opencode/model-b"), [])
        for value in ("codex/model-a", ["missing/model"], ["codex/model-a", "codex/model-a"]):
            cfg = copy.deepcopy(self.cfg)
            cfg["task_fallbacks"]["worker"] = value
            self.assertTrue(any("task_fallbacks.worker" in error
                                for error in agent_config.validate_agent_config(cfg)))
        cfg = copy.deepcopy(self.cfg)
        cfg["roles"]["round1_reviewers"] = ["codex/model-a", "codex/model-a", "opencode/model-b"]
        self.assertEqual(agent_config.validate_agent_config(cfg), [])

    def test_b06_snapshot_keeps_identity_aliases_outside_lineup(self):
        snapshot = review_snapshot.build_review_snapshot(self.cfg, "high", "a-b06")
        self.assertEqual(snapshot["evidence_identities"]["codex/model-old"], "codex/strong")
        self.assertEqual(snapshot["evidence_identities"]["codex/model-new"], "codex/strong")
        self.assertIn("codex/model-old", snapshot["model_traits"])
        self.assertNotIn("codex/model-old", snapshot["ordered_lineup"])
        self.assertEqual(model_policy.match_review_seat(
            snapshot, {"agent": "codex", "model": "model-old"}), "codex/model-a")
        self.assertIsNone(model_policy.match_review_seat(
            snapshot, {"agent": "commandcode", "model": "model-c"}))
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "snapshot.json"
            path.write_text(json.dumps(snapshot), encoding="utf-8")
            deleted = copy.deepcopy(self.cfg)
            del deleted["agents"]["codex"]["models"]["model-old"]
            self.assertEqual(agent_config.validate_agent_config(deleted), [])
            loaded = review_snapshot.load_review_snapshot(path)
            self.assertEqual(model_policy.match_review_seat(
                loaded, {"agent": "codex", "model": "model-old"}), "codex/model-a")
            broken = copy.deepcopy(snapshot)
            broken["model_traits"]["codex/model-old"].pop("review_class")
            path.write_text(json.dumps(broken), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "review_class"):
                review_snapshot.load_review_snapshot(path)

    def test_b13_b14_account_tier_and_local_override_scope(self):
        cfg = copy.deepcopy(self.cfg)
        del cfg["agents"]["agy"]["models"]["model-c"]["account_tier"]
        self.assertTrue(any("account_tier" in error for error in agent_config.validate_agent_config(cfg)))
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "agents.json"
            path.write_text(json.dumps(self.cfg), encoding="utf-8")
            loaded = agent_config.load_agent_config(
                path, local_overrides={"agents": {"codex": {"profiles": ["local-a", "local-b"]}}})
            self.assertEqual(loaded["agents"]["codex"]["profiles"], ["local-a", "local-b"])
            cleared = agent_config.load_agent_config(
                path, local_overrides={"agents": {"codex": {"profiles": []}}})
            self.assertEqual(cleared["agents"]["codex"]["profiles"], [])
            for bad_profiles in (["same", "same"], ["ok", ""], ["ok", 1]):
                with self.assertRaisesRegex(ValueError, "local override agents.codex.profiles"):
                    agent_config.load_agent_config(
                        path, local_overrides={"agents": {"codex": {"profiles": bad_profiles}}})
            for bad_agents in ([], "codex", None):
                with self.assertRaisesRegex(ValueError, "local override path 'agents'"):
                    agent_config.load_agent_config(path, local_overrides={"agents": bad_agents})
            for bad_connections in ([], "codex", None):
                with self.assertRaisesRegex(ValueError, "local override path 'connections'"):
                    agent_config.load_agent_config(path, local_overrides={"connections": bad_connections})
            with self.assertRaisesRegex(ValueError, "review_class"):
                agent_config.load_agent_config(
                    path, local_overrides={"agents": {"codex": {"models": {"model-a": {"review_class": "strong"}}}}})
            self.assertEqual(agent_config.load_agent_config(path, local_overrides={"roles": {}})["roles"],
                             self.cfg["roles"])
            with self.assertRaisesRegex(ValueError, "connections"):
                agent_config.load_agent_config(
                    path, local_overrides={"agents": {"codex": {"connections": {}}}})

    def test_snapshot_fingerprint_and_file_validation(self):
        first = review_snapshot.build_review_snapshot(self.cfg, "high", "a-snap")
        second = review_snapshot.build_review_snapshot(self.cfg, "high", "a-snap")
        self.assertEqual(first["config_fingerprint"], second["config_fingerprint"])
        self.assertEqual(review_snapshot.config_fingerprint(first), first["config_fingerprint"])
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "snapshot.json"
            path.write_text(json.dumps(first), encoding="utf-8")
            self.assertEqual(review_snapshot.load_review_snapshot(path)["activity_id"], "a-snap")
            path.write_text("{bad", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "Failed to parse"):
                review_snapshot.load_review_snapshot(path)
            bad = copy.deepcopy(first)
            bad["config_fingerprint"] = "0" * 64
            path.write_text(json.dumps(bad), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "fingerprint"):
                review_snapshot.load_review_snapshot(path)
            with self.assertRaises(FileNotFoundError):
                review_snapshot.load_review_snapshot(Path(td) / "missing.json")

    def test_open_review_activity_sequences_risk_and_recovery(self):
        ticket = {"repo": "synthetic/repo", "number": 1}
        with tempfile.TemporaryDirectory() as td:
            runs = Path(td) / "runs"
            writer3 = reviewer_writer(runs, m=3)
            writer2 = reviewer_writer(runs, m=2)

            chief = review_snapshot.open_review_activity(
                runs, config=self.cfg, target="codex/model-a", ticket=ticket,
                review_sequence=(1, 3), run_id="run-chief", write_run=writer3)
            self.assertEqual(chief.snapshot["risk"], "high")
            review_snapshot.open_review_activity(
                runs, config=self.cfg, target="opencode/model-b", ticket=ticket,
                review_sequence=(2, 3), run_id="run-second", write_run=writer3)
            activities = list((runs / "_review_activities").glob("*.json"))
            self.assertEqual(len(activities), 1)
            with self.assertRaises(ValueError):
                review_snapshot.open_review_activity(
                    runs, config=self.cfg, target="codex/model-a", ticket=ticket,
                    review_sequence=(1, 3), run_id="run-other", write_run=writer3)
            with self.assertRaises(ValueError):
                review_snapshot.open_review_activity(
                    runs, config=self.cfg, target="opencode/model-b",
                    ticket={"repo": "synthetic/repo", "number": 2},
                    review_sequence=(2, 3), run_id="run-no-chief", write_run=writer3)
            low = review_snapshot.open_review_activity(
                runs, config=self.cfg, target="codex/model-a",
                ticket={"repo": "synthetic/repo", "number": 3},
                review_sequence=(1, 2), run_id="run-low", risk="low", write_run=writer2)
            review_snapshot.open_review_activity(
                runs, config=self.cfg, target="opencode/model-b",
                ticket={"repo": "synthetic/repo", "number": 3},
                review_sequence=(2, 2), run_id="run-low-2", write_run=writer2)
            with self.assertRaises(ValueError):
                review_snapshot.open_review_activity(
                    runs, config=self.cfg, target="opencode/model-b",
                    ticket={"repo": "synthetic/repo", "number": 3},
                    review_sequence=(2, 2), run_id="run-low-3", risk="high",
                    write_run=writer2)
            self.assertEqual(low.snapshot["risk"], "low")
            ambiguous = {"repo": "synthetic/repo", "number": 5}
            review_snapshot.open_review_activity(
                runs, config=self.cfg, target="codex/model-a", ticket=ambiguous,
                review_sequence=(1, 2), run_id="run-amb-low", risk="low",
                activity_id="amb-low", write_run=writer2)
            review_snapshot.open_review_activity(
                runs, config=self.cfg, target="codex/model-a", ticket=ambiguous,
                review_sequence=(1, 2), run_id="run-amb-high", risk="high",
                activity_id="amb-high", write_run=writer2)
            with self.assertRaises(ValueError):
                review_snapshot.open_review_activity(
                    runs, config=self.cfg, target="opencode/model-b",
                    ticket=ambiguous, review_sequence=(2, 2), run_id="run-amb-2",
                    write_run=writer2)
            review_snapshot.open_review_activity(
                runs, config=self.cfg, target="opencode/model-b",
                ticket=ambiguous, review_sequence=(2, 2),
                run_id="run-amb-2-low", risk="low", write_run=writer2)

    def test_open_review_activity_write_run_failure_rolls_back_slot(self):
        ticket = {"repo": "synthetic/repo", "number": 9}
        with tempfile.TemporaryDirectory() as td:
            runs = Path(td) / "runs"

            def fail(_snapshot, _decision):
                raise RuntimeError("run write failed")

            with self.assertRaises(RuntimeError):
                review_snapshot.open_review_activity(
                    runs, config=self.cfg, target="codex/model-a", ticket=ticket,
                    review_sequence=(1, 1), run_id="run-fail", write_run=fail)
            activity = json.loads(next((runs / "_review_activities").glob("*.json")).read_text(encoding="utf-8"))
            self.assertEqual(activity["slot_runs"], {})
            self.assertEqual(activity["attempts"][-1]["result"], "write_run failed")
            self.assertEqual(activity["snapshot"]["activity_id"], "run-fail")
            review_snapshot.open_review_activity(
                runs, config=self.cfg, target="codex/model-a", ticket=ticket,
                review_sequence=(1, 1), run_id="run-retry",
                write_run=reviewer_writer(runs))
            activity = json.loads(next((runs / "_review_activities").glob("*.json")).read_text(encoding="utf-8"))
            self.assertEqual(activity["slot_runs"]["1"]["run_id"], "run-retry")

    def test_open_review_activity_reclaims_pending_and_error_seat(self):
        ticket = {"repo": "synthetic/repo", "number": 10}
        with tempfile.TemporaryDirectory() as td:
            runs = Path(td) / "runs"

            def interrupted(_snapshot, _decision):
                raise KeyboardInterrupt

            with self.assertRaises(KeyboardInterrupt):
                review_snapshot.open_review_activity(
                    runs, config=self.cfg, target="codex/model-a", ticket=ticket,
                    review_sequence=(1, 1), run_id="run-interrupted", write_run=interrupted)
            review_snapshot.open_review_activity(
                runs, config=self.cfg, target="codex/model-a", ticket=ticket,
                review_sequence=(1, 1), run_id="run-reclaimed",
                write_run=reviewer_writer(runs))
            activity = json.loads(next((runs / "_review_activities").glob("*.json")).read_text(encoding="utf-8"))
            self.assertEqual(activity["slot_runs"]["1"]["run_id"], "run-reclaimed")

            second = {"repo": "synthetic/repo", "number": 11}
            review_snapshot.open_review_activity(
                runs, config=self.cfg, target="codex/model-a", ticket=second,
                review_sequence=(1, 1), run_id="run-error",
                write_run=reviewer_writer(runs, status="ERROR", active=False))
            review_snapshot.open_review_activity(
                runs, config=self.cfg, target="codex/model-a", ticket=second,
                review_sequence=(1, 1), run_id="run-reopen",
                write_run=reviewer_writer(runs))
            activity = json.loads((runs / "_review_activities" / "run-error.json").read_text(encoding="utf-8"))
            self.assertEqual(activity["slot_runs"]["1"]["run_id"], "run-reopen")
            self.assertEqual(activity["attempts"][-1]["replaces"], "run-error")

    def test_load_review_snapshot_reads_activity_file(self):
        ticket = {"repo": "synthetic/repo", "number": 20}
        with tempfile.TemporaryDirectory() as td:
            runs = Path(td) / "runs"
            registration = review_snapshot.open_review_activity(
                runs, config=self.cfg, target="codex/model-a", ticket=ticket,
                review_sequence=(1, 1), run_id="activity-load",
                write_run=reviewer_writer(runs))
            path = runs / "_review_activities" / f"{registration.snapshot['activity_id']}.json"
            loaded = review_snapshot.load_review_snapshot(path)
            self.assertEqual(loaded["activity_id"], "activity-load")
            data = json.loads(path.read_text(encoding="utf-8"))
            data["activity_id"] = "other-id"
            path.write_text(json.dumps(data), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "activity_id mismatch"):
                review_snapshot.load_review_snapshot(path)

    def test_match_review_seat_prefers_own_lineup_seat(self):
        cfg = copy.deepcopy(self.cfg)
        cfg["agents"]["codex"]["models"]["model-a"]["review_identity"] = None
        self.assertEqual(agent_config.validate_agent_config(cfg), [])
        snapshot = review_snapshot.build_review_snapshot(cfg, "high", "null-seat")
        self.assertEqual(model_policy.match_review_seat(
            snapshot, {"agent": "codex", "model": "model-a"}), "codex/model-a")
        structural = review_snapshot.build_review_snapshot(self.cfg, "structural", "distinct")
        self.assertEqual(model_policy.match_review_seat(
            structural, {"agent": "codex", "model": "model-b"}), "codex/model-b")
        cfg = copy.deepcopy(self.cfg)
        cfg["agents"]["opencode"]["models"]["model-b"]["review_class"] = "none"
        self.assertEqual(agent_config.validate_agent_config(cfg), [])
        none_snapshot = review_snapshot.build_review_snapshot(cfg, "low", "none-seat")
        self.assertEqual(model_policy.match_review_seat(
            none_snapshot, {"agent": "opencode", "model": "model-b"}), "opencode/model-b")

    def test_legal_replacement_and_original_seat_reopen(self):
        ticket = {"repo": "synthetic/repo", "number": 21}
        with tempfile.TemporaryDirectory() as td:
            runs = Path(td) / "runs"

            def writer(run_id, target, status="ERROR"):
                def write(snapshot, decision):
                    write_review_run(
                        runs, run_id, target, snapshot, decision, status=status,
                        active=False, m=2,
                        extra={"replaces_seat": decision.effective_basis},
                    )
                return write

            review_snapshot.open_review_activity(
                runs, config=self.cfg, target="codex/model-a", ticket=ticket,
                review_sequence=(1, 2), run_id="sol-run", risk="low",
                write_run=writer("sol-run", "codex/model-a"))
            review_snapshot.open_review_activity(
                runs, config=self.cfg, target="agy/model-a", ticket=ticket,
                review_sequence=(1, 2), run_id="swap-run", risk="low",
                replaces_seat="codex/model-a", write_run=writer("swap-run", "agy/model-a"))
            activity = json.loads(next((runs / "_review_activities").glob("*.json")).read_text(encoding="utf-8"))
            self.assertEqual(activity["slot_runs"]["1"]["target"], "agy/model-a")
            self.assertEqual(activity["slot_runs"]["1"]["replaces_seat"], "codex/model-a")
            review_snapshot.open_review_activity(
                runs, config=self.cfg, target="agy/model-a", ticket=ticket,
                review_sequence=(1, 2), run_id="swap-reopen", risk="low",
                write_run=writer("swap-reopen", "agy/model-a"))
            activity = json.loads(next((runs / "_review_activities").glob("*.json")).read_text(encoding="utf-8"))
            self.assertEqual(activity["slot_runs"]["1"]["run_id"], "swap-reopen")
            self.assertEqual(activity["slot_runs"]["1"]["replaces_seat"], "codex/model-a")
            self.assertEqual(activity["attempts"][-1]["replaces"], "swap-run")

    def test_chief_reopen_uses_stored_snapshot_with_or_without_id(self):
        ticket = {"repo": "synthetic/repo", "number": 22}
        changed = copy.deepcopy(self.cfg)
        changed["roles"]["round1_reviewers"].append("opencode/model-b")
        self.assertEqual(agent_config.validate_agent_config(changed), [])
        with tempfile.TemporaryDirectory() as td:
            runs = Path(td) / "runs"
            writer = reviewer_writer(runs, m=2, status="ERROR", active=False)

            review_snapshot.open_review_activity(
                runs, config=self.cfg, target="codex/model-a", ticket=ticket,
                review_sequence=(1, 2), run_id="old", activity_id="frozen",
                write_run=writer, risk="high")
            with_id = review_snapshot.open_review_activity(
                runs, config=changed, target="codex/model-a", ticket=ticket,
                review_sequence=(1, 2), run_id="new-explicit", activity_id="frozen",
                write_run=writer, risk="high")
            without_id = review_snapshot.open_review_activity(
                runs, config=changed, target="codex/model-a", ticket=ticket,
                review_sequence=(1, 2), run_id="new-auto", write_run=writer,
                risk="high")
            self.assertEqual(with_id.snapshot["activity_id"], "frozen")
            self.assertEqual(without_id.snapshot["activity_id"], "frozen")
            self.assertEqual(with_id.snapshot["ordered_lineup"], self.cfg["roles"]["round1_reviewers"])

    def test_pending_placeholder_reclaim_distinguishes_corrupt_and_complete(self):
        ticket = {"repo": "synthetic/repo", "number": 23}
        with tempfile.TemporaryDirectory() as td:
            runs = Path(td) / "runs"
            root = runs / "_review_activities"
            root.mkdir(parents=True)
            snapshot = review_snapshot.build_review_snapshot(self.cfg, "high", "pending")
            activity = {
                "schema_version": 2, "activity_id": "pending", "ticket": ticket,
                "review_sequence": {"k": 1, "m": 1}, "risk": "high",
                "snapshot": snapshot,
                "slot_runs": {"1": {
                    "run_id": "old", "target": "codex/model-a", "status": "pending",
                    "original_seat": "codex/model-a", "authority": "ORIGINAL",
                    "task_role": "reviewer",
                }},
                "attempts": [],
            }
            path = root / "pending.json"
            path.write_text(json.dumps(activity), encoding="utf-8")
            old_run = runs / "old"
            old_run.mkdir()
            (old_run / "run.json").write_text("{not json", encoding="utf-8")
            review_snapshot.open_review_activity(
                runs, config=self.cfg, target="codex/model-a", ticket=ticket,
                review_sequence=(1, 1), run_id="new-attempt", activity_id="pending",
                write_run=reviewer_writer(runs))
            activity = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(activity["slot_runs"]["1"]["run_id"], "new-attempt")
            complete = runs / "complete"
            complete.mkdir()
            decision = model_policy.ReviewSeatDecision(
                slot_key=("pending", 1), original_seat="codex/model-a",
                target="codex/model-a", run_id="complete", action="OPEN",
                authority="ORIGINAL", effective_basis=None, previous_run_id=None,
                is_swap=False,
            )
            write_review_run(runs, "complete", "codex/model-a", snapshot, decision,
                             status="RUNNING", active=False, m=1)
            activity["slot_runs"]["1"] = {
                "run_id": "complete", "target": "codex/model-a", "status": "pending",
                "original_seat": "codex/model-a", "authority": "ORIGINAL",
                "task_role": "reviewer",
            }
            path.write_text(json.dumps(activity), encoding="utf-8")
            review_snapshot.open_review_activity(
                runs, config=self.cfg, target="codex/model-a", ticket=ticket,
                review_sequence=(1, 1), run_id="complete", activity_id="pending",
                write_run=lambda *_args: self.fail("complete record must not be rewritten"))
            self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["slot_runs"]["1"]["status"], "bound")
            with self.assertRaises(ValueError):
                review_snapshot.open_review_activity(
                    runs, config=self.cfg, target="codex/model-a", ticket=ticket,
                    review_sequence=(1, 1), run_id="other", activity_id="pending",
                    write_run=reviewer_writer(runs))

    def test_spawn_fallback_hint_uses_task_role_chain(self):
        cfg = copy.deepcopy(self.cfg)
        cfg["task_fallbacks"]["pr_writer"] = ["agy/model-c"]
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "agents.json"
            path.write_text(json.dumps(cfg), encoding="utf-8")
            self.assertEqual(
                agent_config.spawn_fallback_hint(
                    "codex", group="docs", config_path=path, model_name="model-a", task_role="pr_writer"),
                " Try --agent agy --model model-c --task-role pr_writer.")

    def test_strong_seat_rejects_none_and_ghost_replacement_targets(self):
        cfg = copy.deepcopy(self.cfg)
        cfg["agents"]["opencode"]["models"]["model-b"]["review_class"] = "none"
        self.assertEqual(agent_config.validate_agent_config(cfg), [])
        snapshot = review_snapshot.build_review_snapshot(self.cfg, "high", "bad-rel")
        for target in ("agy/model-c", "ghost/model"):
            bad = copy.deepcopy(snapshot)
            if target == "agy/model-c":
                bad["model_traits"][target] = model_policy.model_traits(self.cfg, target)
            bad["replacement_rules"].setdefault("codex/model-a", {})[target] = {
                "allowed": True, "require_basis": False}
            bad["config_fingerprint"] = review_snapshot.config_fingerprint(bad)
            with tempfile.TemporaryDirectory() as td:
                path = Path(td) / "bad-snapshot.json"
                path.write_text(json.dumps(bad), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, f"replacement_rules.codex/model-a.{target}"):
                    review_snapshot.load_review_snapshot(path)

    def test_codex_first_helper_config_is_valid(self):
        try:
            from .helpers import codex_first_agents_config
        except ImportError:
            from helpers import codex_first_agents_config
        with tempfile.TemporaryDirectory() as td:
            path = codex_first_agents_config(Path(td))
            cfg = agent_config.load_agent_config(path)
            self.assertEqual(cfg["roles"]["fallback_workers"], ["codex/model-a", "agy/model-c"])
            self.assertEqual(agent_config.validate_agent_config(cfg), [])

    def test_activity_lock_uses_msvcrt_fallback_and_rejects_without_backend(self):
        import types
        from unittest import mock

        ticket = {"repo": "synthetic/repo", "number": 30}
        calls = []
        fake = types.ModuleType("msvcrt")
        fake.LK_LOCK, fake.LK_UNLCK = 1, 0
        fake.locking = lambda fd, mode, size: calls.append((fd, mode))
        with tempfile.TemporaryDirectory() as td:
            runs = Path(td) / "runs"
            with mock.patch.dict(sys.modules, {"fcntl": None, "msvcrt": fake}):
                registration = review_snapshot.open_review_activity(
                    runs, config=self.cfg, target="codex/model-a", ticket=ticket,
                    review_sequence=(1, 1), run_id="locked",
                    write_run=reviewer_writer(runs))
            self.assertTrue((runs / "_review_activities" / f"{registration.snapshot['activity_id']}.json").is_file())
            self.assertEqual([mode for _fd, mode in calls], [fake.LK_LOCK, fake.LK_UNLCK])
            with mock.patch.dict(sys.modules, {"fcntl": None, "msvcrt": None}):
                with self.assertRaisesRegex(RuntimeError, "no cross-platform file lock"):
                    review_snapshot.open_review_activity(
                        runs, config=self.cfg, target="codex/model-a", ticket=ticket,
                        review_sequence=(1, 1), run_id="unlocked",
                        write_run=reviewer_writer(runs))

    def test_spawn_fallback_hint_task_role_respects_same_switches(self):
        cfg = copy.deepcopy(self.cfg)
        cfg["task_fallbacks"]["pr_writer"] = ["agy/model-c"]
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "agents.json"
            path.write_text(json.dumps(cfg), encoding="utf-8")
            with_explicit = agent_config.spawn_fallback_hint(
                "codex", group="docs", config_path=path, model_name="model-a", task_role="worker")
            without_explicit = agent_config.spawn_fallback_hint(
                "codex", group="docs", config_path=path, model_name="model-a")
            self.assertEqual(with_explicit, without_explicit)
        cfg["repair_policy"]["formal_reviewer_fixed"] = True
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "agents.json"
            path.write_text(json.dumps(cfg), encoding="utf-8")
            self.assertEqual(agent_config.spawn_fallback_hint(
                "codex", group="review", config_path=path, model_name="model-a", task_role="reviewer"), "")
            self.assertEqual(agent_config.spawn_fallback_hint(
                "codex", group="review", config_path=path, model_name="model-a"), "")

    def test_review_fallback_chain_accepts_registered_none_class(self):
        cfg = copy.deepcopy(self.cfg)
        cfg["roles"]["fallback_reviewers"] = ["agy/model-c"]
        cfg["task_fallbacks"]["reviewer"] = ["agy/model-c"]
        errors = agent_config.validate_agent_config(cfg)
        self.assertEqual(errors, [])

    def test_same_activity_id_does_not_overwrite_existing_snapshot(self):
        ticket = {"repo": "synthetic/repo", "number": 4}
        with tempfile.TemporaryDirectory() as td:
            runs = Path(td) / "runs"
            chief = review_snapshot.open_review_activity(
                runs, config=self.cfg, target="codex/model-a", ticket=ticket,
                review_sequence=(1, 2), run_id="run-a", activity_id="fixed-id",
                write_run=reviewer_writer(runs, m=2))
            path = runs / "_review_activities" / "fixed-id.json"
            before = path.read_bytes()
            changed = copy.deepcopy(self.cfg)
            changed["roles"]["round1_reviewers"] = ["codex/model-a"]
            review_snapshot.open_review_activity(
                runs, config=changed, target="opencode/model-b", ticket=ticket,
                review_sequence=(2, 2), run_id="run-b", activity_id="fixed-id",
                write_run=reviewer_writer(runs, m=2))
            after = path.read_bytes()
            self.assertEqual(chief.snapshot["config_fingerprint"],
                             json.loads(after)["snapshot"]["config_fingerprint"])
            self.assertEqual(before.count(b"fixed-id"), after.count(b"fixed-id"))
            self.assertEqual(json.loads(after)["snapshot"]["ordered_lineup"],
                             self.cfg["roles"]["round1_reviewers"])

    def test_decide_open_and_basis_a01_a07(self):
        cfg = seat_config()

        def decide(snapshot, target, basis=None, **kwargs):
            return model_policy.decide_review_seat(
                snapshot, slot_key=("act", 2), slot=None,
                request=seat_request(target, basis=basis, **kwargs))

        high = review_snapshot.build_review_snapshot(cfg, "high", "act")
        opened = decide(high, "codex/model-a")
        self.assertEqual((opened.action, opened.original_seat, opened.is_swap),
                         ("OPEN", "codex/model-a", False))
        own = decide(high, "opencode/model-b")
        self.assertEqual((own.action, own.original_seat, own.authority),
                         ("OPEN", "opencode/model-b", "ORIGINAL"))
        with self.assertRaisesRegex(ValueError, "STRONG_SEAT_REQUIRED"):
            decide(high, "opencode/model-b", basis="codex/model-a")
        first = decide(high, "codex/model-b")
        self.assertEqual((first.action, first.original_seat, first.is_swap),
                         ("OPEN", "codex/model-a", True))
        reordered = copy.deepcopy(cfg)
        reordered["roles"]["seat_fallbacks"]["codex/model-a"] = [
            "agy/model-a", "codex/model-b", "agy/model-a",
        ]
        reordered_high = review_snapshot.build_review_snapshot(reordered, "high", "act")
        self.assertEqual(decide(reordered_high, "codex/model-b").original_seat, "codex/model-a")

        ambiguous = copy.deepcopy(cfg)
        ambiguous["replacement_rules"]["opencode/model-b"] = {
            "codex/model-b": {"allowed": True, "require_basis": False},
        }
        ambiguous_high = review_snapshot.build_review_snapshot(ambiguous, "high", "act")
        with self.assertRaisesRegex(ValueError, "SEAT_AMBIGUOUS"):
            decide(ambiguous_high, "codex/model-b")
        self.assertEqual(
            decide(ambiguous_high, "codex/model-b", basis="codex/model-a").original_seat,
            "codex/model-a",
        )
        self.assertEqual(
            decide(high, "agy/model-a", basis="codex/model-a").original_seat,
            "codex/model-a",
        )
        with self.assertRaisesRegex(ValueError, "BASIS_REQUIRED"):
            decide(high, "agy/model-a")

        forbidden = copy.deepcopy(cfg)
        forbidden["roles"]["round1_reviewers"].append("codex/model-b")
        del forbidden["replacement_rules"]["codex/model-a"]["codex/model-b"]
        forbidden_high = review_snapshot.build_review_snapshot(forbidden, "high", "act")
        with self.assertRaisesRegex(ValueError, "REPLACEMENT_DENIED"):
            decide(forbidden_high, "codex/model-b", basis="codex/model-a")

    def test_decide_reopen_and_replace_a08_a17(self):
        cfg = seat_config()
        high = review_snapshot.build_review_snapshot(cfg, "high", "act")

        def decide(slot, target, basis=None, **kwargs):
            return model_policy.decide_review_seat(
                high, slot_key=(slot.activity_id, slot.k), slot=slot,
                request=seat_request(target, basis=basis, activity=slot.activity_id,
                                     k=slot.k, **kwargs))

        for allowed in (True, False, None):
            facts = seat_facts("codex/model-a", "old", resume_allowed=allowed)
            slot = seat_slot("codex/model-a", "codex/model-a", "old", facts=facts)
            decision = decide(slot, "codex/model-b")
            self.assertEqual(
                (decision.action, decision.original_seat, decision.is_swap),
                ("REPLACE", "codex/model-a", True),
            )

        slot_f = seat_slot(
            "codex/model-a", "codex/model-b", "old-f",
            basis="codex/model-a", facts=seat_facts("codex/model-b", "old-f"),
        )
        self.assertEqual(decide(slot_f, "codex/model-b").action, "REOPEN")

        slot_n = seat_slot(
            "codex/model-a", "agy/model-a", "old-n",
            basis="codex/model-a", facts=seat_facts("agy/model-a", "old-n"),
        )
        first = decide(slot_n, "claude/model-c", basis="codex/model-a")
        self.assertEqual((first.action, first.original_seat), ("REPLACE", "codex/model-a"))
        second = decide(slot_n, "claude/model-c", basis="codex/model-a")
        self.assertEqual((second.action, second.original_seat), ("REPLACE", "codex/model-a"))

        cfg_chain = copy.deepcopy(cfg)
        slot_s = seat_slot(
            "codex/model-a", "codex/model-a", "r1", facts=seat_facts("codex/model-a", "r1"),
        )
        hop1 = decide(slot_s, "codex/model-b")
        slot_f2 = seat_slot(
            "codex/model-a", "codex/model-b", "r2",
            basis="codex/model-a", facts=seat_facts("codex/model-b", "r2"),
        )
        hop2 = decide(slot_f2, "agy/model-a", basis="codex/model-a")
        slot_n2 = seat_slot(
            "codex/model-a", "agy/model-a", "r3",
            basis="codex/model-a", facts=seat_facts("agy/model-a", "r3"),
        )
        hop3 = decide(slot_n2, "claude/model-c", basis="codex/model-a")
        self.assertEqual(
            [hop1.action, hop2.action, hop3.action], ["REPLACE", "REPLACE", "REPLACE"],
        )
        self.assertEqual({hop1.original_seat, hop2.original_seat, hop3.original_seat},
                         {"codex/model-a"})
        no_shortcut = copy.deepcopy(cfg_chain)
        no_shortcut["roles"]["round1_reviewers"] = [
            "codex/model-a", "agy/model-a", "opencode/model-b",
        ]
        del no_shortcut["replacement_rules"]["codex/model-a"]["claude/model-c"]
        no_shortcut["replacement_rules"]["agy/model-a"]["claude/model-c"] = {
            "allowed": True, "require_basis": True,
        }
        no_shortcut_high = review_snapshot.build_review_snapshot(no_shortcut, "high", "act")
        with self.assertRaisesRegex(ValueError, "REPLACEMENT_DENIED"):
            model_policy.decide_review_seat(
                no_shortcut_high, slot_key=("act", 1), slot=slot_n2,
                request=seat_request("claude/model-c", basis="codex/model-a"),
            )

        slot_s2 = seat_slot(
            "codex/model-a", "codex/model-a", "s2", facts=seat_facts("codex/model-a", "s2"),
        )
        with self.assertRaisesRegex(ValueError, "STRONG_SEAT_REQUIRED"):
            decide(slot_s2, "opencode/model-b", basis="codex/model-a")
        with self.assertRaisesRegex(ValueError, "TARGET_UNQUALIFIED"):
            decide(slot_s2, "agy/model-c", basis="codex/model-a")
        self.assertEqual(decide(slot_s2, "codex/model-b").action, "REPLACE")

        tight = copy.deepcopy(cfg)
        tight["replacement_rules"]["codex/model-a"]["codex/model-b"] = {
            "allowed": True, "require_basis": True,
        }
        tight_high = review_snapshot.build_review_snapshot(tight, "high", "act")
        with self.assertRaisesRegex(ValueError, "BASIS_REQUIRED"):
            model_policy.decide_review_seat(
                tight_high, slot_key=("act", 1), slot=slot_s2,
                request=seat_request("codex/model-b"),
            )
        denied = copy.deepcopy(tight)
        denied["replacement_rules"]["codex/model-a"]["codex/model-b"] = {
            "allowed": False, "require_basis": True,
        }
        denied_high = review_snapshot.build_review_snapshot(denied, "high", "act")
        with self.assertRaisesRegex(ValueError, "REPLACEMENT_DENIED"):
            model_policy.decide_review_seat(
                denied_high, slot_key=("act", 1), slot=slot_s2,
                request=seat_request("codex/model-b"),
            )

        slot_f3 = seat_slot(
            "codex/model-a", "codex/model-b", "f3",
            basis="codex/model-a", facts=seat_facts("codex/model-b", "f3"),
        )
        for target, basis_value in (("agy/model-a", "codex/model-b"),
                                    ("opencode/model-b", "codex/model-b")):
            with self.assertRaisesRegex(ValueError, "BASIS_MISMATCH"):
                decide(slot_f3, target, basis=basis_value)
        self.assertEqual(decide(slot_f3, "agy/model-a", basis="codex/model-a").action, "REPLACE")
        with self.assertRaisesRegex(ValueError, "BASIS_MISMATCH"):
            decide(slot_f3, "codex/model-b", basis="codex/model-b")

        slot_n3 = seat_slot(
            "codex/model-a", "agy/model-a", "n3",
            basis="codex/model-a", facts=seat_facts("agy/model-a", "n3"),
        )
        inherited = decide(slot_n3, "agy/model-a")
        self.assertEqual(
            (inherited.action, inherited.is_swap, inherited.authority,
             inherited.effective_basis, inherited.previous_run_id),
            ("REOPEN", False, "SAVED_BINDING", "codex/model-a", "n3"),
        )
        back = decide(slot_n3, "codex/model-a")
        self.assertEqual(
            (back.action, back.is_swap, back.authority, back.effective_basis),
            ("REPLACE", True, "ORIGINAL", None),
        )

        slot_s3 = seat_slot(
            "codex/model-a", "codex/model-a", "s3", facts=seat_facts("codex/model-a", "s3"),
        )
        self.assertEqual(decide(slot_s3, "codex/model-a", basis="codex/model-a").action, "REOPEN")
        with self.assertRaisesRegex(ValueError, "BASIS_MISMATCH"):
            decide(slot_s3, "codex/model-a", basis="opencode/model-b")

        for status in ("ERROR", "TIMEOUT", "INTERRUPTED"):
            for allowed in (True, False, None):
                facts = seat_facts("codex/model-a", "old", status=status, resume_allowed=allowed)
                slot = seat_slot("codex/model-a", "codex/model-a", "old", facts=facts)
                self.assertEqual(decide(slot, "codex/model-a").action, "REOPEN")
                self.assertEqual(decide(slot, "codex/model-b").action, "REPLACE")

    def test_decide_busy_and_success_a18_a19(self):
        high = review_snapshot.build_review_snapshot(seat_config(), "high", "act")
        for kwargs in (
            {"status": "ERROR", "active": True},
            {"status": "ERROR", "active": None},
            {"status": "RUNNING", "active": False},
            {"status": "WAITING_QUOTA", "active": False},
            {"status": None, "active": False},
        ):
            facts = seat_facts("codex/model-a", "busy", **kwargs)
            slot = seat_slot("codex/model-a", "codex/model-a", "busy", facts=facts)
            with self.assertRaisesRegex(ValueError, "SEAT_BUSY"):
                model_policy.decide_review_seat(
                    high, slot_key=("act", 1), slot=slot,
                    request=seat_request("codex/model-a"),
                )
        for verdict in ("PASS", "FAIL"):
            facts = seat_facts(
                "codex/model-a", "done", status="SUCCESS", active=False, verdict=verdict,
            )
            slot = seat_slot("codex/model-a", "codex/model-a", "done", facts=facts)
            for target, basis in (("codex/model-a", None), ("codex/model-b", None),
                                  ("agy/model-a", "codex/model-a")):
                with self.assertRaisesRegex(ValueError, "REOPEN_DENIED"):
                    model_policy.decide_review_seat(
                        high, slot_key=("act", 1), slot=slot,
                        request=seat_request(target, basis=basis),
                    )

    def test_decide_binding_and_resume_a20_a23_a29(self):
        high = review_snapshot.build_review_snapshot(seat_config(), "high", "act")
        complete = seat_facts("codex/model-a", "same", status="RUNNING", active=False)
        bound = seat_slot("codex/model-a", "codex/model-a", "same", facts=complete)
        for _ in range(2):
            decision = model_policy.decide_review_seat(
                high, slot_key=("act", 1), slot=bound,
                request=seat_request("codex/model-a", run_id="same"),
            )
            self.assertEqual(decision.action, "REUSE")
        pending = seat_slot(
            "codex/model-a", "codex/model-a", "same", state="pending", facts=complete,
        )
        for _ in range(2):
            decision = model_policy.decide_review_seat(
                high, slot_key=("act", 1), slot=pending,
                request=seat_request("codex/model-a", run_id="same"),
            )
            self.assertEqual(decision.action, "FINISH_BINDING")
        resumable = seat_facts(
            "codex/model-a", "same", status="SUCCESS", active=False, session="cid-same",
        )
        self.assertEqual(
            model_policy.decide_review_seat(
                high, slot_key=("act", 1), slot=seat_slot(
                    "codex/model-a", "codex/model-a", "same", facts=resumable,
                ),
                request=seat_request("codex/model-a", operation="resume", run_id="same"),
            ).action,
            "RESUME",
        )
        blocked = seat_facts(
            "codex/model-a", "same", status="SUCCESS", active=False,
        )
        with self.assertRaisesRegex(ValueError, "REOPEN_DENIED"):
            model_policy.decide_review_seat(
                high, slot_key=("act", 1), slot=seat_slot(
                    "codex/model-a", "codex/model-a", "same", facts=blocked,
                ),
                request=seat_request("codex/model-a", operation="resume", run_id="same"),
            )
        for target, activity, k, task_role in (
            ("opencode/model-b", "act", 1, "reviewer"),
            ("codex/model-a", "other", 1, "reviewer"),
            ("codex/model-a", "act", 2, "reviewer"),
            ("codex/model-a", "act", 1, "worker"),
        ):
            with self.assertRaisesRegex(ValueError, "RUN_BINDING_CONFLICT"):
                model_policy.decide_review_seat(
                    high, slot_key=(activity, k), slot=bound,
                    request=seat_request(target, run_id="same", activity=activity,
                                         k=k, task_role=task_role),
                )

        unstarted = seat_slot(
            "codex/model-a", "codex/model-a", "old", state="pending",
            facts=seat_facts("codex/model-a", "old", record="missing", active=None),
        )
        self.assertEqual(
            model_policy.decide_review_seat(
                high, slot_key=("act", 1), slot=unstarted,
                request=seat_request("codex/model-a", run_id="new"),
            ).action,
            "RECLAIM",
        )
        with self.assertRaisesRegex(ValueError, "RUN_BINDING_CONFLICT"):
            model_policy.decide_review_seat(
                high, slot_key=("act", 1), slot=unstarted,
                request=seat_request("opencode/model-b", run_id="new"),
            )
        pending_complete = seat_slot(
            "codex/model-a", "codex/model-a", "same", state="pending", facts=complete,
        )
        self.assertEqual(
            model_policy.decide_review_seat(
                high, slot_key=("act", 1), slot=pending_complete,
                request=seat_request("codex/model-a", run_id="same"),
            ).action,
            "FINISH_BINDING",
        )
        with self.assertRaisesRegex(ValueError, "RUN_BINDING_CONFLICT"):
            model_policy.decide_review_seat(
                high, slot_key=("act", 1), slot=pending_complete,
                request=seat_request("codex/model-a", run_id="new"),
            )
        with self.assertRaisesRegex(ValueError, "RUN_RECORD_UNAVAILABLE"):
            model_policy.decide_review_seat(
                high, slot_key=("act", 1), slot=pending_complete,
                request=seat_request("codex/model-a", operation="resume", run_id="same"),
            )
        contradictory = seat_slot(
            "codex/model-a", "codex/model-a", "same", state="pending",
            facts=seat_facts("opencode/model-b", "same", status="RUNNING"),
        )
        with self.assertRaisesRegex(ValueError, "RUN_RECORD_UNAVAILABLE"):
            model_policy.decide_review_seat(
                high, slot_key=("act", 1), slot=contradictory,
                request=seat_request("codex/model-a", run_id="new"),
            )

        resumable_slot = seat_slot("codex/model-a", "codex/model-a", "same", facts=resumable)
        with self.assertRaisesRegex(ValueError, "RUN_BINDING_CONFLICT"):
            model_policy.decide_review_seat(
                high, slot_key=("act", 1), slot=resumable_slot,
                request=seat_request("codex/model-b", operation="resume", run_id="same"),
            )
        with self.assertRaisesRegex(ValueError, "RUN_BINDING_CONFLICT"):
            model_policy.decide_review_seat(
                high, slot_key=("act", 1), slot=resumable_slot,
                request=seat_request("codex/model-b", operation="resume", run_id="other"),
            )

    def test_decide_structural_and_evidence_a30_a31(self):
        cfg = seat_config()
        structural = copy.deepcopy(cfg)
        structural["roles"]["round1_reviewers_structural"] = [
            "codex/model-a", "codex/model-a", "opencode/model-b",
        ]
        structural_snapshot = review_snapshot.build_review_snapshot(
            structural, "structural", "struct",
        )
        for k in (1, 2):
            facts = seat_facts("codex/model-a", f"r{k}", activity="struct", k=k)
            slot = seat_slot(
                "codex/model-a", "codex/model-a", f"r{k}", activity="struct", k=k, facts=facts,
            )
            decision = model_policy.decide_review_seat(
                structural_snapshot, slot_key=("struct", k), slot=slot,
                request=seat_request("codex/model-b", activity="struct", k=k),
            )
            self.assertEqual(
                (decision.action, decision.original_seat, decision.is_swap),
                ("REPLACE", "codex/model-a", True),
            )
            self.assertEqual(decision.slot_key, ("struct", k))

        high = review_snapshot.build_review_snapshot(cfg, "high", "act")
        self.assertEqual(
            model_policy.match_review_seat(high, {"agent": "codex", "model": "model-old"}),
            "codex/model-a",
        )
        recognized = model_policy.decide_review_seat(
            high, slot_key=None, slot=None,
            request=seat_request("codex/model-old", operation="recognize", run_id=None),
        )
        self.assertEqual((recognized.action, recognized.authority), ("RECOGNIZE", "IDENTITY"))
        with self.assertRaisesRegex(ValueError, "REPLACEMENT_DENIED"):
            model_policy.decide_review_seat(
                high, slot_key=("act", 1), slot=None,
                request=seat_request("codex/model-old"),
            )

    def test_open_write_failure_rolls_back_and_retries_a24(self):
        ticket = {"repo": "synthetic/repo", "number": 40}
        with tempfile.TemporaryDirectory() as td:
            runs = Path(td) / "runs"

            def half_write(_snapshot, decision):
                run_dir = runs / decision.run_id
                run_dir.mkdir(parents=True, exist_ok=True)
                (run_dir / "run.json").write_text("{not json", encoding="utf-8")
                raise RuntimeError("half written")

            with self.assertRaises(RuntimeError):
                review_snapshot.open_review_activity(
                    runs, config=seat_config(), target="codex/model-a", ticket=ticket,
                    review_sequence=(1, 1), run_id="half", write_run=half_write)
            activity = json.loads(next((runs / "_review_activities").glob("*.json")).read_text(encoding="utf-8"))
            self.assertEqual(activity["slot_runs"], {})
            self.assertEqual(activity["attempts"][-1]["result"], "write_run failed")
            retried = review_snapshot.open_review_activity(
                runs, config=seat_config(), target="codex/model-a", ticket=ticket,
                review_sequence=(1, 1), run_id="retry", write_run=reviewer_writer(runs))
            self.assertEqual(retried.decision.action, "OPEN")
            activity = json.loads(next((runs / "_review_activities").glob("*.json")).read_text(encoding="utf-8"))
            self.assertEqual(activity["slot_runs"]["1"]["run_id"], "retry")

    def test_open_complete_write_then_interrupt_confirms_binding_a25(self):
        ticket = {"repo": "synthetic/repo", "number": 41}
        with tempfile.TemporaryDirectory() as td:
            runs = Path(td) / "runs"

            def write_then_interrupt(snapshot, decision):
                write_review_run(runs, decision.run_id, decision.target, snapshot, decision)
                raise KeyboardInterrupt

            with self.assertRaises(KeyboardInterrupt):
                review_snapshot.open_review_activity(
                    runs, config=seat_config(), target="codex/model-a", ticket=ticket,
                    review_sequence=(1, 1), run_id="confirm", write_run=write_then_interrupt)
            path = next((runs / "_review_activities").glob("*.json"))
            activity = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(activity["slot_runs"]["1"]["status"], "pending")
            self.assertEqual(activity["attempts"][-1]["result"], "write_run incomplete confirmation")
            attempts = len(activity["attempts"])
            review_snapshot.open_review_activity(
                runs, config=seat_config(), target="codex/model-a", ticket=ticket,
                review_sequence=(1, 1), run_id="confirm",
                write_run=lambda *_args: self.fail("confirmed binding must not write again"))
            activity = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(activity["slot_runs"]["1"]["status"], "bound")
            self.assertEqual(len(activity["attempts"]), attempts)

    def test_manual_activity_id_equivalence_a26(self):
        ticket = {"repo": "synthetic/repo", "number": 42}
        cfg = seat_config()
        with tempfile.TemporaryDirectory() as td:
            with_dir = Path(td) / "with"
            without_dir = Path(td) / "without"

            def sequence(runs, activity_id):
                writer = reviewer_writer(runs, m=2)
                chief = review_snapshot.open_review_activity(
                    runs, config=cfg, target="codex/model-a", ticket=ticket,
                    review_sequence=(1, 2), run_id="chief", activity_id=activity_id,
                    write_run=writer)
                second = review_snapshot.open_review_activity(
                    runs, config=cfg, target="codex/model-b", ticket=ticket,
                    review_sequence=(2, 2), run_id="second", activity_id=activity_id,
                    write_run=writer)
                path = next((runs / "_review_activities").glob("*.json"))
                return chief, second, json.loads(path.read_text(encoding="utf-8"))

            chief_id, second_id, activity_id = sequence(with_dir, "fixed")
            chief_auto, second_auto, activity_auto = sequence(without_dir, None)
            self.assertEqual(
                (chief_id.decision.action, second_id.decision.action),
                (chief_auto.decision.action, second_auto.decision.action),
            )
            self.assertEqual(
                (chief_id.decision.original_seat, second_id.decision.original_seat),
                (chief_auto.decision.original_seat, second_auto.decision.original_seat),
            )
            self.assertEqual(
                chief_id.snapshot["config_fingerprint"],
                chief_auto.snapshot["config_fingerprint"],
            )
            self.assertEqual(activity_id["slot_runs"], activity_auto["slot_runs"])
            self.assertEqual(activity_id["attempts"], activity_auto["attempts"])

    def test_ambiguous_activity_and_risk_conflict_a27(self):
        ticket = {"repo": "synthetic/repo", "number": 43}
        cfg = seat_config()
        with tempfile.TemporaryDirectory() as td:
            runs = Path(td) / "runs"
            writer = reviewer_writer(runs, m=2)
            review_snapshot.open_review_activity(
                runs, config=cfg, target="codex/model-a", ticket=ticket,
                review_sequence=(1, 2), run_id="low-chief", risk="low",
                activity_id="low", write_run=writer)
            review_snapshot.open_review_activity(
                runs, config=cfg, target="codex/model-a", ticket=ticket,
                review_sequence=(1, 2), run_id="high-chief", risk="high",
                activity_id="high", write_run=writer)
            with self.assertRaisesRegex(ValueError, "SEAT_AMBIGUOUS"):
                review_snapshot.open_review_activity(
                    runs, config=cfg, target="opencode/model-b", ticket=ticket,
                    review_sequence=(2, 2), run_id="ambiguous", write_run=writer)
            with self.assertRaisesRegex(ValueError, "ACTIVITY_MISMATCH"):
                review_snapshot.open_review_activity(
                    runs, config=cfg, target="opencode/model-b", ticket=ticket,
                    review_sequence=(2, 2), run_id="wrong-risk", risk="high",
                    activity_id="low", write_run=writer)
            with self.assertRaisesRegex(ValueError, "ACTIVITY_MISMATCH"):
                review_snapshot.open_review_activity(
                    runs, config=cfg, target="opencode/model-b",
                    ticket={"repo": "synthetic/repo", "number": 44},
                    review_sequence=(2, 2), run_id="wrong-ticket", risk="low",
                    activity_id="low", write_run=writer)
            chosen = review_snapshot.open_review_activity(
                runs, config=cfg, target="opencode/model-b", ticket=ticket,
                review_sequence=(2, 2), run_id="chosen", risk="low",
                activity_id="low", write_run=writer)
            self.assertEqual(chosen.snapshot["activity_id"], "low")

    def test_snapshot_freeze_after_config_change_a28(self):
        ticket = {"repo": "synthetic/repo", "number": 45}
        cfg_a = seat_config()
        cfg_b = copy.deepcopy(cfg_a)
        cfg_b["roles"]["round1_reviewers"] = ["opencode/model-b", "codex/model-a"]
        del cfg_b["replacement_rules"]["codex/model-a"]["agy/model-a"]
        del cfg_b["agents"]["agy"]["models"]["model-a"]
        with tempfile.TemporaryDirectory() as td:
            runs = Path(td) / "runs"
            writer_a = reviewer_writer(runs, m=1, status="ERROR", active=False)
            review_snapshot.open_review_activity(
                runs, config=cfg_a, target="codex/model-a", ticket=ticket,
                review_sequence=(1, 1), run_id="frozen-chief", activity_id="frozen",
                write_run=writer_a)
            frozen_path = runs / "_review_activities" / "frozen.json"
            frozen_before = json.loads(frozen_path.read_text(encoding="utf-8"))
            reopened = review_snapshot.open_review_activity(
                runs, config=cfg_b, target="agy/model-a", ticket=ticket,
                review_sequence=(1, 1), run_id="replaced", activity_id="frozen",
                replaces_seat="codex/model-a", write_run=reviewer_writer(runs))
            self.assertEqual(
                (reopened.decision.action, reopened.decision.target),
                ("REPLACE", "agy/model-a"),
            )
            frozen = json.loads(frozen_path.read_text(encoding="utf-8"))
            self.assertEqual(frozen["snapshot"], frozen_before["snapshot"])
            fresh = review_snapshot.open_review_activity(
                runs, config=cfg_b,
                ticket={"repo": "synthetic/repo", "number": 46},
                review_sequence=(1, 1), run_id="fresh-chief", activity_id="fresh",
                target="opencode/model-b", write_run=reviewer_writer(runs))
            self.assertEqual(frozen["snapshot"]["ordered_lineup"],
                             cfg_a["roles"]["round1_reviewers"])
            self.assertNotEqual(fresh.snapshot["config_fingerprint"],
                                frozen["snapshot"]["config_fingerprint"])

    def test_concurrent_registration_a32(self):
        import threading

        ticket = {"repo": "synthetic/repo", "number": 47}
        cfg = seat_config()
        with tempfile.TemporaryDirectory() as td:
            runs = Path(td) / "runs"
            writer = reviewer_writer(runs, m=4)
            chief_barrier = threading.Barrier(2)
            chief_results = []

            def chief_race(run_id):
                chief_barrier.wait()
                try:
                    registration = review_snapshot.open_review_activity(
                        runs, config=cfg, target="codex/model-a", ticket=ticket,
                        review_sequence=(1, 4), run_id=run_id, write_run=writer)
                    chief_results.append(("ok", registration.decision.action, run_id))
                except ValueError as exc:
                    chief_results.append(("err", str(exc), run_id))

            threads = [
                threading.Thread(target=chief_race, args=("chief-a",)),
                threading.Thread(target=chief_race, args=("chief-b",)),
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=10)
            self.assertEqual(sum(1 for result in chief_results if result[0] == "ok"), 1)
            self.assertTrue(any(result[0] == "err" and "SEAT_BUSY" in result[1]
                                for result in chief_results))
            path = next((runs / "_review_activities").glob("*.json"))
            activity = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(list(activity["slot_runs"]), ["1"])
            fingerprint = activity["snapshot"]["config_fingerprint"]

            seat_barrier = threading.Barrier(2)
            seat_results = []

            def seat_race(target, run_id, k):
                seat_barrier.wait()
                try:
                    registration = review_snapshot.open_review_activity(
                        runs, config=cfg, target=target, ticket=ticket,
                        review_sequence=(k, 4), run_id=run_id, write_run=writer)
                    seat_results.append(("ok", registration.decision.action, k))
                except ValueError as exc:
                    seat_results.append(("err", str(exc), k))

            threads = [
                threading.Thread(target=seat_race, args=("codex/model-a", "seat-a", 2)),
                threading.Thread(target=seat_race, args=("opencode/model-b", "seat-b", 3)),
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=10)
            self.assertEqual([result[0] for result in seat_results], ["ok", "ok"])
            activity = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(set(activity["slot_runs"]), {"1", "2", "3"})
            self.assertEqual(activity["snapshot"]["config_fingerprint"], fingerprint)

    def test_open_resume_keeps_run_a29(self):
        ticket = {"repo": "synthetic/repo", "number": 49}
        with tempfile.TemporaryDirectory() as td:
            runs = Path(td) / "runs"
            cfg = seat_config()
            writer = reviewer_writer(runs, status="SUCCESS", active=False,
                                     extra={"conversation_id": "cid-resume"})
            review_snapshot.open_review_activity(
                runs, config=cfg, target="codex/model-a", ticket=ticket,
                review_sequence=(1, 1), run_id="resume-run", write_run=writer)
            path = next((runs / "_review_activities").glob("*.json"))
            before = path.read_bytes()
            resumed = review_snapshot.open_review_activity(
                runs, config=cfg, target="codex/model-a", ticket=ticket,
                review_sequence=(1, 1), run_id="resume-run", operation="resume",
                write_run=lambda *_args: self.fail("resume must not write a run"))
            self.assertEqual(resumed.decision.action, "RESUME")
            self.assertEqual(path.read_bytes(), before)

            blocked_writer = reviewer_writer(runs, status="SUCCESS", active=False)
            review_snapshot.open_review_activity(
                runs, config=cfg, target="codex/model-a",
                ticket={"repo": "synthetic/repo", "number": 50},
                review_sequence=(1, 1), run_id="blocked-run", write_run=blocked_writer)
            with self.assertRaisesRegex(ValueError, "REOPEN_DENIED"):
                review_snapshot.open_review_activity(
                    runs, config=cfg, target="codex/model-a",
                    ticket={"repo": "synthetic/repo", "number": 50},
                    review_sequence=(1, 1), run_id="blocked-run", operation="resume",
                    write_run=lambda *_args: self.fail("blocked resume must not write a run"))

    def test_quota_fallback_source_is_not_original_basis(self):
        cfg = agent_config.load_agent_config()
        cfg["replacement_rules"]["codex/gpt-6.2-sol"]["agy/gemini-4-neon-high"] = {
            "allowed": True, "require_basis": True}
        snapshot = review_snapshot.build_review_snapshot(cfg, "high", "quota")
        sol = "codex/gpt-6.2-sol"
        neon = "agy/gemini-4-neon-high"
        sol62 = "codex/gpt-6.1-sol"
        slot = seat_slot(
            sol, neon, "neon-run", activity="quota", basis=sol,
            facts=seat_facts(neon, "neon-run", activity="quota"),
        )
        quota_to_62 = [{
            "from_agent": "agy", "from_model": "gemini-4-neon-high",
            "to_agent": "codex", "to_model": "gpt-6.1-sol",
        }]
        decision = model_policy.decide_review_seat(
            snapshot, slot_key=("quota", 1), slot=slot,
            request=seat_request(sol62, activity="quota", quota=quota_to_62),
        )
        self.assertEqual(
            (decision.action, decision.original_seat, decision.effective_basis),
            ("REPLACE", sol, sol),
        )
        explicit = model_policy.decide_review_seat(
            snapshot, slot_key=("quota", 1), slot=slot,
            request=seat_request(sol62, activity="quota", basis=sol, quota=quota_to_62),
        )
        self.assertEqual((explicit.action, explicit.effective_basis), ("REPLACE", sol))
        with self.assertRaisesRegex(ValueError, "BASIS_MISMATCH"):
            model_policy.decide_review_seat(
                snapshot, slot_key=("quota", 1), slot=slot,
                request=seat_request(sol62, activity="quota", basis=neon),
            )

        slot62 = seat_slot(
            sol, sol62, "six-two", activity="quota", basis=sol,
            facts=seat_facts(sol62, "six-two", activity="quota"),
        )
        quota_62_to_neon = [{
            "from_agent": "codex", "from_model": "gpt-6.2-sol",
            "to_agent": "agy", "to_model": "gemini-4-neon-high",
        }]
        direct_then_quota = model_policy.decide_review_seat(
            snapshot, slot_key=("quota", 1), slot=slot62,
            request=seat_request(neon, activity="quota", quota=quota_62_to_neon),
        )
        self.assertEqual(
            (direct_then_quota.action, direct_then_quota.original_seat,
             direct_then_quota.effective_basis),
            ("REPLACE", sol, sol),
        )
        with self.assertRaisesRegex(ValueError, "BASIS_REQUIRED"):
            model_policy.decide_review_seat(
                snapshot, slot_key=("quota", 1), slot=slot62,
                request=seat_request(neon, activity="quota"),
            )
        irrelevant_quota = [{
            "from_agent": "commandcode", "from_model": "deepseek/deepseek-v4.1-flash",
            "to_agent": "agy", "to_model": "gemini-4-neon-high",
        }]
        with self.assertRaisesRegex(ValueError, "BASIS_REQUIRED"):
            model_policy.decide_review_seat(
                snapshot, slot_key=("quota", 1), slot=slot62,
                request=seat_request(neon, activity="quota", quota=irrelevant_quota),
            )

    def test_legacy_recognition_matches_d1ef239_baseline(self):
        """Differential: pure legacy recognition must equal d1ef239 ship authorization.

        The fixed table was generated by loading
        ``git show d1ef239:skills/coding-compass/scripts/agy_task/ship_review_checks.py``
        in the Temp dir and calling ``is_authorized_reviewer_run(run_data, set(),
        load_agent_config(), lineup)`` for all 896 rows (2 risks, 7 targets,
        8 explicit sources, 8 quota sources). ``agents.json`` is the current
        repository config. This test reads only the checked-in table, never git.
        """
        fixture = json.loads(
            (Path(__file__).resolve().parent / "fixtures" / "legacy_seat_baseline.json")
            .read_text(encoding="utf-8")
        )
        cfg = agent_config.load_agent_config()
        cfg["replacement_rules"]["codex/gpt-6.2-sol"]["agy/gemini-4-neon-high"] = {
            "allowed": True, "require_basis": True}
        snapshots = {
            "high": review_snapshot.build_review_snapshot(cfg, "high", "legacy"),
            "structural": review_snapshot.build_review_snapshot(cfg, "structural", "legacy"),
        }

        def legacy_run_data(target, explicit, quota):
            data = {}
            if target is not None:
                agent, model = target.split("/", 1)
                data["agent"] = agent
                data["model"] = model
            if explicit not in (None, ""):
                data["replaces_seat"] = explicit
            if quota not in (None, ""):
                agent, model = quota.split("/", 1)
                to_agent, to_model = target.split("/", 1) if target else ("", "")
                data["quota_fallbacks"] = [{
                    "from_agent": agent, "from_model": model,
                    "to_agent": to_agent, "to_model": to_model,
                }]
            return data

        rows = fixture["rows"]
        self.assertEqual(len(rows), 896)
        mismatches = []
        for row in rows:
            recognized = model_policy.match_review_seat(
                snapshots[row["risk"]],
                legacy_run_data(row["target"], row["explicit"], row["quota"]),
            )
            if (recognized is not None) != row["authorized"]:
                mismatches.append((row["risk"], row["target"], row["explicit"],
                                   row["quota"], row["authorized"], recognized))
        self.assertEqual(mismatches, [])

        high = snapshots["high"]
        sol = "codex/gpt-6.2-sol"
        eco = "opencode/relay/deepseek-v4.1-flash-eco"
        allowed = (
            ("codex/gpt-6.2-sol", None, None, sol),
            ("agy/gemini-4-neon-high", "codex/gpt-6.2-sol", None, sol),
            (eco, None, sol, "opencode/relay/deepseek-v4.1-flash-1214"),
        )
        for target, explicit, quota, expected in allowed:
            self.assertEqual(
                model_policy.match_review_seat(
                    high, legacy_run_data(target, explicit, quota)),
                expected,
            )
        denied = (
            ("agy/gemini-4-neon-high", None, eco, None),
            ("claude/claude-opus-5-5", None, "codex/gpt-6.2-sol", None),
            ("claude/claude-opus-5-5", None, "opencode/relay/deepseek-v4.1-flash", None),
            (eco, sol, None, None),
        )
        for target, explicit, quota, expected in denied:
            self.assertIsNone(
                model_policy.match_review_seat(
                    high, legacy_run_data(target, explicit, quota)),
                expected,
            )

    def test_legacy_recognize_matches_old_ship_authorization(self):
        from agy_task import ship_review_checks

        cfg = agent_config.load_agent_config()
        snapshot = review_snapshot.build_review_snapshot(cfg, "high", "legacy")
        lineup = cfg["roles"]["round1_reviewers"]
        sol = "codex/gpt-6.2-sol"
        eco = "opencode/relay/deepseek-v4.1-flash-eco"
        old_eco = "opencode/relay/deepseek-v4.1-flash"
        cases = [
            (
                {"agent": "opencode", "model": "relay/deepseek-v4.1-flash-eco",
                 "quota_fallbacks": [{
                     "from_agent": "codex", "from_model": "gpt-6.1-sol",
                     "to_agent": "opencode", "to_model": "relay/deepseek-v4.1-flash-eco",
                 }]},
                "opencode/relay/deepseek-v4.1-flash-1214",
            ),
            (
                {"agent": "codex", "model": "gpt-6.1-sol",
                 "quota_fallbacks": [{
                     "from_agent": "opencode", "from_model": "relay/deepseek-v4.1-flash-eco",
                     "to_agent": "codex", "to_model": "gpt-6.1-sol",
                 }]},
                sol,
            ),
            (
                {"agent": "opencode", "model": "relay/deepseek-v4.1-flash",
                 "quota_fallbacks": [{
                     "from_agent": "opencode", "from_model": "relay/deepseek-v4.1-flash-eco",
                     "to_agent": "opencode", "to_model": "relay/deepseek-v4.1-flash",
                 }]},
                "opencode/relay/deepseek-v4.1-flash-1214",
            ),
        ]
        for run_data, expected in cases:
            recognized = model_policy.match_review_seat(snapshot, run_data)
            authorized, _used_fallback = ship_review_checks.is_authorized_reviewer_run(
                run_data, set(), cfg, lineup)
            self.assertEqual(recognized, expected)
            self.assertTrue(authorized)

    def test_new_format_recognize_requires_snapshot_context(self):
        ticket = {"repo": "synthetic/repo", "number": 60}
        with tempfile.TemporaryDirectory() as td:
            runs = Path(td) / "runs"

            def writer(snapshot, decision):
                write_review_run(
                    runs, decision.run_id, decision.target, snapshot, decision,
                    m=1, extra={"review_snapshot": snapshot},
                )

            registration = review_snapshot.open_review_activity(
                runs, config=self.cfg, target="codex/model-a", ticket=ticket,
                review_sequence=(1, 1), run_id="new-run", write_run=writer)
            run_data = json.loads((runs / "new-run" / "run.json").read_text(encoding="utf-8"))
            run_data.pop("review_snapshot")
            with self.assertRaisesRegex(ValueError, "RUN_RECORD_UNAVAILABLE"):
                model_policy.match_review_seat(registration.snapshot, run_data)
            self.assertEqual(
                model_policy.match_review_seat(
                    registration.snapshot, {"agent": "codex", "model": "model-a"}),
                "codex/model-a",
            )

    def test_callback_dict_must_be_complete_for_finish_binding(self):
        ticket = {"repo": "synthetic/repo", "number": 61}
        with tempfile.TemporaryDirectory() as td:
            runs = Path(td) / "runs"
            writer = reviewer_writer(runs, m=2, active=True)
            review_snapshot.open_review_activity(
                runs, config=self.cfg, target="codex/model-a", ticket=ticket,
                review_sequence=(1, 2), run_id="callback-run", write_run=writer)
            path = next((runs / "_review_activities").glob("*.json"))
            activity = json.loads(path.read_text(encoding="utf-8"))
            activity["slot_runs"]["1"]["status"] = "pending"
            path.write_text(json.dumps(activity), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "RUN_RECORD_UNAVAILABLE"):
                review_snapshot.open_review_activity(
                    runs, config=self.cfg, target="codex/model-a", ticket=ticket,
                    review_sequence=(1, 2), run_id="callback-run",
                    read_run_facts=lambda _run_id: {},
                    write_run=lambda *_args: None)
            activity = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(activity["slot_runs"]["1"]["status"], "pending")

    def test_verify_callback_failure_keeps_original_write_error(self):
        ticket = {"repo": "synthetic/repo", "number": 62}
        with tempfile.TemporaryDirectory() as td:
            runs = Path(td) / "runs"

            def bad_write(_snapshot, _decision):
                raise OSError("write failed before")

            def bad_facts(_run_id):
                raise RuntimeError("facts read failed")

            with self.assertRaisesRegex(OSError, "write failed before"):
                review_snapshot.open_review_activity(
                    runs, config=self.cfg, target="codex/model-a", ticket=ticket,
                    review_sequence=(1, 1), run_id="verify-fail",
                    write_run=bad_write, read_run_facts=bad_facts)
            activity = json.loads(next((runs / "_review_activities").glob("*.json")).read_text(encoding="utf-8"))
            self.assertEqual(activity["slot_runs"], {})
            self.assertEqual(activity["attempts"][-1]["result"], "write_run failed")

    def test_verify_callback_failure_on_success_path_rolls_back(self):
        ticket = {"repo": "synthetic/repo", "number": 63}
        with tempfile.TemporaryDirectory() as td:
            runs = Path(td) / "runs"

            def bad_facts(_run_id):
                raise RuntimeError("facts read failed")

            with self.assertRaisesRegex(ValueError, "RUN_RECORD_UNAVAILABLE"):
                review_snapshot.open_review_activity(
                    runs, config=self.cfg, target="codex/model-a", ticket=ticket,
                    review_sequence=(1, 1), run_id="verify-success",
                    write_run=reviewer_writer(runs), read_run_facts=bad_facts)
            activity = json.loads(next((runs / "_review_activities").glob("*.json")).read_text(encoding="utf-8"))
            self.assertEqual(activity["slot_runs"], {})
            self.assertEqual(activity["attempts"][-1]["result"], "write_run failed")

    def test_recognize_new_checks_attempt_k(self):
        snapshot = review_snapshot.build_review_snapshot(self.cfg, "high", "act")
        attempt = {
            "k": 1, "run_id": "s1", "target": "codex/model-a",
            "original_seat": "codex/model-a", "authority": "ORIGINAL",
            "is_swap": False,
        }
        slot = seat_slot(
            "codex/model-a", "codex/model-a", "other",
            activity="act", k=2, attempts=(attempt,),
        )
        run_data = {
            "agent": "codex", "model": "model-a", "run_id": "s1",
            "model_config_version": 2, "review_activity_id": "act",
            "review_sequence": {"k": 1, "m": 2},
            "task_role": "reviewer",
            "review_config_fingerprint": snapshot["config_fingerprint"],
        }
        with self.assertRaisesRegex(ValueError, "RUN_RECORD_UNAVAILABLE"):
            model_policy.match_review_seat(
                snapshot, run_data, slot_key=("act", 2), slot=slot)
        self.assertEqual(
            model_policy.match_review_seat(
                snapshot, run_data, slot_key=("act", 1),
                slot=seat_slot("codex/model-a", "codex/model-a", "other",
                               activity="act", k=1, attempts=(attempt,)),
            ),
            "codex/model-a",
        )

    def test_registration_errors_have_stable_codes(self):
        ticket = {"repo": "synthetic/repo", "number": 64}
        with tempfile.TemporaryDirectory() as td:
            runs = Path(td) / "runs"
            writer = reviewer_writer(runs, m=2)
            with self.assertRaisesRegex(ValueError, "RUN_RECORD_UNAVAILABLE"):
                review_snapshot.open_review_activity(
                    runs, config=self.cfg, target="codex/model-a", ticket=ticket,
                    review_sequence=(2, 2), run_id="missing-id",
                    activity_id="absent", write_run=writer)
            with self.assertRaisesRegex(ValueError, "RUN_RECORD_UNAVAILABLE"):
                review_snapshot.open_review_activity(
                    runs, config=self.cfg, target="codex/model-a", ticket=ticket,
                    review_sequence=(2, 2), run_id="no-activity", write_run=writer)
            review_snapshot.open_review_activity(
                runs, config=self.cfg, target="codex/model-a", ticket=ticket,
                review_sequence=(1, 2), run_id="fixed", activity_id="fixed",
                write_run=writer)
            path = runs / "_review_activities" / "fixed.json"
            activity = json.loads(path.read_text(encoding="utf-8"))
            activity["snapshot"]["activity_id"] = "other"
            path.write_text(json.dumps(activity), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "ACTIVITY_MISMATCH"):
                review_snapshot.open_review_activity(
                    runs, config=self.cfg, target="codex/model-a", ticket=ticket,
                    review_sequence=(1, 2), run_id="mismatch",
                    activity_id="fixed", write_run=writer)

    def test_late_result_does_not_reclaim_binding_a34(self):
        ticket = {"repo": "synthetic/repo", "number": 48}
        with tempfile.TemporaryDirectory() as td:
            runs = Path(td) / "runs"
            failed = review_snapshot.open_review_activity(
                runs, config=seat_config(), target="codex/model-a", ticket=ticket,
                review_sequence=(1, 1), run_id="old-fail", write_run=reviewer_writer(
                    runs, status="ERROR", active=False, verdict="FAIL"))
            self.assertEqual(failed.decision.action, "OPEN")
            passed = review_snapshot.open_review_activity(
                runs, config=seat_config(), target="codex/model-b", ticket=ticket,
                review_sequence=(1, 1), run_id="new-pass", write_run=reviewer_writer(
                    runs, status="SUCCESS", active=False, verdict="PASS"))
            self.assertEqual(passed.decision.action, "REPLACE")
            path = next((runs / "_review_activities").glob("*.json"))
            activity = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(activity["slot_runs"]["1"]["run_id"], "new-pass")
            self.assertEqual(activity["attempts"][0]["run_id"], "old-fail")
            old_record = runs / "old-fail" / "run.json"
            old = json.loads(old_record.read_text(encoding="utf-8"))
            old["latest_status"] = "SUCCESS"
            old_record.write_text(json.dumps(old), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "REOPEN_DENIED"):
                review_snapshot.open_review_activity(
                    runs, config=seat_config(), target="codex/model-b", ticket=ticket,
                    review_sequence=(1, 1), run_id="late-new",
                    write_run=reviewer_writer(runs))
            activity = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(activity["slot_runs"]["1"]["run_id"], "new-pass")
            self.assertEqual(activity["attempts"][0]["run_id"], "old-fail")
            self.assertEqual(old["verdict"], "FAIL")

def seat_config():
    cfg = build_model_config()
    extra = copy.deepcopy(cfg["agents"]["codex"]["models"]["model-b"])
    extra["role"] = "unpermitted strong"
    extra["review_identity"] = "codex/x"
    cfg["agents"]["codex"]["models"]["model-x"] = extra
    opus = copy.deepcopy(cfg["agents"]["codex"]["models"]["model-b"])
    opus["role"] = "strong opus-like"
    opus["review_identity"] = "claude/strong"
    cfg["agents"]["claude"] = {
        "command": "claude",
        "default_model": "model-c",
        "max_parallel": 4,
        "models": {"model-c": opus},
    }
    cfg["replacement_rules"]["codex/model-a"]["claude/model-c"] = {
        "allowed": True, "require_basis": True,
    }
    cfg["replacement_rules"]["agy/model-a"]["claude/model-c"] = {
        "allowed": True, "require_basis": True,
    }
    return cfg


def seat_request(target, *, operation="register", run_id="run-new", basis=None,
                 activity="act", k=1, m=1, task_role="reviewer", quota=None):
    return model_policy.ReviewSeatRequest(
        operation=operation,
        target=target,
        run_id=run_id,
        explicit_basis=basis,
        quota_fallbacks=quota,
        activity_id=activity,
        k=k,
        m=m,
        task_role=task_role,
    )


def seat_facts(target, run_id, *, status="ERROR", active=False, activity="act",
               k=1, m=1, task_role="reviewer", record="complete",
               resume_allowed=None, verdict=None, session=None):
    return model_policy.ReviewRunFacts(
        initial_record=record,
        target=target,
        run_id=run_id,
        activity_id=activity,
        k=k,
        m=m,
        task_role=task_role,
        latest_status=status,
        verdict=verdict,
        active=active,
        resume_allowed=resume_allowed,
        session=session,
    )


def seat_slot(original, current, run_id, *, activity="act", k=1, state="bound",
              basis=None, authority=None, facts=None, task_role="reviewer",
              attempts=()):
    return model_policy.ReviewSlotState(
        activity_id=activity,
        k=k,
        task_role=task_role,
        original_seat=original,
        current_target=current,
        current_run_id=run_id,
        binding_state=state,
        saved_basis=basis,
        saved_authority=authority,
        attempts=tuple(attempts),
        run=facts,
    )


if __name__ == "__main__":
    unittest.main()
