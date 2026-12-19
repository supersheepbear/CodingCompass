"""Ticket caching, ticket link inference, and spec lookup."""

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from typing import List, Optional, Union

import git_remotes
import platform_ops

resolve_git_github_repo = git_remotes.resolve_git_github_repo


def get_ticket_cache_path(repo: str, runs_dir: Optional[Union[str, Path]] = None) -> Path:
    """Return the Path to the ticket cache file for a repository (owner/name)."""
    if "/" not in repo:
        owner, name = "unknown", repo
    else:
        owner, name = repo.split("/", 1)
    if not runs_dir:
        from agy_task.run_folders import get_default_runs_dir
        runs_dir = get_default_runs_dir()
    runs_p = Path(runs_dir).expanduser().resolve()
    return runs_p / "_tickets" / f"{owner}__{name}.json"


get_ticket_cache_file = get_ticket_cache_path


def load_ticket_cache(repo: str, runs_dir: Optional[Union[str, Path]] = None) -> Optional[dict]:
    """Load ticket cache for repo from runs_dir. Return None if missing or corrupted."""
    try:
        cache_file = get_ticket_cache_path(repo, runs_dir=runs_dir)
        if not cache_file.exists():
            return None
        data = json.loads(cache_file.read_text(encoding="utf-8", errors="replace"))
        if not isinstance(data, dict):
            return None
        return data
    except Exception:
        return None


def _write_atomic_json(cache_path: Path, data: dict):
    """Write data dictionary to cache_path atomically via a temporary file."""
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    temp_file = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            dir=cache_path.parent,
            prefix=f"{cache_path.stem}_",
            suffix=".tmp",
            delete=False,
            encoding="utf-8",
        ) as tf:
            temp_file = Path(tf.name)
            json.dump(data, tf, indent=2, ensure_ascii=False)
        os.replace(temp_file, cache_path)
    except Exception:
        if temp_file and temp_file.exists():
            try:
                temp_file.unlink()
            except Exception:
                pass
        raise


def load_cached_spec(
    repo: str,
    ticket_number: int,
    runs_dir: Optional[Union[str, Path]] = None,
) -> tuple[bool, Optional[dict]]:
    """Load cached spec for repo#ticket_number. Returns (is_cached, spec_or_none)."""
    data = load_ticket_cache(repo, runs_dir=runs_dir)
    if not data:
        return False, None

    specs = data.get("specs")
    if isinstance(specs, dict):
        key = str(ticket_number)
        if key in specs:
            val = specs[key]
            if isinstance(val, dict) and "number" in val:
                return True, val

    tickets = data.get("tickets")
    if isinstance(tickets, list):
        target = next((t for t in tickets if isinstance(t, dict) and t.get("number") == ticket_number), None)
        if target:
            parent_num = target.get("parent")
            if isinstance(parent_num, int):
                parent_ticket = next((t for t in tickets if isinstance(t, dict) and t.get("number") == parent_num), None)
                title = parent_ticket.get("title", "") if parent_ticket else ""
                return True, {"repo": repo, "number": parent_num, "title": title}

    if isinstance(specs, dict) and str(ticket_number) in specs:
        return True, None
    if isinstance(tickets, list) and any(isinstance(t, dict) and t.get("number") == ticket_number for t in tickets):
        return True, None
    return False, None


def save_cached_spec(
    repo: str,
    ticket_number: int,
    spec: Optional[dict],
    runs_dir: Optional[Union[str, Path]] = None,
):
    """Save cached spec for repo#ticket_number in _tickets/<owner>__<name>.json."""
    try:
        cache_path = get_ticket_cache_path(repo, runs_dir=runs_dir)
        data = load_ticket_cache(repo, runs_dir=runs_dir) or {}
        if not isinstance(data, dict):
            data = {}
        if "repo" not in data:
            data["repo"] = repo
        if "tickets" not in data or not isinstance(data["tickets"], list):
            data["tickets"] = []
        if "specs" not in data or not isinstance(data["specs"], dict):
            data["specs"] = {}

        data["specs"][str(ticket_number)] = spec
        if spec and isinstance(spec, dict) and "number" in spec:
            target = next((t for t in data["tickets"] if isinstance(t, dict) and t.get("number") == ticket_number), None)
            if target and target.get("parent") is None:
                target["parent"] = spec["number"]
        _write_atomic_json(cache_path, data)
    except Exception:
        pass


