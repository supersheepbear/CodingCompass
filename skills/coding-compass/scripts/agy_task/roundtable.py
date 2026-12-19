"""Roundtable subcommand for agy-task: multi-seat multi-model consultation."""

import concurrent.futures
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import random
import re
import sys
import time
from typing import Any
import uuid

from .agent_config import load_agent_config
from .commands.receipt_cmd import mark_roundtable_seats_read
from .model_policy import model_traits, resolve_task_role
from .roundtable_format import (
    _seat_failure_reason,
    build_round1_brief,
    build_round2_brief,
    extract_substantive_statement,
    format_answers_md,
    format_roundtable_result,
    get_baseline_sha,
    parse_vote_position,
    write_round1_answers,
)
from .roundtable_roles import (
    ROLE_NAMES,
    ROLES,
    assign_roundtable_roles,
    resolve_roundtable_model,
)
from .repair_clock import extract_block_name
from .run_folders import get_default_runs_dir, record_start_failure
from .runner import run_headless_agy
from .tickets import parse_ticket, parse_timeout

from run_history import parse_tool_steps_from_stream
from run_history.stream_steps import infer_tool_from_stream

FETCH_TOOLS = frozenset((
    "web_search", "websearch", "search_web", "google_search",
    "web_fetch", "webfetch", "fetch_url",
))


def _is_strong_roundtable_target(cfg: dict, target: str) -> bool:
    """A required seat is strong only when the loaded policy says so."""
    traits = model_traits(cfg, target)
    return traits.get("review_class") == "strong"


def _is_fetch_tool(tool: str) -> bool:
    """Recognize dedicated fetch tools, including namespaced MCP names.

    Shell/browser arguments and similar tool names cannot establish that a
    request ran. Their errors must not become network failures by substring.
    """
    return re.split(r"__|[.:/]", tool.lower())[-1] in FETCH_TOOLS


def _step_evidence(step: dict) -> str:
    tool = str(step.get("tool_name") or "tool")
    args = " ".join(str(step.get("args") or "").split())[:120]
    return f"{tool}: {args}" if args else tool


def observed_network_result(worker_dir: Path, agent: str) -> dict:
    """Classify a seat's fetch outcome from its recorded run streams.

    Use the public run-history parser for every backend and event lifecycle.
    Its normalized steps expose errors, but no verifiable fetched content.
    Consequently a completed tool remains not_verified, even with exit code 0;
    only an explicit dedicated fetch-tool error establishes failed. Parser
    exceptions stay local to this seat and are reported as not_verified.
    """
    streams = sorted((worker_dir / "turns").glob("*/stream.ndjson"))
    direct = worker_dir / "stream.ndjson"
    if direct.is_file():
        streams.append(direct)

    steps: list[dict] = []
    parse_errors: list[str] = []
    for stream in streams:
        try:
            stream_tool = agent
            if agent == "opencode" and infer_tool_from_stream(stream) == "commandcode":
                stream_tool = "commandcode"
            steps.extend(parse_tool_steps_from_stream(stream, tool=stream_tool))
        except Exception as exc:
            detail = " ".join(str(exc).split())[:160] or type(exc).__name__
            parse_errors.append(f"证据无法解析（{stream.name}）: {detail}")

    attempts = [
        step for step in steps
        if _is_fetch_tool(str(step.get("tool_name") or ""))
    ]
    if parse_errors:
        return {"outcome": "not_verified", "evidence": parse_errors[0]}
    for step in attempts:
        state = str(step.get("state") or "").upper()
        if state in ("FAILED", "ERROR") or step.get("error"):
            reason = " ".join(str(step.get("error") or "failed").split())[:160]
            return {"outcome": "failed", "evidence": f"{_step_evidence(step)} -> {reason}"}
    return {"outcome": "not_verified", "evidence": None}


def _extract_result_error(res_data: dict) -> str:
    err = " ".join(str(res_data.get("error") or "").split())
    details = res_data.get("error_details")
    detail_msg = ""
    if isinstance(details, dict):
        detail_msg = " ".join(
            str(details.get("message") or details.get("fallback_reason") or details.get("stderr_tail") or "").split()
        )[:300]
    if detail_msg and (not err or err in ("launch_failed", "process_execution_failed")):
        return detail_msg
    return err or detail_msg


def _seat_failure(res: dict) -> str | None:
    ans = extract_substantive_statement(res.get("answer") or "") or str(res.get("answer") or "").strip()
    failure = _seat_failure_reason(res, ans)
    if not failure:
        return None
    err = " ".join(str(res.get("error") or "").split())
    return err or failure


