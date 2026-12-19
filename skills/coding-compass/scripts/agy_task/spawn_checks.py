"""Collect brief and environment failures before a worker is dispatched."""

import io
import logging
import os
import re
import subprocess
from argparse import Namespace
from contextlib import redirect_stderr
from dataclasses import dataclass
from pathlib import Path
from time import monotonic

import platform_ops

from .agent_config import load_agent_config, resolve_agent_model, spawn_fallback_hint
from .backends.commit import auto_commit_skip_reason
from .brief_rules import duplicate_heading_errors, extract_brief_sections
from .briefs import (
    append_progress_note,
    append_project_review_rules,
    apply_spawn_brief_header,
    validate_brief,
)
from .compass_config import load_compass_config_value, normalize_rel_path
from .dispatch_brief import append_spawn_tail
from .host_prepare import run_host_prepare_command
from .model_policy import ROLE_KEY_ALIASES, group_purpose, resolve_task_role
from .project_risk import (
    changed_paths_since_main,
    declared_high_risk_paths,
    systemd_low_risk_warning,
)
from .repair_guard import append_review_requirements
from .review_seat_default import review_seat_model
from .ticket_temp import COMPASS_TEMP_SUBDIR, run_temp_dir
from .tickets import TitleError, parse_timeout, validate_run_title_inputs

PROBE_TIMEOUT = 10.0
_TEMP_LINE = re.compile(r"(?m)^[ \t]*Temp dir:[ \t]*([^\n]*)$")
PI_TEMP_LINE = (
    "Temp dir: none. Do not create scratch files or temporary scripts; "
    "write any file you need inside the worktree at a path named in the brief."
)
logger = logging.getLogger(__name__)

REVIEW_PARAMS_ERROR = (
    "预审请写 --task-role pre_reviewer；正式审查请写 --review k/m --review-risk <档>"
)
REVIEW_PARAMS_WARNING = (
    "参数提醒：--group review 或 --task-role reviewer 没写 --agent 和 --review，可能不会登记成正式审查。"
)

WORKER_HIGH_RISK_WARNING = (
    "参数提醒：本单命中高风险（brief 写了风险档 high，或文件落在项目 high_risk_paths），"
    "建议改用 --task-role worker_high_risk（首选 DeepSeek，见 roles.worker_high_risk）；"
    "只提醒不拦。"
)
_HIGH_RISK_DECLARATION = re.compile(
    r"^[ \t]*(?:#+[ \t]*)?(?:风险档(?:位|级)?|风险等级)[ \t]*[:：]?[ \t]*(?:为|是)?[ \t]*(?:high\b|高)"
    r"|高风险"
    r"|^[ \t]*(?:#+[ \t]*)?risk(?:[ \t]+tier)?[ \t]*[:：]?[ \t]*(?:is[ \t]+)?high\b",
    re.IGNORECASE | re.MULTILINE,
)
_BRIEF_BODY_MARKER = "<!-- end-worker-brief-header -->"
_BRIEF_TAIL_MARKERS = ("\nReply contract:", "\n## 执行者须知（必须遵守）")
_PATH_SUFFIXES = {".py", ".md", ".json", ".toml", ".yaml", ".yml", ".sh", ".sql", ".txt", ".csv"}


def _review_dispatch_error(
    explicit: str | None,
    group: str | None,
    has_review: bool,
) -> str | None:
    """Refuse a review dispatch that names neither a role nor a review seat."""
    if explicit:
        return None
    if (group or "").strip().lower() == "review" and not has_review:
        return REVIEW_PARAMS_ERROR
    return None


def _entry_role(args: Namespace, group: str | None) -> str | None:
    """Return the purpose the entry point already knows; None means no reliable fact."""
    if getattr(args, "task_role", None):
        return None
    normalized = (group or "").strip().lower()
    if normalized == "review":
        return "reviewer" if getattr(args, "review", None) else "pre_reviewer"
    if group_purpose(normalized) is not None:
        return None
    if not normalized and os.environ.get("AGY_TASK_RUN_ID"):
        return "smoke"
    if not (getattr(args, "agent", None) or getattr(args, "model", None)):
        return "worker"
    return None


def _purpose_target(source: dict, purpose: str) -> str | None:
    """Return the first configured target for a purpose, falling back to worker."""
    roles = source.get("roles") or {}
    key = purpose if purpose in roles and not isinstance(roles[purpose], dict) else None
    if key is None:
        for name in roles:
            mapped = (
                "reviewer" if name.startswith("round1_reviewers")
                else ROLE_KEY_ALIASES.get(name, name)
            )
            if mapped == purpose:
                key = name
                break
    value = roles.get(key) if key else roles.get("worker")
    if isinstance(value, list):
        value = value[0] if value else None
    return value if isinstance(value, str) else None


