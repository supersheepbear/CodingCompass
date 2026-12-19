"""Brief building and output formatting for agy-task roundtable."""

from datetime import datetime, timezone
from pathlib import Path
import random
import re
import subprocess

from .roundtable_roles import ROLE_NAMES, ROLES, base_role_name


def _position_label(idx: int) -> str:
    return chr(ord("A") + idx) if idx < 26 else f"P{idx + 1}"


def get_baseline_sha(cwd: Path | None = None) -> str:
    """Get baseline git commit SHA or HEAD."""
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(cwd) if cwd else None,
            capture_output=True,
            text=True,
            check=True,
        )
        return proc.stdout.strip()
    except Exception:
        return "HEAD"


_SUMMARY_HEADING_RE = re.compile(r"^##\s+Summary for humans\b", re.I)
_SUMMARY_FIELD_RE = re.compile(
    r"(?i)^\s*[-*]?\s*(?:\*\*)?(?:asked|why|did|result|left)(?:\*\*)?\s*:"
)
_ANY_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s+")
_RECEIPT_META_RE = re.compile(
    r"(?i)^\s*(?:[-*]\s*)?(?:\*\*)?(?:conclusion|criteria|changed files|new suppressions|"
    r"commit|external effects|worktree state|exit paths|docs synced|validation run|"
    r"not verified|repair clock|risks/left|decision needed|probes|full[- ]suite runs|"
    r"结论|验收|未验证|待决定|修复时钟|风险|改动文件|提交|外部影响|工作区状态|退出路径|"
    r"文档同步|探针)\b"
)


def _remove_summary_sections(lines: list[str]) -> list[str]:
    out: list[str] = []
    index = 0
    while index < len(lines):
        if not _SUMMARY_HEADING_RE.match(lines[index]):
            out.append(lines[index])
            index += 1
            continue
        index += 1
        while index < len(lines):
            line = lines[index]
            if _ANY_HEADING_RE.match(line):
                break
            if not line.strip():
                look = index + 1
                while look < len(lines) and not lines[look].strip():
                    look += 1
                if look < len(lines) and _SUMMARY_FIELD_RE.match(lines[look]):
                    index += 1
                    continue
                break
            if not _SUMMARY_FIELD_RE.match(line) and line.startswith("#"):
                break
            index += 1
    return out


def extract_substantive_statement(raw_text: str) -> str:
    """Strip scope lock prefix and receipt/summary boilerplate from raw response."""
    if not raw_text:
        return ""
    lines = raw_text.strip().splitlines()
    while lines and lines[0].strip().startswith("Executing:"):
        lines.pop(0)
    text = "\n".join(_remove_summary_sections(lines)).strip()
    receipt_match = re.search(r"^##\s+Receipt\b", text, flags=re.M | re.I)
    if not receipt_match:
        return text
    before = text[:receipt_match.start()].strip()
    if before:
        return before
    after = text[receipt_match.end():]
    kept = []
    for line in after.splitlines():
        if re.match(r"^\s*VERDICT\s*:", line):
            break
        if _RECEIPT_META_RE.match(line):
            continue
        kept.append(line)
    return "\n".join(kept).strip()


def parse_vote_position(answer: str) -> str:
    """Parse substantive position string with support-with-conditions and Chinese opposition."""
    if not answer:
        return "无回答"
    ans_lower = answer.lower()
    if "support-with-conditions" in ans_lower or "有条件支持" in answer or "有条件" in answer:
        return "有条件支持"
    if "oppose" in ans_lower or "反对" in answer or "不赞成" in answer:
        return "反对"
    if "support" in ans_lower or "支持" in answer or "赞成" in answer:
        return "支持"
    return "审慎支持"


_DEEP_INVESTIGATION_CONTRACT = (
    "- Verify facts online when network/search is available; do not guess.\n"
    "- Attach a source URL for every external fact (or `file:line` for local code facts).\n"
    "- Explicitly list items you could not verify.\n"
    "- Run hands-on read-only checks/measurements whenever possible and include what you ran.\n"
    "- No word limit: explain thoroughly in full."
)


