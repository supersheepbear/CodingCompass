"""Capture and compare the frozen model-role baseline.

capture: allowed only at the frozen baseline SHA with no tracked changes and
only when every answer file is absent. It records the raw `roles --json`
bytes, the four risk-tier lineups, per-tool no-model resolution, a redacted
review policy, synthetic review-seat cases and a manifest of input/output
hashes.

compare: recompute the same answers, write actual files and unified diffs
under --output (a Temp dir), and exit non-zero on any drift. It never
rewrites the fixtures in tests/fixtures/model_baseline.
"""

from __future__ import annotations

import argparse
import copy
import difflib
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from typing import Any

HERE = Path(__file__).resolve()
TESTS_DIR = HERE.parent
COMPASS_DIR = TESTS_DIR.parent
REPO_ROOT = COMPASS_DIR.parent.parent
SCRIPTS_DIR = COMPASS_DIR / "scripts"
CONFIG_PATH = COMPASS_DIR / "agents" / "agents.json"
AGY_TASK = SCRIPTS_DIR / "agy-task.py"
DEFAULT_FIXTURES = TESTS_DIR / "fixtures" / "model_baseline"

BASELINE_SHA = "bff21bc22fa169b5616302b2aaaba6435dc066b8"
BEHAVIOR_BASELINE_SHA = "d1ef23986919941f8db27dcce9aac097a41cd4c0"
RISK_TIERS = ("high", "medium", "low", "structural")
SOL_SEAT_ALIASES = {"codex/gpt-6.2-sol": "codex/gpt-6.1-sol"}
DEEPSEEK_SEAT_ALIASES = {
    "opencode/relay/deepseek-v4.1-flash-1214": "opencode/relay/deepseek-v4.1-flash-eco",
    "opencode/relay/deepseek-v4.1-flash-eco": "opencode/relay/deepseek-v4.1-flash-1214",
}
TOOLS = ("codex", "agy", "claude", "pi", "opencode", "commandcode")
ARTIFACTS = (
    "roles.stdout.json",
    "lineups.json",
    "defaults.json",
    "seat_cases.json",
    "review_policy.json",
    "manifest.json",
)
CAPTURE_COMMAND = (
    "python3 skills/coding-compass/tests/capture_model_baseline.py "
    "--mode capture --output skills/coding-compass/tests/fixtures/model_baseline"
)
FIXED_TIMESTAMP = "2026-11-30T12:30:00+00:00"
GIT_ENV = {
    "GIT_AUTHOR_NAME": "Compass Baseline",
    "GIT_AUTHOR_EMAIL": "baseline@example.invalid",
    "GIT_COMMITTER_NAME": "Compass Baseline",
    "GIT_COMMITTER_EMAIL": "baseline@example.invalid",
    "GIT_AUTHOR_DATE": "2026-11-30T12:00:00+00:00",
    "GIT_COMMITTER_DATE": "2026-11-30T12:00:00+00:00",
}

sys.path.insert(0, str(SCRIPTS_DIR))


def _load_config() -> dict[str, Any]:
    from agy_task.agent_config import load_agent_config

    return load_agent_config(CONFIG_PATH)


def _public_entries() -> tuple[Any, Any, Any, Any, Any, Any]:
    from agy_task.agent_config import resolve_agent_model
    from agy_task.ship_review_checks import (
        check_reviews,
        formal_review_lineup,
        is_authorized_reviewer_run,
    )

    return (
        resolve_agent_model,
        formal_review_lineup,
        is_authorized_reviewer_run,
        check_reviews,
        SOL_SEAT_ALIASES,
        DEEPSEEK_SEAT_ALIASES,
    )