def ensure_temp_root(prompt: str, agent: str) -> None:
    if agent != "pi" and any("<run-id>" in val for val in _TEMP_LINE.findall(prompt)):
        (platform_ops.temp_dir() / COMPASS_TEMP_SUBDIR).mkdir(parents=True, exist_ok=True)


def replace_temp_placeholder(prompt: str, folder: Path) -> str:
    def replace(match: re.Match[str]) -> str:
        return f"Temp dir: {folder.as_posix()}/" if "<run-id>" in match.group(1) else match.group(0)
    return _TEMP_LINE.sub(replace, prompt)


def materialize_temp_dir(
    prompt: str, agent: str, run_id: str, ticket_links: list[dict] | None = None
) -> str:
    if agent == "pi":
        return prompt
    if any("<run-id>" in val for val in _TEMP_LINE.findall(prompt)):
        folder = run_temp_dir(run_id, ticket_links=ticket_links, temp_root=platform_ops.temp_dir())
        folder.mkdir(parents=True, exist_ok=True)
        prompt = replace_temp_placeholder(prompt, folder)
    temp_path = extract_assigned_temp_dir(prompt, agent)
    return append_progress_note(prompt, temp_path)


def extract_assigned_temp_dir(prompt: str, agent: str) -> str | None:
    matches = [] if agent == "pi" else _TEMP_LINE.findall(prompt)
    val = matches[-1].strip() if matches else ""
    if not val or val.lower() == "none" or val.lower().startswith("none.") or "<run-id>" in val:
        return None
    return val.rstrip("/\\") or val


@dataclass
class SpawnInputs:
    prompt: str
    cwd: Path
    group: str | None
    review: tuple[int, int] | None
    agent: str
    model: str | None
    model_info: dict
    timeout: float | None
    schema: Path | None
    errors: list[str]
    warnings: list[str]
    task_role: str | None = None
    brief_body_offset: int | None = None
    reply_contract: bool = True
    read_dirs: list[str] | None = None


def _read_dir_target_errors(
    raw_dirs: list[str], mounts: list[tuple[Path, Path]], cwd: Path
) -> list[str]:
    """Reject read dirs inside the worktree or overlapping another read dir."""
    resolved_by_target = {target: resolved for resolved, target in mounts}
    entries: list[list[Path]] = []
    for raw in raw_dirs:
        original = Path(os.path.abspath(os.path.expanduser(raw)))
        entries.append([original, resolved_by_target[original]])
    problems: list[str] = []
    for index, paths in enumerate(entries):
        if any(path.is_relative_to(cwd) for path in paths):
            problems.append(f"--read-dir {str(paths[0])!r}: must not be inside the worktree")
        for other in entries[:index]:
            if any(
                a.is_relative_to(b) or b.is_relative_to(a)
                for a in paths for b in other
            ):
                problems.append(
                    f"--read-dir {str(paths[0])!r} overlaps --read-dir {str(other[0])!r}"
                )
                break
    return problems


def _brief_structure_errors(prompt: str, *, check_brief: bool) -> list[str]:
    """Run the brief's own constrained-heading checks before any injection."""
    return validate_brief(prompt) if check_brief else duplicate_heading_errors(prompt)


def _user_brief_text(prompt: str) -> str:
    """Strip injected header and tail so paths in boilerplate cannot trigger."""
    text = prompt.split(_BRIEF_BODY_MARKER, 1)[1] if _BRIEF_BODY_MARKER in prompt else prompt
    for marker in _BRIEF_TAIL_MARKERS:
        if marker in text:
            text = text.split(marker, 1)[0]
    return text


def _brief_file_paths(text: str, declared_files: list[str]) -> list[str]:
    """Return repository-relative paths found anywhere in the brief body."""
    candidates = re.findall(r"`([^`\n]+)`", text)
    candidates += re.findall(r"\]\(([^)\s]+)\)", text)
    candidates += re.findall(r"[^\s]+", re.sub(r"`[^`\n]+`", " ", text))
    paths: list[str] = []
    for raw in candidates:
        token = raw.strip().strip("'\"").rstrip(",.;:，。；：)")
        if not token or token.startswith(("~", "/", "#", "-")):
            continue
        if "://" in token or re.search(r"[<>*?{}\[\]$%|]", token):
            continue
        norm = normalize_rel_path(token)
        if not norm or norm == "." or ".." in Path(norm).parts:
            continue
        if ("/" not in norm and Path(norm).suffix.lower() not in _PATH_SUFFIXES
                and norm not in declared_files):
            continue
        if norm not in paths:
            paths.append(norm)
    return paths


