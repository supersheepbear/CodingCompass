"""Public tests for the repo-owned progress board and its local data root."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

TESTS_DIR = Path(__file__).resolve().parent
COMPASS_DIR = TESTS_DIR.parent
BOARD_PY = COMPASS_DIR / "scripts" / "board.py"
BOARD_GH_PY = COMPASS_DIR / "scripts" / "board_gh.py"
BOARD_HTML = COMPASS_DIR / "board" / "index.html"


def _load_module(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _load_board_module():
    return _load_module(BOARD_PY, "board_under_test")


def _load_gh_module():
    return _load_module(BOARD_GH_PY, "board_gh_under_test")


@unittest.skipIf(sys.platform == "win32", "board.py keeps POSIX fcntl file locking")
class TestPanelLocalBoard(unittest.TestCase):
    def setUp(self):
        self.tmpdir = Path(tempfile.mkdtemp(prefix="board-local-"))
        self.addCleanup(shutil.rmtree, self.tmpdir, ignore_errors=True)
        self.runs_dir = self.tmpdir / "runs"
        self.gh_log = self.tmpdir / "gh.log"
        self.gh_log.write_text("", encoding="utf-8")
        self.gh_cases = self.tmpdir / "gh-cases.json"
        self.gh_cases.write_text("{}", encoding="utf-8")
        self.make_fake_gh()

    def make_fake_gh(self):
        bindir = self.tmpdir / "bin"
        bindir.mkdir()
        script = bindir / "gh"
        script.write_text(
            f"""#!/usr/bin/env python3
import json, sys, time
from pathlib import Path
log = Path({str(self.gh_log)!r})
cases = json.loads(Path({str(self.gh_cases)!r}).read_text())
args = sys.argv[1:]
with log.open("a", encoding="utf-8") as stream:
    stream.write(json.dumps(args) + "\\n")
if "api" in args:
    path = args[args.index("api") + 1].split("?", 1)[0]
    parts = path.split("/")
    repo = "/".join(parts[1:3]) if len(parts) >= 3 else ""
    repo_case = cases.get("repo:" + repo, {{}})
    if repo_case.get("marker"):
        Path(repo_case["marker"]).write_text("x", encoding="utf-8")
    time.sleep(float(repo_case.get("sleep", 0)))
    if repo_case.get("api_fail"):
        sys.stderr.write(repo_case.get("stderr", "synthetic milestone list failure\\n"))
        raise SystemExit(1)
    print(json.dumps(repo_case.get("milestones", [])))
    raise SystemExit(0)
if "view" in args:
    number = args[args.index("view") + 1]
elif "edit" in args:
    number = args[args.index("edit") + 1]
else:
    number = ""
case = cases.get(number, {{"mode": "fail"}})
if case.get("marker"):
    Path(case["marker"]).write_text("x", encoding="utf-8")
if case.get("release"):
    while not Path(case["release"]).exists() and time.monotonic() < case["release_deadline"]:
        time.sleep(0.02)
time.sleep(float(case.get("sleep", 0)))
if "edit" in args:
    if case.get("edit_fail"):
        sys.stderr.write(case.get("edit_stderr", "synthetic label failure\\n"))
        raise SystemExit(1)
    print(json.dumps({{"ok": True}}))
    raise SystemExit(0)
if case.get("mode") == "fail":
    sys.stderr.write(case.get("stderr", "synthetic gh failure\\n"))
    raise SystemExit(1)
milestone = case.get("milestone")
body = case.get("body", "")
if case.get("mode") == "closed":
    print(json.dumps({{"state": "CLOSED", "closedAt": case.get("closedAt"), "milestone": {{"title": milestone}} if milestone else None, "title": case.get("title", ""), "body": body}}))
else:
    print(json.dumps({{"state": "OPEN", "closedAt": None, "milestone": {{"title": milestone}} if milestone else None, "title": case.get("title", ""), "body": body}}))