def build_round1_brief(
    role: str,
    why: str,
    question_text: str,
    cwd: Path | None = None,
) -> str:
    """Build round 1 brief for a role seat."""
    sha = get_baseline_sha(cwd)
    role_info = ROLES.get(base_role_name(role), {})
    role_prompt = role_info.get("prompt", "")

    return f"""## Goal
As the '{role}' seat, conduct a deep investigation of the motion below and state your position, strongest arguments, and biggest risk in full detail (no word limit).

## Why
Roundtable consultation: {why}

## Current state
Baseline commit: {sha}. Read-only investigation. Tools are limited to read/search/verification. Do not edit files. 只看主链路和相关日志，不泛读无关目录。

## Completion criteria
- [ ] Deep investigation completed with clear position, strongest arguments, biggest risk, and no word limit
{_DEEP_INVESTIGATION_CONTRACT}

## Validation
breadth: smallest

## Role: {role}
{role_prompt}

## Output Contract
State your position (support / oppose / support-with-conditions), your strongest arguments backed by evidence, and the biggest risk you see.
{_DEEP_INVESTIGATION_CONTRACT}

## Question
{question_text.strip()}
"""


def _redact_anonymous(text: str, items: list[dict]) -> str:
    """Strip declared role/model/tool identifiers from text for anonymous Round 2.

    Tokens come from this session's real targets, their declared
    ``anonymous_tokens`` (which already include call aliases chosen by the
    caller), and the agents actually used. There is no built-in brand list, so
    ordinary prose is only touched when a declared identity word matches.
    """
    clean = text or ""
    for sr in sorted({it.get("role", "") for it in items if it.get("role")}, key=len, reverse=True):
        clean = re.sub(re.escape(sr), "Role", clean)
    for r in ROLE_NAMES:
        clean = re.sub(re.escape(r), "Role", clean)
        en = ROLES[r]["en_name"]
        clean = re.sub(rf"\b{re.escape(en)}(?:-\d+)?\b", "Role", clean, flags=re.IGNORECASE)

    declared: set[str] = set()
    for item in items:
        model = str(item.get("model") or "")
        if model:
            declared.add(model)
            if "/" in model:
                declared.add(model.rsplit("/", 1)[-1])
        agent = str(item.get("agent") or "")
        if agent:
            declared.add(agent)
        for token in item.get("redaction_tokens") or []:
            if isinstance(token, str) and token.strip():
                declared.add(token.strip())
    for token in sorted(declared, key=len, reverse=True):
        clean = re.sub(rf"\b{re.escape(token)}\b", "model", clean, flags=re.IGNORECASE)
    return re.sub(r"^Executing:.*$", "", clean, flags=re.MULTILINE).strip()


def _seat_failure_reason(item: dict, substantive: str) -> str | None:
    """Return a concise failure/absence reason if a Round 1 seat did not produce a valid answer."""
    status = item.get("status")
    exit_code = item.get("exit_code")
    err = " ".join(str(item.get("error") or "").split())
    if status is not None and str(status).strip().upper() != "SUCCESS":
        status_label = str(status).strip().upper() or "ERROR"
        return f"status: {status_label}, error: {err}" if err else f"status: {status_label}"
    if exit_code is not None and exit_code != 0:
        return f"exit_code: {exit_code}, error: {err}" if err else f"exit_code: {exit_code}"
    if not substantive.strip():
        return f"absent (empty response; {err})" if err else "absent (empty response)"
    return None