def _hits_high_risk_path(files: list[str], dirs: list[str], paths: list[str]) -> bool:
    return any(
        path in files or any(path == d.rstrip("/") or path.startswith(d) for d in dirs)
        for path in paths
    )


def _worker_high_risk_hint(prompt: str, cwd: Path) -> str | None:
    """Warn only; never refuse a worker dispatched as task_role worker."""
    text = _user_brief_text(prompt)
    declared = bool(_HIGH_RISK_DECLARATION.search(text))
    if not declared and cwd.is_dir():
        files, dirs, err = declared_high_risk_paths(cwd)
        if not err:
            declared = _hits_high_risk_path(files, dirs, _brief_file_paths(text, files))
    return WORKER_HIGH_RISK_WARNING if declared else None


def prepare_spawn(args: Namespace) -> SpawnInputs:
    """Validate independent dispatch inputs without stopping at the first error."""
    errors: list[str] = []
    if not str(getattr(args, "why", None) or "").strip():
        errors.append("--why is required and cannot be empty")
    group, review = None, None
    try:
        group, review = validate_run_title_inputs(
            getattr(args, "group", None),
            getattr(args, "title", None),
            getattr(args, "new_ticket", None),
            getattr(args, "review", None),
            nested=bool(os.environ.get("AGY_TASK_RUN_ID")),
        )
    except TitleError as exc:
        errors.append(str(exc))
    prompt = ""
    brief_read = False
    try:
        prompt = Path(args.brief).resolve().read_text(encoding="utf-8")
        brief_read = True
    except FileNotFoundError:
        errors.append(f"Brief file not found: {Path(args.brief).resolve()}")
    except (OSError, UnicodeError) as exc:
        errors.append(f"Cannot read brief: {exc}")
    if brief_read and not prompt.strip():
        errors.append(f"Brief file is empty: {Path(args.brief).resolve()}")
    agent_name = getattr(args, "agent", None)
    model_name = getattr(args, "model", None)
    agent, model, model_info = agent_name or "", None, {}
    explicit = (getattr(args, "task_role", None) or "").strip() or None
    purpose = explicit or _entry_role(args, group) or group_purpose(group) or "worker"
    keep_legacy = explicit == "reviewer" or (
        (group or "").strip().lower() == "review" and purpose != "pre_reviewer"
    )
    seat_target = None
    try:
        seat_target = review_seat_model(args, group, review, purpose)
    except ValueError as exc:
        errors.append(str(exc))
    if seat_target:
        agent_name, model_name = seat_target.split("/", 1)
    try:
        if agent_name is None and model_name is None and not keep_legacy:
            target = _purpose_target(load_agent_config(), purpose)
            if target:
                agent_name, model_name = target.split("/", 1)
        agent, model, model_info = resolve_agent_model(
            agent_name=agent_name,
            model_name=model_name,
        )
    except ValueError as exc:
        errors.append(str(exc))
    task_role = None
    if agent and model:
        target = f"{agent}/{model}"
        entry = _entry_role(args, group)
        try:
            task_role = resolve_task_role(
                load_agent_config(),
                target,
                group=group,
                entry_role=entry,
                explicit=explicit,
            )
        except ValueError as exc:
            errors.append(str(exc))
    cwd = Path(args.cwd).resolve()
    header_file = getattr(args, "brief_header", None)
    brief_body = prompt
    body_offset = None
    reply_contract = False
    diagnostics = io.StringIO()
    try:
        with redirect_stderr(diagnostics):
            prompt, body_offset, standard_contract = apply_spawn_brief_header(
                prompt,
                header_file,
                getattr(args, "var", None),
                cwd=cwd,
                writable=auto_commit_skip_reason(group, task_role) is None,
            )
            reply_contract = standard_contract and not getattr(args, "no_reply_contract", False)
    except SystemExit:
        errors.extend(
            line.removeprefix("Error: ") for line in diagnostics.getvalue().splitlines()
        )
    except (OSError, UnicodeError) as exc:
        errors.append(f"Cannot read brief header: {exc}")
    check_brief = not getattr(args, "no_brief_check", False) and (
        os.environ.get("AGY_TASK_BRIEF_CHECK") != "0"
    )
    # A built-in prefix must not shift line numbers in diagnostics about the user's file.
    brief_source = brief_body if header_file is None else prompt
    structure_errors = _brief_structure_errors(brief_source, check_brief=check_brief)
    if not structure_errors and brief_source != prompt:
        structure_errors = duplicate_heading_errors(prompt)
    errors.extend(structure_errors)
    if group == "review":
        try:
            prompt = append_review_requirements(prompt, cwd)
            prompt = append_project_review_rules(prompt, cwd)
        except ValueError as exc:
            errors.append(str(exc))
    prompt = append_spawn_tail(
        prompt,
        args,
        agent=agent,
        model=model,
        group=group,
        task_role=task_role,
        reply_contract=reply_contract,
        cwd=cwd,
    )
    prompt, local_errors, warnings = collect_spawn_checks(
        prompt,
        cwd,
        agent,
        group,
        check_brief=check_brief,
        check_headings=False,
        task_role=task_role,
        run_host_prepare=not getattr(args, "_host_claim", False),
    )
    errors.extend(local_errors)
    if explicit == "reviewer" and not (
        getattr(args, "agent", None) or getattr(args, "review", None)
    ):
        warnings.append(REVIEW_PARAMS_WARNING)
    if review and review[0] == 1 and cwd.is_dir() and (
        (getattr(args, "review_risk", None) or "").strip().lower() == "low"
    ):
        hint = systemd_low_risk_warning(
            changed_paths_since_main(cwd), getattr(args, "review_risk", None)
        )
        if hint:
            warnings.append(hint)
    timeout = None
    try:
        timeout = parse_timeout(args.timeout)
    except ValueError as exc:
        errors.append(f"Invalid --timeout: {exc}")
    schema = Path(args.json_schema).resolve() if args.json_schema else None
    if schema and not schema.is_file():
        errors.append(f"JSON schema file not found: {schema}")
    read_dirs: list[str] = []
    raw_read_dirs = getattr(args, "read_dirs", None) or []
    if raw_read_dirs and agent == "zcode":
        from .backends.zcode import validate_read_dirs

        try:
            mounts = validate_read_dirs(raw_read_dirs)
            problems = _read_dir_target_errors(raw_read_dirs, mounts, cwd)
            if problems:
                raise ValueError("; ".join(problems))
            read_dirs = [str(target) for _source, target in mounts]
        except ValueError as exc:
            errors.append(str(exc))
    return SpawnInputs(
        prompt,
        cwd,
        group,
        review,
        agent,
        model,
        model_info,
        timeout,
        schema,
        errors,
        warnings,
        task_role,
        body_offset,
        reply_contract,
        read_dirs or None,
    )


