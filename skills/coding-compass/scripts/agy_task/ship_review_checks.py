"""Ship review gate validation against recorded review snapshots."""

from collections import Counter
from datetime import datetime, timezone
import json
from pathlib import Path
import re

from .commands.receipt_cmd import _latest_result
from .model_policy import (
    TERMINAL_STATUSES,
    ReviewRunFacts,
    ReviewSlotState,
    match_review_seat,
    model_traits,
)
from .review_snapshot import load_review_snapshot
from .small_change import (
    fail_at_or_after as _fail_at_or_after,
    is_small_change as _is_small_change,
    is_test_only_reuse as _is_test_only_reuse,
    review_time as _review_timestamp,
    seats_with_fail_at_or_after as _seats_with_fail_at_or_after,
)
from .ship_git import resolve_base_ref, run_git, same_branch_patch as same_patch
from .ticket_cleanup import find_ticket_runs

RISK_TO_REVIEW_ROLE = {
    "high": "round1_reviewers",
    "medium": "round1_reviewers_medium",
    "low": "round1_reviewers_low",
    "structural": "round1_reviewers_structural",
}


def _read_json_dict(path: Path | None) -> dict | None:
    if path is None:
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else None
    except (OSError, ValueError, TypeError):
        return None


def extract_last_verdict(response: object) -> str | None:
    """Return PASS/FAIL/BLOCK if the last non-empty line is an exact VERDICT line."""
    if not isinstance(response, str) or not response.strip():
        return None
    match = re.fullmatch(r"VERDICT:\s*(PASS|FAIL|BLOCK)", response.rstrip().splitlines()[-1], re.IGNORECASE)
    return match.group(1).upper() if match else None


def _parse_verdict(result: dict) -> str:
    explicit = result.get("verdict")
    if isinstance(explicit, str) and explicit.strip().upper() in {"PASS", "FAIL", "BLOCK"}:
        return explicit.strip().upper()
    return extract_last_verdict(result.get("response", "")) or "FAIL"


def _effective_status(raw: dict, latest_status: str, *, is_last: bool) -> str:
    raw_status = str(raw.get("status") or "").strip().upper()
    if is_last:
        return latest_status if latest_status != "SUCCESS" else (raw_status or latest_status)
    return raw_status or "SUCCESS"


def _baseline_value(data: dict, turn_dir: Path | None = None) -> str | None:
    for key in ("base_sha", "baseline_sha", "base_ref", "base_commit", "baseline", "compare_base_sha"):
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    if turn_dir is not None:
        for path in (turn_dir / "brief.md", turn_dir.parent / "brief.md"):
            if path.is_file():
                match = re.search(r"^\s*Baseline:\s*([^\s`]+)", path.read_text(encoding="utf-8", errors="replace"), re.MULTILINE | re.IGNORECASE)
                if match:
                    return match.group(1)
    return None


def _same_commit_pass(commit_sha, pass_turn, fail_turn, repo_path, base_branch):
    if not commit_sha or fail_turn is None or not pass_turn["passed"]:
        return False
    if fail_turn["head_sha"] != commit_sha or pass_turn["head_sha"] != commit_sha:
        return False
    left, right = fail_turn.get("baseline"), pass_turn.get("baseline")
    if not left or not right or not _sha_matches(left, right):
        return False
    ref = resolve_base_ref(repo_path, base_branch, prefer_origin=True) if repo_path and base_branch else None
    current = run_git(repo_path, "merge-base", ref, commit_sha) if ref else None
    current_sha = current.stdout.strip() if current is not None and current.returncode == 0 else None
    return not (current_sha and not _sha_matches(left, current_sha))


def _turn_entry(result: dict, *, status: str, fallback_ts: float, fallback_flag: bool,
                turn_dir: Path | None = None) -> dict:
    verdict = _parse_verdict(result)
    end, start = _review_timestamp(result.get("ended_at")), _review_timestamp(result.get("started_at"))
    norm = (status or "ERROR").strip().upper()
    head_sha = str(result.get("head_sha") or result.get("commit_sha") or result.get("reviewed_sha") or "").strip() or None
    # Rule 1: review records without a commit SHA never count as PASS.
    passed = norm == "SUCCESS" and verdict == "PASS" and bool(head_sha)
    explicit_fail = norm == "SUCCESS" and verdict in {"FAIL", "BLOCK"}
    return {
        "timestamp": end if end is not None else fallback_ts,
        "ended_at": result["ended_at"] if end is not None else None,
        "started_at": result["started_at"] if start is not None else None,
        "start": start,
        "fallback": fallback_flag,
        "tie_rank": 0 if norm != "SUCCESS" else (1 if passed else 2),
        "status": norm,
        "verdict": verdict,
        "passed": passed,
        "explicit_fail": explicit_fail,
        "head_sha": head_sha,
        "baseline": _baseline_value(result, turn_dir),
    }


def _missing_entry(latest_status: str, fallback_ts: float, fallback_flag: bool) -> dict:
    return _turn_entry({}, status=(latest_status if latest_status != "SUCCESS" else "ERROR"),
                       fallback_ts=fallback_ts, fallback_flag=fallback_flag)


