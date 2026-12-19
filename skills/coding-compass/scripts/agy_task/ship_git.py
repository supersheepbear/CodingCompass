"""Git and GitHub CLI invocation helpers for ship."""

import json
import os
from pathlib import Path
import subprocess
import sys
import uuid


def get_git_cmd() -> list[str]:
    """Return the git executable command prefix, supporting test overrides."""
    bin_override = os.environ.get("AGY_TASK_GIT_BIN")
    if bin_override:
        return [sys.executable, bin_override] if bin_override.endswith(".py") else [bin_override]
    return ["git"]


def get_gh_cmd() -> list[str]:
    """Return the gh executable command prefix, supporting test overrides."""
    bin_override = os.environ.get("AGY_TASK_GH_BIN")
    if bin_override:
        return [sys.executable, bin_override] if bin_override.endswith(".py") else [bin_override]
    return ["gh"]


def get_git_branch_sha(repo_path: Path, branch_name: str) -> str:
    cmd = get_git_cmd() + ["-C", str(repo_path), "rev-parse", branch_name]
    res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", check=True)
    return res.stdout.strip()


def _repo_flag(repo_slug: str | None) -> list[str]:
    return ["--repo", repo_slug] if repo_slug else []


def find_existing_pr(
    repo: Path, head_branch: str, remote: str, *, strict: bool = False
) -> tuple[dict | None, str | None, str | None]:
    """Return (open PR, repo slug, error); only an OPEN PR is reused.

    origin keeps the original bare branch lookup; other remotes resolve their
    GitHub repo and pass --repo. With strict, exhausted failures keep the error
    instead of being treated as no PR.
    """
    slug = None if remote == "origin" else remote_github_repo(repo, remote)
    command = get_gh_cmd() + [
        "pr", "view", head_branch, *_repo_flag(slug),
        "--json", "number,url,state,baseRefName",
    ]
    last_error = "gh pr view failed"
    for _ in range(2):
        try:
            res = subprocess.run(command, cwd=str(repo), capture_output=True, text=True)
        except OSError as exc:
            last_error = str(exc)
            continue
        if res.returncode != 0:
            message = (res.stderr or res.stdout).strip()
            if "no pull requests found" in message.casefold():
                return None, slug, None
            last_error = message or f"exit {res.returncode}"
            continue
        try:
            data = json.loads(res.stdout)
        except ValueError as exc:
            last_error = f"invalid JSON: {exc}"
            continue
        if isinstance(data, dict) and data.get("state") == "OPEN":
            return data, slug, None
        return None, slug, None
    return None, slug, last_error if strict else None


def remote_github_repo(repo_path: Path, remote: str) -> str | None:
    """Resolve the GitHub owner/name for the given git remote."""
    try:
        res = subprocess.run(
            get_git_cmd() + ["-C", str(repo_path), "remote", "get-url", remote],
            capture_output=True, text=True,
        )
    except OSError:
        return None
    if res.returncode != 0:
        return None
    from git_remotes import parse_github_remote
    return parse_github_remote(res.stdout)


def get_commit_subject(repo_path: Path, commit_sha: str) -> str:
    cmd = get_git_cmd() + ["-C", str(repo_path), "log", "-1", "--format=%s", commit_sha]
    res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    return res.stdout.strip()


def get_git_common_dir(repo_path: Path) -> Path:
    cmd = get_git_cmd() + ["-C", str(repo_path), "rev-parse", "--git-common-dir"]
    res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", check=True)
    raw = res.stdout.strip()
    p = Path(raw)
    return (repo_path / p).resolve() if not p.is_absolute() else p


def get_git_current_branch(repo_path: Path) -> str:
    cmd = get_git_cmd() + ["-C", str(repo_path), "branch", "--show-current"]
    res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", check=True)
    return res.stdout.strip()


_origin_fallback_warned: set[tuple[str, str]] = set()


def reset_origin_fallback_warnings() -> None:
    """Start a new ship run with a clean warning-dedup set."""
    _origin_fallback_warned.clear()


def resolve_base_ref(repo_path: Path, base_branch: str, *, prefer_origin: bool = False) -> str | None:
    """Resolve the base ref, warning once per run if a preferred origin ref is unavailable."""
    origin_ref = f"origin/{base_branch}"
    candidates = (origin_ref, base_branch) if prefer_origin else (base_branch, origin_ref)
    for candidate in candidates:
        res = subprocess.run(
            get_git_cmd() + ["-C", str(repo_path), "rev-parse", "--verify", candidate],
            check=False, capture_output=True, text=True,
        )
        if res.returncode == 0:
            if prefer_origin and candidate == base_branch:
                key = (str(Path(repo_path).resolve()), base_branch)
                if key not in _origin_fallback_warned:
                    _origin_fallback_warned.add(key)
                    print(f"Warning: '{origin_ref}' not found, using local base '{base_branch}'", file=sys.stderr)
            return candidate
    return None