def collect_spawn_checks(
    prompt: str,
    cwd: Path,
    agent: str,
    group: str | None,
    *,
    check_brief: bool,
    check_headings: bool = True,
    task_role: str | None = None,
    run_host_prepare: bool = True,
) -> tuple[str, list[str], list[str]]:
    """Return the delivered prompt and all local errors and warnings."""
    writable = auto_commit_skip_reason(group, task_role) is None
    errors = _brief_structure_errors(prompt, check_brief=check_brief) if check_headings else []
    warnings: list[str] = []
    if not cwd.is_dir():
        errors.append(f"CWD not found: {cwd}")
    temp_lines = _TEMP_LINE.findall(prompt)
    if not temp_lines:
        temp_label = platform_ops.temp_dir_label()
        instruction = (
            PI_TEMP_LINE
            if agent == "pi"
            else f"Temp dir: {temp_label}/compass/<ticket>/<run-id>/\n"
            "Put all scratch files and temporary scripts ONLY inside this assigned Temp dir; "
            f"never create directories or files directly under {temp_label} or anywhere else outside this Temp dir and the worktree.\n"
            "This Temp dir line is authoritative; ignore any other temp-folder wording."
        )
        prompt = prompt.rstrip() + "\n\n" + instruction + "\n"
    elif agent == "pi":
        for value in temp_lines:
            if value.strip() not in {"none", PI_TEMP_LINE.removeprefix("Temp dir: ")}:
                errors.append("pi has no writable temp dir")
    if (group or "").strip().lower() == "review" and "Approved decisions" not in {
        name for name, _ in extract_brief_sections(prompt)
    }:
        warnings.append(
            "Review brief has no ## Approved decisions section; reviewers may raise P1 only on behaviour not listed there"
        )
    if cwd.is_dir():
        from .repair_diff import is_main_worktree

        if is_main_worktree(cwd):
            warnings.append(
                f"工作目录 {cwd} 是仓库主工作树（非独立 linked worktree），"
                "建议用 `git worktree add` 另开工作树以免污染主分支。"
            )
    if writable and cwd.is_dir():
        from .backends.commit import RUNNER_GUARD_PATHS
        from .repair_diff import capture_dirty_paths

        dirty_paths = capture_dirty_paths(cwd, ignore=RUNNER_GUARD_PATHS)
        if dirty_paths:
            from .spawn import _dirty_symlink_hint

            hint = _dirty_symlink_hint(cwd, dirty_paths) or ""
            sample = ", ".join(dirty_paths[:5])
            suffix = (
                f" 等共 {len(dirty_paths)} 个文件"
                if len(dirty_paths) > 5
                else f"（共 {len(dirty_paths)} 个文件）"
            )
            errors.append(
                f"工作目录 {cwd} 已有未提交改动，拒绝启动写手：{sample}{suffix}。"
                f"请先提交或暂存已有改动，或用 `git worktree add` 另开干净工作树。{hint}"
            )
    host_prepare_ok = True
    if writable and cwd.is_dir() and run_host_prepare:
        host_errors = run_host_prepare_command(cwd, agent, writable=True)
        errors.extend(host_errors)
        host_prepare_ok = not host_errors
    if host_prepare_ok and writable and cwd.is_dir() and run_host_prepare:
        raw, source, err = load_compass_config_value(cwd, "preflight_command")
        if err:
            errors.append(err)
        elif raw is not None:
            if not isinstance(raw, str) or not raw.strip():
                errors.append(
                    f"Refusal: Invalid preflight_command in {source}: expected a non-empty command string"
                )
            else:
                try:
                    result = subprocess.run(
                        raw.strip(),
                        shell=True,
                        cwd=cwd,
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        timeout=PROBE_TIMEOUT,
                        check=False,
                    )
                    if result.returncode:
                        errors.append(
                            "preflight_command failed: "
                            f"{(result.stderr or result.stdout).strip() or result.returncode}"
                        )
                except subprocess.TimeoutExpired:
                    warnings.append(
                        "preflight_command timed out; continuing without verification"
                    )
                except OSError as exc:
                    errors.append(f"preflight_command failed: {exc}")
    if task_role in ("worker", "worker_hard") and (
        hint := _worker_high_risk_hint(prompt, cwd)
    ) is not None:
        warnings.append(hint)
    return prompt, errors, warnings