""",
            encoding="utf-8",
        )
        script.chmod(0o755)

    def new_board(self, name, repositories=None, *, home_config=True, snapshot=False):
        home = self.tmpdir / name / "home"
        home.mkdir(parents=True)
        root = self.tmpdir / name / "board"
        if home_config:
            config_dir = home / ".config" / "compass"
            config_dir.mkdir(parents=True)
            section = {
                "directory": str(root),
                "url": "http://example.test:8443/",
                "ticket_repositories": repositories
                if repositories is not None
                else {"#": "owner/repo"},
            }
            filename = "legacy-local.json" if snapshot else "local.json"
            (config_dir / filename).write_text(
                json.dumps({"schema_version": 1, "board": section}), encoding="utf-8"
            )
        return home, root

    def env(self, home, extra=None):
        tmp = self.tmpdir / "tmp"
        tmp.mkdir(exist_ok=True)
        env = os.environ.copy()
        env.update(
            {
                "HOME": str(home),
                "USERPROFILE": str(home),
                "XDG_CONFIG_HOME": str(home / ".config"),
                "XDG_STATE_HOME": str(home / ".local" / "state"),
                "TMPDIR": str(tmp),
                "PATH": str(self.tmpdir / "bin") + os.pathsep + env.get("PATH", ""),
                "AGY_TASK_RUNS_DIR": str(self.runs_dir),
                "CODING_COMPASS_TEST": "1",
            }
        )
        for name in (
            "PYTHONPATH",
            "AGY_TASK_RUN_ID",
            "AGY_TASK_GH_BIN",
            "CODING_COMPASS_SUITE_RUNS_DIR",
        ):
            env.pop(name, None)
        env.update(extra or {})
        return env

    def run_board(self, home, *args, extra=None, timeout=60):
        return subprocess.run(
            [sys.executable, str(BOARD_PY), *args],
            check=False,
            env=self.env(home, extra),
            cwd=str(self.tmpdir),
            capture_output=True,
            text=True,
            timeout=timeout,
        )

    def row(self, root, row_id):
        return json.loads(
            (root / "data" / "rows" / f"{row_id}.json").read_text(encoding="utf-8")
        )

    def write_row(self, root, row_id, row):
        rows = root / "data" / "rows"
        rows.mkdir(parents=True, exist_ok=True)
        (rows / f"{row_id}.json").write_text(
            json.dumps(row, ensure_ascii=False), encoding="utf-8"
        )

    def set_cases(self, cases):
        self.gh_cases.write_text(json.dumps(cases), encoding="utf-8")

    def timeline_file(self, repo, number):
        owner, name = repo.split("/", 1)
        return (
            self.runs_dir
            / "_panel"
            / "board_timelines"
            / f"{owner}__{name}__{number}.json"
        )

    @unittest.skipUnless(shutil.which("node"), "node is not installed")
    def test_page_link_functions_only_use_safe_full_urls(self):
        script = self.tmpdir / "page_probe.js"
        script.write_text(
            f"""