def is_gh_available() -> tuple[bool, list[str]]:
    """Determine whether GitHub CLI is available, respecting CODING_COMPASS_TEST."""
    explicit = os.environ.get("AGY_TASK_GH") or os.environ.get("RUN_HISTORY_GH") or os.environ.get("FAKE_GH")
    if explicit:
        if explicit.endswith(".py"):
            return True, [sys.executable, explicit]
        elif explicit.lower().endswith((".cmd", ".bat")):
            return True, [os.environ.get("COMSPEC", "cmd.exe"), "/c", explicit]
        return True, [explicit]

    resolved = shutil.which("gh")
    if not resolved:
        return False, []

    if os.environ.get("CODING_COMPASS_TEST") == "1":
        norm = resolved.lower()
        temp_dir = tempfile.gettempdir().lower()
        if norm.endswith(".py") or norm.endswith(".bat") or "test" in norm or temp_dir in norm:
            if resolved.endswith(".py"):
                return True, [sys.executable, resolved]
            elif resolved.lower().endswith((".cmd", ".bat")):
                return True, [os.environ.get("COMSPEC", "cmd.exe"), "/c", resolved]
            return True, [resolved]
        return False, []

    return True, [resolved]


def parse_parent_from_body(body: str, repo: str) -> Optional[tuple[str, int]]:
    """Extract parent issue number and repo from issue body text."""
    if not body:
        return None
    pattern = re.compile(
        r"(?i)(?:\b(?:parent|spec)(?:\s+issue)?\b|\*{2}(?:parent|spec)\*{2})[:\s]+(?:([a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+))?#(\d+)"
    )
    m = pattern.search(body)
    if m:
        parent_repo = m.group(1) or repo
        parent_num = int(m.group(2))
        return parent_repo, parent_num
    return None


def _run_gh_view(cmd_prefix: list[str], repo: str, number: int, fields: str) -> dict:
    cmd = list(cmd_prefix) + ["issue", "view", str(number), "-R", repo, "--json", fields]
    res = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        creationflags=platform_ops.no_window_creationflags(),
    )
    if res.returncode != 0:
        err = (res.stderr or "").strip() or (res.stdout or "").strip() or f"exit code {res.returncode}"
        raise RuntimeError(err)
    if not res.stdout or not res.stdout.strip():
        raise RuntimeError("empty output from gh issue view")
    return json.loads(res.stdout)


def lookup_spec(repo: str, ticket_number: int, runs_dir: Optional[Union[str, Path]] = None) -> Optional[dict]:
    """Look up parent issue (spec) for a given ticket. Never fails caller; on error returns None."""
    is_cached, cached_spec = load_cached_spec(repo, ticket_number, runs_dir)
    if is_cached and cached_spec:
        return cached_spec

    avail, cmd_prefix = is_gh_available()
    if not avail:
        return None

    try:
        try:
            data = _run_gh_view(cmd_prefix, repo, ticket_number, "title,body,number,parent")
        except RuntimeError as e:
            if "unknown field" in str(e).lower() or "parent" in str(e).lower():
                data = _run_gh_view(cmd_prefix, repo, ticket_number, "title,body,number")
            else:
                raise

        parent_info = None
        raw_parent = data.get("parent")
        if isinstance(raw_parent, dict):
            p_num = raw_parent.get("number")
            p_title = raw_parent.get("title")
            if p_num is not None:
                parent_info = (repo, int(p_num), p_title)
        elif isinstance(raw_parent, int):
            parent_info = (repo, int(raw_parent), None)

        if not parent_info:
            body_res = parse_parent_from_body(data.get("body", ""), repo)
            if body_res:
                parent_info = (body_res[0], body_res[1], None)

        if not parent_info:
            save_cached_spec(repo, ticket_number, None, runs_dir)
            return None

        p_repo, p_num, p_title = parent_info
        if not p_title:
            try:
                parent_view = _run_gh_view(cmd_prefix, p_repo, p_num, "title,number")
                p_title = parent_view.get("title", "")
            except Exception:
                p_title = ""

        spec = {"repo": p_repo, "number": p_num, "title": p_title or ""}
        save_cached_spec(repo, ticket_number, spec, runs_dir)
        return spec

    except Exception as e:
        sys.stderr.write(f"Warning: spec lookup failed for {repo}#{ticket_number}: {e}\n")
        return None


