"""Per-ticket cleanup (`--apply` / `--abandon`) reusing `worktree_gc` and `status` reminders."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import uuid

import platform_ops
from run_history.tickets import load_ticket_cache

from .run_folders import get_default_runs_dir, is_reserved_runs_entry
from .ship_git import fetch_origin, get_git_cmd
from .ticket_temp import COMPASS_TEMP_SUBDIR, cleanup_ticket_temp_dirs, protected_run_ids, ticket_temp_slug
from .tickets import parse_ticket
from .worktree_gc import GCResult, WorktreeDecision, resolve_target_ref, run_worktree_gc
from .worktree_inspect import TargetRefNotFound, is_desktop_worktree, is_within, parse_worktree_porcelain, scan_live_processes

_READ_ONLY_GROUPS = frozenset({"review", "roundtable", "investigation", "smoke"})
_REMINDER_COOLDOWN_SEC = 6 * 3600


def _git_out(cwd: Path, *args: str) -> tuple[int, str]:
    res = subprocess.run([*get_git_cmd(), "-C", str(cwd), *args], check=False, capture_output=True, text=True, encoding="utf-8", errors="replace")
    return res.returncode, res.stdout.strip()


def _read_json(path: Path) -> dict | None:
    try:
        return data if isinstance(data := json.loads(path.read_text(encoding="utf-8")), dict) else None
    except (OSError, ValueError):
        return None


def _save_state(runs_dir: Path, state: dict) -> None:
    path = runs_dir / "_tickets" / "cleanup_state.json"
    tmp = path.with_suffix(f".tmp.{uuid.uuid4().hex}")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        tmp.unlink(missing_ok=True)


def _ticket_ids(links: object) -> list[tuple[str, str, int]]:
    out = []
    for link in links if isinstance(links, list) else []:
        if isinstance(link, dict) and "/" in (repo := str(link.get("repo") or "").strip()):
            try:
                if (num := int(link.get("number"))) > 0:
                    out.append((repo.lower(), repo, num))
            except (TypeError, ValueError):
                continue
    return out


def _iter_runs(runs_dir: Path):
    for rdir in (sorted(runs_dir.iterdir(), key=lambda p: p.name) if runs_dir.is_dir() else []):
        if rdir.is_dir() and not is_reserved_runs_entry(rdir.name) and (data := _read_json(rdir / "run.json")):
            yield str(data.get("run_id") or rdir.name), rdir, data


def _wt_info(raw_path: object, cache: dict | None = None) -> tuple[Path, Path, str | None] | None:
    if not isinstance(raw_path, str) or not (key := raw_path.strip()):
        return None
    if cache is not None and key in cache:
        return cache[key]
    res = None
    if Path(key).exists() and (top := _git_out(Path(key), "rev-parse", "--show-toplevel"))[0] == 0 and top[1]:
        wt = Path(os.path.realpath(top[1]))
        rc_l, porcelain = _git_out(wt, "worktree", "list", "--porcelain")
        if entries := (parse_worktree_porcelain(porcelain) if rc_l == 0 else []):
            br = next((e.get("branch") for e in entries if Path(os.path.realpath(e["path"])) == wt), None)
            res = (wt, Path(os.path.realpath(entries[0]["path"])), br)
    if cache is not None:
        cache[key] = res
    return res


def _ticket_token(name: str, number: int) -> bool:
    return number >= 100 and re.search(rf"(?<!\d){number}(?!\d)", name) is not None


def _discovered_ticket_worktrees(
    main_wt: Path, tickets: set[tuple[str, int]], temp_root: Path, foreign: set[Path]
) -> set[Path]:
    rc, porcelain = _git_out(main_wt, "worktree", "list", "--porcelain")
    slugs = {ticket_temp_slug(repo, number) for repo, number in tickets}
    compass_root = temp_root / COMPASS_TEMP_SUBDIR
    entries = parse_worktree_porcelain(porcelain) if rc == 0 else []
    return {
        path for idx, entry in enumerate(entries)
        if idx and (path := Path(os.path.realpath(entry["path"]))) not in foreign and (
            any(is_within(path, compass_root / slug) for slug in slugs)
            or (not is_within(path, compass_root)
                and any(_ticket_token(entry.get("branch") or "", n) or _ticket_token(path.name, n) for _, n in tickets))
        )
    }


def find_ticket_runs(runs_dir: Path, ticket_ids: set[tuple[str, int]]) -> list[dict]:
    if not runs_dir.is_dir() or not ticket_ids:
        return []
    matched: dict[str, dict] = {}
    for rid, rdir, data in _iter_runs(runs_dir):
        if (tids := {(rl, n) for rl, _, n in _ticket_ids(data.get("ticket_links"))}) & ticket_ids:
            matched[rid] = {"run_id": rid, "run_dir": rdir, "cwd": data.get("cwd"), "worktree": data.get("worktree"), "ticket_ids": tids}
    for rt_file in sorted((runs_dir / "_roundtables").glob("*/roundtable.json")) if (runs_dir / "_roundtables").is_dir() else []:
        rt = _read_json(rt_file)
        rt_tids = {(rl, n) for rl, _, n in _ticket_ids(rt.get("ticket_links"))} if rt else set()
        for role in (rt.get("roles") or []) if (rt_tids & ticket_ids) else []:
            for wid in (role.get("worker_id_r1"), role.get("worker_id_r2")) if isinstance(role, dict) else ():
                if isinstance(wid, str) and wid and wid not in matched and (sd := _read_json(runs_dir / wid / "run.json")):
                    matched[wid] = {"run_id": wid, "run_dir": runs_dir / wid, "cwd": sd.get("cwd"), "worktree": sd.get("worktree"), "ticket_ids": rt_tids}
    return [matched[k] for k in sorted(matched)]


def run_ticket_cleanup(
    *, tickets: list[str], apply: bool | None = None, abandon: bool = False, target: str | None = None,
    runs_dir: Path | None = None, keep: list[str] | None = None, keep_config: Path | None = None,
    temp_root: Path | None = None, process_scanner=None, keep_ticket_temp: bool = False,
    discover: bool = True,
) -> dict:
    if not tickets:
        raise ValueError("at least one --ticket owner/repo#N is required")
    do_apply, parsed, seen = (abandon if apply is None else bool(apply)), [], set()
    for raw in tickets:
        if not (item := parse_ticket(str(raw))):
            raise ValueError(f"invalid --ticket '{raw}': expected 'owner/repo#N'")
        if (key := (item["repo"].lower(), item["number"])) not in seen:
            seen.add(key)
            parsed.append(item)

    r_runs = (Path(runs_dir) if runs_dir else get_default_runs_dir()).expanduser().resolve()
    r_temp = (Path(temp_root) if temp_root else platform_ops.temp_dir()).expanduser().resolve()
    scanner, runs = process_scanner or scan_live_processes, find_ticket_runs(r_runs, seen)

    wt_cache = {}
    foreign: set[Path] = set()
    if discover:
        foreign = {
            info[0] for _, _, data in _iter_runs(r_runs)
            if (tids := {(rl, n) for rl, _, n in _ticket_ids(data.get("ticket_links"))}) and tids - seen
            for k in ("cwd", "worktree") if (info := _wt_info(data.get(k), wt_cache))
        }
    repo_wts, repo_tickets = {}, {}
    for run in runs:
        for k in ("cwd", "worktree"):
            if info := _wt_info(run.get(k), wt_cache):
                repo_wts.setdefault(info[1], set())
                repo_tickets.setdefault(info[1], set()).update(
                    (t["repo"], t["number"]) for t in parsed if (t["repo"].lower(), t["number"]) in run["ticket_ids"]
                )
                if info[0] not in foreign:
                    repo_wts[info[1]].add(info[0])
    if discover:
        covered = {x for ts in repo_tickets.values() for x in ts}
        for t in parsed:
            slug_root = r_temp / COMPASS_TEMP_SUBDIR / ticket_temp_slug(t["repo"], t["number"])
            if (t["repo"], t["number"]) in covered or not slug_root.is_dir() or slug_root.is_symlink():
                continue
            for root, dirs, files in os.walk(slug_root):
                has_git = ".git" in dirs or ".git" in files
                dirs[:] = [d for d in dirs if d != ".git"]
                if has_git and (info := _wt_info(root, wt_cache)) and not is_within(info[1], r_temp):
                    repo_tickets.setdefault(info[1], set()).add((t["repo"], t["number"]))
        for main_wt, tickets in repo_tickets.items():
            repo_wts.setdefault(main_wt, set()).update(_discovered_ticket_worktrees(main_wt, tickets, r_temp, foreign))

    mode = ("abandon" if abandon else "apply") if do_apply else ("abandon-dry-run" if abandon else "dry-run")
    wt_results = []
    for main_wt, wts in sorted(repo_wts.items(), key=lambda kv: str(kv[0])):
        if target is None:
            fetch_origin(main_wt)
        try:
            wt_results.append(run_worktree_gc(
                repo=main_wt, target=target, apply=do_apply, keep=keep, keep_config=keep_config,
                runs_dir=r_runs, process_scanner=scanner, only_paths=wts, abandon=abandon,
            ).to_dict())
        except TargetRefNotFound as exc:
            wt_results.append(GCResult(
                mode, str(main_wt), target or "", "", [],
                [WorktreeDecision(str(main_wt), None, False, None, 0, "skip", str(exc))],
                0, 0, 0, 0, 0, 0,
            ).to_dict())
    skipped = sum(1 for r in wt_results for i in r["items"] if i["action"] == "skip")
    if skipped and skipped == len(wt_results):
        reasons = [i["reason"] for r in wt_results for i in r["items"] if i["action"] == "skip"]
        raise ValueError("; ".join(reasons))
    if keep_ticket_temp:
        temp_note, temp_items = "临时目录保留（--keep-ticket-open）", []
    else:
        temp_note = "因为有仓库被跳过，临时目录全部保留" if skipped else None
        temp_items = [] if skipped else cleanup_ticket_temp_dirs(
            parsed, runs, r_runs, apply=do_apply, temp_root=r_temp, scanner=scanner,
        )
    failed = sum(r["failed_count"] for r in wt_results) + sum(1 for t in temp_items if t["action"] == "failed")

    if do_apply and failed == 0 and skipped == 0 and not keep_ticket_temp:
        kept_wt = [i for r in wt_results for i in r["items"] if i["action"] == "keep" and i["reason"] not in ("main worktree", "desktop session worktree")]
        if not kept_wt and not any(t["action"] == "keep" for t in temp_items):
            state, now = (_read_json(r_runs / "_tickets" / "cleanup_state.json") or {}), time.time()
            for t in parsed:
                tid = (t["repo"].lower(), t["number"])
                rids = sorted(r["run_id"] for r in runs if tid in r["ticket_ids"])
                state[f"{tid[0]}#{tid[1]}"] = {"handled": "abandoned" if abandon else "cleaned", "handled_at": now, "run_ids": rids}
            _save_state(r_runs, state)

    return {
        "mode": mode, "tickets": [f"{t['repo']}#{t['number']}" for t in parsed],
        "matched_runs": [r["run_id"] for r in runs], "worktree_results": wt_results,
        "temp_items": temp_items, "temp_note": temp_note,
        "failed_count": failed, "skipped_count": skipped,
        "exit_code": 1 if failed > 0 else 0,
    }


def _auto_commits(rdir: Path) -> list[str]:
    paths = (sorted((rdir / "turns").glob("*/result.json")) if (rdir / "turns").is_dir() else []) + [rdir / "result.json"]
    return list(dict.fromkeys(str(d["auto_commit"]).strip() for p in paths
                              if (d := _read_json(p)) and isinstance(d.get("auto_commit"), str) and len(d["auto_commit"].strip()) >= 7))


def print_leftover_ticket_reminders(
    runs_dir: Path, *, limit_tickets: set[tuple[str, int]] | None = None, stream=None, temp_root: Path | None = None
) -> None:
    if not runs_dir.is_dir():
        return
    r_temp = (Path(temp_root) if temp_root else platform_ops.temp_dir()).expanduser().resolve()
    compass, compass_names = r_temp / COMPASS_TEMP_SUBDIR, {}
    if not compass.is_symlink() and compass.is_dir():
        try:
            compass_names = {e.name.casefold(): e for e in compass.iterdir() if e.is_dir() and not e.is_symlink()}
        except OSError:
            pass
    protected, by_ticket = protected_run_ids(runs_dir), {}
    for rid, rdir, data in _iter_runs(runs_dir):
        for rl, orig_repo, num in _ticket_ids(data.get("ticket_links")):
            if limit_tickets is None or (rl, num) in limit_tickets:
                by_ticket.setdefault((rl, num), {"repo": orig_repo, "num": num, "runs": []})["runs"].append((rid, rdir, data))

    state = _read_json(runs_dir / "_tickets" / "cleanup_state.json") or {}
    dirty, now, caches, targets, wt_cache, out = False, time.time(), {}, {}, {}, stream or sys.stdout
    for key in sorted(by_ticket):
        repo, num, runs = by_ticket[key]["repo"], by_ticket[key]["num"], by_ticket[key]["runs"]
        rids, tkey = sorted(rid for rid, _, _ in runs), f"{key[0]}#{num}"
        entry = state.get(tkey) if isinstance(state.get(tkey), dict) else {}
        if any(rid in protected for rid in rids) or (entry.get("handled") and set(rids) <= set(entry.get("run_ids") or ())):
            continue
        wts, commits, temps = set(), [], ({compass_names[slug]} if (slug := ticket_temp_slug(repo, num)) in compass_names else set())
        for rid, rdir, data in runs:
            if (r_temp / rid).is_dir() and not (r_temp / rid).is_symlink():
                temps.add(r_temp / rid)
            grp = str(data.get("group") or "").strip().lower()
            for pk in ("cwd", "worktree"):
                if (info := _wt_info(data.get(pk), wt_cache)) and info[0] != info[1] and not is_desktop_worktree(info[2], Path(str(data.get(pk))), info[0]):
                    wts.add(info[0])
                    if grp not in _READ_ONLY_GROUPS:
                        commits.extend((info[1], s) for s in _auto_commits(rdir))
        if not wts and not temps:
            continue
        caches.setdefault(key[0], load_ticket_cache(repo, runs_dir=runs_dir))
        closed = any(isinstance(t, dict) and t.get("number") == num and str(t.get("state") or "").lower() == "closed"
                     for t in ((caches[key[0]] or {}).get("tickets") or []))
        merged = False
        for main_wt, sha in commits:
            if main_wt not in targets:
                fetch_origin(main_wt)
                try:
                    targets[main_wt] = resolve_target_ref(main_wt, None)[1]
                except ValueError:
                    targets[main_wt] = None
            if targets[main_wt] and _git_out(main_wt, "merge-base", "--is-ancestor", sha, targets[main_wt])[0] == 0:
                merged = True
                break
        if not merged and not closed:
            continue
        cmd_flag = "--abandon" if (closed and not merged and wts) else "--apply"
        reason = "提交已合入主分支" if merged else ("issue 已关闭（未合入）" if cmd_flag == "--abandon" else "issue 已关闭")
        sig = f"{len(wts)}:{len(temps)}:{cmd_flag}"
        if entry.get("reminded_sig") == sig and (now - float(entry.get("reminded_at") or 0)) < _REMINDER_COOLDOWN_SEC:
            continue
        parts = ([f"工作树 {len(wts)} 个"] if wts else []) + ([f"临时目录 {len(temps)} 个"] if temps else [])
        out.write(f"提醒: 工单 {repo}#{num} {reason}但仍有残留（{'，'.join(parts)}），请运行: agy-task.py cleanup --ticket {repo}#{num} {cmd_flag}\n")
        state[tkey], dirty = {**entry, "reminded_sig": sig, "reminded_at": now}, True
    if dirty:
        _save_state(runs_dir, state)