def _read_review_turns(run_dir: Path, data: dict, fallback_flag: bool) -> list[dict]:
    """Read per-turn verdicts using receipt's actual-turn contract; never mask missing/error turns."""
    latest_status = str(data.get("latest_status") or data.get("status") or "ERROR").upper()
    run_file = run_dir / "run.json"
    default_ts = _review_timestamp(data.get("updated_at")) or (run_file.stat().st_mtime if run_file.is_file() else 0.0)
    latest_file, _, _ = _latest_result(run_dir)

    turns_dir = run_dir / "turns"
    if turns_dir.is_dir():
        turn_files = sorted(
            (p / "result.json" for p in turns_dir.iterdir()
             if p.is_dir() and p.name.isdecimal() and (p / "result.json").is_file()),
            key=lambda p: int(p.parent.name),
        )
        latest_num = int(latest_file.parent.name) if latest_file and latest_file.parent.name.isdecimal() else None
        entries: list[dict] = []
        for res_file in turn_files:
            num = int(res_file.parent.name)
            if latest_num is not None and num > latest_num:
                continue
            raw = _read_json_dict(res_file)
            status = _effective_status(raw, latest_status, is_last=(latest_num == num)) if raw is not None else "ERROR"
            entries.append(_turn_entry(raw or {}, status=status, fallback_ts=default_ts, fallback_flag=fallback_flag, turn_dir=res_file.parent))
        if latest_file is None:
            entries.append(_missing_entry(latest_status, max([default_ts, *(e["timestamp"] for e in entries)]), fallback_flag))
        return entries

    recorded = data.get("review_turns")
    if isinstance(recorded, list) and recorded:
        ordered = sorted((r for r in recorded if isinstance(r, dict)), key=lambda r: int(r.get("turn") or 0))
        if ordered:
            try:
                expected = max(1, int(data.get("turn_count", 1)))
            except (TypeError, ValueError):
                expected = 1
            missing_last = int(ordered[-1].get("turn") or len(ordered)) < expected
            entries = [
                _turn_entry(
                    rec,
                    status=_effective_status(rec, latest_status, is_last=(not missing_last and i == len(ordered) - 1)),
                    fallback_ts=default_ts,
                    fallback_flag=fallback_flag, turn_dir=run_dir,
                )
                for i, rec in enumerate(ordered)
            ]
            if missing_last:
                entries.append(_missing_entry(latest_status, max([default_ts, *(e["timestamp"] for e in entries)]), fallback_flag))
            return entries

    if latest_file is None:
        return [_missing_entry(latest_status, default_ts, fallback_flag)]
    raw = _read_json_dict(latest_file)
    status = _effective_status(raw, latest_status, is_last=True) if raw is not None else "ERROR"
    return [_turn_entry(raw or {}, status=status, fallback_ts=default_ts, fallback_flag=fallback_flag, turn_dir=latest_file.parent)]


def _session_identity(r_id: str, data: dict, run_dir: Path) -> str:
    """Identify the underlying model session for seat deduplication."""
    for source in (data, _read_json_dict(_latest_result(run_dir)[0]) or {}):
        for key in ("conversation_id", "session_id", "session"):
            val = source.get(key)
            if isinstance(val, str) and val.strip():
                return f"session:{val.strip()}"
    return f"run:{r_id}"


def strong_reviewer_pool(roles: dict) -> set[str]:
    """Return the explicit strong-model list configured in agents.json roles."""
    return {str(t).strip() for t in (roles.get("strong_models") or []) if isinstance(t, str) and t.strip()}


def _sha_matches(recorded: str | None, commit_sha: str | None) -> bool:
    rec = (recorded or "").strip().lower()
    if not rec:
        return False
    if not commit_sha:
        return True
    cur = commit_sha.strip().lower()
    return rec == cur or (len(rec) >= 7 and cur.startswith(rec)) or (len(cur) >= 7 and rec.startswith(cur))


def formal_review_lineup(roles: dict, risk: str = "high") -> list[str]:
    """Return the configured formal review lineup for the given risk tier."""
    key = RISK_TO_REVIEW_ROLE.get((risk or "high").strip().lower())
    if not key:
        raise ValueError(f"Unknown risk tier '{risk}'; expected high, medium, low, or structural")
    return list(roles.get(key) or roles.get("round1_reviewers") or [roles["reviewer"]])


def _fallback_origin_target(data: dict, formal_targets: list[str], policy: dict | None = None) -> str | None:
    hops = data.get("quota_fallbacks", [])
    if isinstance(hops, list) and hops and isinstance(hops[0], dict):
        origin = f"{hops[0].get('from_agent')}/{hops[0].get('from_model')}"
        if origin in formal_targets:
            return origin
        if policy is not None:
            identity = (policy.get("evidence_identities") or {}).get(origin)
            if isinstance(identity, str) and identity:
                for seat in formal_targets:
                    if (policy.get("evidence_identities") or {}).get(seat) == identity:
                        return seat
    return None


def _run_target(data: dict) -> str:
    return f"{data.get('agent') or data.get('backend') or ''}/{data.get('model') or ''}"


def _review_sequence(data: dict) -> tuple[int | None, int | None]:
    sequence = data.get("review_sequence")
    if isinstance(sequence, dict):
        return sequence.get("k"), sequence.get("m")
    k = data.get("review_k")
    m = data.get("review_m")
    return (k if type(k) is int else None), (m if type(m) is int else None)


def _is_modern_run(data: dict) -> bool:
    return data.get("model_config_version") == 2 or any(key in data for key in (
        "review_activity_id", "review_config_fingerprint", "review_snapshot",
        "review_sequence", "model_config_version"))


