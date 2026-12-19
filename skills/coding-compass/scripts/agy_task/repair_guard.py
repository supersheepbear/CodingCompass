"""Repair-phase gating for compass heavy runners and review/repair brief helpers."""

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import sys

from .agent_config import get_repair_enforcement_defaults, merge_repair_enforcement
from .compass_config import load_compass_config_value
from .repair_clock import extract_block_name, resolve_ticket_phase
from .run_folders import get_default_runs_dir, is_reserved_runs_entry
from .tickets import format_ticket_labels, parse_ticket


class RepairPhaseRefusal(ValueError):
    """Raised when a heavy command or full-suite runs during repair without override."""

    exit_code = 4


def load_repair_enforcement_config(cwd: Path | None = None) -> dict:
    """Merge agents.json defaults with project config overrides read through the unified reader."""
    cfg = get_repair_enforcement_defaults()
    if cwd is None:
        return cfg
    overrides: dict = {}
    for key in cfg:
        value, source, err = load_compass_config_value(cwd, key)
        if err:
            raise ValueError(f"{err} ({source})")
        if value is not None:
            overrides[key] = value
    return merge_repair_enforcement(cfg, overrides)


def _worktree_root(path: Path) -> Path:
    resolved = path.expanduser().resolve()
    try:
        res = subprocess.run(
            ["git", "-C", str(resolved), "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, timeout=2.0, check=False,
        )
        if res.returncode == 0 and res.stdout.strip():
            return Path(res.stdout.strip()).resolve()
    except OSError:
        pass
    return resolved


def _resolve_ticket_from_disk(runs_dir: Path, cwd: Path | None, ticket: str | None) -> tuple[list[dict], Path | None]:
    if ticket:
        parsed = parse_ticket(ticket)
        if not parsed:
            raise ValueError(f"invalid --ticket '{ticket}': expected 'owner/repo#N'")
        return [parsed], None

    target_root = _worktree_root(cwd) if cwd is not None else None
    if runs_dir.is_dir() and (run_id := (os.environ.get("AGY_TASK_RUN_ID") or "").strip()):
        run_dir = runs_dir / run_id
        run_json = run_dir / "run.json"
        if run_json.is_file():
            try:
                data = json.loads(run_json.read_text(encoding="utf-8"))
                links = data.get("ticket_links")
                raw_root = data.get("worktree") or data.get("cwd")
                same_wt = bool(raw_root) and (target_root is None or _worktree_root(Path(raw_root)) == target_root)
                if same_wt and isinstance(links, list) and links:
                    return links, run_dir
            except (OSError, ValueError):
                pass

    if target_root is not None and runs_dir.is_dir():
        matches = []
        for entry in runs_dir.iterdir():
            if not entry.is_dir() or is_reserved_runs_entry(entry.name):
                continue
            rjson = entry / "run.json"
            if not rjson.is_file():
                continue
            try:
                data = json.loads(rjson.read_text(encoding="utf-8"))
                raw_cwd = data.get("worktree") or data.get("cwd")
                links = data.get("ticket_links")
                if not raw_cwd or not isinstance(links, list) or not links:
                    continue
                if _worktree_root(Path(raw_cwd)) == target_root:
                    ts = str(data.get("updated_at") or data.get("created_at") or "")
                    matches.append((ts, rjson.stat().st_mtime, links, entry))
            except (OSError, ValueError):
                continue
        if matches:
            matches.sort(key=lambda item: (item[0], item[1]), reverse=True)
            return matches[0][2], matches[0][3]

    if cwd is not None:
        from git_remotes import resolve_git_github_repo

        repo = resolve_git_github_repo(cwd)
        if repo:
            br = subprocess.run(
                ["git", "-C", str(cwd), "rev-parse", "--abbrev-ref", "HEAD"],
                capture_output=True, text=True, timeout=2.0, check=False,
            )
            branch = br.stdout.strip() if br.returncode == 0 else ""
            nums = [int(m) for m in re.findall(r"(?:^|[-_/#])(\d+)(?=$|[-_/])", branch) if int(m) > 0]
            if len(dict.fromkeys(nums)) == 1:
                return [{"repo": repo, "number": nums[0]}], None
    return [], None


def _record_repair_override(
    runs_dir: Path, run_dir: Path | None, *, entry: str, cwd: Path | None, command: str | list[str], labels: list[str]
) -> None:
    cmd_str = command if isinstance(command, str) else " ".join(str(x) for x in command)
    record = json.dumps({
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "entry": entry,
        "phase": "repair",
        "tickets": labels,
        "cwd": str(cwd or ""),
        "command": cmd_str,
    }, ensure_ascii=False) + "\n"
    for folder in (runs_dir, *((run_dir,) if run_dir is not None and run_dir != runs_dir else ())):
        audit_file = folder / "repair_overrides.jsonl"
        try:
            folder.mkdir(parents=True, exist_ok=True)
            with audit_file.open("a", encoding="utf-8") as fh:
                fh.write(record)
        except OSError as exc:
            raise RepairPhaseRefusal(f"无法写入修复期放行记录 {audit_file}: {exc}；已拒绝启动长跑。") from exc


def enforce_heavy_repair_gate(
    *, entry: str, cwd: Path | str | None, command: str | list[str],
    allow_in_repair: bool = False, runs_dir: Path | None = None, ticket: str | None = None,
) -> str | None:
    """Refuse heavy/full-suite launches during disk-verified repair unless --allow-in-repair is set."""
    resolved_runs = (Path(runs_dir) if runs_dir else get_default_runs_dir()).expanduser().resolve()
    cwd_path = Path(cwd).expanduser().resolve() if cwd else Path.cwd().resolve()
    links, matched_run = _resolve_ticket_from_disk(resolved_runs, cwd_path, ticket)
    if not links:
        return None
    phase = resolve_ticket_phase(resolved_runs, links)
    if phase != "repair":
        return phase
    labels = format_ticket_labels(links)
    label_text = ", ".join(labels) or "当前工单"
    if not allow_in_repair:
        raise RepairPhaseRefusal(
            f"修复轮只跑改到的测试；大批测试等正式 PASS 后（工单 {label_text} 处于 repair 阶段；"
            "确需在修复轮放行请加 --allow-in-repair）。"
        )
    _record_repair_override(resolved_runs, matched_run, entry=entry, cwd=cwd_path, command=command, labels=labels)
    sys.stderr.write(f"[repair-gate] --allow-in-repair 已放行并记录 ({entry}, {label_text})\n")
    return phase


def append_review_requirements(text: str, cwd: Path) -> str:
    """Idempotently append baseline diff breakdown and mandatory review criteria."""
    extras = []
    if "## 本票改动统计" not in text:
        from .repair_diff import compute_diff_numstat, format_diff_summary, resolve_baseline_ref

        base_ref, label = resolve_baseline_ref(cwd, text)
        diff = compute_diff_numstat(cwd, base_ref, load_repair_enforcement_config(cwd)["path_prefixes"])
        if diff is not None:
            extras.append(f"## 本票改动统计（对照 {label} `{base_ref[:10]}`）\n{format_diff_summary(diff)}")
    if "按项目真实使用路径分的档位" not in text:
        extras.append("- 每条问题必须标明按项目真实使用路径分的档位（说明它落在哪条真实调用链上，对应 P0/P1/P2 等严重度）。")
    if "可以删除的代码" not in text or "原来的保护由谁接替" not in text:
        extras.append("- 如有冗余/死代码或临时补丁，必须列出可以删除的代码，并写明删掉后原来的保护由谁接替。")
    if not extras:
        return text
    header = "" if "## 审查附加要求" in text else "## 审查附加要求\n"
    return text.rstrip() + "\n\n" + header + "\n".join(extras) + "\n"


def append_repair_reminder(text: str, runs_dir: Path, ticket_links: list, group: str | None, cwd: Path, *, block: str | None = None) -> str:
    """Insert repair-phase scope reminder right before Reply contract: (or end) once."""
    if (group or "").strip().lower() in {"review", "smoke", "investigation", "roundtable"}:
        return text
    eff_block = block or extract_block_name(text)
    if resolve_ticket_phase(runs_dir, ticket_links, block=eff_block) != "repair" or "## 修复轮约束" in text:
        return text
    cfg = load_repair_enforcement_config(cwd)
    note = (
        "## 修复轮约束（工具强制生效中）\n"
        "- 当前处于修复轮：只跑本次改到的测试（用 `-k` 或具体测试文件），不要跑完整套件或 `exhaustive` 等大批测试；"
        "`agy-task.py full-suite` / `heavy-job` 在修复阶段默认直接拒绝。\n"
        f"- 每轮结束会自动统计代码净增减与测试耗时；单条测试超过 {cfg['long_test_seconds']} 秒、带 `-m exhaustive` 或完整套件会标红记入回执与 `status`。\n"
        "- 大批测试等正式审查 PASS 后再跑；确需在修复轮放行重入口需显式加 `--allow-in-repair`。"
    )
    if (idx := text.find("Reply contract:")) != -1:
        prefix, tail = text[:idx].rstrip(), text[idx:]
        return f"{prefix}\n\n{note}\n\n{tail}" if prefix else f"{note}\n\n{tail}"
    return text.rstrip() + "\n\n" + note + "\n"