def check_spawn_accounts(
    agent: str = "agy",
    group: str | None = None,
    model: str | None = None,
    *,
    task_role: str | None = None,
) -> tuple[list[str], list[str]]:
    """Only reject confirmed exhaustion; never select or switch an account."""
    from .accounts import query_aswap_list, query_aswap_status

    try:
        deadline = monotonic() + PROBE_TIMEOUT
        ok, data, error = query_aswap_status(timeout=PROBE_TIMEOUT)
        if not ok:
            raise ValueError(error)
        if not isinstance(data, dict):
            raise TypeError("invalid status")
        if "accounts" not in data or data["accounts"] == []:
            ok, listed, error = query_aswap_list(timeout=max(0, deadline - monotonic()))
            if not ok:
                raise ValueError(error)
            if not isinstance(listed, dict):
                raise ValueError("invalid account list")
            data = {**data, "accounts": listed.get("accounts")}
        accounts = data.get("accounts")
        if not isinstance(accounts, list) or any(
            not isinstance(a, dict) for a in accounts
        ):
            raise ValueError("invalid accounts")
        if any(not isinstance(a.get("managed", True), bool) for a in accounts):
            raise TypeError("invalid managed flag")
        usable = [a for a in accounts if a.get("managed", True)]
        if not usable:
            raise ValueError("no managed accounts")
        exhausted = {"exhausted", "quota_exhausted", "resource_exhausted"}
        for account in usable:
            status = account.get("usageStatus")
            if not isinstance(status, str) or status.lower() not in exhausted | {"ok"}:
                raise ValueError("unknown account availability")
        if all(a["usageStatus"].lower() in exhausted for a in usable):
            return [
                "Quota confirmed exhausted for all managed agy accounts"
                + spawn_fallback_hint(agent, group, model_name=model, task_role=task_role)
            ], []
        return [], []
    except subprocess.TimeoutExpired:
        return [], ["Quota probe timed out; continuing without verification"]
    except Exception as exc:
        logger.debug("Quota probe failed", exc_info=True)
        detail = " ".join(str(exc).splitlines())
        return [], [f"Quota probe failed: {detail}; continuing without verification"]


def report_spawn_checks(errors: list[str], warnings: list[str]) -> None:
    """Print one diagnostic per line and refuse all collected errors together."""
    import sys

    for warning in warnings:
        sys.stderr.write(f"Warning: {warning}\n")
    for error in errors:
        sys.stderr.write(f"Error: {' '.join(error.splitlines())}\n")
    if errors:
        raise SystemExit(2)