def _legacy_policy_from(legacy: dict, lineup: list[str]) -> dict:
    """Build the fixed baseline policy view without consulting the current model table."""
    tiers = legacy.get("risk_tiers") if isinstance(legacy.get("risk_tiers"), dict) else {}
    risk = next((tier for tier, targets in tiers.items() if list(targets or []) == list(lineup)), "high")
    targets = set(lineup)
    fallback_reviewers = legacy.get("fallback_reviewers") if isinstance(legacy.get("fallback_reviewers"), list) else []
    targets.update(target for target in fallback_reviewers if isinstance(target, str))
    seat_fallbacks = legacy.get("seat_fallbacks") if isinstance(legacy.get("seat_fallbacks"), dict) else {}
    for seat, backups in seat_fallbacks.items():
        if isinstance(seat, str):
            targets.add(seat)
        if isinstance(backups, list):
            targets.update(target for target in backups if isinstance(target, str))

    identities: dict[str, str] = {}
    groups = legacy.get("evidence_identities") if isinstance(legacy.get("evidence_identities"), dict) else {}
    for group, mapping in groups.items():
        if not isinstance(mapping, dict) or not isinstance(group, str):
            continue
        for source, target in mapping.items():
            for value in (source, target):
                if isinstance(value, str) and value.strip():
                    identities.setdefault(value.strip(), group)
                    targets.add(value.strip())

    strong_models = set(strong_reviewer_pool({"strong_models": legacy.get("strong_models")}))
    traits = {}
    for target in targets:
        if not isinstance(target, str) or "/" not in target:
            continue
        traits[target] = {
            "review_class": "strong" if target in strong_models else "executor",
            "task_roles": ["reviewer"],
            "review_identity": identities.get(target),
            "executor_note_roles": [],
            "network": True,
            "account_tier": None,
            "anonymous_tokens": [],
        }

    rules = {}
    for seat, backups in seat_fallbacks.items():
        if seat not in lineup or not isinstance(backups, list):
            continue
        rules[seat] = {}
        for index, target in enumerate(backups):
            if isinstance(target, str):
                rules[seat][target] = {"allowed": True, "require_basis": index != 0}

    return {
        "schema_version": 2,
        "activity_id": "legacy",
        "risk": risk,
        "ordered_lineup": list(lineup),
        "evidence_identities": identities,
        "model_traits": traits,
        "replacement_rules": rules,
        "fallback_reviewers": list(fallback_reviewers),
        "formal_reviewer_fixed": bool(legacy.get("formal_reviewer_fixed", False)),
        "baseline": {
            "baseline_sha": legacy.get("baseline_sha"),
            "config_fingerprint": legacy.get("config_fingerprint"),
        },
    }


def _legacy_config(config: dict, *, lineup: list[str] | None = None, risk: str | None = None) -> dict | None:
    legacy = config.get("legacy_review_policy")
    if not isinstance(legacy, dict):
        return None
    tiers = legacy.get("risk_tiers") if isinstance(legacy.get("risk_tiers"), dict) else {}
    if lineup is None:
        if risk is not None:
            lineup = list(tiers.get(risk) or [])
        else:
            targets = [target for targets in tiers.values() for target in (targets or [])]
            lineup = list(dict.fromkeys([*targets, *strong_reviewer_pool({"strong_models": legacy.get("strong_models")})]))
    if not lineup:
        return None
    requirements = legacy.get("reviewer_requirements") if isinstance(legacy.get("reviewer_requirements"), dict) else {}
    reviewer = requirements.get("reviewer") or lineup[0]
    roles = {
        "reviewer": reviewer,
        "round1_reviewers": list(tiers.get("high") or lineup),
        "round1_reviewers_medium": list(tiers.get("medium") or lineup),
        "round1_reviewers_low": list(tiers.get("low") or lineup),
        "round1_reviewers_structural": list(tiers.get("structural") or lineup),
        "fallback_reviewers": list(legacy.get("fallback_reviewers") or []),
        "seat_fallbacks": dict(legacy.get("seat_fallbacks") or {}),
        "strong_models": list(legacy.get("strong_models") or []),
    }
    return {
        "roles": roles,
        "repair_policy": {"formal_reviewer_fixed": bool(legacy.get("formal_reviewer_fixed", False))},
        "legacy_review_policy": legacy,
        "_legacy_policy": _legacy_policy_from(legacy, lineup),
    }


def _legacy_fallback_authorized(
    data: dict, adapter: dict, unavailable: set[str], lineup: list[str],
) -> bool:
    """Reproduce the baseline fallback_reviewers provenance rule for old records."""
    roles = adapter["roles"]
    fixed = adapter["repair_policy"]["formal_reviewer_fixed"]
    if fixed:
        return False
    fallback_chain = list(roles.get("fallback_reviewers") or [])
    target = _run_target(data)
    if target not in fallback_chain:
        return False
    direct_targets = list(dict.fromkeys(lineup))
    path = None
    for hop in (data.get("quota_fallbacks") if isinstance(data.get("quota_fallbacks"), list) else []):
        if not isinstance(hop, dict):
            path = None
            break
        from_t = f"{hop.get('from_agent')}/{hop.get('from_model')}"
        to_t = f"{hop.get('to_agent')}/{hop.get('to_model')}"
        if path is None:
            if from_t not in direct_targets:
                break
            path = [from_t]
        elif from_t != path[-1]:
            path = None
            break
        path.append(to_t)
    if (
        data.get("group") == "review" and path is not None and len(path) > 1
        and path[1:] == fallback_chain[:len(path) - 1] and path[-1] == target
    ):
        return True
    index = fallback_chain.index(target)
    return all(req in unavailable for req in direct_targets) and all(
        candidate in unavailable for candidate in fallback_chain[:index]
    )


def _legacy_authorization(
    data: dict, adapter: dict, unavailable: set[str], lineup: list[str],
) -> tuple[str, bool] | None:
    policy = adapter["_legacy_policy"]
    try:
        seat = match_review_seat(policy, data)
    except ValueError:
        seat = None
    if seat is not None:
        return seat, False
    if _legacy_fallback_authorized(data, adapter, unavailable, lineup):
        origin = _fallback_origin_target(data, lineup, policy)
        return (origin or _run_target(data)), True
    return None