const fs = require("fs");
const src = fs.readFileSync({str(BOARD_HTML)!r}, "utf8");
function extract(name) {{
  const start = src.indexOf("function " + name + "(");
  if (start < 0) throw new Error("missing " + name);
  const open = src.indexOf("{{", start);
  let depth = 0;
  for (let i = open; i < src.length; i++) {{
    if (src[i] === "{{") depth++;
    if (src[i] === "}}") {{ depth--; if (depth === 0) return src.slice(start, i + 1); }}
  }}
  throw new Error("unbalanced " + name);
}}
const txt = v => v == null ? "" : String(v).trim();
const safeUrl = u => {{ const s = String(u ?? "").trim(); return /^https?:\\/\\//i.test(s) ? s : ""; }};
eval(extract("prInfo"));
eval(extract("ticketInfo"));
const rows = [
  {{ticket: "#1", url: "https://github.com/fake-owner/fake-repo/issues/1"}},
  {{ticket: "SBS#2"}},
  {{url: "javascript:alert(1)"}},
  {{pr: "8", pr_url: "https://github.com/fake-owner/fake-repo/pull/8"}},
  {{pr: "9"}},
  {{pr: "javascript:1", pr_url: "javascript:1"}},
];
console.log(JSON.stringify({{tickets: rows.map(ticketInfo), prs: rows.map(prInfo)}}));
""",
            encoding="utf-8",
        )
        result = subprocess.run(
            ["node", str(script)],
            check=False,
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        self.assertEqual(
            data["tickets"][0],
            {"label": "#1", "href": "https://github.com/fake-owner/fake-repo/issues/1"},
        )
        self.assertEqual(data["tickets"][1], {"label": "SBS#2", "href": ""})
        self.assertEqual(data["tickets"][2]["href"], "")
        self.assertEqual(
            data["prs"][3],
            {
                "label": "PR #8",
                "href": "https://github.com/fake-owner/fake-repo/pull/8",
            },
        )
        self.assertEqual(data["prs"][4], {"label": "9", "href": ""})
        self.assertEqual(data["prs"][5]["href"], "")

    def test_configured_roots_stay_separate_and_unconfigured_skips(self):
        home_a, root_a = self.new_board("a", {"#": "owner/repo-a"})
        home_b, root_b = self.new_board("b", {"#": "owner/repo-b"})
        patch = json.dumps(
            {"status": "进行中", "ticket": "#1", "title": "Synthetic active"}
        )
        self.assertEqual(self.run_board(home_a, "set", "a-one", patch).returncode, 0)
        self.assertEqual(self.run_board(home_b, "set", "b-one", patch).returncode, 0)
        self.assertIn("进行中", self.row(root_a, "a-one")["status"])
        self.assertIn("进行中", self.row(root_b, "b-one")["status"])
        self.assertFalse((root_a / "data" / "rows" / "b-one.json").exists())
        self.assertFalse((root_b / "data" / "rows" / "a-one.json").exists())
        self.assertFalse((COMPASS_DIR / "data" / "board.json").exists())
        home_c, _root_c = self.new_board("c", home_config=False)
        result = self.run_board(home_c, "build")
        self.assertEqual(result.returncode, 0)
        self.assertIn("未配置", result.stdout)
        self.assertFalse((self.tmpdir / "c" / "board").exists())
        home_s, root_s = self.new_board(
            "snapshot", {"#": "owner/repo-s"}, snapshot=True
        )
        self.assertEqual(self.run_board(home_s, "set", "s-one", patch).returncode, 0)
        self.assertIn("进行中", self.row(root_s, "s-one")["status"])

    def test_set_statuses_and_validation(self):
        home, root = self.new_board("set")
        result = self.run_board(
            home,
            "set",
            "old",
            json.dumps({"status": "排队", "ticket": "#1", "title": "Old"}),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.row(root, "old")["status"], "排队")
        result = self.run_board(
            home,
            "set",
            "done",
            json.dumps({"status": "做完了", "ticket": "#2", "title": "Done"}),
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("status 只能是", result.stderr)
        result = self.run_board(
            home, "set", "idea", json.dumps({"status": "进行中", "title": "No ticket"})
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("工单", result.stderr)
        result = self.run_board(
            home, "set", "idea", json.dumps({"status": "进行中", "ticket": "无单"})
        )
        self.assertEqual(result.returncode, 1)
        result = self.run_board(
            home,
            "set",
            "merge",
            json.dumps(
                {"status": "进行中", "ticket": "#1", "title": "A", "unknown": {"x": 1}}
            ),
        )
        self.assertEqual(result.returncode, 0)
        result = self.run_board(home, "set", "merge", json.dumps({"result": "kept"}))
        self.assertEqual(result.returncode, 0)
        row = self.row(root, "merge")
        self.assertEqual(
            (row["title"], row["ticket"], row["unknown"]["x"]), ("A", "#1", 1)
        )
        result = self.run_board(
            home,
            "set",
            "merge",
            json.dumps({"status": "等你拍板", "blocker": "等你决定"}),
        )
        self.assertEqual(result.returncode, 0)
        self.assertEqual(self.row(root, "merge")["status"], "等你拍板")

    def test_build_fills_links_without_rewriting_rows_and_rejects_bad_mappings(self):
        home, root = self.new_board(
            "links", {"#": "owner/repo", "SBS#": "owner/repo-b"}
        )
        self.write_row(root, "old", {"status": "排队", "ticket": "#7", "title": "Old"})
        self.write_row(root, "pr", {"status": "排队", "ticket": "#6", "title": "PR", "pr": "8"})
        result = self.run_board(home, "build")
        self.assertEqual(result.returncode, 0, result.stderr)
        rows = json.loads((root / "data" / "board.json").read_text(encoding="utf-8"))[
            "rows"
        ]
        by_ticket = {row["ticket"]: row for row in rows}
        self.assertEqual(
            by_ticket["#7"]["url"], "https://github.com/owner/repo/issues/7"
        )
        self.assertEqual(
            by_ticket["#6"]["pr_url"], "https://github.com/owner/repo/pull/8"
        )
        self.assertNotIn("url", self.row(root, "old"))
        conflict = self.run_board(
            home,
            "set",
            "conflict",
            json.dumps(
                {
                    "status": "进行中",
                    "ticket": "SBS#1",
                    "title": "Conflict",
                    "url": "https://github.com/owner/repo/issues/1",
                }
            ),
        )
        self.assertEqual(conflict.returncode, 1)
        self.assertIn("不同", conflict.stderr)
        unknown = self.run_board(
            home,
            "set",
            "unknown",
            json.dumps({"status": "进行中", "ticket": "ZZ#7", "title": "Unknown"}),
        )
        self.assertEqual(unknown.returncode, 1)
        self.assertIn("前缀", unknown.stderr)
        url_only = self.run_board(
            home,
            "set",
            "url-only",
            json.dumps(
                {
                    "status": "进行中",
                    "title": "URL only",
                    "url": "https://github.com/owner/repo/issues/9",
                }
            ),
        )
        self.assertEqual(url_only.returncode, 0, url_only.stderr)
        self.assertEqual(
            self.row(root, "url-only")["url"], "https://github.com/owner/repo/issues/9"
        )
        home_n, _root_n = self.new_board("numeric", {"SBS#": "owner/repo-b"})
        numeric = self.run_board(
            home_n,
            "set",
            "n",
            json.dumps({"status": "进行中", "issue": 7, "title": "N"}),
        )
        self.assertEqual((numeric.returncode, "仓库映射" in numeric.stderr), (1, True))

    def test_set_recomputes_auto_links_and_keeps_hand_filled_links(self):
        home, root = self.new_board(
            "relink", {"#": "owner/repo-a", "SBS#": "owner/repo-b"}
        )
        self.assertEqual(
            self.run_board(
                home,
                "set",
                "row",
                json.dumps({"status": "进行中", "ticket": "#7", "title": "Row"}),
            ).returncode,
            0,
        )
        self.assertEqual(
            self.row(root, "row")["url"], "https://github.com/owner/repo-a/issues/7"
        )
        self.assertEqual(
            self.run_board(home, "set", "row", json.dumps({"ticket": "#8"})).returncode,
            0,
        )
        self.assertEqual(
            self.row(root, "row")["url"], "https://github.com/owner/repo-a/issues/8"
        )
        self.assertEqual(
            self.run_board(home, "set", "row", json.dumps({"pr": "8"})).returncode, 0
        )
        self.assertEqual(
            self.row(root, "row")["pr_url"], "https://github.com/owner/repo-a/pull/8"
        )
        self.assertEqual(
            self.run_board(home, "set", "row", json.dumps({"pr": "9"})).returncode, 0
        )
        self.assertEqual(
            self.row(root, "row")["pr_url"], "https://github.com/owner/repo-a/pull/9"
        )
        self.assertEqual(
            self.run_board(
                home, "set", "row", json.dumps({"ticket": "SBS#9"})
            ).returncode,
            0,
        )
        self.assertEqual(
            self.row(root, "row")["url"], "https://github.com/owner/repo-b/issues/9"
        )
        self.assertEqual(
            self.row(root, "row")["pr_url"], "https://github.com/owner/repo-b/pull/9"
        )
        self.assertEqual(
            self.run_board(
                home, "set", "row", json.dumps({"url": "https://example.test/custom/1"})
            ).returncode,
            0,
        )
        self.assertEqual(self.row(root, "row")["url"], "https://example.test/custom/1")
        self.assertEqual(
            self.run_board(
                home, "set", "row", json.dumps({"ticket": "#10"})
            ).returncode,
            0,
        )
        self.assertEqual(self.row(root, "row")["url"], "https://example.test/custom/1")
        self.assertEqual(
            self.row(root, "row")["pr_url"], "https://github.com/owner/repo-a/pull/9"
        )
        self.assertEqual(
            self.run_board(
                home,
                "set",
                "row",
                json.dumps({"pr_url": "https://example.test/pull/55"}),
            ).returncode,
            0,
        )
        self.assertEqual(
            self.row(root, "row")["pr_url"], "https://example.test/pull/55"
        )
        self.assertEqual(
            self.run_board(home, "set", "row", json.dumps({"pr": "11"})).returncode, 0
        )
        self.assertEqual(
            self.row(root, "row")["pr_url"], "https://example.test/pull/55"
        )
        conflict = self.run_board(
            home,
            "set",
            "row",
            json.dumps({"url": "https://github.com/owner/repo-b/issues/99"}),
        )
        self.assertEqual(conflict.returncode, 1)
        self.assertIn("不同", conflict.stderr)

    def test_set_unrelated_field_on_legacy_mismatch_row_keeps_link(self):
        home, root = self.new_board(
            "legacy-mismatch", {"#": "owner/repo-a", "SBS#": "owner/repo-b"}
        )
        self.write_row(
            root,
            "t38",
            {
                "ticket": "#671",
                "status": "进行中",
                "title": "Legacy",
                "url": "https://github.com/owner/repo-a/pull/708",
            },
        )
        result = self.run_board(home, "set", "t38", json.dumps({"result": "unrelated"}))
        self.assertEqual(result.returncode, 0, result.stderr)
        row = self.row(root, "t38")
        self.assertEqual(row["url"], "https://github.com/owner/repo-a/pull/708")
        self.assertEqual((row["status"], row["result"]), ("进行中", "unrelated"))
        conflict = self.run_board(
            home,
            "set",
            "t38",
            json.dumps({"url": "https://github.com/owner/repo-b/issues/999"}),
        )
        self.assertEqual(conflict.returncode, 1)
        self.assertIn("不同", conflict.stderr)
        self.assertEqual(
            self.row(root, "t38")["url"], "https://github.com/owner/repo-a/pull/708"
        )

    def test_build_keeps_placeholder_and_unresolved_rows_like_real_shape(self):
        home, root = self.new_board(
            "shape", {"#": "owner/repo-a", "SBS#": "owner/repo-b"}
        )
        samples = {
            "empty": {
                "ticket": "",
                "status": "待开单",
                "title": "Empty",
                "milestone": "3.8",
            },
            "missing": {"status": "待开单", "title": "Missing"},
            "compass": {"ticket": "compass", "status": "做完了", "title": "Compass"},
            "milestone": {
                "ticket": "M3.8",
                "status": "进行中",
                "title": "Milestone",
                "url": "https://github.com/owner/repo-a/milestone/12",
            },
            "skuld": {"ticket": "#123", "status": "排队", "title": "Skuld"},
            "sbs": {"ticket": "SBS#45", "status": "做完了", "title": "SBS", "pr": "46"},
            "mismatch": {
                "ticket": "#808",
                "status": "排队",
                "title": "Mismatch",
                "url": "https://github.com/owner/repo-a/pull/826",
            },
            "user": {
                "ticket": "#77",
                "status": "做完了",
                "title": "User",
                "url": "https://example.test/custom/77",
            },
        }
        for row_id, row in samples.items():
            self.write_row(root, row_id, row)
        result = self.run_board(home, "build")
        self.assertEqual(result.returncode, 0, result.stderr)
        rows = json.loads((root / "data" / "board.json").read_text(encoding="utf-8"))[
            "rows"
        ]
        by_title = {row["title"]: row for row in rows}
        self.assertEqual(len(rows), len(samples))
        self.assertEqual(by_title["Empty"]["ticket"], "")
        self.assertEqual(by_title["Missing"]["status"], "待开单")
        self.assertEqual(by_title["Compass"]["ticket"], "compass")
        self.assertEqual(
            by_title["Milestone"]["url"], "https://github.com/owner/repo-a/milestone/12"
        )
        self.assertEqual(
            by_title["Skuld"]["url"], "https://github.com/owner/repo-a/issues/123"
        )
        self.assertEqual(
            by_title["SBS"]["url"], "https://github.com/owner/repo-b/issues/45"
        )
        self.assertEqual(
            by_title["SBS"]["pr_url"], "https://github.com/owner/repo-b/pull/46"
        )
        self.assertEqual(
            by_title["Mismatch"]["url"], "https://github.com/owner/repo-a/pull/826"
        )
        self.assertEqual(by_title["User"]["url"], "https://example.test/custom/77")

    def test_sync_closed_deletes_rows_and_keeps_timeline(self):
        home, root = self.new_board("sync", {"#": "owner/repo", "SBS#": "owner/repo-b"})
        self.write_row(
            root, "closed", {"status": "进行中", "ticket": "#1", "title": "Closed"}
        )
        self.write_row(
            root, "open", {"status": "进行中", "ticket": "SBS#2", "title": "Open"}
        )
        self.write_row(
            root, "failed", {"status": "等你拍板", "ticket": "#3", "title": "Failed"}
        )
        self.write_row(
            root, "queued-closed", {"status": "排队", "ticket": "#4", "title": "Queued closed"}
        )
        self.write_row(
            root, "dup-a", {"status": "进行中", "ticket": "SBS#2", "title": "Dup A"}
        )
        self.write_row(
            root, "dup-b", {"status": "进行中", "ticket": "SBS#2", "title": "Dup B"}
        )
        self.write_row(
            root,
            "url-only",
            {
                "status": "进行中",
                "url": "https://github.com/owner/repo/issues/5",
                "title": "URL only",
            },
        )
        self.set_cases(
            {
                "1": {"mode": "closed", "closedAt": "2026-01-02T12:00:00Z"},
                "2": {"mode": "open"},
                "3": {"mode": "fail", "stderr": "synthetic gh failure\n"},
                "4": {"mode": "closed", "closedAt": "2026-01-04T00:00:00Z"},
                "5": {"mode": "closed", "closedAt": "2026-01-03T00:00:00Z"},
            }
        )
        result = self.run_board(home, "sync")
        self.assertEqual(result.returncode, 0, result.stderr)
        for name in ("closed", "queued-closed", "url-only"):
            self.assertFalse((root / "data" / "rows" / f"{name}.json").exists())
        self.assertEqual(self.row(root, "open")["status"], "进行中")
        self.assertEqual(self.row(root, "failed")["status"], "等你拍板")
        board = json.loads((root / "data" / "board.json").read_text(encoding="utf-8"))
        titles = {row["title"] for row in board["rows"]}
        for title in ("Closed", "URL only"):
            self.assertNotIn(title, titles)
        self.assertIn("已关闭并删除 3 行", result.stdout)
        self.assertIn("synthetic gh failure", result.stdout)
        self.assertIn("重复工单号清单", result.stdout)
        self.assertIn("owner/repo-b#2", result.stdout)
        timeline = json.loads(
            self.timeline_file("owner/repo", 1).read_text(encoding="utf-8")
        )
        self.assertEqual(timeline[0]["status"], "已关闭")
        self.assertEqual(timeline[0]["text"], "GitHub 工单已关闭，删行")
        calls = [
            json.loads(line)
            for line in self.gh_log.read_text(encoding="utf-8").splitlines()
        ]
        self.assertIn(
            ["issue", "view", "2", "-R", "owner/repo-b", "--json", "state,closedAt,milestone,title,body"],
            calls,
        )
        self.assertIn(
            ["issue", "view", "5", "-R", "owner/repo", "--json", "state,closedAt,milestone,title,body"],
            calls,
        )
        self.assertIn(
            ["issue", "edit", "1", "-R", "owner/repo", "--remove-label", "进行中"],
            calls,
        )
        self.assertIn(
            ["issue", "edit", "5", "-R", "owner/repo", "--remove-label", "进行中"],
            calls,
        )

    def test_sync_uses_ticket_when_display_url_is_another_pr(self):
        home, root = self.new_board("sync-pr-link", {"#": "owner/repo"})
        self.write_row(
            root,
            "t38",
            {
                "ticket": "#671",
                "status": "进行中",
                "title": "Legacy",
                "url": "https://github.com/owner/repo/pull/708",
            },
        )
        self.set_cases({"671": {"mode": "closed", "closedAt": "2026-01-02T12:00:00Z"}})
        result = self.run_board(home, "sync")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((root / "data" / "rows" / "t38.json").exists())
        calls = [
            json.loads(line)
            for line in self.gh_log.read_text(encoding="utf-8").splitlines()
        ]
        self.assertIn(
            ["issue", "view", "671", "-R", "owner/repo", "--json", "state,closedAt,milestone,title,body"],
            calls,
        )
        self.assertTrue(self.timeline_file("owner/repo", 671).is_file())

    def test_gh_timeout_is_reported(self):
        gh = _load_gh_module()
        gh.GH_TIMEOUT = 0.1
        self.set_cases({"7": {"mode": "open", "sleep": 1}})
        path = str(self.tmpdir / "bin") + os.pathsep + os.environ.get("PATH", "")
        with mock.patch.dict(os.environ, {"PATH": path, "AGY_TASK_GH_BIN": ""}):
            result = gh.gh_result("owner/repo", 7)
        self.assertFalse(result["ok"])
        self.assertIn("timed out", result["reason"])

    def test_sync_rereads_lock_and_skips_row_changed_during_gh(self):
        home, root = self.new_board("reread", {"#": "owner/repo"})
        self.write_row(root, "row", {"status": "进行中", "ticket": "#7", "title": "Row"})
        marker, release = self.tmpdir / "gh-started", self.tmpdir / "gh-release"
        self.set_cases({"7": {"mode": "open", "release": str(release), "release_deadline": time.monotonic() + 30, "marker": str(marker)}})
        extra = {"AGY_TASK_BOARD_LOCK_TIMEOUT_SEC": "20"}
        process = subprocess.Popen(
            [sys.executable, str(BOARD_PY), "sync"],
            env=self.env(home, extra),
            cwd=str(self.tmpdir),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline and not marker.exists():
                time.sleep(0.02)
            self.assertTrue(marker.exists())
            changed = self.run_board(home, "set", "row", json.dumps({"ticket": "#8"}), extra=extra)
            self.assertEqual(changed.returncode, 0, changed.stderr)
            release.write_text("x", encoding="utf-8")
            out, err = process.communicate(timeout=30)
        finally:
            release.write_text("x", encoding="utf-8")
            process.kill()
            process.communicate()
        self.assertEqual(process.returncode, 0, err)
        self.assertEqual(self.row(root, "row")["ticket"], "#8")
        self.assertIn("工单号已变", out)

    def test_row_write_survives_aggregate_failure_and_rebuild_recovers(self):
        home, root = self.new_board("recover", {"#": "owner/repo"})
        board = root / "data" / "board.json"
        board.parent.mkdir(parents=True)
        board.write_text(json.dumps({"rows": [], "note": "old"}), encoding="utf-8")
        inject = self.tmpdir / "inject"
        inject.mkdir()
        (inject / "sitecustomize.py").write_text(
            "import os\n_real = os.replace\ndef replace(src, dst):\n"
            "    if os.path.basename(str(dst)) == 'board.json':\n"
            "        raise OSError('synthetic aggregate write failure')\n"
            "    return _real(src, dst)\nos.replace = replace\n",
            encoding="utf-8",
        )
        result = self.run_board(
            home,
            "set",
            "row",
            json.dumps({"status": "进行中", "ticket": "#1", "title": "Row"}),
            extra={"PYTHONPATH": str(inject)},
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("synthetic aggregate write failure", result.stderr)
        self.assertEqual(self.row(root, "row")["title"], "Row")
        self.assertEqual(json.loads(board.read_text(encoding="utf-8"))["note"], "old")
        self.assertEqual(list((root / "data").glob(".*.tmp")), [])
        rebuilt = self.run_board(home, "build")
        self.assertEqual(rebuilt.returncode, 0, rebuilt.stderr)
        self.assertEqual(
            json.loads(board.read_text(encoding="utf-8"))["rows"][0]["title"], "Row"
        )

    def test_keyboard_interrupt_returns_130_and_releases_lock(self):
        home, root = self.new_board("interrupt", {"#": "owner/repo"})
        inject = self.tmpdir / "interrupt-inject"
        inject.mkdir()
        (inject / "sitecustomize.py").write_text(
            "import os\n_real = os.replace\ndef replace(src, dst):\n"
            "    if os.path.basename(str(dst)) == 'board.json':\n"
            "        raise KeyboardInterrupt\n"
            "    return _real(src, dst)\nos.replace = replace\n",
            encoding="utf-8",
        )
        result = self.run_board(
            home,
            "set",
            "row",
            json.dumps({"status": "进行中", "ticket": "#1", "title": "Row"}),
            extra={"PYTHONPATH": str(inject)},
        )
        self.assertEqual(result.returncode, 130)
        self.assertEqual(self.row(root, "row")["title"], "Row")
        rebuilt = self.run_board(home, "build")
        self.assertEqual(rebuilt.returncode, 0, rebuilt.stderr)

    def test_concurrent_sets_keep_both_fields(self):
        home, root = self.new_board("concurrent", {"#": "owner/repo"})
        self.write_row(root, "row", {"status": "进行中", "ticket": "#1", "title": "Row"})
        processes = [
            subprocess.Popen(
                [sys.executable, str(BOARD_PY), "set", "row", json.dumps(patch)],
                env=self.env(home),
                cwd=str(self.tmpdir),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            for patch in ({"stage": "stage-a"}, {"result": "result-b"})
        ]
        for process in processes:
            _out, err = process.communicate(timeout=20)
            self.assertEqual(process.returncode, 0, err)
        row = self.row(root, "row")
        self.assertEqual((row["stage"], row["result"]), ("stage-a", "result-b"))

if __name__ == "__main__":
    unittest.main()
