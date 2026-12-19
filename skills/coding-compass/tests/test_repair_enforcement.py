"""Tests for 3-layer repair-phase enforcement: reminders, heavy-runner gate, zero pytest injection."""

import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

from agy_task import build_parser, heavy_job
from agy_task.agent_config import load_agent_config, validate_agent_config
from agy_task.commands import full_suite_cmd, heavy_job_cmd
from agy_task.compass_config import load_compass_config_value
from agy_task.repair_clock import resolve_ticket_phase
from agy_task.repair_guard import (
    RepairPhaseRefusal,
    append_repair_reminder,
    enforce_heavy_repair_gate,
    load_repair_enforcement_config,
)
from agy_task.self_check import load_self_check_rules
from agy_task.ship_review_checks import check_reviews

LINK = {"repo": "owner/repo", "number": 266}
CONFIG_BASELINE = Path(__file__).resolve().parent / "fixtures" / "project_compat" / "config-baseline.json"


def _config_fixture() -> dict:
    return json.loads(CONFIG_BASELINE.read_text(encoding="utf-8"))


def _fixture_entry(entry_id: str) -> dict:
    return next(entry for entry in _config_fixture()["entries"] if entry["id"] == entry_id)


def _write_fixture_files(base: Path, entry: dict) -> None:
    base.mkdir(parents=True, exist_ok=True)
    for name, text in entry["files"].items():
        if text is not None:
            (base / name).write_text(text, encoding="utf-8")


def _fixture_call(entry: dict, entry_point: str) -> dict:
    return next(call for call in entry["calls"] if call[0] == entry_point)[2]


def _write_turn_run(runs_dir: Path, run_id: str, group: str, agent: str, model: str, turns: list[tuple], *, latest_status="SUCCESS", cwd: Path | None = None) -> None:
    run_dir = runs_dir / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    run_payload = {"group": group, "agent": agent, "model": model, "latest_status": latest_status, "ticket_links": [LINK]}
    if cwd is not None:
        run_payload["cwd"] = str(cwd)
    (run_dir / "run.json").write_text(json.dumps(run_payload), encoding="utf-8")
    for idx, (started, ended, resp, status) in enumerate(turns, 1):
        tdir = run_dir / "turns" / f"{idx:03d}"
        tdir.mkdir(parents=True, exist_ok=True)
        res = {"started_at": started, "ended_at": ended, "response": resp, "status": status, "head_sha": "a" * 40}
        (tdir / "result.json").write_text(json.dumps(res), encoding="utf-8")
        (run_dir / "result.json").write_text(json.dumps(res), encoding="utf-8")


def _find_pytest_python() -> str | None:
    if importlib.util.find_spec("pytest") is not None:
        return sys.executable
    repo_root = Path(__file__).resolve().parents[3]
    for cand in (repo_root / ".venv" / "bin" / "python", repo_root / ".venv" / "Scripts" / "python.exe"):
        if cand.is_file():
            res = subprocess.run([str(cand), "-c", "import pytest"], capture_output=True)
            if res.returncode == 0:
                return str(cand)
    return None