def _modern_facts(data: dict) -> ReviewRunFacts:
    k, m = _review_sequence(data)
    return ReviewRunFacts(
        initial_record="complete",
        target=_run_target(data),
        run_id=data.get("run_id"),
        activity_id=data.get("review_activity_id"),
        k=k,
        m=m,
        task_role=data.get("task_role"),
        latest_status=data.get("latest_status") or data.get("status"),
        verdict=data.get("verdict") or data.get("review_verdict"),
        active=data.get("active") if type(data.get("active")) is bool else None,
        resume_allowed=data.get("resume_allowed") if type(data.get("resume_allowed")) is bool else None,
        resume_reason=data.get("resume_reason"),
        session=data.get("conversation_id") or data.get("session_id"),
        fingerprint=data.get("review_config_fingerprint"),
        model_config_version=data.get("model_config_version"),
    )


def _modern_complete(data: dict) -> bool:
    k, m = _review_sequence(data)
    required = ("run_id", "model", "latest_status", "task_role", "review_activity_id", "review_config_fingerprint")
    return (isinstance(data.get("agent") or data.get("backend"), str)
            and all(isinstance(data.get(key), str) and bool(data.get(key)) for key in required)
            and data.get("model_config_version") == 2 and type(k) is int and type(m) is int)


def _slot_from_activity(activity: dict, k: int, data: dict) -> ReviewSlotState:
    slot_data = (activity.get("slot_runs") or {}).get(str(k))
    if not isinstance(slot_data, dict):
        raise ValueError(f"RUN_RECORD_UNAVAILABLE: review activity has no seat k={k}")
    return ReviewSlotState(
        activity_id=activity.get("activity_id"),
        k=k,
        task_role=slot_data.get("task_role") or data.get("task_role"),
        original_seat=slot_data.get("original_seat"),
        current_target=slot_data.get("target"),
        current_run_id=slot_data.get("run_id") if isinstance(slot_data.get("run_id"), str) else None,
        binding_state=slot_data.get("status", "pending"),
        saved_basis=slot_data.get("replaces_seat"),
        saved_authority=slot_data.get("authority"),
        attempts=tuple(activity.get("attempts") or ()),
        run=_modern_facts(data),
    )


def _recognize_modern(policy: dict, activity: dict, data: dict) -> str | None:
    k, _m = _review_sequence(data)
    activity_id = data.get("review_activity_id")
    if not isinstance(activity_id, str) or not isinstance(k, int):
        raise ValueError("RUN_RECORD_UNAVAILABLE: review record is missing activity or sequence")
    slot = _slot_from_activity(activity, k, data)
    return match_review_seat(policy, data, slot_key=(activity_id, k), slot=slot)


def is_authorized_reviewer_run(
    data: dict, unavailable: set[str], config: dict, lineup: list[str] | None = None,
) -> tuple[bool, bool]:
    """Return (authorized, used_fallback) for an already recorded review run."""
    if data.get("task_role") == "pre_reviewer":
        return False, False
    if _is_modern_run(data):
        snapshot = data.get("review_snapshot")
        activity = data.get("_review_activity")
        if not isinstance(snapshot, dict) and isinstance(activity, dict):
            snapshot = activity.get("snapshot")
        if not isinstance(snapshot, dict) or not isinstance(activity, dict):
            return False, False
        try:
            return _recognize_modern(snapshot, activity, data) is not None, False
        except ValueError:
            return False, False
    adapter = _legacy_config(config, lineup=lineup)
    if adapter is None:
        return False, False
    selected = _legacy_authorization(
        data, adapter, unavailable, list(adapter["_legacy_policy"]["ordered_lineup"]),
    )
    return (selected is not None, bool(selected and selected[1]))


def _format_lineup(lineup: list[str]) -> str:
    counts = Counter(lineup)
    if len(counts) == 1:
        target, count = next(iter(counts.items()))
        return f"{count} {target}" if count > 1 else target
    return " + ".join(f"{count} {target}" for target, count in counts.items())


def _is_after_fail(turn: dict, latest_fail_end: float | None) -> bool:
    if latest_fail_end is None:
        return True
    return (turn["start"] > latest_fail_end) if turn["start"] is not None else (turn["timestamp"] > latest_fail_end)


def _fail_cutoff(turn: dict) -> str:
    return turn["ended_at"] or f"{datetime.fromtimestamp(turn['timestamp'], timezone.utc).isoformat()} (fallback timestamp)"


def _seat_summary(seat: str, need: int, count: int) -> str:
    return f"  {seat}: needs {need} PASS on current HEAD (or reusable earlier PASS), has {count}"


def _fresh_pass_summary(need: int, count: int, cutoff: str) -> str:
    return f"needs {need} PASS on current HEAD started after {cutoff}, has {count}"


def _run_details(session: dict) -> list[str]:
    by_run: dict[str, list[dict]] = {}
    for turn in session["turns"]:
        by_run.setdefault(turn["run_id"], []).append(turn)
    lines = []
    for run_id, turns in by_run.items():
        latest = turns[-1]
        last_pass = max((t for t in reversed(turns) if t["passed"]), key=lambda t: t["timestamp"], default=None)
        status = latest["verdict"] if latest["status"] == "SUCCESS" else latest["status"]
        sha = last_pass["head_sha"][:8] if last_pass else "none"
        lines.append(f"  - {session['seat']} | run: {run_id} | latest: {status} | "
                     f"started at: {latest['started_at'] or 'unknown'} | ended at: {latest['ended_at'] or 'unknown'} | "
                     f"last PASS: {sha}")
    return lines


def _sort_key(run: dict) -> tuple:
    latest = run["latest"]
    return (latest["timestamp"], latest["fallback"], latest["tie_rank"])


