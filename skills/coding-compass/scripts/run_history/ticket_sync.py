"""GraphQL synchronization for GitHub tickets cache."""

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
from typing import Optional, Union

import platform_ops


TICKETS_GRAPHQL_QUERY = """query($owner: String!, $name: String!, $cursor: String) {
  repository(owner: $owner, name: $name) {
    issues(first: 100, after: $cursor, states: [OPEN, CLOSED]) {
      pageInfo { hasNextPage endCursor }
      nodes {
        number title state
        labels(first: 20) { nodes { name } }
        parent { number }
        blockedBy(first: 50) { nodes { number } }
      }
    }
  }
}"""


def sync_tickets(repo: str, runs_dir: Optional[Union[str, Path]] = None) -> dict:
    """Fetch all tickets for repo from GitHub via gh GraphQL and write atomically to cache."""
    from .tickets import (
        _write_atomic_json,
        get_ticket_cache_path,
        is_gh_available,
        load_ticket_cache,
    )

    if "/" not in repo:
        raise ValueError(f"Invalid repo format '{repo}', expected 'owner/name'")
    owner, name = repo.split("/", 1)

    avail, cmd_prefix = is_gh_available()
    if not avail:
        raise RuntimeError(f"GitHub CLI executable not found: {os.environ.get('RUN_HISTORY_GH') or 'gh'}")

    existing_cache = load_ticket_cache(repo, runs_dir=runs_dir) or {}
    specs_dict = dict(existing_cache.get("specs", {})) if isinstance(existing_cache.get("specs"), dict) else {}

    tickets = []
    cursor = None

    while True:
        cmd = list(cmd_prefix) + [
            "api", "graphql", "-F", f"owner={owner}", "-F", f"name={name}", "-f", f"query={TICKETS_GRAPHQL_QUERY}",
        ]
        if cursor:
            cmd.extend(["-F", f"cursor={cursor}"])

        try:
            res = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
                creationflags=platform_ops.no_window_creationflags(),
            )
        except FileNotFoundError as e:
            raise RuntimeError("GitHub CLI executable not found") from e

        if res.returncode != 0:
            err = (res.stderr or "").strip() or (res.stdout or "").strip() or f"exit code {res.returncode}"
            raise RuntimeError(f"gh api graphql failed: {err}")

        if not res.stdout or not res.stdout.strip():
            raise RuntimeError("gh api graphql returned empty output")

        try:
            payload = json.loads(res.stdout)
        except Exception as e:
            raise RuntimeError(f"Failed to parse gh api graphql JSON output: {e}") from e

        if "errors" in payload and payload["errors"]:
            err_msgs = "; ".join(e.get("message", str(e)) for e in payload["errors"])
            raise RuntimeError(f"GraphQL returned errors: {err_msgs}")

        repo_data = payload.get("data", {}).get("repository")
        if not repo_data:
            raise RuntimeError(f"Repository '{repo}' not found or inaccessible")

        issues_data = repo_data.get("issues", {})
        for node in issues_data.get("nodes", []):
            num = node.get("number")
            labels_nodes = node.get("labels", {}).get("nodes", []) if node.get("labels") else []
            labels = [lbl.get("name") for lbl in labels_nodes if isinstance(lbl, dict) and "name" in lbl]
            parent_node = node.get("parent")
            parent_num = parent_node.get("number") if isinstance(parent_node, dict) else None
            blocked_nodes = node.get("blockedBy", {}).get("nodes", []) if node.get("blockedBy") else []
            blocked_by = [b.get("number") for b in blocked_nodes if isinstance(b, dict) and "number" in b]

            key = str(num)
            if parent_num is None and key in specs_dict:
                cached_s = specs_dict[key]
                if isinstance(cached_s, dict) and "number" in cached_s:
                    parent_num = cached_s["number"]
            elif parent_num is not None:
                existing = specs_dict.get(key)
                if not isinstance(existing, dict) or existing.get("number") != parent_num:
                    specs_dict[key] = {"repo": repo, "number": parent_num, "title": ""}

            tickets.append({
                "number": num,
                "title": node.get("title", ""),
                "state": (node.get("state") or "").lower(),
                "labels": labels,
                "parent": parent_num,
                "blocked_by": blocked_by,
            })

        page_info = issues_data.get("pageInfo", {})
        if not page_info.get("hasNextPage") or not page_info.get("endCursor"):
            break
        cursor = page_info["endCursor"]

    tickets.sort(key=lambda t: t.get("number") or 0)
    synced_at = datetime.now(timezone.utc).isoformat()
    cache_data = {
        "repo": repo,
        "synced_at": synced_at,
        "tickets": tickets,
        "specs": specs_dict,
    }

    cache_path = get_ticket_cache_path(repo, runs_dir=runs_dir)
    _write_atomic_json(cache_path, cache_data)
    return cache_data

# Per-folder workers serialize cache/status updates and coalesce refresh requests.
import threading
_sync_lock = threading.RLock()
_workers = {}
_worker_lock = threading.RLock()


def read_sync_status(runs_dir):
    defaults = dict(last_sync=None, last_error=None, gh_missing=False, repos=[])
    try:
        return {**defaults, **json.loads((Path(runs_dir) / '_panel/ticket_sync.json').read_text(encoding='utf-8'))}
    except (OSError, ValueError, TypeError):
        return defaults


def _sync_and_record(repos, runs_dir):
    from .tickets import _write_atomic_json, is_gh_available
    with _sync_lock:
        status = read_sync_status(runs_dir)
        status.update(last_error=None, gh_missing=not is_gh_available()[0], repos=sorted(set(status['repos']) | set(repos)))
        errors = []
        for repo in repos:
            try:
                sync_tickets(repo, runs_dir)
            except Exception as exc:
                errors.append(f'{repo}: {exc}')
                status['gh_missing'] |= 'executable not found' in str(exc)
        status.update(last_sync=datetime.now(timezone.utc).isoformat(), last_error='; '.join(errors) or None)
        _write_atomic_json(Path(runs_dir) / '_panel/ticket_sync.json', status)
        return status


def sync_known_repos(runs_dir):
    repos = [p.stem.replace('__', '/', 1) for p in (Path(runs_dir) / '_tickets').glob('*__*.json')]
    return _sync_and_record(repos, runs_dir)


def sync_repo_and_record(repo, runs_dir):
    return _sync_and_record([repo], runs_dir)


def _sync_in_background(runs_dir):
    try:
        sync_known_repos(runs_dir)
    except Exception:
        pass  # A removed/unwritable run folder must never crash a sync thread.


def start_auto_sync(runs_dir, interval_s=300):
    key = str(Path(runs_dir).expanduser().resolve())
    with _worker_lock:
        if key in _workers and _workers[key].is_alive():
            return _workers[key]
        stop, wake = threading.Event(), threading.Event()
        def run():
            while not stop.is_set():
                _sync_in_background(key)
                wake.wait(interval_s)
                wake.clear()
        thread = threading.Thread(target=run, daemon=True, name='ticket-sync')
        thread.stop_event, thread.wake_event = stop, wake
        _workers[key] = thread
        thread.start()
        return thread


def request_sync(runs_dir):
    key = str(Path(runs_dir).expanduser().resolve())
    with _worker_lock:
        if key in _workers and _workers[key].is_alive():
            _workers[key].wake_event.set()
        else:
            threading.Thread(target=_sync_in_background, args=(key,), daemon=True, name='ticket-sync-once').start()