def _collect_optional_seat_skips(
    assignments: list[dict],
    round1_results: list[dict],
    round2_results: list[dict],
) -> list[dict]:
    """Return skip records for any optional seat that failed or answered empty."""
    by_round = (
        (1, {r.get("seat_index"): r for r in round1_results}),
        (2, {r.get("seat_index"): r for r in round2_results}),
    )
    skipped: list[dict] = []
    for assign in assignments:
        if not assign.get("optional", False):
            continue
        seat_idx, ag, mo = assign["seat_index"], assign["agent"], assign["model"]
        for round_num, results_map in by_round:
            res = results_map.get(seat_idx)
            if res is None:
                continue
            reason = _seat_failure(res)
            if reason:
                label = f"{assign.get('role') or '席位'}/{ag}/{mo}"
                text = f"{label} 未计入：第 {round_num} 轮（{reason}）" if round_num == 2 else f"{label} 未计入：{reason}"
                skipped.append({"target": f"{ag}/{mo}", "agent": ag, "model": mo, "round": round_num, "reason": text})
                break
    return skipped


def cmd_roundtable(args) -> int:
    """Execute multi-seat roundtable across configured models in parallel, with optional round 2."""
    why = getattr(args, "why", None)
    if not why or not str(why).strip():
        sys.stderr.write("Error: --why is required and cannot be empty\n")
        sys.exit(2)

    q_path = Path(args.question).resolve()
    if not q_path.is_file():
        sys.stderr.write(f"Error: Question file not found: {q_path}\n")
        sys.exit(1)
    question_text = q_path.read_text(encoding="utf-8")

    raw_rounds = getattr(args, "rounds", None)
    rounds = 2 if raw_rounds is None else raw_rounds
    anonymous = bool(getattr(args, "anonymous", False))
    if anonymous and rounds < 2:
        rounds = 2
    if rounds < 1 or rounds > 2:
        sys.stderr.write("Error: Roundtable supports at most two rounds (a third round is refused)\n")
        sys.exit(2)

    raw_network = getattr(args, "network", None)
    network = True if raw_network is None else bool(raw_network)

    config_path = Path(os.environ["AGY_TASK_AGENTS_CONFIG"]) if os.environ.get("AGY_TASK_AGENTS_CONFIG") else None
    try:
        cfg = load_agent_config(config_path)
        assignments, notices = assign_roundtable_roles(getattr(args, "models", None), config_path=config_path)
        for assign in assignments:
            target = f"{assign['agent']}/{assign['model']}"
            resolve_task_role(cfg, target, entry_role="roundtable")
            traits = model_traits(cfg, target)
            if network and not assign.get("optional", False) and not traits.get("network"):
                raise ValueError(f"target '{target}' does not declare network capability for this roundtable")
    except ValueError as e:
        sys.stderr.write(f"Error: {e}\n")
        sys.exit(2)
    for n in notices:
        print(n)

    alias_tokens = cfg.get("call_aliases") if isinstance(cfg.get("call_aliases"), dict) else {}
    for assign in assignments:
        target = f"{assign['agent']}/{assign['model']}"
        traits = model_traits(cfg, target)
        supplied = list(traits.get("anonymous_tokens") or [])
        supplied += [alias for alias, real in alias_tokens.items() if real == target]
        assign["redaction_tokens"] = supplied

    allow_no_strong = bool(getattr(args, "allow_no_strong", False))
    has_strong_seat = any(
        not a.get("optional", False)
        and _is_strong_roundtable_target(cfg, f"{a['agent']}/{a['model']}")
        for a in assignments
    )
    require_strong = not allow_no_strong and has_strong_seat

    runs_dir = (Path(args.runs_dir) if getattr(args, "runs_dir", None) else get_default_runs_dir()).expanduser().resolve()
    cwd = Path(args.cwd).resolve() if getattr(args, "cwd", None) else Path.cwd().resolve()
    group = getattr(args, "group", None)
    ticket_links: list[dict] = []
    for raw_ticket in getattr(args, "ticket", None) or []:
        if not str(raw_ticket).strip():
            continue
        parsed = parse_ticket(str(raw_ticket))
        if not parsed:
            sys.stderr.write(f"Error: invalid --ticket '{raw_ticket}': expected 'owner/repo#N'\n")
            sys.exit(2)
        ticket_links.append({**parsed, "source": "explicit"})
    ticket_strs = [f"{t['repo']}#{t['number']}" for t in ticket_links]
    raw_block = getattr(args, "block", None)
    rt_block = (
        raw_block.strip()
        if isinstance(raw_block, str) and raw_block.strip()
        else (extract_block_name(question_text) or extract_block_name(why))
    )
    roundtable_id = getattr(args, "id", None) or f"rt-{int(time.time())}-{uuid.uuid4().hex[:4]}"
    timeout_sec = parse_timeout(getattr(args, "timeout", None))
    if timeout_sec is None:
        timeout_sec = 3600.0

    rt_dir = runs_dir / "_roundtables" / roundtable_id

    def _seat_id(round_num: int, idx: int, assign: dict) -> str:
        slug = assign["model"].replace("/", "_").replace(":", "_")
        return f"{roundtable_id}-r{round_num}-{idx+1}-{slug}"

    existing = [_seat_id(r, i, a) for r in range(1, rounds + 1) for i, a in enumerate(assignments)
                if (runs_dir / _seat_id(r, i, a)).exists()]
    if existing or (rt_dir / "answers.md").exists() or (rt_dir / "roundtable.json").exists():
        sample = existing[0] if existing else str(rt_dir)
        sys.stderr.write(
            f"Error: roundtable '{roundtable_id}' already exists ({sample}); use a new --id.\n")
        sys.exit(2)

    try:
        rt_dir.mkdir(parents=True, exist_ok=False)
    except FileExistsError:
        sys.stderr.write(
            f"Error: roundtable '{roundtable_id}' already exists; use a new --id.\n")
        sys.exit(2)

    def _execute_subagents(
        round_num: int,
        briefs_by_idx: list[str],
        seat_assignments: list[dict] | None = None,
    ) -> list[dict]:
        active = assignments if seat_assignments is None else seat_assignments
        if not active:
            return []

        def _run_attempt(assign: dict, brief: str, tried_targets: set[str]) -> dict:
            ag, mo, inf = assign["agent"], assign["model"], assign["model_info"]
            idx = (assign.get("seat_index") or 1) - 1
            worker_id = _seat_id(round_num, idx, assign)
            if assign.get("fallback_attempt"):
                worker_id += f"-fallback{assign['fallback_attempt']}"
            seat_dir = runs_dir / worker_id
            seat_dir.mkdir(parents=True, exist_ok=True)
            rj = seat_dir / "run.json"
            rj.write_text(json.dumps({"budget_sec": timeout_sec}), encoding="utf-8")
            runner_kwargs = {
                "task_id": worker_id,
                "prompt": brief,
                "cwd": cwd,
                "title": f"Roundtable {roundtable_id} R{round_num}: {assign['role']} ({mo})",
                "timeout_sec": timeout_sec,
                "runs_dir": runs_dir,
                "guard": True,
                "agent": ag,
                "model": mo,
                "effort": inf.get("effort", "high"),
                "no_account_check": False,
                "network": network,
                "group": "roundtable",
                "ticket_links": ticket_links or None,
                "task_role": "roundtable",
                "tried_targets": tried_targets,
            }
            try:
                rc = run_headless_agy(**runner_kwargs)
            except Exception as exc:
                rc = 1
                reason = f"{type(exc).__name__}: {exc}"
                sys.stderr.write(f"Error: seat {worker_id} failed to start: {reason}\n")
                record_start_failure(seat_dir / "run.json", seat_dir / "result.json",
                                     task_id=worker_id, agent=ag, model=mo, reason=reason)
            final_ag, final_mo = ag, mo
            if (seat_dir / "run.json").is_file():
                try:
                    seat_meta = json.loads((seat_dir / "run.json").read_text(encoding="utf-8"))
                    if isinstance(seat_meta, dict):
                        final_ag = str(seat_meta.get("agent") or seat_meta.get("backend") or ag)
                        final_mo = str(seat_meta.get("model") or mo)
                        if rt_block and not seat_meta.get("block"):
                            seat_meta["block"] = rt_block
                            (seat_dir / "run.json").write_text(json.dumps(seat_meta, indent=2, ensure_ascii=False), encoding="utf-8")
                except (OSError, ValueError):
                    pass
            res_path = seat_dir / "result.json"
            ans, st, err = "", ("ERROR" if rc != 0 else "SUCCESS"), ""
            if res_path.is_file():
                try:
                    res_data = json.loads(res_path.read_text(encoding="utf-8"))
                    ans = res_data.get("response", "")
                    st = res_data.get("status", st)
                    err = _extract_result_error(res_data)
                except Exception:
                    pass
            else:
                err = f"runner exited with code {rc} without producing a result"
                st = "ERROR"
                record_start_failure(seat_dir / "run.json", res_path,
                                     task_id=worker_id, agent=final_ag, model=final_mo, reason=err)
            observed = observed_network_result(seat_dir, final_ag)
            return {
                "seat_index": assign["seat_index"],
                "worker_id": worker_id,
                "role": assign["role"],
                "agent": final_ag,
                "model": final_mo,
                "optional": bool(assign.get("optional", False)),
                "round": round_num,
                "exit_code": rc,
                "status": st,
                "answer": ans,
                "error": err,
                "network_requested": network and final_ag in ("codex", "opencode", "claude"),
                "network_outcome": observed["outcome"],
                "network_evidence": observed["evidence"],
                "redaction_tokens": list(assign.get("redaction_tokens") or []),
            }

        def _run_worker(assign: dict, brief: str) -> dict:
            original = f"{assign['agent']}/{assign['model']}"
            tried = {original}
            result = _run_attempt(assign, brief, tried)
            if assign.get("optional", False):
                return result
            attempts = []
            for target in cfg["roles"].get("seat_fallbacks", {}).get(original, []):
                if result["status"] not in ("ERROR", "TIMEOUT"):
                    break
                traits = model_traits(cfg, target)
                if target in tried or (network and not traits.get("network")):
                    continue
                tried.add(target)
                attempts.append({key: result[key] for key in (
                    "worker_id", "agent", "model", "status", "error")})
                ag, mo, inf = resolve_roundtable_model(target, config_path=config_path)
                replacement = {**assign, "agent": ag, "model": mo, "model_info": inf,
                               "fallback_attempt": len(attempts),
                               "redaction_tokens": list(assign.get("redaction_tokens") or [])
                               + list(traits.get("anonymous_tokens") or [])
                               + [alias for alias, real in alias_tokens.items() if real == target]}
                result = _run_attempt(replacement, brief, tried)
            if attempts:
                result["fallback_attempts"] = attempts
            return result

        with concurrent.futures.ThreadPoolExecutor(max_workers=len(active)) as ex:
            futs = [ex.submit(_run_worker, a, b) for a, b in zip(active, briefs_by_idx)]
            return [f.result() for f in futs]

    assign_by_seat = {a["seat_index"]: a for a in assignments}
    optional_seat_indices = {a["seat_index"] for a in assignments if a.get("optional", False)}

    def _result_target_strong(result: dict) -> bool:
        try:
            return _is_strong_roundtable_target(cfg, f"{result['agent']}/{result['model']}")
        except ValueError:
            return False

    def _has_strong_success(results: list[dict]) -> bool:
        return any(
            r.get("seat_index") not in optional_seat_indices
            and r["status"] == "SUCCESS"
            and r["exit_code"] == 0
            and bool(str(r.get("answer") or "").strip())
            and _result_target_strong(r)
            for r in results
        )

    def _has_required_success(results: list[dict]) -> bool:
        return any(
            r.get("seat_index") not in optional_seat_indices
            and r["status"] == "SUCCESS"
            and r["exit_code"] == 0
            and bool(str(r.get("answer") or "").strip())
            for r in results
        )

    def _required_error_summary(results: list[dict]) -> str:
        parts = []
        for r in results:
            a = assign_by_seat.get(r.get("seat_index"))
            if not a or a.get("optional", False):
                continue
            detail = r["error"] or ("empty response" if r["status"] == "SUCCESS" and not str(r.get("answer") or "").strip() else "")
            parts.append(f"{r['agent']}/{r['model']} ({r['status']}{': ' + detail if detail else ''})")
        return ", ".join(parts) or "none succeeded"

    def _strong_error_summary(results: list[dict]) -> str:
        parts = []
        for r in results:
            a = assign_by_seat.get(r.get("seat_index"))
            if not a or a.get("optional", False):
                continue
            assigned_target = f"{a['agent']}/{a['model']}"
            if not (_is_strong_roundtable_target(cfg, assigned_target) or _result_target_strong(r)):
                continue
            detail = r["error"] or ("empty response" if r["status"] == "SUCCESS" and not str(r.get("answer") or "").strip() else "")
            parts.append(f"{r['agent']}/{r['model']} ({r['status']}{': ' + detail if detail else ''})")
        return ", ".join(parts) or "none succeeded"

    # Round 1
    r1_briefs = [build_round1_brief(a["role"], why, question_text, cwd=cwd) for a in assignments]
    round1_results = _execute_subagents(1, r1_briefs)
    failure = ""
    if require_strong and not _has_strong_success(round1_results):
        failure = f"all strong model seats failed/unavailable in round 1 ({_strong_error_summary(round1_results)}); no downgrade allowed"
    elif not _has_required_success(round1_results):
        failure = f"all required roundtable seats failed/unavailable in round 1 ({_required_error_summary(round1_results)})"
    # Round 2
    round2_results = []
    r1_answers_dir = None
    if rounds >= 2 and not failure:
        r1_answers_dir = rt_dir / "r1"
        r1_seed = random.SystemRandom().randrange(2**31) if anonymous else None
        r1_entries = write_round1_answers(
            r1_answers_dir, round1_results, anonymous=anonymous, seed=r1_seed,
        )
        r1_by_seat = {r.get("seat_index"): r for r in round1_results}
        r2_assignments = [
            a for a in assignments
            if not (a.get("optional", False) and (r1_by_seat.get(a["seat_index"]) is None or _seat_failure(r1_by_seat[a["seat_index"]]) is not None))
        ]
        r2_briefs = [
            build_round2_brief(
                a["role"], why, question_text, r1_entries,
                anonymous=anonymous, cwd=cwd, r1_dir=r1_answers_dir,
                seat_index=a.get("seat_index"),
            )
            for a in r2_assignments
        ]
        round2_results = _execute_subagents(2, r2_briefs, seat_assignments=r2_assignments)
        if require_strong and not _has_strong_success(round2_results):
            failure = f"all strong model seats failed/unavailable in round 2 ({_strong_error_summary(round2_results)}); no downgrade allowed"
        elif not _has_required_success(round2_results):
            failure = f"all required roundtable seats failed/unavailable in round 2 ({_required_error_summary(round2_results)})"

    # Format result file (answers.md)
    skipped_optional = _collect_optional_seat_skips(assignments, round1_results, round2_results)
    answers_content = format_roundtable_result(
        roundtable_id=roundtable_id,
        question_text=question_text,
        why=why,
        group=group,
        rounds=rounds,
        anonymous=anonymous,
        round1_results=round1_results,
        round2_results=round2_results,
        network=network,
        skipped_optional=skipped_optional,
    )
    answers_file = rt_dir / "answers.md"
    answers_file.write_text(answers_content, encoding="utf-8")

    seat_network = [
        {
            "role": r["role"],
            "agent": r["agent"],
            "model": r["model"],
            "round": r["round"],
            "requested": r["network_requested"],
            "outcome": r["network_outcome"],
            "evidence": r["network_evidence"],
        }
        for results in (round1_results, round2_results)
        for r in results
    ]

    # Write roundtable.json
    r1_by_seat_meta = {r.get("seat_index"): r for r in round1_results}
    r2_by_seat_meta = {r.get("seat_index"): r for r in round2_results}
    rt_metadata = {
        "id": roundtable_id,
        "ts": datetime.now(timezone.utc).isoformat(),
        "question": question_text,
        "why": why,
        "group": group,
        "tickets": ticket_strs,
        "ticket_links": ticket_links,
        **({"block": rt_block} if rt_block else {}),
        "rounds": rounds,
        "anonymous": anonymous,
        "network": {"requested": network, "seats": seat_network},
        "roles": [
            {
                "seat_index": a["seat_index"],
                "role": a["role"],
                "base_role": a["base_role"],
                "agent": a["agent"],
                "model": a["model"],
                "reused_default": a["reused_default"],
                "optional": bool(a.get("optional", False)),
                "worker_id_r1": (r1_by_seat_meta.get(a["seat_index"]) or {}).get("worker_id"),
                "worker_id_r2": (r2_by_seat_meta.get(a["seat_index"]) or {}).get("worker_id") if rounds >= 2 else None,
                "fallback_attempts": {
                    str(r["round"]): r["fallback_attempts"]
                    for r in (r1_by_seat_meta.get(a["seat_index"], {}), r2_by_seat_meta.get(a["seat_index"], {}))
                    if r.get("fallback_attempts")
                },
            }
            for a in assignments
        ],
        **({"optional_seats_skipped": skipped_optional} if skipped_optional else {}),
        "answers_file": str(answers_file.resolve()),
        "result_file": str(answers_file.resolve()),
        **({"r1_dir": str(r1_answers_dir.resolve())} if r1_answers_dir is not None else {}),
        **({"status": "FAILED", "error": failure} if failure else {"status": "SUCCESS"}),
    }
    (rt_dir / "roundtable.json").write_text(json.dumps(rt_metadata, indent=2, ensure_ascii=False), encoding="utf-8")
    mark_roundtable_seats_read(runs_dir, round1_results, round2_results)
    if failure:
        sys.stderr.write(f"Error: Roundtable '{roundtable_id}' failed: {failure}\n")
        return 1
    print(f"Roundtable '{roundtable_id}' completed: {len(assignments)} seats across {rounds} round(s).")
    print(f"Result written to: {answers_file}")
    return 0