def _merge_session(existing: dict, incoming: dict) -> dict:
    turns = sorted(existing["turns"] + incoming["turns"], key=lambda t: (t["timestamp"], t["tie_rank"]))
    inc_ts, ext_ts = incoming["latest"]["timestamp"], existing["latest"]["timestamp"]
    pick_inc = inc_ts > ext_ts or (inc_ts == ext_ts and (not incoming["latest"]["passed"] or _sort_key(incoming) >= _sort_key(existing)))
    newer = incoming if pick_inc else existing
    return {**newer, "turns": turns, "last_fail_end": max((t["timestamp"] for t in turns if t["explicit_fail"]), default=None)}


def _review_class(policy: dict, target: str) -> str | None:
    try:
        return model_traits(policy, target).get("review_class")
    except ValueError:
        return None


def _session_record(
    r_id: str, data: dict, run_dir: Path, seat: str, fallback: bool,
    turns: list[dict] | None = None,
) -> dict:
    turns = _read_review_turns(run_dir, data, fallback) if turns is None else turns
    for turn in turns:
        turn.setdefault("run_id", r_id)
    return {
        "id": r_id, "session": _session_identity(r_id, data, run_dir), "target": _run_target(data),
        "seat": seat, "turns": turns, "latest": turns[-1], "fallback": fallback,
        "last_fail_end": max((t["timestamp"] for t in turns if t["explicit_fail"]), default=None),
    }


def _seat_groups(sessions_by_id, lineup, per_seat, initial_fallbacks):
    required = Counter(lineup)
    groups: dict[object, tuple[str, int]] = (
        {index: (target, 1) for index, target in enumerate(lineup, 1)} if per_seat
        else {seat: (seat, need) for seat, need in required.items()}
    )
    by_seat: dict[object, list[dict]] = {key: [] for key in groups}
    shared_fallbacks = list(initial_fallbacks)
    for rec in sessions_by_id.values():
        key = rec.get("seat_no") if per_seat else rec["seat"]
        if key in by_seat:
            by_seat[key].append(rec)
        elif rec["fallback"]:
            shared_fallbacks.append(rec)
    return groups, by_seat, shared_fallbacks


def _evaluate_seats(
    sessions_by_id: dict[str, dict], *, groups, by_seat, shared_fallbacks,
    lineup: list[str], policy: dict, commit_sha: str | None, repo_path: Path | None,
    base_branch: str | None, fixed: bool, unavailable: set[str],
    test_only_reuse: bool = False,
) -> dict:
    all_sessions = list(sessions_by_id.values())
    latest_failure = max((t for s in all_sessions for t in s["turns"] if t["explicit_fail"]), key=lambda t: t["timestamp"], default=None)
    latest_fail_end = latest_failure["timestamp"] if latest_failure is not None else None

    def _has_head_pass(session: dict, fail_end: float | None = None, fail_turn: dict | None = None) -> bool:
        cutoff = fail_end if fail_end is not None else session["last_fail_end"]
        latest = session["latest"]
        return (latest["passed"] and _sha_matches(latest["head_sha"], commit_sha)
                and (_is_after_fail(latest, cutoff) or _same_commit_pass(commit_sha, latest, fail_turn, repo_path, base_branch)))

    head_passes = [s for s in all_sessions if _has_head_pass(s)]
    head_has_strong = any(_review_class(policy, s["target"]) == "strong" for s in head_passes)
    head_executor_baselines = [
        s["latest"]["baseline"] for s in head_passes if _review_class(policy, s["target"]) == "executor"]
    head_has_executor = bool(head_executor_baselines)
    small_cache: dict[str, bool] = {}
    branch_reused: set[int] = set()

    def _seat_repassed_on_head(seat_sessions: list[dict]) -> bool:
        seat_fail = max((s["last_fail_end"] for s in seat_sessions if s["last_fail_end"] is not None), default=None)
        fresh = [s for s in seat_sessions if _has_head_pass(s, seat_fail)]
        if not fresh:
            return False
        latest_ts = max(s["latest"]["timestamp"] for s in fresh)
        return not any(
            not s["latest"]["passed"] and s["latest"]["timestamp"] >= latest_ts
            and (s["latest"]["explicit_fail"] or s["latest"]["status"] != "SUCCESS")
            for s in seat_sessions
        )

    def _can_reuse_old_pass(session: dict) -> bool:
        old_sha = session["latest"]["head_sha"]
        if not (commit_sha and session["latest"]["passed"] and old_sha and not _sha_matches(old_sha, commit_sha)):
            return False
        if latest_failure is not None and session["latest"]["ended_at"] is None:
            return False
        failed_seats = {
            seat for seat, runs in by_seat.items()
            if any(_fail_at_or_after(t, session["latest"])
                   for s in runs for t in s["turns"] if t["explicit_fail"])
        }
        if not failed_seats and (same_patch(repo_path, base_branch, old_sha, commit_sha) or (
                test_only_reuse and _is_test_only_reuse(
                    session, old_sha, commit_sha, repo_path, head_executor_baselines, groups, by_seat,
                    _is_after_fail))):
            branch_reused.add(id(session))
            return True
        if not (head_has_strong and head_has_executor and _is_after_fail(session["latest"], session["last_fail_end"])):
            return False
        if old_sha not in small_cache:
            small_cache[old_sha] = _is_small_change(repo_path, old_sha, commit_sha)
        if not small_cache[old_sha]:
            return False
        session_failed = any(
            _fail_at_or_after(t, session["latest"])
            for t in session["turns"] if t["explicit_fail"]
        )
        repair_seats = _seats_with_fail_at_or_after(by_seat, session["latest"], old_sha)
        return (not session_failed and bool(repair_seats)
                and all(_seat_repassed_on_head(by_seat[fs]) for fs in repair_seats))

    details, fallback_details = [], []
    all_seats_ok, deficits = True, 0
    for key, (seat, need) in groups.items():
        ordered = sorted(by_seat[key], key=_sort_key)
        slot_fail_runs = [s for s in ordered if s["last_fail_end"] is not None]
        slot_fail_end = max((s["last_fail_end"] for s in slot_fail_runs), default=None)
        valid = [s for s in ordered if _has_head_pass(s) or _can_reuse_old_pass(s)]
        latest_pass_ts = max((s["latest"]["timestamp"] for s in valid), default=None)
        unrecovered = [
            s for s in ordered
            if not s["latest"]["passed"] and (latest_pass_ts is None or s["latest"]["timestamp"] >= latest_pass_ts)
            and (s["latest"]["explicit_fail"] or (s["latest"]["status"] != "SUCCESS" and len(ordered) >= need and s in ordered[-need:]))
        ]
        fresh_ok = True
        if slot_fail_end is not None:
            latest_fail = max((t for s in slot_fail_runs for t in s["turns"] if t["explicit_fail"]), key=lambda t: t["timestamp"])
            wave_start = latest_fail["start"] if latest_fail["start"] is not None else latest_fail["timestamp"]
            needed_fresh = min(need, max(1, sum(1 for s in slot_fail_runs if s["last_fail_end"] >= wave_start)))
            fresh_count = sum(
                1 for s in valid
                if _has_head_pass(s, slot_fail_end, latest_fail)
                or (id(s) in branch_reused and _is_after_fail(s["latest"], slot_fail_end))
            )
            fresh_ok = fresh_count >= needed_fresh
        if len(valid) >= need and not unrecovered and fresh_ok:
            continue
        summary = _seat_summary(seat, need, len(valid))
        if slot_fail_end is not None:
            summary += " | " + _fresh_pass_summary(needed_fresh, fresh_count, _fail_cutoff(latest_fail))
        seat_details = [summary]
        for session in ordered:
            seat_details.extend(_run_details(session))
        if not fixed and seat in unavailable:
            deficits += max(0, need - len(valid))
            fallback_details.extend(seat_details)
            continue
        all_seats_ok = False
        details.extend(seat_details)

    if deficits > 0:
        ordered_fb = sorted(shared_fallbacks, key=_sort_key)
        if len(ordered_fb) < deficits or not all(_has_head_pass(s, latest_fail_end) for s in ordered_fb[-deficits:]):
            all_seats_ok = False
            details.extend(fallback_details)
            for s in ordered_fb[-deficits:]:
                details.extend(_run_details(s))

    return {"all_seats_ok": all_seats_ok, "details": details, "branch_reused": branch_reused, "latest_failure": latest_failure,
            "latest_fail_end": latest_fail_end, "all_sessions": all_sessions}