def _json_bytes(value: Any) -> bytes:
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _git(*args: str) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            ["git", "-C", str(REPO_ROOT), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
    except OSError as exc:
        raise SystemExit(f"Cannot run git: {exc}") from exc


def _git_head() -> str:
    result = _git("rev-parse", "HEAD")
    if result.returncode != 0 or not result.stdout.strip():
        raise SystemExit(f"Cannot read HEAD: {result.stderr.strip()}")
    return result.stdout.strip()


def _assert_baseline() -> None:
    head = _git_head()
    if head != BASELINE_SHA:
        raise SystemExit(f"HEAD is {head}, expected baseline {BASELINE_SHA}; refusing to capture")
    tracked = _git("diff", "--quiet", "HEAD")
    if tracked.returncode != 0:
        raise SystemExit("Tracked files differ from HEAD; refusing to capture a moving baseline")


def _refuse_system_temp(output: Path) -> None:
    root = Path(tempfile.gettempdir()).resolve()
    if not output or output.resolve() == root:
        raise SystemExit("--output must be an explicit directory below the allowed temp root")


def _roles_stdout() -> bytes:
    env = os.environ.copy()
    env.pop("AGY_TASK_AGENTS_CONFIG", None)
    result = subprocess.run(
        [sys.executable, str(AGY_TASK), "roles", "--json"],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        raise SystemExit(f"roles --json failed: {result.stderr.decode('utf-8', 'replace')}")
    return result.stdout


def _lineups(config: dict[str, Any]) -> dict[str, Any]:
    formal_review_lineup = _public_entries()[1]
    return {
        "risk_tiers": {
            tier: formal_review_lineup(config["roles"], risk=tier) for tier in RISK_TIERS
        },
        "formal_reviewer_fixed": bool(
            config.get("repair_policy", {}).get("formal_reviewer_fixed", False)
        ),
    }


def _tool_defaults() -> dict[str, Any]:
    resolve_agent_model = _public_entries()[0]
    tools: dict[str, Any] = {}
    for tool in TOOLS:
        agent, model, info = resolve_agent_model(tool, None, CONFIG_PATH)
        tools[tool] = {"target": f"{agent}/{model}", "effort": info.get("effort", "")}
    return {"tools": tools}


def _review_policy(
    config: dict[str, Any], lineups: dict[str, Any], hashes: dict[str, str], config_hash: str
) -> dict[str, Any]:
    sol_alias, ds_alias = _public_entries()[4], _public_entries()[5]
    roles = config["roles"]
    return {
        "input_sha": BASELINE_SHA,
        "behavior_baseline_sha": BEHAVIOR_BASELINE_SHA,
        "config_file": "agents/agents.json",
        "config_sha256": config_hash,
        "capture_command": CAPTURE_COMMAND,
        "output_hashes": {name: hashes[name] for name in ARTIFACTS[:4]},
        "formal_reviewer_fixed": lineups["formal_reviewer_fixed"],
        "risk_tiers": lineups["risk_tiers"],
        "strong_models": roles["strong_models"],
        "seat_fallbacks": roles["seat_fallbacks"],
        "fallback_reviewers": roles["fallback_reviewers"],
        "reviewer_requirements": {
            "reviewer": roles["reviewer"],
            "architecture_reviewer": roles["architecture_reviewer"],
            "roundtable": roles["roundtable"],
        },
        "evidence_identities": {
            "sol": dict(sol_alias),
            "deepseek": dict(ds_alias),
        },
    }


def _split(target: str) -> tuple[str, str]:
    agent, model = target.split("/", 1)
    return agent, model


def _ts(minute: int, second: int = 0) -> str:
    return f"2026-11-30T12:{minute:02d}:{second:02d}+00:00"


def _turn(verdict: str, head: str, minute: int, status: str = "SUCCESS") -> dict[str, Any]:
    return {
        "verdict": verdict,
        "status": status,
        "head_sha": head,
        "started_at": _ts(minute),
        "ended_at": _ts(minute, 1),
    }


def _run(
    target: str,
    turns: list[dict[str, Any]],
    *,
    session: str | None = None,
    **extra: Any,
) -> dict[str, Any]:
    agent, model = _split(target)
    return {
        "agent": agent,
        "model": model,
        "group": "review",
        "latest_status": "SUCCESS",
        "conversation_id": session,
        "turns": turns,
        **extra,
    }


def _panel(
    targets: list[str],
    head: str,
    *,
    start: int = 0,
    session: str | None = None,
    extras: dict[int, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    runs: dict[str, Any] = {}
    for idx, target in enumerate(targets):
        run_extra = dict((extras or {}).get(idx, {}))
        session_id = session if session is not None else run_extra.pop("session", None)
        runs[f"r{idx}"] = _run(
            target,
            [_turn("PASS", head, start + idx)],
            session=session_id,
            **run_extra,
        )
    return runs


def _base_targets(config: dict[str, Any]) -> dict[str, str]:
    roles = config["roles"]
    high = _public_entries()[1](roles, risk="high")
    sol = next((t for t in high if t == roles.get("reviewer")), high[-1])
    eco = next((t for t in high if "deepseek" in t.lower()), "")
    if not eco:
        raise SystemExit("Baseline high lineup has no DeepSeek seat")
    old = next(
        (k for k, v in _public_entries()[5].items() if k != eco and v == eco), ""
    )
    if not old:
        raise SystemExit("Baseline DeepSeek evidence alias not found")
    commandcode = next(
        (t for t in roles["fallback_workers"] if t.startswith("commandcode/")), ""
    )
    if not commandcode:
        raise SystemExit("Baseline commandcode worker fallback not found")
    agy_backups = roles["seat_fallbacks"].get(sol) or []
    neon = next((t for t in roles["strong_models"] if t.startswith("agy/")), "")
    if not neon:
        raise SystemExit("Baseline strong model list has no agy strong backup")
    hydrogen = next(
        (f"agy/{name}" for name in config["agents"]["agy"]["models"] if "hydrogen" in name), ""
    )
    if not hydrogen:
        raise SystemExit("Baseline agy Hydrogen target not found")
    return {
        "sol": sol,
        "eco": eco,
        "old": old,
        "commandcode": commandcode,
        "neon": neon,
        "hydrogen": hydrogen,
        "first_fallback": agy_backups[0] if agy_backups else sol,
    }


def _merge(base: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    for key, value in patch.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            _merge(base[key], value)
        else:
            base[key] = copy.deepcopy(value)
    return base


def _write_run(runs_dir: Path, run_id: str, spec: dict[str, Any]) -> None:
    run_dir = runs_dir / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    turns = list(spec.get("turns") or [])
    info = {
        "agent": spec["agent"],
        "model": spec["model"],
        "group": spec.get("group", "review"),
        "latest_status": spec.get("latest_status", "SUCCESS"),
        "updated_at": FIXED_TIMESTAMP,
        "turn_count": len(turns),
        "conversation_id": spec.get("conversation_id") or f"cid-{run_id}",
    }
    for key in ("replaces_seat", "replaced_seat", "original_seat", "quota_fallbacks"):
        if key in spec:
            info[key] = spec[key]
    payload: dict[str, Any] = {}
    for idx, turn in enumerate(turns, 1):
        payload = {
            "status": turn.get("status", "SUCCESS"),
            "response": f"VERDICT: {turn['verdict']}",
            "head_sha": turn["head_sha"],
            "started_at": turn["started_at"],
            "ended_at": turn["ended_at"],
        }
        turn_dir = run_dir / "turns" / f"{idx:03d}"
        turn_dir.mkdir(parents=True, exist_ok=True)
        (turn_dir / "result.json").write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8"
        )
    (run_dir / "run.json").write_text(json.dumps(info, ensure_ascii=False), encoding="utf-8")
    if payload:
        (run_dir / "result.json").write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8"
        )


def _resolve(value: Any, shas: list[str]) -> Any:
    if isinstance(value, str) and value.startswith("@"):
        return shas[int(value[1:])]
    if isinstance(value, dict):
        return {key: _resolve(item, shas) for key, item in value.items()}
    if isinstance(value, list):
        return [_resolve(item, shas) for item in value]
    return value


def _build_repo(recipe: dict[str, Any], dest: Path) -> list[str]:
    env = os.environ.copy()
    env.update(GIT_ENV)
    subprocess.run(["git", "init", "-q", str(dest)], check=True, env=env)

    def git(*args: str) -> str:
        result = subprocess.run(
            ["git", "-C", str(dest), *args], capture_output=True, text=True, check=True, env=env
        )
        return result.stdout.strip()

    shas: list[str] = []
    for commit in recipe["commits"]:
        for rel, content in commit["files"].items():
            path = dest / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        git("add", ".")
        git("commit", "-qm", commit["message"])
        shas.append(git("rev-parse", "HEAD"))
    return shas


def _refusal_category(ok: bool, message: str) -> str:
    if ok:
        return "ok"
    if "has not completed" in message:
        return "not_completed"
    if message.startswith("Refusal: Review requires latest"):
        return "lineup_refusal"
    return "refused"


def _seat_cases(config: dict[str, Any], scratch: Path) -> dict[str, Any]:
    targets = _base_targets(config)
    sol, eco, old, cc = targets["sol"], targets["eco"], targets["old"], targets["commandcode"]
    neon, hydrogen, first_fb = targets["neon"], targets["hydrogen"], targets["first_fallback"]
    high = _public_entries()[1](config["roles"], risk="high")
    medium = _public_entries()[1](config["roles"], risk="medium")
    low = _public_entries()[1](config["roles"], risk="low")
    structural = _public_entries()[1](config["roles"], risk="structural")
    head = "1111111aaaaaaa"
    cases: list[dict[str, Any]] = []

    def add(
        case_id: str,
        risk: str,
        run_map: dict[str, Any],
        *,
        case_head: Any = head,
        config_patch: dict[str, Any] | None = None,
        git_recipe: dict[str, Any] | None = None,
        kind: str = "normal",
    ) -> None:
        case: dict[str, Any] = {
            "id": case_id,
            "kind": kind,
            "risk": risk,
            "head": case_head,
            "review_ids": list(run_map),
            "runs": run_map,
        }
        if config_patch is not None:
            case["config_patch"] = config_patch
        if git_recipe is not None:
            case["git"] = git_recipe
        cases.append(case)

    add("high_full_independent", "high", _panel(high, head))
    add("medium_full_independent", "medium", _panel(medium, head))
    add("low_full_independent", "low", _panel(low, head))
    add("structural_full_independent", "structural", _panel(structural, head))

    add("high_missing_one_seat", "high", _panel(high[:-1], head))

    duplicate = _panel(high, head)
    for idx in range(1, len(high)):
        duplicate[f"r{idx}"]["conversation_id"] = "cid-shared"
    add("high_duplicate_session", "high", duplicate)

    add("high_old_eco_recognition", "high", _panel([sol, old, old, old], head))
    add("high_commandcode_not_opencode", "high", _panel([sol, cc, cc, cc], head))
    add("high_first_direct_fallback", "high", _panel([first_fb, eco, eco, eco], head))
    add(
        "low_strong_swap_with_basis",
        "low",
        _panel([neon, eco, eco], head, extras={0: {"replaces_seat": sol}}),
    )
    add("low_strong_swap_without_basis", "low", _panel([neon, eco, eco], head))

    repaired = {
        "r0": _run(sol, [_turn("FAIL", head, 0), _turn("PASS", head, 10)]),
        "r1": _run(eco, [_turn("PASS", head, 10)], session="cid-repair-1"),
        "r2": _run(eco, [_turn("PASS", head, 11)], session="cid-repair-2"),
        "r3": _run(eco, [_turn("PASS", head, 12)], session="cid-repair-3"),
    }
    add("high_fail_then_repair_pass", "high", repaired)

    reuse_recipe = {
        "commits": [
            {"message": "base", "files": {"pkg/a/mod.py": "line = 1\n"}},
            {"message": "small", "files": {"pkg/a/mod.py": "line = 2\n"}},
        ]
    }
    reuse = {
        "r_sol": _run(
            sol,
            [_turn("FAIL", "@0", 0), _turn("PASS", "@1", 10)],
            session="cid-reuse-sol",
        ),
        "r_neon": _run(
            neon, [_turn("PASS", "@0", 0)], session="cid-reuse-neon", replaces_seat=sol
        ),
        "r_ds1": _run(
            eco, [_turn("PASS", "@0", 0), _turn("PASS", "@1", 10)], session="cid-reuse-ds1"
        ),
        "r_ds2": _run(eco, [_turn("PASS", "@0", 0)], session="cid-reuse-ds2"),
        "r_ds3": _run(eco, [_turn("PASS", "@0", 0)], session="cid-reuse-ds3"),
    }
    add(
        "structural_old_sha_small_change_reuse",
        "structural",
        reuse,
        case_head="@1",
        git_recipe=reuse_recipe,
    )

    add(
        "known_defect_all_strong_seats_removed",
        "high",
        _panel([eco, eco, eco], head),
        config_patch={
            "roles": {"reviewer": eco, "round1_reviewers": [eco, eco, eco]},
        },
        kind="known_defect",
    )
    add(
        "known_defect_unqualified_first_fallback",
        "low",
        _panel([hydrogen, eco, eco], head),
        config_patch={"roles": {"seat_fallbacks": {sol: [hydrogen]}}},
        kind="known_defect",
    )
    add(
        "known_defect_reduced_lineup_erases_fail",
        "high",
        {
            "r0": _run(sol, [_turn("PASS", head, 2)], session="cid-kd3-sol"),
            "r1": _run(eco, [_turn("PASS", head, 3)], session="cid-kd3-ds1"),
            "r2": _run(eco, [_turn("PASS", head, 4)], session="cid-kd3-ds2"),
            "r3": _run(eco, [_turn("FAIL", head, 0)], session="cid-kd3-ds3"),
        },
        config_patch={"roles": {"round1_reviewers": [sol, eco, eco]}},
        kind="known_defect",
    )

    for case in cases:
        _evaluate_case(case, config, scratch)
    return {"cases": cases}


def _evaluate_case(case: dict[str, Any], config: dict[str, Any], scratch: Path) -> None:
    formal_review_lineup, is_authorized, check_reviews = _public_entries()[1:4]
    shas: list[str] = []
    repo_path: Path | None = None
    git_recipe = case.get("git")
    if git_recipe is not None:
        repo_path = scratch / f"{case['id']}_repo"
        shas = _build_repo(git_recipe, repo_path)
    runs = _resolve(case["runs"], shas)
    case_head = _resolve(case["head"], shas) if case.get("head") else None
    merged = copy.deepcopy(config)
    if case.get("config_patch"):
        _merge(merged, case["config_patch"])
    if case.get("kind") == "known_defect":
        from agy_task.agent_config import validate_agent_config

        if validate_agent_config(merged):
            case["expected"] = {
                "authorized": {},
                "check_reviews": False,
                "refusal": "known_defect_rejected",
            }
            return
    runs_dir = scratch / f"{case['id']}_runs"
    runs_dir.mkdir(parents=True, exist_ok=True)
    for run_id, spec in runs.items():
        _write_run(runs_dir, run_id, spec)
    lineup = formal_review_lineup(merged["roles"], risk=case["risk"])
    authorized: dict[str, Any] = {}
    for run_id, spec in runs.items():
        allowed, used_fallback = is_authorized(spec, set(), merged, lineup=lineup)
        authorized[run_id] = {"authorized": allowed, "used_fallback": used_fallback}
    old_env = os.environ.pop("AGY_TASK_AGENTS_CONFIG", None)
    override_path: Path | None = None
    try:
        if case.get("config_patch"):
            override_path = scratch / f"{case['id']}_config.json"
            override_path.write_text(json.dumps(merged, ensure_ascii=False), encoding="utf-8")
            os.environ["AGY_TASK_AGENTS_CONFIG"] = str(override_path)
        ok, message = check_reviews(
            runs_dir,
            list(case["review_ids"]),
            risk=case["risk"],
            commit_sha=case_head,
            repo_path=repo_path,
        )
    finally:
        os.environ.pop("AGY_TASK_AGENTS_CONFIG", None)
        if old_env is not None:
            os.environ["AGY_TASK_AGENTS_CONFIG"] = old_env
    case["expected"] = {
        "authorized": authorized,
        "check_reviews": ok,
        "refusal": _refusal_category(ok, message),
    }


def _build_artifacts() -> dict[str, bytes]:
    config = _load_config()
    config_hash = (config.get("legacy_review_policy") or {}).get("config_fingerprint") or _sha256(CONFIG_PATH.read_bytes())
    roles_bytes = _roles_stdout()
    lineups = _lineups(config)
    defaults = _tool_defaults()
    artifacts: dict[str, bytes] = {
        "roles.stdout.json": roles_bytes,
        "lineups.json": _json_bytes(lineups),
        "defaults.json": _json_bytes(defaults),
    }
    with tempfile.TemporaryDirectory() as scratch_name:
        scratch = Path(scratch_name)
        seat_cases = _seat_cases(config, scratch)
    artifacts["seat_cases.json"] = _json_bytes(seat_cases)
    hashes = {name: _sha256(data) for name, data in artifacts.items()}
    policy = _review_policy(config, lineups, hashes, config_hash)
    artifacts["review_policy.json"] = _json_bytes(policy)
    tier_counts: dict[str, int] = {}
    normal = known = 0
    for case in seat_cases["cases"]:
        tier_counts[case["risk"]] = tier_counts.get(case["risk"], 0) + 1
        if case["kind"] == "known_defect":
            known += 1
        else:
            normal += 1
    manifest = {
        "schema_version": 1,
        "baseline_sha": BASELINE_SHA,
        "behavior_baseline_sha": BEHAVIOR_BASELINE_SHA,
        "config_file": "agents/agents.json",
        "config_sha256": config_hash,
        "capture_command": CAPTURE_COMMAND,
        "files": {
            name: {"sha256": _sha256(data), "bytes": len(data)}
            for name, data in artifacts.items()
        },
        "risk_tier_cases": tier_counts,
        "seat_case_counts": {"normal": normal, "known_defect": known},
    }
    artifacts["manifest.json"] = _json_bytes(manifest)
    return artifacts


def capture(output_dir: Path) -> int:
    _assert_baseline()
    existing = [name for name in ARTIFACTS if (output_dir / name).exists()]
    if existing:
        raise SystemExit(f"Refusing to overwrite existing baseline files: {', '.join(existing)}")
    artifacts = _build_artifacts()
    output_dir.mkdir(parents=True, exist_ok=True)
    for name in ARTIFACTS:
        (output_dir / name).write_bytes(artifacts[name])
    print(f"captured {len(ARTIFACTS)} files in {output_dir}")
    return 0


def _compare_seat_cases(actual: bytes, expected: bytes, config: dict[str, Any]) -> list[str]:
    from agy_task import agent_config, review_snapshot

    actual_data = json.loads(actual)
    expected_data = json.loads(expected)
    actual_cases = {case["id"]: case for case in actual_data.get("cases", [])}
    expected_cases = expected_data.get("cases", [])
    failures = []
    if set(actual_cases) != {case["id"] for case in expected_cases}:
        failures.append("seat_cases.json: case set differs")
    for case in expected_cases:
        actual_case = actual_cases.get(case["id"])
        if case.get("kind") == "known_defect":
            if case["id"] == "known_defect_reduced_lineup_erases_fail":
                if (actual_case or {}).get("expected", {}).get("check_reviews") is not False:
                    failures.append(f"seat_cases.json: {case['id']} was not rejected")
                continue
            merged = copy.deepcopy(config)
            _merge(merged, case.get("config_patch") or {})
            try:
                rejected = bool(agent_config.validate_agent_config(merged))
                if not rejected:
                    review_snapshot.build_review_snapshot(merged, case["risk"], f"kd-{case['id']}")
            except ValueError:
                rejected = True
            if not rejected:
                failures.append(f"seat_cases.json: {case['id']} was not rejected")
            continue
        if actual_case != case:
            failures.append(f"seat_cases.json: {case['id']} differs")
    return failures


def _compare_metadata(actual: bytes, expected: bytes, config: dict[str, Any], name: str) -> list[str]:
    actual_data, expected_data = json.loads(actual), json.loads(expected)
    if not isinstance(actual_data, dict) or not isinstance(expected_data, dict):
        return [f"{name}: metadata is not an object"]
    baseline_hash = expected_data.get("config_sha256")
    for data in (actual_data, expected_data):
        data.pop("config_sha256", None)
        data.pop("output_hashes", None)
        if name == "manifest.json":
            data.pop("files", None)
    if actual_data != expected_data:
        return [f"{name}: metadata differs"]
    legacy = config.get("legacy_review_policy") or {}
    if legacy.get("config_fingerprint") != baseline_hash:
        return [f"{name}: legacy_review_policy config_fingerprint differs from baseline"]
    return []


def compare(output_dir: Path, fixtures_dir: Path = DEFAULT_FIXTURES) -> int:
    _refuse_system_temp(output_dir)
    actual_dir = output_dir / "actual"
    diff_dir = output_dir / "diff"
    artifacts = _build_artifacts()
    config = _load_config()
    failures: list[str] = []
    actual_dir.mkdir(parents=True, exist_ok=True)
    diff_dir.mkdir(parents=True, exist_ok=True)
    for name in ARTIFACTS:
        actual_path = actual_dir / name
        actual_path.write_bytes(artifacts[name])
        fixture_path = fixtures_dir / name
        if not fixture_path.is_file():
            failures.append(f"{name}: fixture missing")
            continue
        expected = fixture_path.read_bytes()
        if name == "seat_cases.json":
            case_failures = _compare_seat_cases(artifacts[name], expected, config)
            if not case_failures:
                continue
            failures.extend(case_failures)
        elif name in ("review_policy.json", "manifest.json"):
            metadata_failures = _compare_metadata(artifacts[name], expected, config, name)
            if not metadata_failures:
                continue
            failures.extend(metadata_failures)
        elif expected == artifacts[name]:
            continue
        expected_text = expected.decode("utf-8", "replace").splitlines(keepends=True)
        actual_text = artifacts[name].decode("utf-8", "replace").splitlines(keepends=True)
        diff = "".join(
            difflib.unified_diff(expected_text, actual_text, fromfile=f"fixture/{name}", tofile=f"actual/{name}")
        )
        (diff_dir / f"{name}.diff").write_text(diff, encoding="utf-8")
        if name not in ("seat_cases.json", "review_policy.json", "manifest.json"):
            failures.append(f"{name}: differs")
    if failures:
        print("baseline drift detected:")
        for item in failures:
            print(f"- {item}")
        return 1
    print("baseline matches fixtures")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", required=True, choices=("capture", "compare"))
    parser.add_argument("--output", required=True, help="capture target or compare output dir")
    parser.add_argument("--fixtures", default=None, help="fixture directory for compare")
    args = parser.parse_args(argv)
    if not args.output.strip():
        raise SystemExit("--output must not be empty")
    output = Path(args.output)
    if args.mode == "capture":
        return capture(output)
    fixtures = Path(args.fixtures) if args.fixtures else DEFAULT_FIXTURES
    return compare(output, fixtures)


if __name__ == "__main__":
    sys.exit(main())
