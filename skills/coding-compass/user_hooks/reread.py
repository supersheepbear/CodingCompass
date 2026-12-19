"""SessionStart hook: inject compass rules after compaction or resume; errors stay swallowed."""

import hashlib
import json
import os
import re
import sys
from pathlib import Path

_HOOK_DIR = Path(__file__).resolve().parent
_SCRIPTS_DIR = _HOOK_DIR.parent / "scripts"
sys.path.append(str(_SCRIPTS_DIR))
sys.path.insert(0, str(_HOOK_DIR))
try:
    import compass_local
except ImportError:  # loose copy without the shared reader keeps the old defaults
    compass_local = None
try:
    import recovery
except ImportError:  # loose copy without the recovery helper keeps plan-only output
    recovery = None

FULL_SOURCES = ("compact", "resume")
SHORT_SOURCES = ("startup", "clear", "fork")
HARD_RULE_REFS = (
    ("backends.md", "模型分工（见 agents/agents.json 的 roles）、难度判断与满员/额度后备"),
    ("verification.md", "PR 前审查、收敛规则与最终全测门禁"),
    ("gates.md", "合并许可、发布与收尾复盘"),
    ("worker-sessions.md", "派活、wait/receipt 与 user_hooks 开关"),
    ("plan-format.md", "任务图、切片规模与计划恢复点"),
    ("supervisor-style.md", "主管沟通、每轮唤醒节奏、复审 brief 与裁决"),
    ("review-verdict.md", "对抗式回归审查标准、定级与 VERDICT 规则"),
)
KEY_RULES = (
    "按用户真实使用路径定修不修",
    "不纵容过度防御，碰不到的输入只求结果一致或受控拒绝",
    "罕见边角记清单",
    "同一处边角第二轮就由主管收手，收成一条保守规则，并写明哪些真实使用仍必须放行",
)
OPS_ALERT_MAX = 10
CORE_CARD = "references/core-card.md"
HOOK_CARD = "compass-core-card.md"
CORE_FILES = ("SKILL.md", *(f"references/{name}" for name, _summary in HARD_RULE_REFS))
REREAD_STATE_SUFFIX = ".reread-state"
REREAD_STATE_HEADER = "v1"
COMMAND_FILES = {
    "ship": ("gates.md",),
    "repair-team": ("verification.md", "review-verdict.md"),
    "spawn": ("worker-sessions.md",),
    "resume": ("worker-sessions.md",),
    "roundtable": ("worker-sessions.md",),
    "batch": ("worker-sessions.md",),
    "integrate": ("worker-sessions.md",),
}
COMMAND_PURPOSE = {
    "gates.md": "发布操作与合并/清理门槛",
    "verification.md": "PR 前审查、收敛规则与最终全测",
    "review-verdict.md": "审查定级与 VERDICT 规则",
    "worker-sessions.md": "派活、续跑、圆桌、批量和集成规则",
}


def fallback_compass_dir(home: Path | None = None) -> Path:
    """Return the default installed coding-compass folder under home."""
    return (home or Path.home()) / ".claude" / "skills" / "coding-compass"


def _has_skill(folder: Path) -> bool:
    try:
        return (folder / "SKILL.md").is_file()
    except OSError:
        return False


def find_compass_dir(
    event: dict,
    home: Path | None = None,
    compass_dir: Path | None = None,
) -> Path | None:
    """Locate the coding-compass directory containing SKILL.md, or None."""
    if compass_dir is not None:
        return compass_dir if _has_skill(compass_dir) else None
    candidates: list[Path] = []
    cwd = event.get("cwd")
    if isinstance(cwd, str) and cwd.strip():
        candidates.append(Path(cwd) / "skills" / "coding-compass")
    candidates.append(Path(__file__).resolve().parent.parent)
    base_home = home or Path.home()
    candidates.append(base_home / ".claude" / "skills" / "coding-compass")
    candidates.append(base_home / ".gemini" / "skills" / "coding-compass")
    for candidate in candidates:
        if _has_skill(candidate):
            return candidate
    return None