def run_git(
    repo_path: Path | None, *args: str, input_text: str | None = None,
    input_bytes: bytes | None = None, text: bool = True,
) -> subprocess.CompletedProcess | None:
    if not repo_path:
        return None
    try:
        if text:
            return subprocess.run(
                get_git_cmd() + ["-C", str(repo_path), *args],
                input=input_text, capture_output=True, text=True,
                encoding="utf-8", errors="replace", check=False,
            )
        return subprocess.run(
            get_git_cmd() + ["-C", str(repo_path), *args],
            input=input_bytes, capture_output=True, check=False,
        )
    except OSError:
        return None


def _branch_patch_id(repo_path: Path, base_ref: str, sha: str) -> bytes | None:
    fork = run_git(repo_path, "merge-base", base_ref, sha, text=False)
    if fork is None or fork.returncode != 0 or not fork.stdout.strip():
        return None
    diff = run_git(
        repo_path, "diff", "--no-ext-diff", "--no-renames",
        fork.stdout.strip().decode("ascii"), sha, text=False,
    )
    if diff is None or diff.returncode != 0:
        return None
    if not diff.stdout:
        return b""
    patched = run_git(
        repo_path, "patch-id", "--verbatim", text=False, input_bytes=diff.stdout,
    )
    if patched is not None and patched.returncode == 0:
        ids = [line.split()[0] for line in patched.stdout.splitlines() if line.strip()]
        if len(ids) == 1:
            return ids[0]
    return b"".join(
        b"@@\n" if line.startswith(b"@@") else line
        for line in diff.stdout.splitlines(keepends=True)
    )


def same_branch_patch(
    repo_path: Path | None, base_branch: str | None, old_sha: str, head_sha: str,
) -> bool:
    """True when both commits carry the byte-identical own-branch patch against remote base."""
    if not repo_path or not base_branch or not old_sha or not head_sha:
        return False
    origin_ref = f"origin/{base_branch}"
    resolved = run_git(repo_path, "rev-parse", "--verify", origin_ref)
    if resolved is None or resolved.returncode != 0:
        return False
    old_id = _branch_patch_id(repo_path, origin_ref, old_sha)
    head_id = _branch_patch_id(repo_path, origin_ref, head_sha)
    return old_id is not None and old_id == head_id


def write_commit_receipt(repo_path: Path, commit_sha: str, record_path: Path, payload: dict) -> None:
    """Atomically write a commit-scoped JSON receipt after re-verifying HEAD did not move."""
    record_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = record_path.with_suffix(f".tmp.{uuid.uuid4().hex}")
    try:
        temporary.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        if get_git_branch_sha(repo_path, "HEAD") != commit_sha:
            raise ValueError("HEAD changed before recording receipt")
        os.replace(temporary, record_path)
    finally:
        temporary.unlink(missing_ok=True)
    if not record_path.is_file():
        raise OSError(f"receipt missing after write ({record_path})")


REBASE_REMINDER = "先变基或合入最新主线，在新提交上重跑完整测试再发"


def _lookup_and_compare_base(
    repo_path: Path, remote: str, base_branch: str, commit_sha: str, timeout: float,
) -> tuple[str, str]:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    base = get_git_cmd() + ["-C", str(repo_path)]
    ref = f"refs/heads/{base_branch}"
    try:
        lookup = subprocess.run(
            base + ["ls-remote", remote, ref],
            check=False, capture_output=True, text=True, encoding="utf-8",
            errors="replace", stdin=subprocess.DEVNULL, env=env, timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        detail = " ".join(str(exc).split())
        return "error", f"查询远端 {remote} 的目标分支 {base_branch} 失败：{detail}"
    if lookup.returncode != 0:
        detail = " ".join((lookup.stderr or lookup.stdout or "").split()) or f"exit {lookup.returncode}"
        return "error", f"查询远端 {remote} 的目标分支 {base_branch} 失败：{detail}"
    base_sha = ""
    for line in lookup.stdout.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1] == ref:
            base_sha = parts[0]
            break
    if not base_sha:
        return "error", f"远端 {remote} 上找不到目标分支 {base_branch}"
    try:
        ancestor = subprocess.run(
            base + ["merge-base", "--is-ancestor", base_sha, commit_sha],
            check=False, capture_output=True, text=True, encoding="utf-8",
            errors="replace", env=env,
        )
    except OSError as exc:
        return "error", f"核对 {remote}/{base_branch} 与待发布提交的关系失败：{exc}"
    if ancestor.returncode == 0:
        return "ok", ""
    return "behind", base_sha


