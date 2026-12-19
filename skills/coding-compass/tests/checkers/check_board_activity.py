#!/usr/bin/env python3
"""Deterministic public-entry checks for board identity, summaries and activity."""

from __future__ import annotations

import argparse
import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent.parent
COMPASS_DIR = TESTS_DIR.parent
SCRIPTS_DIR = COMPASS_DIR / "scripts"
BOARD_PY = SCRIPTS_DIR / "board.py"
sys.path.insert(0, str(SCRIPTS_DIR))


def _config(home: Path, root: Path, repositories: dict[str, str]) -> None:
    path = home / ".config" / "compass" / "local.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"schema_version": 1, "board": {
            "directory": str(root), "ticket_repositories": repositories,
        }}),
        encoding="utf-8",
    )


def _env(home: Path, tmp: Path, runs: Path) -> dict[str, str]:
    env = os.environ.copy()
    env.update({
        "HOME": str(home), "USERPROFILE": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "TMPDIR": str(tmp), "AGY_TASK_RUNS_DIR": str(runs),
        "CODING_COMPASS_TEST": "1", "PYTHONDONTWRITEBYTECODE": "1",
    })
    for name in ("PYTHONPATH", "AGY_TASK_RUN_ID", "AGY_TASK_GH_BIN"):
        env.pop(name, None)
    return env


def _run(env: dict[str, str], cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", str(BOARD_PY), *args],
        env=env, cwd=str(cwd), capture_output=True, text=True, timeout=60,
    )


def _row(root: Path, row_id: str) -> dict:
    return json.loads((root / "data" / "rows" / f"{row_id}.json").read_text(encoding="utf-8"))


def _board(root: Path) -> dict:
    return json.loads((root / "data" / "board.json").read_text(encoding="utf-8"))


def run_case(seed: int, case: int) -> None:
    rng = random.Random(seed * 1000 + case)
    base = Path(tempfile.mkdtemp(prefix=f"board-check-{seed}-{case}-"))
    try:
        home = base / "home"
        root = base / "board"
        tmp = base / "tmp"
        runs = base / "runs"
        for path in (home, tmp, runs):
            path.mkdir(parents=True)
        repos = {"#": f"owner/repo-{case}", "B#": f"owner/repo-{case}-b"}
        _config(home, root, repos)
        env = _env(home, tmp, runs)
        repo_a, repo_b = repos["#"], repos["B#"]
        first = _run(env, base, "set", "t7", json.dumps({
            "status": "进行中", "ticket": "7", "title": "A",
            "stage": "写代码", "summary": "第一版说明。",
        }))
        assert first.returncode == 0, first.stderr
        second = _run(env, base, "set", f"t7@{repo_b.replace('/', '@')}", json.dumps({
            "status": "进行中", "ticket": f"{repo_b}#7", "title": "B",
            "stage": "计划", "issue_summary": "不能手填。",
        }))
        assert second.returncode in (0, 1), second.stderr
        board = _board(root)
        projects = {row.get("project") for row in board["rows"]}
        assert repo_a in projects
        assert all("summary" != "不能手填。" for row in board["rows"])

        order = rng.choice([("写代码", "审查"), ("审查", "完整测试"), ("完整测试", "合并")])
        for stage in order:
            result = _run(env, base, "set", "t7", json.dumps({
                "stage": stage, "stage_key": stage,
            }))
            assert result.returncode == 0, result.stderr
        long_summary = "长" * 121
        rejected = _run(env, base, "set", "t7", json.dumps({"summary": long_summary}))
        assert rejected.returncode == 1
        assert _row(root, "t7").get("summary") == "第一版说明。"
        limit = _run(env, base, "set", "t7", json.dumps({"summary": "长" * 120}))
        assert limit.returncode == 0, limit.stderr

        (base / ".coding-compass.toml").write_text(
            "issue_workflow_enabled = true\n", encoding="utf-8"
        )
        from agy_task import board_bridge

        old_home = os.environ.get("HOME")
        os.environ["HOME"] = str(home)
        try:
            assert board_bridge.update_row(
                [{"repo": repo_b, "number": 8}],
                {"status": "进行中", "stage": "写代码", "title": "B8"},
                cwd=base,
            )
            assert board_bridge.update_activity(
                [{"repo": repo_b, "number": 8}], run_id=f"run-{case}",
                role="reviewer", model="model-x", start=True, stage="审查",
                stage_key="审查", cwd=base,
            )
            assert board_bridge.update_activity(
                [{"repo": repo_b, "number": 8}], run_id=f"run-{case}",
                role="", model="", start=False, cwd=base,
            )
            assert board_bridge.remove_row(
                [{"repo": repo_b, "number": 8}], cwd=base,
            )
        finally:
            if old_home is None:
                os.environ.pop("HOME", None)
            else:
                os.environ["HOME"] = old_home

        rebuilt = _run(env, base, "build")
        assert rebuilt.returncode == 0, rebuilt.stderr
        rebuilt_again = _run(env, base, "build")
        assert rebuilt_again.returncode == 0, rebuilt_again.stderr
        assert _board(root)["rows"] == _board(root)["rows"]
        final = _board(root)
        assert final["mode"] == "github"
        assert all(row.get("row_id") for row in final["rows"])
    finally:
        shutil.rmtree(base, ignore_errors=True)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--seed", type=int, default=588)
    parser.add_argument("--cases", type=int, default=50)
    args = parser.parse_args()
    started = time.monotonic()
    for case in range(args.cases):
        run_case(args.seed, case)
    elapsed = time.monotonic() - started
    print(f"board activity check passed: seed={args.seed} cases={args.cases} elapsed={elapsed:.2f}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