def _init_git_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(path), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(path), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(path), "config", "user.name", "Test"], check=True)
    (path / "app.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(path), "add", "."], check=True)
    subprocess.run(["git", "-C", str(path), "commit", "-q", "-m", "init"], check=True)


class TestRepairEnforcement(unittest.TestCase):
    def setUp(self) -> None:
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.root = Path(holder.name)
        self.runs = self.root / "runs"
        self.runs.mkdir()

    def test_agents_config_enforcement_and_pyproject_override(self) -> None:
        cfg = load_agent_config()
        self.assertEqual(cfg["repair_enforcement"]["long_test_seconds"], 120)
        self.assertNotIn("blocked_markers", cfg["repair_enforcement"])

        bad = json.loads(json.dumps(cfg))
        bad["repair_enforcement"]["long_test_seconds"] = 0
        self.assertTrue(any("long_test_seconds" in e for e in validate_agent_config(bad)))

        (self.root / "pyproject.toml").write_text(
            '[tool.coding-compass]\nlong_test_seconds = 300\nsrc_net_warn_lines = 80\n',
            encoding="utf-8",
        )
        sub = self.root / "pkg" / "sub"
        sub.mkdir(parents=True)
        merged = load_repair_enforcement_config(sub)
        self.assertEqual(merged["long_test_seconds"], 300)
        self.assertEqual(merged["src_net_warn_lines"], 80)

    def test_phase_transitions_and_fallback_reviewers(self) -> None:
        self.assertIsNone(resolve_ticket_phase(self.runs, [LINK]))
        _write_turn_run(self.runs, "r1", "review", "agy", "gemini-4-neon-high", [
            ("2026-11-15T10:10:00+00:00", "2026-11-15T10:12:00+00:00", "VERDICT: FAIL", "SUCCESS"),
        ])
        self.assertEqual(resolve_ticket_phase(self.runs, [LINK]), "repair")

        # Non-formal reviewer PASS keeps repair.
        _write_turn_run(self.runs, "r2", "review", "agy", "sonnet-4-6-thinking", [
            ("2026-11-15T10:20:00+00:00", "2026-11-15T10:22:00+00:00", "VERDICT: PASS", "SUCCESS"),
        ])
        self.assertEqual(resolve_ticket_phase(self.runs, [LINK]), "repair")

        # Authorized fallback reviewer PASS unlocks post-pass; subsequent formal BLOCK returns to repair.
        cfg = load_agent_config()
        rev_agent, rev_model = cfg["roles"]["reviewer"].split("/", 1)
        _write_turn_run(self.runs, "r3_err", "review", rev_agent, rev_model, [
            ("2026-11-15T10:25:00+00:00", "2026-11-15T10:26:00+00:00", "VERDICT: BLOCK", "ERROR"),
        ], latest_status="ERROR")
        _write_turn_run(self.runs, "r4_fb", "review", "agy", "gemini-4-neon-high", [
            ("2026-11-15T10:30:00+00:00", "2026-11-15T10:32:00+00:00", "VERDICT: PASS", "SUCCESS"),
        ])
        cfg["repair_policy"]["formal_reviewer_fixed"] = False
        cfg["roles"]["round1_reviewers"] = [cfg["roles"]["reviewer"]]
        cfg["roles"]["fallback_reviewers"] = ["agy/gemini-4-neon-high"]
        legacy = cfg["legacy_review_policy"]
        legacy["formal_reviewer_fixed"] = False
        legacy["risk_tiers"] = {
            tier: [cfg["roles"]["reviewer"]]
            for tier in ("high", "medium", "low", "structural")
        }
        legacy["fallback_reviewers"] = ["agy/gemini-4-neon-high"]
        legacy["seat_fallbacks"] = {}
        with patch("agy_task.agent_config.load_agent_config", return_value=cfg), patch("agy_task.repair_clock.load_agent_config", return_value=cfg):
            self.assertEqual(check_reviews(self.runs, ["r3_err", "r4_fb"]), (True, ""))
            self.assertEqual(resolve_ticket_phase(self.runs, [LINK]), "post-pass")
            _write_turn_run(self.runs, "r5_blk", "review", rev_agent, rev_model, [
                ("2026-11-15T10:40:00+00:00", "2026-11-15T10:42:00+00:00", "VERDICT: BLOCK", "SUCCESS"),
            ])
            self.assertEqual(resolve_ticket_phase(self.runs, [LINK]), "repair")

    def test_heavy_gate_blocks_repair_allows_override_and_passes_post_pass_and_normal(self) -> None:
        wt = self.root / "wt"
        _init_git_repo(wt)

        # No FAIL history -> normal dispatch reminder unchanged & gate allows cleanly.
        self.assertEqual(append_repair_reminder("hello", self.runs, [LINK], "worker", wt), "hello")
        self.assertIsNone(enforce_heavy_repair_gate(entry="full-suite", cwd=wt, command="pytest -q", runs_dir=self.runs))

        # Write FAIL matched by worktree cwd -> gate reads disk phase cleanly (even with misleading env).
        _write_turn_run(self.runs, "w1", "worker", "agy", "gemini-4-hydrogen-high", [], cwd=wt)
        _write_turn_run(self.runs, "r1", "review", "agy", "gemini-4-neon-high", [
            ("2026-11-15T10:10:00+00:00", "2026-11-15T10:12:00+00:00", "VERDICT: FAIL", "SUCCESS"),
        ])
        with patch.dict(os.environ, {"COMPASS_PHASE": "post-pass"}, clear=False):
            with self.assertRaises(RepairPhaseRefusal) as ctx:
                enforce_heavy_repair_gate(entry="heavy-job", cwd=wt, command="pytest -q", runs_dir=self.runs)
        self.assertIn("修复轮只跑改到的测试；大批测试等正式 PASS 后", str(ctx.exception))

        # CLI full-suite and heavy-job both refuse with exit code 4 before leasing or launching.
        parser = build_parser()
        err_fs = io.StringIO()
        with contextlib.redirect_stderr(err_fs), patch("agy_task.commands.full_suite_cmd.HeavyLease") as lease_cls:
            with self.assertRaises(SystemExit) as sysex:
                full_suite_cmd.run(parser.parse_args(["full-suite", "--cwd", str(wt), "--runs-dir", str(self.runs), "--cmd", "pytest -q"]))
        self.assertEqual(sysex.exception.code, 4)
        self.assertIn("修复轮只跑改到的测试；大批测试等正式 PASS 后", err_fs.getvalue())
        lease_cls.assert_not_called()

        err_hj = io.StringIO()
        with contextlib.redirect_stderr(err_hj), patch("agy_task.heavy_job.HeavyLease") as lease_cls, patch("pathlib.Path.cwd", return_value=wt):
            with self.assertRaises(SystemExit) as sysex2:
                heavy_job_cmd.run(parser.parse_args(["heavy-job", "run", "--purpose", "smoke", "--runs-dir", str(self.runs), "--", "pytest", "-q"]))
        self.assertEqual(sysex2.exception.code, 4)
        self.assertIn("--allow-in-repair", err_hj.getvalue())
        lease_cls.assert_not_called()

        # Explicit --allow-in-repair proceeds and records override in runs_dir and matched run_dir.
        class _FakeLease:
            token = "tok1"
            def __init__(self, *a, **k): pass
            def __enter__(self): return self
            def __exit__(self, *a): pass
            def child_env(self): return {**os.environ, heavy_job.LEASE_ENV: "tok1"}

        with patch("agy_task.heavy_job.HeavyLease", _FakeLease), patch("agy_task.heavy_job_posix.supervise", return_value=0) as sup:
            code = heavy_job.run_heavy(["pytest", "-q"], purpose="smoke", cwd=wt, allow_in_repair=True, runs_dir=self.runs)
        self.assertEqual(code, 0)
        sup.assert_called_once()
        self.assertTrue((self.runs / "repair_overrides.jsonl").is_file())
        self.assertTrue((self.runs / "w1" / "repair_overrides.jsonl").is_file())

        # Explicit --allow-in-repair fails clearly without launching if override log cannot be written.
        orig_open = Path.open
        def deny_audit(self_path, *a, **kw):
            if self_path.name == "repair_overrides.jsonl":
                raise PermissionError("read-only runs dir")
            return orig_open(self_path, *a, **kw)

        err_perm = io.StringIO()
        with patch.object(Path, "open", deny_audit), patch("agy_task.heavy_job.HeavyLease") as lease_cls, contextlib.redirect_stderr(err_perm):
            with self.assertRaises(RepairPhaseRefusal) as perm_ctx:
                enforce_heavy_repair_gate(entry="heavy-job", cwd=wt, command="pytest -q", allow_in_repair=True, runs_dir=self.runs)
        self.assertIn("无法写入修复期放行记录", str(perm_ctx.exception))
        self.assertNotIn("已放行并记录", err_perm.getvalue())
        lease_cls.assert_not_called()

        # Different worktree does NOT inherit parent AGY_TASK_RUN_ID from repair worktree; same worktree/subdir does.
        other_wt = self.root / "other_wt"
        _init_git_repo(other_wt)
        sub_wt = wt / "subpkg"
        sub_wt.mkdir()
        with patch.dict(os.environ, {"AGY_TASK_RUN_ID": "w1"}, clear=False):
            self.assertIsNone(enforce_heavy_repair_gate(entry="full-suite", cwd=other_wt, command="pytest -q", runs_dir=self.runs))
            with self.assertRaises(RepairPhaseRefusal):
                enforce_heavy_repair_gate(entry="full-suite", cwd=sub_wt, command="pytest -q", runs_dir=self.runs)

        # Formal PASS -> post-pass allows full-suite / heavy-job without --allow-in-repair.
        _write_turn_run(self.runs, "r2", "review", "agy", "gemini-4-neon-high", [
            ("2026-11-15T10:30:00+00:00", "2026-11-15T10:32:00+00:00", "VERDICT: PASS", "SUCCESS"),
        ])
        self.assertEqual(enforce_heavy_repair_gate(entry="full-suite", cwd=wt, command="pytest -q", runs_dir=self.runs), "post-pass")

    def test_fixture_standalone_priority_and_empty_list(self) -> None:
        for entry_id, key, expected in (
            ("standalone_file", "long_test_seconds", (17, ".coding-compass.toml", None)),
            ("both_same_key", "long_test_seconds", (42, "pyproject.toml", None)),
            ("empty_list", "test_command_patterns", ([], "pyproject.toml", None)),
        ):
            tree = self.root / f"fixture_{entry_id}"
            _write_fixture_files(tree, _fixture_entry(entry_id))
            self.assertEqual(load_compass_config_value(tree, key), expected)
        self.assertEqual(load_repair_enforcement_config(self.root / "fixture_standalone_file")["long_test_seconds"], 17)
        self.assertEqual(load_repair_enforcement_config(self.root / "fixture_both_same_key")["long_test_seconds"], 42)
        self.assertEqual(load_self_check_rules(self.root / "fixture_empty_list"), ([], None))
        self.assertEqual(load_repair_enforcement_config(), load_agent_config()["repair_enforcement"])

    def test_fixture_missing_key_falls_back_to_standalone(self) -> None:
        tree = self.root / "fixture_pyproject_missing_key"
        tree.mkdir()
        (tree / "pyproject.toml").write_text('[tool.coding-compass]\nsrc_net_warn_lines = 80\n', encoding="utf-8")
        (tree / ".coding-compass.toml").write_text("long_test_seconds = 23\n", encoding="utf-8")
        self.assertEqual(load_compass_config_value(tree, "long_test_seconds"), (23, ".coding-compass.toml", None))

    def test_fixture_subdir_roots(self) -> None:
        for entry_id, parts, git in (
            ("subdir_git_root", ("pkg", "sub"), True),
            ("subdir_non_git_ancestor", ("inner", "deep"), False),
        ):
            entry = _fixture_entry(entry_id)
            tree = self.root / f"fixture_{entry_id}"
            _write_fixture_files(tree, entry)
            if git:
                _init_git_repo(tree)
            child = tree.joinpath(*parts)
            child.mkdir(parents=True, exist_ok=True)
            expected = _fixture_call(entry, "load_repair_enforcement_config")["long_test_seconds"]
            self.assertEqual(load_compass_config_value(child, "long_test_seconds")[0], expected)
            self.assertEqual(load_repair_enforcement_config(child)["long_test_seconds"], expected)

    def test_sample_shape_fixture_preserves_existing_readers(self) -> None:
        entry = _fixture_entry("sample_shape")
        tree = self.root / "fixture_sample_shape"
        _write_fixture_files(tree, entry)
        for call in entry["calls"]:
            if call[0] == "load_compass_config_value":
                self.assertEqual(
                    load_compass_config_value(tree, call[1]["key"]),
                    tuple(call[2][field] for field in ("value", "source", "error")),
                )
            elif call[0] == "load_repair_enforcement_config":
                merged = load_repair_enforcement_config(tree)
                self.assertEqual({key: merged[key] for key in call[2]}, call[2])
        self.assertEqual(load_self_check_rules(tree), (_fixture_call(entry, "load_self_check_rules")["rules"], None))

    def test_bad_project_config_refuses_with_source_instead_of_defaults(self) -> None:
        cases = (
            ("invalid_toml", "Refusal: Invalid pyproject.toml when loading long_test_seconds:"),
            ("malformed_section_shape", "Refusal: Invalid [tool.coding-compass] in pyproject.toml when loading long_test_seconds:"),
        )
        for entry_id, prefix in cases:
            tree = self.root / f"fixture_{entry_id}"
            _write_fixture_files(tree, _fixture_entry(entry_id))
            value, source, err = load_compass_config_value(tree, "long_test_seconds")
            self.assertIsNone(value)
            self.assertEqual(source, "pyproject.toml")
            self.assertTrue((err or "").startswith(prefix))
            with self.assertRaises(ValueError) as raised:
                load_repair_enforcement_config(tree)
            self.assertIn("long_test_seconds", str(raised.exception))
        nested = self.root / "fixture_nested_dotfile"
        nested.mkdir()
        (nested / ".coding-compass.toml").write_text('[tool.coding-compass]\nlong_test_seconds = 17\n', encoding="utf-8")
        value, source, err = load_compass_config_value(nested, "long_test_seconds")
        self.assertIsNone(value)
        self.assertEqual(source, ".coding-compass.toml")
        self.assertIn("top level", err or "")

    def test_zero_pytest_injection_on_fake_project(self) -> None:
        py = _find_pytest_python()
        if not py:
            self.skipTest("pytest is not installed in current Python environment or repo .venv")
        proj = self.root / "proj"
        (proj / "src").mkdir(parents=True)
        (proj / "src" / "app_mod.py").write_text("VALUE = 7\n", encoding="utf-8")
        (proj / "test_app.py").write_text("import app_mod\ndef test_ok():\n    assert app_mod.VALUE == 7\n", encoding="utf-8")
        env = {k: v for k, v in os.environ.items() if not k.startswith(("COMPASS_", "PYTEST_"))}
        env["PYTHONPATH"] = "src"
        res = subprocess.run([py, "-m", "pytest", "-q"], cwd=proj, env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)


if __name__ == "__main__":
    unittest.main()