def _prepare_round1_entries(
    round1_results: list[dict],
    *,
    anonymous: bool = True,
    seed: int | None = None,
    r1_dir: Path | None = None,
) -> list[dict]:
    """Order Round 1 seats, optionally write per-seat markdown files to r1_dir, and mark failures."""
    items = list(round1_results)
    if anonymous:
        rng = random.Random(seed) if seed is not None else random.Random()
        rng.shuffle(items)

    out_dir = Path(r1_dir).resolve() if r1_dir is not None else None
    if out_dir is not None:
        out_dir.mkdir(parents=True, exist_ok=True)

    prepared: list[dict] = []
    for idx, item in enumerate(items):
        letter = _position_label(idx)
        item_role = item.get("role", "")
        item_model = item.get("model", "")
        raw_body = item.get("answer") or ""
        raw_ans = extract_substantive_statement(raw_body) or raw_body.strip()
        failure_reason = _seat_failure_reason(item, raw_ans)

        entry = dict(item)
        entry["position_letter"] = letter
        if failure_reason is not None:
            entry["failed"] = True
            entry["failure_reason"] = (
                _redact_anonymous(failure_reason, items) if anonymous else failure_reason
            )
            entry["answer_file"] = None
        else:
            entry["failed"] = False
            entry["failure_reason"] = ""
            if out_dir is not None:
                body = _redact_anonymous(raw_ans, items) if anonymous else raw_ans
                header = (
                    f"# Position {letter}"
                    if anonymous
                    else f"# Position {letter} ({item_role} / {item_model})"
                )
                file_path = out_dir / f"position-{letter}.md"
                file_path.write_text(f"{header}\n\n{body}\n", encoding="utf-8")
                entry["answer_file"] = str(file_path.resolve())
            else:
                entry["answer_file"] = item.get("answer_file")
        prepared.append(entry)
    return prepared


def write_round1_answers(
    r1_dir: Path,
    round1_results: list[dict],
    *,
    anonymous: bool = True,
    seed: int | None = None,
) -> list[dict]:
    """Persist Round 1 substantive answers under r1_dir and return manifest entries for Round 2."""
    return _prepare_round1_entries(round1_results, anonymous=anonymous, seed=seed, r1_dir=r1_dir)


def build_round2_brief(
    role: str,
    why: str,
    question_text: str,
    round1_results: list[dict],
    anonymous: bool = True,
    cwd: Path | None = None,
    r1_dir: Path | None = None,
    seat_index: int | None = None,
) -> str:
    """Build round 2 cross-review brief referencing Round 1 answer file paths instead of inlining full text."""
    sha = get_baseline_sha(cwd)
    role_info = ROLES.get(base_role_name(role), {})
    role_prompt = role_info.get("prompt", "")

    if round1_results and all("position_letter" in it for it in round1_results):
        entries = list(round1_results)
    else:
        entries = _prepare_round1_entries(
            round1_results, anonymous=anonymous, r1_dir=r1_dir,
        )

    labels = [it["position_letter"] for it in entries]
    range_label = f"{labels[0]}–{labels[-1]}" if len(labels) > 1 else (labels[0] if labels else "A")

    own_pos = "Unknown"
    manifest_lines: list[str] = []
    answers_dir = Path(r1_dir).resolve() if r1_dir is not None else None
    if answers_dir is None:
        first_file = next((it.get("answer_file") for it in entries if it.get("answer_file")), None)
        if first_file:
            answers_dir = Path(first_file).resolve().parent

    if answers_dir is not None:
        manifest_lines.append(f"Round 1 answers dir: {answers_dir}")
        manifest_lines.append("")

    failed_labels: list[str] = []
    for item in entries:
        letter = item["position_letter"]
        item_role = item.get("role", "")
        item_model = item.get("model", "")
        item_seat_idx = item.get("seat_index")
        if (seat_index is not None and item_seat_idx == seat_index) or (
            seat_index is None and item_role == role
        ):
            own_pos = f"Position {letter}"

        label_prefix = (
            f"**Position {letter}**"
            if anonymous
            else f"**Position {letter}** ({item_role} / {item_model})"
        )
        if item.get("failed"):
            failed_labels.append(f"Position {letter}")
            reason = item.get("failure_reason") or "failed"
            manifest_lines.append(f"- {label_prefix}: **[FAILED / ABSENT — {reason}]**")
        else:
            answer_file = item.get("answer_file")
            if answer_file:
                manifest_lines.append(f"- {label_prefix}: `{answer_file}`")
            else:
                manifest_lines.append(f"- {label_prefix}: *(answer file path not provided)*")

    positions_block = "\n".join(manifest_lines)
    failed_note = (
        f"\nFailed/absent Round 1 seats (do not fabricate content for them): {', '.join(failed_labels)}."
        if failed_labels
        else ""
    )

    return f"""## Goal
As the '{role}' seat, read every available Round 1 answer file listed in the Positions section below in full and conduct a deep cross-review. Rebut the position you most disagree with, concede valid weaknesses, and rank available positions ({range_label}) (no word limit).

## Why
Roundtable consultation round 2: {why}

## Current state
Baseline commit: {sha}. Read-only investigation. Tools are limited to read/search/verification. Do not edit files. 只看主链路和相关日志，不泛读无关目录。

## Completion criteria
- [ ] Read all available Round 1 answer files listed below, note any failed/absent seats, rebut most disagreed position, concede valid weaknesses, and rank positions {range_label} (no word limit)
{_DEEP_INVESTIGATION_CONTRACT}

## Validation
breadth: smallest

## Role: {role}
{role_prompt}
Your position in round 1 was {own_pos}.
Round 1 full answers are stored in the files listed below (not inlined here); open and read every available file in full before responding.{failed_note}

## Positions
{positions_block}

## Output Contract
Read every other available seat's Round 1 answer file listed above before answering. Skip failed/absent seats and note their absence if relevant. Rebut the position you most disagree with, quoting the claim you're attacking. Concede any point in your own position that another position genuinely weakened. Rank available positions in {range_label} by persuasiveness, best to worst.
{_DEEP_INVESTIGATION_CONTRACT}

## Question
{question_text.strip()}
"""


