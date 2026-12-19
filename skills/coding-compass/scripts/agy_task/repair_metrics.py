"""Per-turn test-command timing and repair long-test alerts."""

from datetime import datetime, timezone
import json
from pathlib import Path
import re
import shlex

from run_history.stream_steps import parse_steps

from .repair_diff import compute_diff_numstat, format_diff_summary

_SHELL_TOOLS = {"run_command", "command_execution", "bash", "powershell", "shell", "exec", "run_shell_command", "exec_command"}
_SEARCH_OR_INSPECT = {
    "rg", "grep", "egrep", "fgrep", "pgrep", "pkill", "tail", "head",
    "cat", "git", "echo", "sed", "awk", "find", "ls", "cp", "mv", "rm", "touch", "chmod", "mkdir",
}
_UV_VALUE_FLAGS = {"--project", "--directory", "-C", "--with", "--python", "--package", "-p"}
_PY_SKIP_FLAGS = {"-B", "-E", "-O", "-OO", "-s", "-S", "-u", "-v", "-q", "-P"}
_LEADING_CD_RE = re.compile(r"^\s*cd\s+(?:'[^']*'|\"[^\"]*\"|\S+)\s*&&\s*")
_INFO_FLAGS = {"-h", "--help"}
_PYTEST_INFO_FLAGS = _INFO_FLAGS | {"--collect-only", "--co", "--version", "-V"}


def _split_shell_segments(cmd: str) -> list[str]:
    segs, buf, quote, i, n = [], [], None, 0, len(cmd)
    while i < n:
        ch = cmd[i]
        if quote:
            buf.append(ch)
            if ch == "\\" and quote == '"' and i + 1 < n:
                i += 1
                buf.append(cmd[i])
            elif ch == quote:
                quote = None
        elif ch in ("'", '"'):
            quote = ch
            buf.append(ch)
        elif ch in (";", "|", "\n") or (ch == "&" and (i == 0 or cmd[i - 1] != ">")):
            if buf:
                segs.append("".join(buf))
                buf = []
            i += 1 if cmd[i:i + 2] in ("&&", "||", "|&") else 0
        else:
            buf.append(ch)
        i += 1
    return [*segs, "".join(buf)] if buf else segs


def _normalize_command(raw_cmd: str) -> str:
    cmd = _LEADING_CD_RE.sub("", raw_cmd.strip())
    try:
        toks = shlex.split(cmd)
        if len(toks) >= 3 and Path(toks[0]).name.lower() in {"bash", "sh", "zsh", "dash"}:
            for idx in range(1, len(toks) - 1):
                if not toks[idx].startswith("-"):
                    break
                if "c" in toks[idx][1:] and idx + 1 == len(toks) - 1:
                    cmd = toks[idx + 1]
                    break
    except ValueError:
        return cmd
    return _LEADING_CD_RE.sub("", cmd.strip())


def _has_exhaustive_tokens(tokens: list[str]) -> bool:
    for i, tok in enumerate(tokens):
        expr = tokens[i + 1] if tok == "-m" and i + 1 < len(tokens) else (tok[2:] if tok.startswith("-m") and len(tok) > 2 else None)
        if expr and re.search(r"\bexhaustive\b", expr) and not re.search(r"\bnot\s+exhaustive\b", expr):
            return True
    return False


def _strip_env_prefix(tokens: list[str]) -> list[str]:
    i = 1 if tokens and Path(tokens[0]).name.lower() == "env" else 0
    while i < len(tokens) and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", tokens[i]):
        i += 1
    return tokens[i:]


def _is_agy_full_suite(tokens: list[str]) -> bool:
    if not tokens or Path(tokens[0]).stem.lower() not in {"agy-task", "agy_task"} or len(tokens) < 2:
        return False
    if tokens[1] == "full-suite":
        return True
    if tokens[1] == "heavy-job":
        return "--purpose=full-suite" in tokens[2:] or any(
            tokens[i] == "--purpose" and i + 1 < len(tokens) and tokens[i + 1] == "full-suite"
            for i in range(2, len(tokens))
        )
    return False


def _has_own_flag(args: list[str], flags: set[str]) -> bool:
    before_sep = args[:args.index("--")] if "--" in args else args
    return any(tok in flags for tok in before_sep)


def _classify_entry(tokens: list[str]) -> tuple[str, bool] | None:
    name, stem = Path(tokens[0]).name.lower(), Path(tokens[0]).stem.lower()
    if stem == "pytest":
        return ("none", False) if _has_own_flag(tokens[1:], _PYTEST_INFO_FLAGS) else ("pure", False)
    if name == "run_fast.py" or stem == "run_fast":
        return ("none", False) if _has_own_flag(tokens[1:], _INFO_FLAGS) else ("pure", False)
    if name == "run_full.py" or stem == "run_full":
        return ("none", False) if _has_own_flag(tokens[1:], _INFO_FLAGS) else ("pure", True)
    if _is_agy_full_suite(tokens):
        return ("none", False) if _has_own_flag(tokens[2:], _INFO_FLAGS) else ("pure", True)
    return None