def _aggregate(
    sessions_by_id: dict[str, dict],
    *,
    lineup: list[str],
    policy: dict,
    commit_sha: str | None,
    repo_path: Path | None,
    base_branch: str | None,
    fixed: bool,
    unavailable: set[str],
    shared_fallbacks: list[dict] | None = None,
    test_only_reuse: bool = False,
) -> tuple[bool, str]:
    per_seat = bool(sessions_by_id) and all("seat_no" in rec for rec in sessions_by_id.values())
    strict = any(
        rec["latest"]["passed"] and not _sha_matches(rec["latest"]["head_sha"], commit_sha)
        for rec in sessions_by_id.values())
    groups, by_seat, fallbacks = _seat_groups(
        sessions_by_id, lineup, per_seat and not strict, shared_fallbacks or [],
    )
    result = _evaluate_seats(
        sessions_by_id, groups=groups, by_seat=by_seat, shared_fallbacks=fallbacks,
        lineup=lineup, policy=policy, commit_sha=commit_sha, repo_path=repo_path,
        base_branch=base_branch, fixed=fixed, unavailable=unavailable,
        test_only_reuse=test_only_reuse,
    )
    if strict and result["all_seats_ok"] and result["latest_fail_end"] is not None:
        needs_executor = any(_review_class(policy, seat) == "executor" for seat in lineup)
        if needs_executor and not any(
            _review_class(policy, s["target"]) == "executor"
            and (
                s["latest"]["passed"] and _sha_matches(s["latest"]["head_sha"], commit_sha)
                and (_is_after_fail(s["latest"], result["latest_fail_end"])
                     or _same_commit_pass(commit_sha, s["latest"], result["latest_failure"], repo_path, base_branch))
                or (id(s) in result["branch_reused"]
                    and _is_after_fail(s["latest"], result["latest_fail_end"]))
            )
            for s in result["all_sessions"]
        ):
            lines = ["Refusal: Review requires at least 1 executor PASS on current HEAD after FAIL",
                     f"  Latest FAIL: run {result['latest_failure']['run_id']} | ended at {result['latest_failure']['ended_at'] or 'unknown'}",
                     f"  Executors: {_fresh_pass_summary(1, 0, _fail_cutoff(result['latest_failure']))}"]
            for s in result["all_sessions"]:
                if _review_class(policy, s["target"]) == "executor":
                    lines.extend(_run_details(s))
            return False, "\n".join(lines)

    if result["all_seats_ok"]:
        return True, ""
    suffix = "" if fixed else " (or recorded fallback)"
    return False, "\n".join([f"Refusal: Review requires latest {_format_lineup(lineup)} PASS{suffix}", *result["details"]])


