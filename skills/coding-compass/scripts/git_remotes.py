"""
git_remotes.py - Shared GitHub remote URL parsing and git repository remote resolution.
"""

from pathlib import Path
import os
import re
import subprocess
from typing import Optional, Union

import platform_ops

_GIT_REMOTE_REPO_CACHE: dict[str, Optional[str]] = {}


def parse_github_remote(url: Optional[str]) -> Optional[str]:
    """Parse a git remote URL or multi-line remote output and return 'owner/name' if GitHub, else None.

    If ambiguous (multiple differing GitHub repos), returns None.
    """
    if not url or not isinstance(url, str):
        return None
    lines = [l.strip() for l in url.splitlines() if l.strip()]
    if not lines:
        return None
    found_repos = set()
    for line in lines:
        m = re.search(
            r"(?:^|[/@])github\.com(?::\d+)?[:/](?P<owner>[a-zA-Z0-9](?:[a-zA-Z0-9]|-(?=[a-zA-Z0-9])){0,38})/(?P<repo>[a-zA-Z0-9_.-]{1,100}?)(?:\.git)?$",
            line,
            re.IGNORECASE,
        )
        if m:
            owner = m.group("owner")
            repo = m.group("repo")
            if repo not in (".", ".."):
                found_repos.add(f"{owner}/{repo}")

    if len(found_repos) == 1:
        return next(iter(found_repos))
    return None


def resolve_git_github_repo(path_str: Optional[Union[str, Path]]) -> Optional[str]:
    """Resolve GitHub owner/repo from `git -C <path> remote get-url origin`. Caches per path."""
    if not path_str:
        return None
    try:
        resolved_path = str(Path(path_str).expanduser().resolve())
    except Exception:
        return None

    if resolved_path in _GIT_REMOTE_REPO_CACHE:
        return _GIT_REMOTE_REPO_CACHE[resolved_path]

    if not os.path.isdir(resolved_path):
        _GIT_REMOTE_REPO_CACHE[resolved_path] = None
        return None

    try:
        res = subprocess.run(
            ["git", "-C", resolved_path, "remote", "get-url", "origin"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=2.0,
            creationflags=platform_ops.no_window_creationflags(),
        )
        if res.returncode != 0:
            _GIT_REMOTE_REPO_CACHE[resolved_path] = None
            return None
        repo = parse_github_remote(res.stdout)
        _GIT_REMOTE_REPO_CACHE[resolved_path] = repo
        return repo
    except Exception:
        _GIT_REMOTE_REPO_CACHE[resolved_path] = None
        return None
