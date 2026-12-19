"""Recover diagnosis attempt evidence from existing runner artifacts, without guesses."""

import json


def _read(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def read_attempts(directory):
    """Return visible attempts and gaps; hidden service retries have no durable ledger."""
    run = _read(directory / "run.json")
    turns = sorted((directory / "turns").glob("[0-9]*"))
    fallbacks = run.get("quota_fallbacks", [])
    switches = run.get("account_switches", [])
    gaps, attempts = [], []
    if not isinstance(fallbacks, list) or not isinstance(switches, list):
        fallbacks, switches = [], []
        gaps.append("runner transition ledger malformed")
    turn_numbers = {int(turn.name) for turn in turns if turn.name.isdigit()}
    for event in [*fallbacks, *switches]:
        if not isinstance(event, dict) or type(event.get("turn")) is not int:
            gaps.append("runner transition has no valid turn number")
            continue
        number = event["turn"]
        if number not in turn_numbers:
            gaps.append(f"transition turn {number}: artifacts missing")
        moved = "to_agent" not in event or event.get("from_agent") != event.get("to_agent")
        if moved and number + 1 not in turn_numbers:
            gaps.append(f"continuation turn {number + 1}: artifacts missing")
    if type(run.get("turn_count")) is int and run["turn_count"] > len(turn_numbers):
        gaps.append("runner turn_count exceeds retained turn folders")
    if not turns:
        gaps.append("runner did not retain per-turn artifacts; attempt count and identity unavailable")
    first = next((item for item in fallbacks if isinstance(item, dict)), {})
    agent, model = first.get("from_agent", run.get("agent")), first.get("from_model", run.get("model"))
    for turn in turns:
        if not turn.name.isdigit():
            continue
        number = int(turn.name)
        result = _read(turn / "result.json")
        transitions = [item for item in fallbacks if isinstance(item, dict) and item.get("turn") == number]
        account_changes = [item for item in switches if isinstance(item, dict) and item.get("turn") == number]
        for event in transitions:
            attempts.append({"turn": number, "agent": event.get("from_agent", "unknown"),
                             "model": event.get("from_model", "unknown"),
                             "status": event.get("reason") or "quota_exhausted",
                             "source": "run.json quota_fallbacks"})
            agent, model = event.get("to_agent"), event.get("to_model")
        # Cross-backend fallback and account continuation move to the next turn.
        moved = transitions and transitions[-1].get("from_agent") != agent
        if not moved:
            attempts.append({"turn": number, "agent": result.get("agent") or agent or "unknown",
                             "model": result.get("model") or model or "unknown",
                             "status": result.get("status", "unknown"),
                             "source": "turn result / runner model selection"})
        if account_changes and not result:
            gaps.append(f"turn {number}: account switch without retained result")
        if not result:
            gaps.append(f"turn {number}: result unavailable (launch or completion unconfirmed)")
    for attempt in attempts:
        for key in ("agent", "model"):
            if not isinstance(attempt[key], str) or not attempt[key].strip():
                attempt[key] = "unknown"
        turn = directory / "turns" / f"{attempt['turn']:03d}"
        attempt["confirmed"] = (attempt["status"] in ("SUCCESS", "quota_exhausted", "model_unavailable")
                                or (turn / "pid").is_file())
        if not attempt["confirmed"]:
            gaps.append(f"turn {attempt['turn']}: process launch unconfirmed")
    if any(a["model"] == "unknown" or a["agent"] == "unknown" for a in attempts):
        gaps.append("runner did not retain model identity for every attempt")
    # The shared Codex service overwrites per-turn streams and reports only its last
    # plan. No number of internal account launches can be established from it.
    if run.get("provider") or run.get("selected_login"):
        gaps.append("Codex failover service does not expose internal attempt history in the run folder")
    return attempts, gaps


def collect_call(record, directory):
    """Attach facts after success, failure or interrupt; never assume requested == actual."""
    attempts, gaps = read_attempts(directory)
    record.update(attempts=attempts, attempt_count=len(attempts) if not gaps else "unknown",
                  attempt_count_lower_bound=sum(a["confirmed"] for a in attempts), accounting_gaps=gaps)
    record["actual_agent"] = attempts[-1]["agent"] if attempts else "unknown"
    record["actual_model"] = attempts[-1]["model"] if attempts else "unknown"
    record["identity_reason"] = "runner attempt evidence" if attempts else \
        "runner did not retain model identity"
    record["model_changed"] = any((a["agent"], a["model"]) != (record["agent"], record["model"])
                                  for a in attempts)
    result = _read(directory / "result.json")
    effective = result.get("network_effective")
    if type(effective) is bool:
        record.update(network_effective=effective,
                      network_reason=result.get("network_reason") or "reported by backend")
    if "cost" in result:
        record["cost"] = result["cost"]