def _network_section(round1_results: list[dict], round2_results: list[dict] | None) -> list[str]:
    rows = ["| 席位 | 轮次 | 请求联网 | 观察结果 | 证据 |", "| --- | --- | --- | --- | --- |"]
    labels = {"succeeded": "成功", "failed": "失败"}
    for round_num, results in ((1, round1_results), (2, round2_results or [])):
        for r in results:
            evidence = " ".join(str(r.get("network_evidence") or "无可核对证据").split()).replace("|", "\\|")
            rows.append(
                f"| {r.get('role', '未知')} | {round_num} | {'是' if r.get('network_requested') else '否'} | "
                f"{labels.get(r.get('network_outcome') or '', '未验证')} | {evidence} |"
            )
    return [
        "## 网络能力",
        "",
        *rows,
        "",
        "请求联网表示显式放开沙箱网络（codex/opencode）；agy/pi/commandcode 默认自带网络。观察值使用统一运行记录解析器：明确的抓取工具错误记失败；当前解析器不提供可核对的抓取正文，其余记未验证。",
        "",
    ]


def _is_excluded_optional(item: dict) -> bool:
    if not item.get("optional", False):
        return False
    clean = extract_substantive_statement(item.get("answer") or "").strip()
    return _seat_failure_reason(item, clean) is not None


def _seat_body(result: dict) -> str:
    """Show the seat's answer, or why it could not start/was excluded, instead of a blank record."""
    stmt = extract_substantive_statement(result.get("answer") or "").strip()
    if _is_excluded_optional(result):
        error = " ".join(str(result.get("error") or "").split())
        failure = _seat_failure_reason(result, stmt)
        return f"*(未计入: {error or failure})*"
    if stmt:
        return stmt
    error = " ".join(str(result.get("error") or "").split())
    return f"*(启动失败: {error})*" if error else "*(无回答)*"