def _classify_exec_tokens(tokens: list[str], norm_pats: set[str]) -> tuple[str, bool]:
    if not tokens:
        return "none", False
    base = Path(tokens[0]).name.lower()
    if base in _SEARCH_OR_INSPECT or ((base.startswith("python") or base == "py") and "-c" in tokens[1:]):
        return "none", False
    if base == "uv" and tokens[1:2] == ["run"]:
        i = 2
        while i < len(tokens) and tokens[i].startswith("-"):
            if tokens[i] == "--":
                i += 1
                break
            i += 2 if tokens[i] in _UV_VALUE_FLAGS else 1
        return _classify_exec_tokens(_strip_env_prefix(tokens[i:]), norm_pats)
    if (direct := _classify_entry(tokens)) is not None:
        return direct
    if base.startswith("python") or base == "py":
        i = 1
        while i < len(tokens) and tokens[i] in _PY_SKIP_FLAGS:
            i += 1
        rest = tokens[i:]
        if len(rest) >= 2 and rest[0] == "-m":
            mod = rest[1].split(".")[0].lower()
            if mod == "pytest":
                return ("none", False) if _has_own_flag(rest[2:], _PYTEST_INFO_FLAGS) else ("pure", False)
            if mod == "unittest":
                if _has_own_flag(rest[2:], _INFO_FLAGS):
                    return "none", False
                return "pure", "discover" in rest[2:]
            return ("unknown", False) if mod in norm_pats else ("none", False)
        if rest and (py_entry := _classify_entry(rest)) is not None:
            return py_entry
    matched = any(p == Path(a).name.lower() or p in Path(a).stem.lower() for a in tokens for p in norm_pats)
    return ("unknown", False) if matched else ("none", False)


def _analyze_segment(seg: str, norm_pats: set[str]) -> tuple[str, bool, bool]:
    try:
        tokens = shlex.split(seg)
    except ValueError:
        low = seg.lower()
        unclear = any(p in low for p in (*norm_pats, "run_full", "full-suite", "unittest"))
        return ("unknown" if unclear else "none"), False, False
    tokens = _strip_env_prefix(tokens)
    kind, is_suite = _classify_exec_tokens(tokens, norm_pats)
    is_exh = (kind != "none") and _has_exhaustive_tokens(tokens)
    return kind, is_suite, is_exh


def _analyze_command(raw_cmd: str, norm_pats: set[str]) -> tuple[str, bool, bool]:
    segs = [s for s in _split_shell_segments(_normalize_command(raw_cmd)) if s.strip()]
    if not segs:
        return "none", False, False
    analyzed = [_analyze_segment(seg, norm_pats) for seg in segs]
    if len(analyzed) == 1:
        return analyzed[0]
    any_test = any(k != "none" for k, _, _ in analyzed)
    return ("unknown" if any_test else "none"), any(s for _, s, _ in analyzed), any(e for _, _, e in analyzed)


def _parse_iso(ts: str | None) -> float | None:
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp() if isinstance(ts, str) and ts.strip() else None
    except ValueError:
        return None


def compute_test_timing(
    stream_path: Path, started_at: str | None, ended_at: str | None, agent: str | None, patterns: list[str],
    *, steps: list[dict] | None = None, long_test_seconds: int = 120,
) -> dict:
    """Time unambiguous test calls from step durations; detect repair long-test violations."""
    parsed = steps if steps is not None else (parse_steps(stream_path, tool=agent) if stream_path.is_file() else [])
    norm_pats = {"pytest"} | {p.lower().removesuffix(".py") for p in patterns if p} | {p.lower() for p in patterns if p}
    test_sec, known_cmds, unknown_cmds = 0.0, 0, 0
    long_candidates = []
    for step in parsed:
        if (step.get("tool_name") or "").lower() not in _SHELL_TOOLS:
            continue
        raw_cmd = str(step.get("args") or "")
        kind, is_suite, is_exh = _analyze_command(raw_cmd, norm_pats)
        if kind == "none" and not is_suite:
            continue
        dur = step.get("duration")
        valid_dur = float(dur) if (kind == "pure" and isinstance(dur, (int, float)) and dur >= 0) else None
        if valid_dur is not None:
            test_sec += valid_dur
            known_cmds += 1
        else:
            unknown_cmds += 1

        reasons = []
        if valid_dur is not None and valid_dur > long_test_seconds:
            reasons.append(f"耗时 {valid_dur:.1f}s > {long_test_seconds}s")
        if is_exh:
            reasons.append("带 -m exhaustive")
        if is_suite:
            reasons.append("完整套件命令")
        if reasons:
            long_candidates.append({"command": raw_cmd[:200], "seconds": round(valid_dur, 2) if valid_dur is not None else None, "reasons": reasons})

    t0, t1 = _parse_iso(started_at), _parse_iso(ended_at)
    turn_sec = max(0.0, t1 - t0) if (t0 is not None and t1 is not None and t1 >= t0) else None
    timing_known = not (unknown_cmds > 0 and known_cmds == 0)
    ratio = (test_sec / turn_sec) if (timing_known and turn_sec and turn_sec > 0) else None
    return {
        "test_seconds": round(test_sec, 2) if timing_known else None,
        "test_minutes": round(test_sec / 60.0, 2) if timing_known else None,
        "turn_seconds": round(turn_sec, 2) if turn_sec is not None else None,
        "test_ratio": round(ratio, 4) if ratio is not None else None,
        "test_commands": known_cmds + unknown_cmds,
        "unknown_timing_commands": unknown_cmds,
        "_long_candidates": long_candidates,
    }