def resolve_compass_base(
    event: dict,
    home: Path | None = None,
    compass_dir: Path | None = None,
) -> tuple[Path | None, Path]:
    """Return (found_dir, effective_base_dir) for coding-compass."""
    found = find_compass_dir(event, home=home, compass_dir=compass_dir)
    base = found or (compass_dir if compass_dir is not None else fallback_compass_dir(home))
    return found, base


def find_agents_md(event: dict) -> Path | None:
    """Locate project AGENTS.md from event['cwd'] up to the repo root, or None."""
    cwd = event.get("cwd") if isinstance(event, dict) else None
    if not isinstance(cwd, str) or not cwd.strip():
        return None
    cur = Path(cwd)
    for folder in (cur, *cur.parents):
        candidate = folder / "AGENTS.md"
        try:
            if candidate.is_file():
                return candidate
            if (folder / ".git").exists():
                break
        except OSError:
            break
    return None


def _read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return None


def format_refs(compass_base: Path, agents_path: Path | None = None) -> str:
    """Format full-reread checklist paths for the 7 hard-rule refs, AGENTS.md, and 4 key rules."""
    refs_dir = compass_base / "references"
    agents_target = agents_path.as_posix() if agents_path is not None else "项目根目录 AGENTS.md"
    lines = ["主管必须完整重读以下 7 份硬规矩参考文件（全文，不挑段落）和项目 AGENTS.md 的红线与范围规矩（仅列路径，不塞全文）："]
    for filename, summary in HARD_RULE_REFS:
        lines.append(f"- {(refs_dir / filename).as_posix()} — {summary}")
    lines.append(f"- {agents_target} — 红线与范围规矩")
    lines.append("最要紧的四条规矩：" + "；".join(KEY_RULES) + "。")
    return "\n".join(lines)