def format_roundtable_result(
    roundtable_id: str,
    question_text: str,
    why: str,
    group: str | None,
    rounds: int,
    anonymous: bool,
    round1_results: list[dict],
    round2_results: list[dict] | None = None,
    network: bool = False,
    skipped_optional: list[dict] | None = None,
) -> str:
    """Format final roundtable report with required 5 sections in exact order."""
    r2 = round2_results or []
    vote_rows = []
    for r1_item in round1_results:
        role = r1_item.get("role", "未知")
        model = r1_item.get("model", "未知")
        seat_idx = r1_item.get("seat_index")
        clean_r1 = extract_substantive_statement(r1_item.get("answer") or "")
        r1_excluded = _is_excluded_optional(r1_item)
        pos = "未计入" if r1_excluded else parse_vote_position(clean_r1)
        r2_item = (
            next((x for x in r2 if seat_idx is not None and x.get("seat_index") == seat_idx), None)
            or next((x for x in r2 if x.get("role") == role), None)
        )
        if r2_item is None:
            r2_summary = "未计入" if r1_excluded else "无"
        else:
            r2_raw = (r2_item.get("answer", "") or "").strip()
            r2_clean = extract_substantive_statement(r2_raw)
            r2_as_opt = r2_item if "optional" in r2_item else {**r2_item, "optional": r1_item.get("optional", False)}
            if _is_excluded_optional(r2_as_opt):
                r2_summary = "未计入"
            else:
                r2_summary = (r2_clean[:60] + "...") if len(r2_clean) > 60 else (r2_clean or "无")
        vote_rows.append(f"| {role} | {model} | {pos} | {r2_summary} |")

    table_md = "\n".join([
        "| 角色 | 模型 | 轮次 1 立场 | 轮次 2 交叉评审结论 |",
        "| --- | --- | --- | --- |",
        *vote_rows,
    ])

    skeptic_entries = [
        (r.get("role", "怀疑者"), extract_substantive_statement(r.get("answer", "")).strip())
        for r in round1_results
        if base_role_name(r.get("role", "")) == "怀疑者" and not _is_excluded_optional(r)
    ]
    non_empty_skeptics = [(role_name, body) for role_name, body in skeptic_entries if body]
    if len(non_empty_skeptics) == 1:
        dissent = non_empty_skeptics[0][1]
    elif non_empty_skeptics:
        dissent = "\n\n".join(f"**[{role_name}]**\n{body}" for role_name, body in non_empty_skeptics)
    else:
        dissent = "暂无未被驳倒的反对意见。"

    lines = [
        f"# Roundtable: {roundtable_id}",
        "",
        f"- **议题**: {question_text.strip()}",
        f"- **Why**: {why}",
        f"- **Group**: {group or 'none'}",
        f"- **轮次**: {rounds} (匿名: {'是' if anonymous else '否'})",
        f"- **联网**: {'已开启（全席联网：codex/opencode 开启网络权限，其余后端默认可联网）' if network else '未请求'}",
        f"- **Timestamp**: {datetime.now(timezone.utc).isoformat()}",
        *[
            f"- **可选席位**: {str(s.get('reason') or s.get('target') or '').strip()}"
            for s in (skipped_optional or [])
            if str(s.get("reason") or s.get("target") or "").strip()
        ],
        "",
        "---",
        "",
        "## 结论",
        "[待 Supervisor 综合评判填写] 各视角独立陈述与交叉评审已汇总如下。",
        "",
        "## 共识",
        "[待 Supervisor 从各席位回答中提炼]",
        "",
        "## 未被驳倒的反对意见",
        dissent,
        "",
        "## 投票表",
        table_md,
        "",
        "## 什么会改变结论",
        "[待 Supervisor 根据各席位假设与边界裁定]",
        "",
        *_network_section(round1_results, round2_results),
        "---",
        "",
        "## 详细记录",
        "### 轮次 1: 独立陈述",
    ]
    for r in round1_results:
        lines.extend([
            f"#### [{r.get('role', '未知')}] 模型: {r.get('model')} (状态: {r.get('status', 'UNKNOWN')})",
            _seat_body(r),
            "",
        ])
    if r2:
        lines.append("### 轮次 2: 交叉评审")
        for r in r2:
            lines.extend([
                f"#### [{r.get('role', '未知')}] 模型: {r.get('model')} (状态: {r.get('status', 'UNKNOWN')})",
                _seat_body(r),
                "",
            ])
    return "\n".join(lines)


def format_answers_md(
    roundtable_id: str,
    question_text: str,
    why: str,
    group: str | None,
    results: list[dict],
) -> str:
    """Backward compatibility wrapper formatting results with 5 sections."""
    return format_roundtable_result(
        roundtable_id=roundtable_id,
        question_text=question_text,
        why=why,
        group=group,
        rounds=1,
        anonymous=False,
        round1_results=results,
    )
