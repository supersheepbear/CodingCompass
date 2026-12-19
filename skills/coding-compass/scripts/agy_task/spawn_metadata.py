"""Build the initial worker metadata from validated spawn inputs."""

import json
import os
import sys
from pathlib import Path

from .brief_rules import map_tier, parse_tier
from .budget import resolve_budget
from .model_policy import ReviewRunFacts
from .repair_clock import extract_block_name
from .run_folders import is_pid_alive
from .spawn_checks import extract_assigned_temp_dir


def review_run_facts_reader(runs_dir: Path):
    """Return an I/O callback that reports real run/turn facts under the activity lock."""
    def read(run_id: str) -> ReviewRunFacts:
        base = Path(runs_dir) / str(run_id)
        run_json = base / "run.json"
        if not run_json.is_file():
            return ReviewRunFacts(initial_record="missing")
        try:
            data = json.loads(run_json.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            return ReviewRunFacts(initial_record=f"invalid: {exc}")
        if not isinstance(data, dict):
            return ReviewRunFacts(initial_record="invalid")
        turns = (
            sorted(
                (p for p in (base / "turns").iterdir() if p.is_dir() and p.name.isdecimal()),
                key=lambda p: int(p.name),
            )
            if (base / "turns").is_dir()
            else []
        )
        latest = turns[-1] if turns else None
        status, verdict = data.get("latest_status"), None
        result_file = (latest / "result.json") if latest is not None else (base / "result.json")
        if result_file.is_file():
            try:
                result = json.loads(result_file.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                result = {}
            if isinstance(result, dict):
                status = result.get("status") or status
                verdict = result.get("verdict") or result.get("review_verdict")
        pid_file = (latest / "pid") if latest is not None else (base / "pid")
        active = None
        if pid_file.is_file():
            try:
                active = is_pid_alive(int(pid_file.read_text(encoding="utf-8").strip()))
            except (OSError, ValueError):
                active = None
        elif result_file.is_file():
            active = False
        agent = data.get("agent") or data.get("backend")
        model = data.get("model")
        target = f"{agent}/{model}" if isinstance(agent, str) and isinstance(model, str) and agent and model else None
        sequence = data.get("review_sequence") if isinstance(data.get("review_sequence"), dict) else {}
        return ReviewRunFacts(
            initial_record="complete",
            target=target,
            run_id=data.get("run_id"),
            activity_id=data.get("review_activity_id"),
            k=sequence.get("k"),
            m=sequence.get("m"),
            task_role=data.get("task_role"),
            latest_status=status,
            verdict=verdict,
            active=active,
            resume_allowed=data.get("resume_allowed") if type(data.get("resume_allowed")) is bool else None,
            resume_reason=data.get("resume_reason"),
            session=data.get("conversation_id") or data.get("session_id"),
            fingerprint=data.get("review_config_fingerprint"),
            model_config_version=data.get("model_config_version"),
        )
    return read


def build_spawn_metadata(args, prompt, model_info, *, run_group, run_title,
                         spec_data, agent_name, model_name, profile, cwd=None, ticket_links=None,
                         task_role=None, reply_contract: bool = True, brief_body_offset: int | None = None,
                         codex_channel: str | None = None, read_dirs: list[str] | None = None):
    tier = parse_tier(
        prompt, getattr(args, "tier", None), size_arg=getattr(args, "size", None)
    )
    tier_info = map_tier(tier)
    size = getattr(args, "size", None) or tier_info["size"]
    effort = getattr(args, "effort", None)
    if effort is None:
        effort = model_info.get("effort", tier_info["effort"])
    network = getattr(args, "network", False)
    if network and agent_name not in ("codex", "opencode", "claude"):
        sys.stderr.write(
            f"Warning: --network ignored for {agent_name}; agy/pi/commandcode already have network access\n"
        )
        network = False
    read_dirs = read_dirs or []
    if (getattr(args, "read_dirs", None) or []) and (agent_name or "").lower() != "zcode":
        sys.stderr.write(
            f"Warning: --read-dir only applies to zcode; ignored for {agent_name}\n"
        )
    raw_block = getattr(args, "block", None)
    block = raw_block.strip() if isinstance(raw_block, str) and raw_block.strip() else extract_block_name(prompt)
    from .briefs import get_reply_contract

    brief_tail_options = {
        "reply_contract": reply_contract,
        "review_verdict": True,
        "deepseek_note": not getattr(args, "no_deepseek_note", False),
        "human_speak_note": not getattr(args, "no_human_speak_note", False),
    }
    data = {
        "spec": spec_data,
        "title": run_title,
        "group": run_group or ("smoke" if os.environ.get("AGY_TASK_RUN_ID") else None),
        "agent": agent_name,
        "model": model_name,
        "tier": tier,
        "size": size,
        "effort": effort,
        "backend": agent_name,
        "network": network,
        "budget_sec": resolve_budget(getattr(args, "budget", None), size),
        "brief_tail_options": brief_tail_options,
        "receipt_required": get_reply_contract() in prompt,
    }
    if block:
        data["block"] = block
    if read_dirs and (agent_name or "").lower() == "zcode":
        data["read_dirs"] = list(read_dirs)
    if brief_body_offset is not None:
        data["brief_body_offset"] = brief_body_offset
    if profile:
        data["profile"] = profile
    if agent_name == "codex" and codex_channel:
        data["codex_channel"] = codex_channel
    if cwd is not None:
        data["cwd"] = str(cwd)
    if ticket_links:
        data["ticket_links"] = ticket_links
    if assigned_temp := extract_assigned_temp_dir(prompt, agent_name):
        data["temp_dir"] = assigned_temp
    if task_role:
        data["task_role"] = task_role
    replaces_seat = getattr(args, "replaces_seat", None)
    if isinstance(replaces_seat, str) and replaces_seat.strip():
        data["replaces_seat"] = replaces_seat.strip()
    return data