def _write_long_test_records(turn_dir: Path, long_tests: list[dict], long_minutes: float) -> None:
    payload = json.dumps({
        "turn": turn_dir.name,
        "long_test_count": len(long_tests),
        "long_test_minutes": long_minutes,
        "long_tests": long_tests,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }, indent=2, ensure_ascii=False)
    try:
        (turn_dir / "repair_long_tests.json").write_text(payload, encoding="utf-8")
        if turn_dir.parent.name == "turns":
            (turn_dir.parent.parent / "repair_long_tests.json").write_text(payload, encoding="utf-8")
    except OSError:
        pass


def attach_turn_metrics(
    result_payload: dict, *, cwd: Path, turn_dir: Path, stream_path: Path,
    start_sha: str | None, dirty_baseline: bool = False, agent: str | None, phase: str | None,
    cfg: dict | None = None,
) -> dict:
    """Compute and store turn diff, test-time metrics, repair long-test flags, and warnings."""
    if cfg is None:
        from .repair_guard import load_repair_enforcement_config
        cfg = load_repair_enforcement_config(cwd)
    diff = compute_diff_numstat(
        cwd, start_sha, cfg["path_prefixes"],
        end_ref=result_payload.get("auto_commit"), dirty_baseline=dirty_baseline,
    )
    timing = compute_test_timing(
        stream_path, result_payload.get("started_at"), result_payload.get("ended_at"),
        agent, cfg["test_command_patterns"], long_test_seconds=int(cfg.get("long_test_seconds", 120)),
    )
    long_candidates = timing.pop("_long_candidates", [])
    long_tests = long_candidates if phase == "repair" else []
    long_minutes = round(sum(float(x.get("seconds") or 0.0) for x in long_tests) / 60.0, 1)
    if phase == "repair" and long_tests:
        _write_long_test_records(turn_dir, long_tests, long_minutes)
    warnings = []
    if phase == "repair":
        src_net = ((diff or {}).get("src") or {}).get("net", 0)
        if src_net > cfg["src_net_warn_lines"]:
            warnings.append(f"WARNING: 修复轮 src/ 净增 {src_net} 行，超过阈值 {cfg['src_net_warn_lines']} 行（疑偏离修复目标）")
        if (ratio := timing.get("test_ratio")) is not None and ratio > cfg["test_time_warn_ratio"]:
            prefix = "至少 " if timing.get("unknown_timing_commands") else ""
            warnings.append(f"WARNING: 修复轮测试耗时占比 {prefix}{ratio * 100:.1f}%（{timing['test_minutes']:.2f}m），超过阈值 {cfg['test_time_warn_ratio'] * 100:.0f}%（疑跑了过多测试）")
    metrics = {
        "phase": phase, "diff": diff, "timing": timing,
        "long_tests": long_tests, "long_test_count": len(long_tests), "long_test_minutes": long_minutes,
        "warnings": warnings,
    }
    result_payload["turn_metrics"] = metrics
    return metrics


def format_turn_metrics_lines(data: dict) -> list[str]:
    """Render concise lines for turn_metrics in result.json."""
    metrics = data.get("turn_metrics") if isinstance(data, dict) else None
    if not isinstance(metrics, dict):
        return []
    lines = [f"diff_metrics: {format_diff_summary(metrics['diff'])}"] if metrics.get("diff") else []
    if timing := metrics.get("timing") or {}:
        t_min, cmds, unk = timing.get("test_minutes"), timing.get("test_commands", 0), timing.get("unknown_timing_commands", 0)
        turn_s, ratio = timing.get("turn_seconds"), timing.get("test_ratio")
        if t_min is None:
            lines.append(f"test_time: 未知（检测到 {cmds} 条测试相关命令，未拿到纯 pytest 单步耗时）")
        else:
            bound = "下界 >=" if unk else ""
            unk_note = f"，另有 {unk} 条未知/混合" if unk else ""
            pct = f" ({bound}{ratio * 100:.1f}%, {cmds} cmds{unk_note})" if (turn_s is not None and ratio is not None) else f" ({cmds} cmds{unk_note})"
            lines.append(f"test_time: {'>=' if unk else ''}{t_min:.2f}m{f' / {turn_s / 60:.2f}m' if turn_s is not None else ''}{pct}")
    if (long_cnt := metrics.get("long_test_count") or 0) > 0:
        lines.append(f"⚠ 修复轮长测试 {long_cnt} 条 / {float(metrics.get('long_test_minutes') or 0.0):.1f} 分钟")
    lines.extend(metrics.get("warnings") or [])
    return lines
