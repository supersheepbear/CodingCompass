"""Best-effort GitHub label and comment actions for the progress board."""

from __future__ import annotations
import json
import os
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .run_folders import get_default_runs_dir
from .ship_git import get_gh_cmd

GH_TIMEOUT = 15

def _run_gh(args: list[str]) -> tuple[int, str, str]:
    try:
        result = subprocess.run(
            get_gh_cmd() + args, capture_output=True, text=True,
            timeout=GH_TIMEOUT, check=False,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        return 1, "", str(exc)
    return (
        result.returncode,
        (result.stdout or "").strip(),
        (result.stderr or result.stdout or "").strip(),
    )

def _label(repo: str, number: int, flag: str, label: str) -> str | None:
    rc, _out, err = _run_gh(["issue", "edit", str(number), "-R", repo, flag, label])
    return None if rc == 0 else (err or f"gh 退出码 {rc}")

def set_state_label(repo: str, number: int, label: str) -> str | None:
    """Add one state label; return a short failure reason or None."""
    return _label(repo, number, "--add-label", label)

def remove_state_label(repo: str, number: int, label: str) -> str | None:
    """Remove one state label; return a short failure reason or None."""
    return _label(repo, number, "--remove-label", label)

def claim_comment(repo: str, number: int, run_id: str, session_id: str | None = None) -> str | None:
    """Leave one claim comment naming the run and supervisor session."""
    parts = [f"已认领：worker {run_id}"]
    if session_id:
        parts.append(f"会话 {session_id}")
    rc, _out, err = _run_gh(
        ["issue", "comment", str(number), "-R", repo, "--body", " · ".join(parts)]
    )
    return None if rc == 0 else (err or f"gh 退出码 {rc}")

def _stamp_path(repo: str, number: int, runs_dir: Path | None) -> Path:
    safe_repo = repo.casefold().replace("/", "__")
    return (runs_dir or get_default_runs_dir()).expanduser() / "_panel" / "board_comments" / f"{safe_repo}__{number}.json"

def post_summary_comment(
    repo: str, number: int, body: str, *, marker: str | None = None,
    runs_dir: Path | None = None,
) -> str | None:
    """Post one summary comment, guarded by a marker and a local stamp."""
    stamp = _stamp_path(repo, number, runs_dir)
    try:
        if stamp.is_file():
            return None
    except OSError:
        return None
    text = str(body).rstrip() + "\n\n" + (
        marker or f"<!-- compass-board-summary:{repo.casefold()}#{number} -->"
    )
    rc, _out, err = _run_gh(["issue", "comment", str(number), "-R", repo, "--body", text])
    if rc != 0:
        return err or f"gh 退出码 {rc}"
    try:
        stamp.parent.mkdir(parents=True, exist_ok=True)
        handle, temporary = tempfile.mkstemp(
            prefix=f".{stamp.name}.", suffix=".tmp", dir=str(stamp.parent)
        )
        try:
            with os.fdopen(handle, "w", encoding="utf-8") as stream:
                json.dump(
                    {"repo": repo, "number": number, "at": datetime.now(timezone.utc).isoformat()},
                    stream, ensure_ascii=False, indent=2,
                )
                stream.write("\n")
            os.replace(temporary, stamp)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
    except OSError as exc:
        sys.stderr.write(f"Warning: 写关单评论标记失败：{exc}\n")
    return None

def merge_target_repo(pr_url: str | None, pr_repo: str | None) -> str | None:
    """Return the repo gh pr merge acts on: explicit remote repo, else PR URL repo."""
    if pr_repo:
        return pr_repo
    parts = str(pr_url or "").strip().rstrip("/").split("/")
    if len(parts) >= 7 and parts[-2] == "pull" and parts[-4] and parts[-3]:
        return f"{parts[-4]}/{parts[-3]}"
    return None


def post_ruling_comments(
    refs: list[dict[str, Any]], runs_dir: Path, pr_number: str, pr_repo: str | None,
) -> None:
    """Best-effort post each ticket's rulings file after the PR is really merged."""
    if not pr_repo:
        print("提示：算不出合并目标仓库，跳过贴裁定评论。", file=sys.stderr)
        return
    if not refs:
        return
    from .decisions import resolve_parent_session_id

    sid = resolve_parent_session_id(Path(runs_dir).expanduser())
    if sid == "_unlinked":
        print("提示：找不到当前会话，跳过贴裁定评论。", file=sys.stderr)
        return
    plan_dir = Path(runs_dir).expanduser() / "_plans" / sid
    pending = []
    for ref in refs:
        ruling_file = plan_dir / f"{ref['number']}-rulings.md"
        if not ruling_file.is_file():
            print(f"提示：没有找到裁定文件 {ruling_file}，跳过贴评论。", file=sys.stderr)
            continue
        pending.append((ref, ruling_file))
    if not pending:
        return
    rc, out, err = _run_gh([
        "pr", "view", str(pr_number), "--repo", pr_repo, "--json", "state",
    ])
    if rc != 0:
        reason = err or f"gh 退出码 {rc}"
        print(f"提示：确认 PR #{pr_number} 合并状态失败（{reason}），跳过贴裁定评论。", file=sys.stderr)
        return
    try:
        state = str(json.loads(out).get("state") or "")
    except (TypeError, ValueError):
        state = ""
    if state.upper() != "MERGED":
        print(f"提示：PR #{pr_number} 还不是 MERGED 状态（{state or '未知'}），跳过贴裁定评论。", file=sys.stderr)
        return
    for ref, ruling_file in pending:
        rc, _out, err = _run_gh([
            "issue", "comment", str(ref["number"]), "--repo", ref["repo"],
            "--body-file", str(ruling_file),
        ])
        if rc != 0:
            reason = err or f"gh 退出码 {rc}"
            print(f"Warning: 贴裁定评论失败 {ref['repo']}#{ref['number']}：{reason}", file=sys.stderr)


def post_closed_summary(
    repo: str, number: int, row: dict[str, Any], warnings: list[str] | None = None,
    *, runs_dir: Path | None = None,
) -> None:
    """Post the once-only close summary used by sync and ship --merge."""
    lines = [f"进度板已关闭 {repo}#{number}，并删掉这一行。"]
    for key, label in (("title", "工单"), ("stage", "关闭时阶段")):
        value = str(row.get(key) or "").strip()
        if value:
            lines.append(f"{label}：{value}")
    try:
        import board_timeline

        steps = [str(item.get("text") or "").strip() for item in board_timeline.load_timeline((repo, number), f"t{number}")[-3:]]
        steps = [step for step in steps if step]
        if steps:
            lines.append("时间线：" + "；".join(steps))
    except Exception:
        pass
    reason = post_summary_comment(repo, number, "\n".join(lines), runs_dir=runs_dir)
    if reason and warnings is not None:
        warnings.append(f"贴关单时间线评论失败 {repo}#{number}：{reason}")