def _is_current_formal_run(runs_dir: Path, run_id: str, data: dict) -> bool:
    if not _is_modern_run(data):
        from .agent_config import load_agent_config

        return is_authorized_reviewer_run(data, set(), load_agent_config())[0]
    if not _modern_complete(data) or data["run_id"] != run_id:
        return False
    activity_id = data["review_activity_id"]
    activity_path = runs_dir / "_review_activities" / f"{activity_id}.json"
    snapshot = load_review_snapshot(activity_path)
    activity = _read_json_dict(activity_path)
    if (not activity or snapshot.get("activity_id") != activity_id or data.get("review_snapshot") != snapshot
            or data["review_config_fingerprint"] != snapshot.get("config_fingerprint")):
        return False
    k, _ = _review_sequence(data)
    slot = _slot_from_activity(activity, k, data)
    return (
        slot.binding_state == "bound" and slot.current_run_id == run_id
        and _recognize_modern(snapshot, activity, data) is not None
    )


def check_minimum_review(
    runs_dir: Path, ticket_ids: set[tuple[str, int]], commit_sha: str,
) -> tuple[bool, str]:
    """Find one current formal PASS for a ship ticket without requiring its whole lineup."""
    for match in find_ticket_runs(runs_dir, ticket_ids):
        run_dir = match["run_dir"]
        data = _read_json_dict(run_dir / "run.json")
        if (
            not data or data.get("group") != "review"
            or data.get("task_role") not in (None, "reviewer")
            or (data.get("latest_status") or data.get("status")) != "SUCCESS"
        ):
            continue
        try:
            turns = _read_review_turns(run_dir, data, False)
            if not turns:
                continue
            latest = turns[-1]
            last_fail = max((turn["timestamp"] for turn in turns if turn["explicit_fail"]), default=None)
            if (
                latest["passed"] and _sha_matches(latest["head_sha"], commit_sha)
                and _is_after_fail(latest, last_fail)
                and _is_current_formal_run(runs_dir, run_dir.name, data)
            ):
                return True, ""
        except (OSError, TypeError, ValueError):
            continue
    return False, (
        f"Refusal: 待发布提交 {commit_sha} 上没有正式审查 PASS。请在检出这个提交的工作树里派正式审查（--group review）。"
        "席数和风险档按项目配置，参数见 agy-task.py spawn --help。审查通过后再运行 ship。"
    )