def _file_hash(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except (OSError, ValueError):
        return None


def core_hashes(compass_base: Path) -> dict[str, str] | None:
    """Return one content hash per hot-layer file, or None when any is missing."""
    hashes: dict[str, str] = {}
    for rel in CORE_FILES:
        digest = _file_hash(compass_base / rel)
        if digest is None:
            return None
        hashes[rel] = digest
    return hashes


def reread_state_path(state: Path, session_id: str) -> Path:
    """Return this session's read-progress file."""
    return state / f"{session_id}{REREAD_STATE_SUFFIX}"


def _canonical_path(value: str) -> str | None:
    """Normalize a file path so a Read of the same file matches the core list."""
    try:
        return os.path.normcase(str(Path(value).expanduser().resolve()))
    except (OSError, ValueError, TypeError):
        return None


def _core_targets(
    event: dict, home: Path | None = None, compass_dir: Path | None = None
) -> tuple[Path, dict[str, str]] | None:
    """Return the compass base and one canonical path per readable core file."""
    found, base = resolve_compass_base(event, home=home, compass_dir=compass_dir)
    if found is None or core_hashes(base) is None:
        return None
    targets: dict[str, str] = {}
    for rel in CORE_FILES:
        canonical = _canonical_path((base / rel).as_posix())
        if canonical is None:
            return None
        targets[rel] = canonical
    return base, targets


def load_read_hashes(path: Path) -> dict[str, str] | None:
    """Read rel -> digest records; missing or malformed header means no record."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        return None
    if not lines or lines[0].strip() != REREAD_STATE_HEADER:
        return None
    records: dict[str, str] = {}
    for line in lines[1:]:
        rel, sep, digest = line.strip().partition("\t")
        if sep and rel in CORE_FILES and digest:
            records[rel] = digest
    return records


def _ensure_reread_state(path: Path) -> None:
    """Create the read-record file header when it is absent."""
    try:
        if path.exists():
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"{REREAD_STATE_HEADER}\n", encoding="utf-8")
    except (OSError, ValueError):
        pass


def ensure_reread_state(state: Path, session_id: str) -> None:
    """Create this session's read-record file if needed."""
    if session_id:
        _ensure_reread_state(reread_state_path(state, session_id))


def _append_reread_line(path: Path, rel: str, digest: str) -> None:
    """Append one rel/digest record; O_APPEND keeps parallel Reads from colliding."""
    try:
        flags = os.O_WRONLY | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(path, flags)
    except (OSError, ValueError):
        return
    try:
        os.write(fd, f"{rel}\t{digest}\n".encode("utf-8"))
    except (OSError, ValueError):
        pass
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def needed_core_files(compass_base: Path, state: Path, session_id: str) -> list[str]:
    """Return core files with no record or a digest different from current bytes."""
    current = core_hashes(compass_base)
    if current is None:
        return list(CORE_FILES)
    records = load_read_hashes(reread_state_path(state, session_id)) or {}
    return [rel for rel in CORE_FILES if records.get(rel) != current[rel]]


def format_needed(compass_base: Path, needed: list[str]) -> str:
    """Format the files that must be reread after a missing or changed read record."""
    if not needed:
        return ""
    targets = "、".join((compass_base / rel).as_posix() for rel in needed)
    return f"还要重读这些规矩文件（没读过或当前版本已变）：{targets}"


def record_core_read(
    event: dict,
    state: Path | None = None,
    home: Path | None = None,
    compass_dir: Path | None = None,
) -> None:
    """Record one core file's content hash at the moment a Read covers it."""
    if not isinstance(event, dict) or event.get("tool_name") != "Read":
        return
    data = event.get("tool_input")
    path_text = str(data.get("file_path") or "") if isinstance(data, dict) else ""
    session_id = str(event.get("session_id") or "")
    if not path_text or not session_id:
        return
    targets = _core_targets(event, home=home, compass_dir=compass_dir)
    if targets is None:
        return
    read_path = _canonical_path(path_text)
    if read_path is None:
        return
    base, mapping = targets
    rel = next((name for name, target in mapping.items() if target == read_path), None)
    if rel is None:
        return
    digest = _file_hash(base / rel)
    if digest is None:
        return
    state_root = state or state_dir(home)
    state_path = reread_state_path(state_root, session_id)
    _ensure_reread_state(state_path)
    _append_reread_line(state_path, rel, digest)


def missing_core_reads(
    event: dict,
    state: Path | None = None,
    home: Path | None = None,
    compass_dir: Path | None = None,
) -> list[str] | None:
    """Return the full paths still unread after compact/resume, or None when no gate applies."""
    session_id = str(event.get("session_id") or "") if isinstance(event, dict) else ""
    if not session_id:
        return None
    records = load_read_hashes(reread_state_path(state or state_dir(home), session_id))
    if records is None:
        return None
    targets = _core_targets(event, home=home, compass_dir=compass_dir)
    if targets is None:
        return None
    base, _ = targets
    current = core_hashes(base)
    if current is None:
        return None
    return [(base / rel).as_posix() for rel in CORE_FILES if records.get(rel) != current[rel]]


def missing_reminder(missing: list[str]) -> str:
    """Name the core files still unread after compact/resume."""
    return (
        "Reminder (A7): 上下文压缩或恢复后还没读完 8 份核心规矩。"
        "还差：" + "、".join(missing) + "。先读完再派活或裁决，分段读也算读过该文件。"
    )


def card_path(compass_base: Path) -> Path:
    """Prefer the card installed beside the hooks, then the skill folder original."""
    local = Path(__file__).resolve().parent / HOOK_CARD
    if local.is_file():
        return local
    return compass_base / CORE_CARD


def has_core_card(compass_base: Path) -> bool:
    """Return True when either card copy can be read."""
    try:
        return bool(card_path(compass_base).read_text(encoding="utf-8").strip())
    except Exception:
        return False


def format_core_card(compass_base: Path, *, unchanged: bool = True) -> str:
    """Format the short A7 card pointer; name changed files separately when needed."""
    card = card_path(compass_base).as_posix()
    if unchanged:
        return (
            f"先完整读要点卡 {card}（约两三千字，涵盖主管红线、派活审查底线和每轮唤醒节奏）；"
            "八份核心规矩原文没变，不要整份重读。"
        )
    return (
        f"先完整读要点卡 {card}（约两三千字，涵盖主管红线、派活审查底线和每轮唤醒节奏）；"
        "只重读下面点名的规矩文件，其它不要整份重读。"
    )


def _format_session_recovery(
    session_id: str, home: Path | None, cwd: str | Path | None = None
) -> str:
    """Return this session's plan, notifications, live tasks, board state, and roadmap."""
    if recovery is None:
        return ""
    return recovery.format_session_recovery(session_id, home, cwd=cwd)


def format_card_pointer(
    compass_base: Path, agents_path: Path | None = None, *, unchanged: bool = True
) -> str:
    """Format the compact recovery pointer to the card and project red lines."""
    agents_target = agents_path.as_posix() if agents_path is not None else "项目根目录 AGENTS.md"
    return (
        f"{format_core_card(compass_base, unchanged=unchanged)}\n"
        f"同时按路径读 {agents_target} 的红线与范围规矩（只列路径，不塞全文）。"
    )


def command_files(command: str) -> tuple[str, ...]:
    """Return the reference filenames this decision command should re-read first."""
    text = str(command or "").replace("\\\n", " ").replace("'", "").replace('"', "")
    for verb, files in COMMAND_FILES.items():
        if re.search(rf"(?<![\w.-])agy-task\.py[ \t]+{verb}(?=$|[\s;&|()<>])", text):
            return files
    return ()


def format_command_refs(
    compass_base: Path, command: str = "", *, files: tuple[str, ...] | None = None
) -> str | None:
    """Format a one-line pointer to the references the pending command needs."""
    names = tuple(files) if files is not None else command_files(command)
    if not names:
        return None
    files = names
    refs_dir = compass_base / "references"
    targets = "、".join(
        f"{(refs_dir / name).as_posix()}（{COMMAND_PURPOSE.get(name, name)}）"
        for name in files
    )
    return f"这次命令对应的规矩：先重读 {targets}。"


def state_dir(home: Path | None = None) -> Path:
    """Return the configured hook state folder (same default as after.py)."""
    base_home = home or Path.home()
    default = base_home / ".claude" / "hooks" / "state"
    if compass_local is None:
        return default
    try:
        cfg = compass_local.load_local_config(home)
    except compass_local.LocalConfigError:
        return default
    hooks = cfg.get("hooks") if cfg else None
    if not isinstance(hooks, dict) or "state_dir" not in hooks:
        return default
    value = hooks["state_dir"]
    if not isinstance(value, str) or not value.strip():
        return default
    try:
        return compass_local.local_path(value, base_home)
    except (AttributeError, ValueError, TypeError):
        return default


def _ops_root(home: Path | None) -> Path | None:
    """Return COMPASS_OPS_STATE_DIR, then the configured ops.state_dir, else None."""
    env = os.environ.get("COMPASS_OPS_STATE_DIR", "").strip()
    if env:
        return Path(env).expanduser()
    if compass_local is None:
        return None
    try:
        cfg = compass_local.load_local_config(home)
    except compass_local.LocalConfigError:
        return None
    ops = cfg.get("ops") if cfg else None
    if not isinstance(ops, dict) or "state_dir" not in ops:
        return None
    value = ops["state_dir"]
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return compass_local.local_path(value, home if home is not None else Path.home())
    except compass_local.LocalConfigError:
        return None


def format_ops_alerts(home: Path | None = None) -> str | None:
    """Format the pending ops-check incidents, or None when there is nothing to add."""
    root = _ops_root(home)
    if root is None:
        return None
    try:
        data = json.loads((root / "latest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    incidents = data.get("open_incidents")
    if not isinstance(incidents, list):
        return None
    rows: list[str] = []
    for item in incidents:
        if not isinstance(item, dict):
            continue
        key, tier, summary = item.get("key"), item.get("tier"), item.get("summary")
        if not isinstance(key, str) or not key or not isinstance(tier, str) or not isinstance(summary, str):
            continue
        rows.append(f"{key} {tier} {summary[:150]}".replace("\r", " ").replace("\n", " "))
    if not rows:
        return None
    lines = [f"当前未处理的运维报警（{len(rows)} 条）"]
    lines.extend(rows[:OPS_ALERT_MAX])
    if len(rows) > OPS_ALERT_MAX:
        lines.append(f"另有 {len(rows) - OPS_ALERT_MAX} 条")
    return "\n".join(lines)


def decide(
    event: dict,
    compass_dir: Path | None = None,
    home: Path | None = None,
) -> dict | None:
    """Return the SessionStart hook output for one event, or None to stay silent."""
    if not isinstance(event, dict):
        return None
    source = str(event.get("source") or "").strip()
    if source not in FULL_SOURCES and source not in SHORT_SOURCES:
        return None

    found, base = resolve_compass_base(event, home=home, compass_dir=compass_dir)
    skill_path = base / "SKILL.md"
    agents_path = find_agents_md(event)
    session_id = str(event.get("session_id") or "")
    hook_state = state_dir(home)
    full_required = False

    if source in FULL_SOURCES:
        needed = needed_core_files(base, hook_state, session_id)
        card_available = has_core_card(base)
        compact_card = source == "compact" and not needed and card_available
        resume_card = source == "resume" and card_available
        if compact_card or resume_card:
            header = f"上下文刚被压缩/恢复（source={source}），先读要点卡和项目红线。"
            context = f"{header}\n\n{format_card_pointer(base, agents_path, unchanged=not needed)}"
            if source == "resume" and needed:
                context = f"{context}\n\n{format_needed(base, needed)}"
                ensure_reread_state(hook_state, session_id)
        else:
            full_required = True
            header = f"上下文刚被压缩/恢复，开工前先完整重读 compass（source={source}）。"
            skill_text = _read_text(skill_path) if found else None
            if skill_text:
                body = f"{header}\n\n## SKILL.md ({skill_path.as_posix()})\n{skill_text.strip()}"
            else:
                body = f"{header}\n未找到 SKILL.md，请按路径完整重读：{skill_path.as_posix()}"
            context = f"{body}\n\n{format_refs(base, agents_path=agents_path)}"
            if needed:
                context = f"{context}\n\n{format_needed(base, needed)}"
        recovery_text = _format_session_recovery(session_id, home, cwd=event.get("cwd"))
        if recovery_text:
            context = f"{context}\n\n{recovery_text}"
    else:
        context = f"SessionStart ({source}): 开工前请遵守 coding-compass 规矩，需要时先读 {skill_path.as_posix()}。"

    config_error = None
    if compass_local is not None:
        try:
            compass_local.load_local_config(home)
        except compass_local.LocalConfigError as exc:
            config_error = str(exc)
    if config_error:
        context = (f"{context}\n\n本机配置错误（{config_error}）。"
                   "本次只提示一次，不循环阻塞；修正本机配置前可选提醒会跳过。")
    ops_alerts = format_ops_alerts(home)
    if ops_alerts:
        context = f"{context}\n\n{ops_alerts}"

    if source in FULL_SOURCES and full_required:
        ensure_reread_state(hook_state, session_id)

    return {
        "hookSpecificOutput": {
            "hookEventName": "SessionStart",
            "additionalContext": context,
        }
    }


def main() -> None:
    """Read the SessionStart event from stdin and print additionalContext."""
    try:
        event = json.load(sys.stdin)
        if not isinstance(event, dict):
            return
        result = decide(event)
        if result:
            print(json.dumps(result, ensure_ascii=True))
    except Exception:
        return


if __name__ == "__main__":
    main()