def check_branch_freshness(
    repo_path: Path, remote: str, base_branch: str, head_branch: str,
    commit_sha: str, *, require_merge: bool, timeout: float = 15.0,
) -> str | None:
    """Refuse merge (or warn otherwise) when commit_sha lacks the remote base tip."""
    status, detail = _lookup_and_compare_base(
        repo_path, remote, base_branch, commit_sha, timeout,
    )
    if status == "ok":
        return None
    if status == "behind":
        reminder = (
            f"分支 {head_branch} 落后于 {remote}/{base_branch} 最新提交"
            f"（{detail[:12]} 不在待发布提交 {commit_sha[:12]} 里）；{REBASE_REMINDER}；"
            "可先 git fetch 再变基。"
        )
        if require_merge:
            return f"Refusal: {reminder}"
        print(f"Warning: {reminder}", file=sys.stderr)
        return None
    if require_merge:
        return f"Refusal: {detail}；无法确认分支是否跟上目标分支，{REBASE_REMINDER}。"
    return None


def fetch_origin(repo_path: Path, timeout: float = 10.0) -> None:
    """Best-effort quiet `git fetch origin` without prompting; ignores offline errors."""
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    base = get_git_cmd() + ["-C", str(repo_path)]
    chk = subprocess.run(base + ["remote", "get-url", "origin"], check=False, capture_output=True, stdin=subprocess.DEVNULL, env=env)
    if chk.returncode != 0:
        return
    try:
        subprocess.run(base + ["fetch", "--quiet", "origin"], check=False, capture_output=True, stdin=subprocess.DEVNULL, env=env, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        pass


def safe_delete_merged_branch(repo_root: Path, branch: str, target_ref: str) -> tuple[bool, str]:
    """Delete a local branch only if merged into HEAD or verified merged into target_ref."""
    if (branch or "").startswith("claude/"):
        return False, f"branch '{branch}' kept: desktop session branch"
    base = get_git_cmd() + ["-C", str(repo_root)]
    kw = {"check": False, "capture_output": True, "text": True, "encoding": "utf-8", "errors": "replace"}
    br_res = subprocess.run(base + ["branch", "-d", branch], **kw)
    if br_res.returncode == 0:
        return True, ""
    if target_ref.startswith(("origin/", "refs/remotes/")):
        cur = subprocess.run(base + ["symbolic-ref", "--quiet", "--short", "HEAD"], **kw)
        sha_res = subprocess.run(base + ["rev-parse", "--verify", f"refs/heads/{branch}^{{commit}}"], **kw)
        br_sha = sha_res.stdout.strip() if sha_res.returncode == 0 else ""
        if br_sha and (cur.returncode != 0 or cur.stdout.strip() != branch):
            if subprocess.run(base + ["merge-base", "--is-ancestor", br_sha, target_ref], **kw).returncode == 0:
                if subprocess.run(base + ["update-ref", "-d", f"refs/heads/{branch}", br_sha], **kw).returncode == 0:
                    return True, ""
    detail = " ".join((br_res.stderr or br_res.stdout).split())[:160]
    return False, f"branch '{branch}' kept: {detail}"


def _gh_err(res: subprocess.CompletedProcess) -> str:
    return " ".join((res.stderr or res.stdout).split()) or f"exit {res.returncode}"


def ensure_delete_branch_on_merge(
    repo_slug: str | None, gh_cmd: list[str] | None = None, *, dry_run: bool = False
) -> str | None:
    """Ensure delete_branch_on_merge is enabled on GitHub; warn on failure or dry-run."""
    if not repo_slug:
        return None
    base = gh_cmd or get_gh_cmd()
    kw = {
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": 10,
    }
    try:
        read = subprocess.run(base + ["api", f"repos/{repo_slug}", "--jq", ".delete_branch_on_merge"], check=False, **kw)
        if read.returncode != 0:
            return f"Warning: could not check delete_branch_on_merge for {repo_slug}: {_gh_err(read)}"
        if read.stdout.strip().lower() == "true":
            return None
        if dry_run:
            return f"Warning: delete_branch_on_merge is disabled for {repo_slug} (skipped in --dry-run)"
        patch = subprocess.run(base + ["api", "-X", "PATCH", f"repos/{repo_slug}", "-F", "delete_branch_on_merge=true"], check=False, **kw)
        if patch.returncode != 0:
            return f"Warning: could not enable delete_branch_on_merge for {repo_slug}: {_gh_err(patch)}"
    except (OSError, subprocess.SubprocessError) as exc:
        return f"Warning: could not configure delete_branch_on_merge for {repo_slug}: {' '.join(str(exc).split())}"
    return None