def check_reviews(
    runs_dir: Path,
    reviews: list[str],
    risk: str = "high",
    commit_sha: str | None = None,
    repo_path: Path | None = None,
    base_branch: str | None = None,
    high_risk_hit: str | None = None,
) -> tuple[bool, str]:
    """Require finished runs with commit SHAs, HEAD PASS per seat (or verified small-change reuse), and session dedup."""
    from .agent_config import load_agent_config

    config = load_agent_config()
    if (risk or "high").strip().lower() not in RISK_TO_REVIEW_ROLE:
        raise ValueError(f"Unknown risk tier '{risk}'; expected high, medium, low, or structural")
    runs_dir = Path(runs_dir)
    records = []
    for r_id in dict.fromkeys(reviews):
        data = _read_json_dict(runs_dir / r_id / "run.json")
        status = (data.get("latest_status") or data.get("status") or "") if data else ""
        if not data or status not in TERMINAL_STATUSES | {"SUCCESS"}:
            return False, f"Refusal: Review run '{r_id}' has not completed"
        if data.get("task_role") == "pre_reviewer":
            return False, (
                f"Refusal: Review run '{r_id}' 是预审记录，不算正式席"
                " (pre-review record, not a formal seat)"
            )
        if data.get("group") == "review":
            records.append((r_id, data))

    modern = [(r_id, data) for r_id, data in records if _is_modern_run(data)]
    legacy = [(r_id, data) for r_id, data in records if not _is_modern_run(data)]
    if not records:
        lineup = formal_review_lineup(config["roles"], risk=risk)
        return False, "\n".join([f"Refusal: Review requires latest {_format_lineup(lineup)} PASS",
                                 *(_seat_summary(seat, need, 0) for seat, need in Counter(lineup).items())])
    if not modern:
        sessions: dict[str, dict] = {}
        adapter = _legacy_config(config, risk=risk)
        if adapter is None:
            return False, "Refusal: Review requires the fixed legacy_review_policy"
        roles = adapter["roles"]
        lineup = formal_review_lineup(roles, risk=risk)
        unavailable = {
            _run_target(d) for _, d in records
            if (d.get("latest_status") or d.get("status")) in TERMINAL_STATUSES
        }
        shared_fallbacks: list[dict] = []
        for r_id, data in records:
            selected = _legacy_authorization(data, adapter, unavailable, lineup)
            if selected is None:
                continue
            seat, fallback = selected
            run_dir = runs_dir / r_id
            rec = _session_record(r_id, data, run_dir, seat, fallback)
            sessions[rec["session"]] = (
                _merge_session(sessions[rec["session"]], rec)
                if rec["session"] in sessions else rec
            )
        return _aggregate(
            sessions,
            lineup=lineup, policy=adapter["_legacy_policy"], commit_sha=commit_sha,
            repo_path=repo_path, fixed=adapter["repair_policy"]["formal_reviewer_fixed"],
            unavailable=unavailable, shared_fallbacks=shared_fallbacks, base_branch=base_branch,
        )

    if legacy:
        return False, "Refusal: Review mixes new-format and legacy review records"

    activity_ids = {data.get("review_activity_id") for _, data in modern}
    if len(activity_ids) != 1 or not all(isinstance(value, str) and value for value in activity_ids):
        return False, "Refusal: Review records belong to different review activities"
    activity_id = next(iter(activity_ids))
    activity_path = runs_dir / "_review_activities" / f"{activity_id}.json"
    if not activity_path.is_file():
        return False, f"Refusal: Review activity snapshot '{activity_id}' is missing"
    try:
        snapshot = load_review_snapshot(activity_path)
    except (OSError, ValueError) as exc:
        return False, f"Refusal: Review activity snapshot '{activity_id}' is invalid: {exc}"
    if snapshot.get("activity_id") != activity_id:
        return False, "Refusal: Review activity id does not match its snapshot"
    if snapshot.get("risk") != (risk or "high"):
        computed_risk = risk or "high"
        message = (
            "Refusal: Review risk does not match the activity snapshot: "
            f"snapshot risk '{snapshot.get('risk')}', computed risk '{computed_risk}'"
        )
        if computed_risk == "high" and high_risk_hit:
            message += f", matching high-risk file '{high_risk_hit}'"
        return False, message
    lineup = [str(target) for target in snapshot.get("ordered_lineup") or []]
    if not lineup:
        return False, "Refusal: Review activity snapshot has no ordered lineup"
    if snapshot.get("risk") != "low" and not any(_review_class(snapshot, target) == "strong" for target in lineup):
        return False, "Refusal: Review activity snapshot has no strong reviewer seat"
    for target in lineup:
        try:
            traits = model_traits(snapshot, target)
        except ValueError:
            return False, f"Refusal: Review activity seat '{target}' has no model attributes"
        if "task_roles" in traits and traits.get("review_class") not in {"strong", "executor"}:
            return False, f"Refusal: Review activity seat '{target}' is not review-qualified"
        if "task_roles" in traits and "reviewer" not in traits["task_roles"]:
            return False, f"Refusal: Review activity seat '{target}' lacks the reviewer task role"
    activity = _read_json_dict(activity_path) or {}

    for r_id, data in modern:
        if data.get("review_snapshot") != snapshot:
            return False, f"Refusal: Review run '{r_id}' does not carry this activity snapshot"
        if data.get("review_config_fingerprint") != snapshot.get("config_fingerprint"):
            return False, f"Refusal: Review run '{r_id}' fingerprint does not match the activity"
        if not _modern_complete(data):
            return False, f"Refusal: Review run '{r_id}' is missing new-format fields"

    referenced: set[str] = set()
    for slot in (activity.get("slot_runs") or {}).values():
        run_id = slot.get("run_id") if isinstance(slot, dict) else None
        if isinstance(run_id, str) and run_id:
            referenced.add(run_id)
    for attempt in activity.get("attempts") or []:
        if not isinstance(attempt, dict) or attempt.get("result") == "write_run failed":
            continue
        run_id = attempt.get("run_id")
        if isinstance(run_id, str) and run_id:
            referenced.add(run_id)
    latest_ids = {r_id for r_id, _ in modern}
    current_ids = {
        slot.get("run_id")
        for slot in (activity.get("slot_runs") or {}).values()
        if isinstance(slot, dict) and isinstance(slot.get("run_id"), str)
    }
    missing_current = current_ids - latest_ids
    if missing_current:
        return False, f"Refusal: Review is missing latest run(s): {', '.join(sorted(missing_current))}"

    runs_by_id: dict[str, dict] = {}
    for run_id in referenced | latest_ids:
        data = _read_json_dict(runs_dir / run_id / "run.json")
        if data is None:
            if run_id in current_ids:
                return False, f"Refusal: Review activity run '{run_id}' is missing"
            continue
        if not _is_modern_run(data) or not _modern_complete(data):
            if run_id in latest_ids:
                return False, f"Refusal: Review run '{run_id}' is missing new-format fields"
            continue
        if data.get("review_activity_id") != activity_id:
            return False, f"Refusal: Review run '{run_id}' belongs to another activity"
        if data.get("review_snapshot") != snapshot:
            return False, f"Refusal: Review run '{run_id}' does not carry this activity snapshot"
        if data.get("review_config_fingerprint") != snapshot.get("config_fingerprint"):
            return False, f"Refusal: Review run '{run_id}' fingerprint does not match the activity"
        runs_by_id[run_id] = data

    sessions_by_id: dict[str, dict] = {}
    for k_text, slot in (activity.get("slot_runs") or {}).items():
        if not isinstance(slot, dict):
            continue
        try:
            k = int(k_text)
        except (TypeError, ValueError):
            continue
        current_id = slot.get("run_id")
        current = runs_by_id.get(current_id) if isinstance(current_id, str) else None
        if current is None or slot.get("status") != "bound":
            continue
        try:
            seat = _recognize_modern(snapshot, activity, current)
        except ValueError as exc:
            if slot.get("status") == "pending":
                continue
            return False, f"Refusal: {exc}"
        if seat is None:
            return False, f"Refusal: Review run '{current_id}' is not an authorized seat of this activity"
        combined_turns: list[dict] = []
        for attempt in activity.get("attempts") or []:
            if not isinstance(attempt, dict) or attempt.get("k") != k:
                continue
            attempt_run = attempt.get("run_id")
            data = runs_by_id.get(attempt_run) if isinstance(attempt_run, str) else None
            if data is None or attempt_run == current_id:
                continue
            combined_turns.extend({**turn, "run_id": attempt_run}
                                  for turn in _read_review_turns(runs_dir / attempt_run, data, False))
        combined_turns.extend(_read_review_turns(runs_dir / current_id, current, False))
        combined_turns = sorted(combined_turns, key=lambda turn: (turn["timestamp"], turn["tie_rank"]))
        rec = _session_record(current_id, current, runs_dir / current_id, seat, False, combined_turns)
        rec["seat_no"] = k
        sessions_by_id[rec["session"]] = (
            _merge_session(sessions_by_id[rec["session"]], rec)
            if rec["session"] in sessions_by_id else rec
        )

    return _aggregate(
        sessions_by_id,
        lineup=lineup, policy=snapshot, commit_sha=commit_sha,
        repo_path=repo_path, base_branch=base_branch,
        fixed=bool(snapshot.get("formal_reviewer_fixed", False)),
        unavailable=set(), shared_fallbacks=[], test_only_reuse=True,
    )