def find_cached_repos_with_ticket(
    target_num: int,
    runs_dir: Optional[Union[str, Path]] = None,
) -> List[str]:
    if not runs_dir:
        from agy_task.run_folders import get_default_runs_dir
        runs_dir = get_default_runs_dir()
    runs_p = Path(runs_dir).expanduser().resolve()
    tickets_dir = runs_p / "_tickets"
    if not tickets_dir.exists() or not tickets_dir.is_dir():
        return []

    matching_repos: List[str] = []
    try:
        for item in tickets_dir.iterdir():
            if item.is_file() and item.suffix == ".json":
                try:
                    data = json.loads(item.read_text(encoding="utf-8", errors="replace"))
                    if isinstance(data, dict):
                        repo = data.get("repo")
                        if not repo:
                            continue
                        tickets = data.get("tickets", [])
                        specs = data.get("specs", {})
                        has_ticket = False
                        if isinstance(tickets, list) and any(
                            isinstance(t, dict) and t.get("number") == target_num for t in tickets
                        ):
                            has_ticket = True
                        elif isinstance(specs, dict):
                            if str(target_num) in specs or target_num in specs:
                                has_ticket = True
                            elif any(isinstance(v, dict) and v.get("number") == target_num and v.get("repo", repo) == repo for v in specs.values()):
                                has_ticket = True
                        if has_ticket and repo not in matching_repos:
                            matching_repos.append(repo)
                except Exception:
                    continue
    except Exception:
        pass

    matching_repos.sort()
    return matching_repos


def infer_ticket_links(
    title: Optional[str],
    cwd: Optional[str] = None,
    project: Optional[str] = None,
    repo: Optional[str] = None,
    runs_dir: Optional[Union[str, Path]] = None,
) -> List[dict]:
    """Infer ticket links for a run without explicit ticket_links."""
    if not title:
        return []
    matches = re.findall(r"#(\d+)", title)
    if not matches:
        return []
    nums = list(dict.fromkeys(int(m) for m in matches if int(m) > 0))
    if len(nums) != 1:
        return []
    target_num = nums[0]

    if repo and isinstance(repo, str) and "/" in repo:
        return [{"repo": repo, "number": target_num, "source": "inferred", "inferred_by": "recorded_repo"}]

    resolved_repo = resolve_git_github_repo(cwd)
    if not resolved_repo and project and project != cwd:
        resolved_repo = resolve_git_github_repo(project)
    if resolved_repo:
        return [{"repo": resolved_repo, "number": target_num, "source": "inferred", "inferred_by": "git_remote"}]

    candidate_repos = find_cached_repos_with_ticket(target_num, runs_dir=runs_dir)
    if len(candidate_repos) == 1:
        return [{"repo": candidate_repos[0], "number": target_num, "source": "inferred", "inferred_by": "unique_cache"}]

    return []


# Import GraphQL query and sync function from dedicated module
from .ticket_sync import TICKETS_GRAPHQL_QUERY, sync_tickets
